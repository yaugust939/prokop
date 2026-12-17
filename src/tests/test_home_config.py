"""Тесты фундамента: профиль, конфигурация, время, логирование."""

from __future__ import annotations

from datetime import datetime

from prokop import home as home_mod
import pytest

from prokop.config import (
    REASONING_EFFORTS,
    AuxiliaryModelConfig,
    Config,
    ConfigError,
    GatesConfig,
    RunsConfig,
    load_config,
    normalize_reasoning_effort,
    save_config,
    config_path,
)
from prokop.timeutil import now, reset_cache
from prokop.logging_setup import configure, get_logger


def test_home_resolves_profile(home):
    assert home_mod.home_dir() == home / "test"
    assert home_mod.resolve("a", "b") == home / "test" / "a" / "b"


def test_home_switch_profile(home, monkeypatch):
    monkeypatch.setenv(home_mod.ENV_PROFILE, "second")
    home_mod.reset_cache()
    assert home_mod.profile_name() == "second"
    assert home_mod.home_dir().name == "second"


def test_config_roundtrip(home):
    config = Config()
    config.model.provider = "openai-compatible"
    config.model.model = "gpt-test"
    config.memory.provider = "builtin"
    config.toolsets.enabled = ["core", "coding"]
    config.auxiliary["compression"] = __import__(
        "prokop.config", fromlist=["AuxiliaryModelConfig"]
    ).AuxiliaryModelConfig(model="aux-model", timeout=10.0)
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.model.provider == "openai-compatible"
    assert loaded.toolsets.enabled == ["core", "coding"]
    assert loaded.aux("compression").model == "aux-model"
    assert loaded.aux("vision").model is None


def test_config_missing_file_defaults(home):
    loaded = load_config(home)
    assert loaded.model.provider is None


def test_now_is_timezone_aware(home):
    reset_cache()
    value = now("UTC")
    assert value.tzinfo is not None


def test_logger_namespaced():
    configure(level="WARNING")
    logger = get_logger("tools")
    assert logger.name == "prokop.tools"


# --- секции gates и runs (M2) ---------------------------------------------


def test_gates_defaults_are_off():
    """Гейты по умолчанию выключены — текущее поведение не меняется."""
    config = Config()
    assert isinstance(config.gates, GatesConfig)
    assert config.gates.enabled is False
    assert config.gates.tools == []
    assert config.gates.pause_on == ["ask"]
    assert config.to_dict()["gates"] == {
        "enabled": False,
        "tools": [],
        "pause_on": ["ask"],
    }


def test_runs_defaults_keep_current_behaviour():
    """Прогоны включены и ничего не меняют: журнал, 200 прогонов, 200 событий."""
    config = Config()
    assert isinstance(config.runs, RunsConfig)
    assert config.runs.enabled is True
    assert config.runs.keep == 200
    assert config.runs.export_events == 200
    assert config.to_dict()["runs"] == {
        "enabled": True,
        "keep": 200,
        "export_events": 200,
    }


def test_config_parses_gates_and_runs_sections():
    config = Config.from_dict(
        {
            "gates": {
                "enabled": True,
                "tools": ["run_command"],
                "pause_on": ["ask", "deny"],
            },
            "runs": {"enabled": False, "keep": 10, "export_events": 5},
        }
    )
    assert config.gates.enabled is True
    assert config.gates.tools == ["run_command"]
    assert config.gates.pause_on == ["ask", "deny"]
    assert config.runs.enabled is False
    assert (config.runs.keep, config.runs.export_events) == (10, 5)


def test_config_without_new_sections_keeps_defaults():
    config = Config.from_dict({"model": {"provider": "deepseek"}})
    assert config.model.provider == "deepseek"
    assert config.gates == GatesConfig()
    assert config.runs == RunsConfig()
    assert Config.from_dict(None).gates.enabled is False
    assert Config.from_dict({"gates": "мусор", "runs": 7}).runs == RunsConfig()


def test_gates_section_normalizes_values():
    gates = GatesConfig.from_dict(
        {"enabled": "да", "tools": [" run_command ", "", "run_command"], "pause_on": []}
    )
    assert gates.enabled is True
    assert gates.tools == ["run_command"]
    assert gates.pause_on == ["ask"], "пустой pause_on — значение по умолчанию"
    assert GatesConfig.from_dict({"enabled": "off"}).enabled is False


def test_runs_section_clamps_values():
    assert RunsConfig.from_dict({"keep": -5}).keep == 0
    assert RunsConfig.from_dict({"keep": "abc"}).keep == 200
    assert RunsConfig.from_dict({"export_events": "7"}).export_events == 7
    assert RunsConfig.from_dict({"enabled": "off"}).enabled is False
    assert RunsConfig.from_dict({"enabled": None}).enabled is True


def test_config_gates_runs_roundtrip_through_yaml(home):
    config = Config()
    config.gates = GatesConfig(enabled=True, tools=["run_command"], pause_on=["ask", "deny"])
    config.runs = RunsConfig(keep=20, export_events=50)
    save_config(config, home)

    loaded = load_config(home)
    assert loaded.gates == config.gates
    assert loaded.runs == config.runs
    assert config_path(home).exists()


# --- reasoning_effort: уровни размышления ----------------------------------


def test_reasoning_effort_levels_and_normalization():
    assert REASONING_EFFORTS == ("low", "medium", "high")
    assert normalize_reasoning_effort(None, label="model.reasoning_effort") is None
    assert normalize_reasoning_effort("", label="model.reasoning_effort") is None
    assert normalize_reasoning_effort("  ", label="model.reasoning_effort") is None
    for level in REASONING_EFFORTS:
        assert (
            normalize_reasoning_effort(
                f"  {level.upper()} ", label="model.reasoning_effort"
            )
            == level
        )


def test_reasoning_effort_rejects_unknown_value():
    with pytest.raises(ConfigError) as exc:
        normalize_reasoning_effort("extreme", label="model.reasoning_effort")
    assert str(exc.value).startswith("model.reasoning_effort:")
    with pytest.raises(ConfigError) as exc:
        normalize_reasoning_effort(3, label="model.reasoning_effort")
    assert str(exc.value).startswith("model.reasoning_effort:")


def test_config_model_reasoning_effort_validates_and_normalizes():
    config = Config.from_dict({"model": {"reasoning_effort": " High "}})
    assert config.model.reasoning_effort == "high"

    assert Config.from_dict({"model": {"reasoning_effort": None}}).model.reasoning_effort is None
    assert Config.from_dict({"model": {"reasoning_effort": ""}}).model.reasoning_effort is None

    with pytest.raises(ConfigError) as exc:
        Config.from_dict({"model": {"reasoning_effort": "ultra"}})
    assert str(exc.value).startswith("model.reasoning_effort:")

    with pytest.raises(ConfigError) as exc:
        Config.from_dict({"model": {"reasoning_effort": 1}})
    assert str(exc.value).startswith("model.reasoning_effort:")


def test_config_auxiliary_reasoning_effort_validates_and_normalizes():
    config = Config.from_dict(
        {
            "auxiliary": {
                "vision": {"model": "v", "reasoning_effort": "MEDIUM "},
                "titles": {"reasoning_effort": None},
                "compression": {"reasoning_effort": ""},
            }
        }
    )
    assert config.auxiliary["vision"] == AuxiliaryModelConfig(
        model="v", reasoning_effort="medium"
    )
    assert config.auxiliary["titles"].reasoning_effort is None
    assert config.auxiliary["compression"].reasoning_effort is None

    with pytest.raises(ConfigError) as exc:
        Config.from_dict(
            {"auxiliary": {"vision": {"reasoning_effort": "максимум"}}}
        )
    assert str(exc.value).startswith("auxiliary.vision.reasoning_effort:")

    with pytest.raises(ConfigError) as exc:
        Config.from_dict({"auxiliary": {"vision": {"reasoning_effort": 5}}})
    assert str(exc.value).startswith("auxiliary.vision.reasoning_effort:")
