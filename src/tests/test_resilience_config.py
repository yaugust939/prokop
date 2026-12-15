"""Тесты конфигурации устойчивости: ``providers``, ``trace``, ``hooks`` и пути.

Проверяются умолчания (поведение 0.13.0), строгий разбор, безопасность
(секреты не хранятся в конфиге, команды hooks не исполняются) и пути профиля.
Сеть не используется.
"""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError, load_config, save_config
from prokop.hooks.config import HooksConfig, hooks_config_from_dict
from prokop.paths import (
    HEALTH_FILENAME,
    STATE_DIR,
    TRACES_DIR,
    resolve_health_path,
    resolve_home,
    resolve_state_path,
    resolve_traces_path,
)
from prokop.providers.config import (
    DEFAULT_BASE_S,
    DEFAULT_CAP_S,
    DEFAULT_COOLDOWN_S,
    DEFAULT_KEY_STRATEGY,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_COOLDOWN_S,
    DEFAULT_MAX_WAIT_S,
    DEFAULT_RETRY_AFTER_CAP_S,
    FallbackTarget,
    ProvidersConfig,
    RetryConfig,
    providers_config_from_dict,
)
from prokop.trace.config import TraceConfig, trace_config_from_dict


# --- сырые секции Config ---------------------------------------------------


def test_config_without_resilience_sections_keeps_defaults():
    config = Config.from_dict({})
    assert config.providers == {}
    assert config.trace == {}
    assert config.hooks == {}
    dumped = Config().to_dict()
    assert dumped["providers"] == {}
    assert dumped["trace"] == {}
    assert dumped["hooks"] == {}
    assert Config.from_dict(None).providers == {}


@pytest.mark.parametrize("section", ["providers", "trace", "hooks"])
@pytest.mark.parametrize("bad", ["строка", ["список"], 7, True])
def test_config_rejects_non_dict_resilience_sections(section, bad):
    with pytest.raises(ConfigError):
        Config.from_dict({section: bad})


def test_config_keeps_unknown_resilience_keys_raw_for_strict_layer():
    config = Config.from_dict(
        {
            "providers": {"retry": {"bogus": 1}},
            "trace": {"bogus": 1},
            "hooks": {"bogus": 1},
        }
    )
    assert config.providers == {"retry": {"bogus": 1}}
    assert config.trace == {"bogus": 1}
    assert config.hooks == {"bogus": 1}
    with pytest.raises(ConfigError):
        providers_config_from_dict(config.providers)
    with pytest.raises(ConfigError):
        trace_config_from_dict(config.trace)
    with pytest.raises(ConfigError):
        hooks_config_from_dict(config.hooks)


def test_config_resilience_sections_roundtrip_through_yaml(home):
    sections = {
        "providers": {
            "retry": {"max_attempts": 4, "base_s": 0.5},
            "deepseek": {"keys": ["env:DEEPSEEK_API_KEY_2"], "key_strategy": "round_robin"},
            "fallback": {
                "chain": [{"provider": "deepseek-alt", "model": "deepseek-v4-flash"}]
            },
        },
        "trace": {"enabled": True, "capture": "redacted"},
        "hooks": {"queue_size": 50, "timeout_s": 5},
    }
    config = Config.from_dict(sections)
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.providers == sections["providers"]
    assert loaded.trace == sections["trace"]
    assert loaded.hooks == sections["hooks"]
    assert Config.from_dict(config.to_dict()).providers == sections["providers"]


# --- providers: умолчания (поведение 0.13.0) --------------------------------


def test_providers_defaults_match_013_behavior():
    for data in (None, {}):
        cfg = providers_config_from_dict(data)
        assert isinstance(cfg, ProvidersConfig)
        assert cfg.retry == RetryConfig(
            max_attempts=DEFAULT_MAX_ATTEMPTS,
            base_s=DEFAULT_BASE_S,
            cap_s=DEFAULT_CAP_S,
            retry_after_cap_s=DEFAULT_RETRY_AFTER_CAP_S,
        )
        assert (cfg.retry.max_attempts, cfg.retry.base_s, cfg.retry.cap_s, cfg.retry.retry_after_cap_s) == (
            3,
            1.0,
            30.0,
            60.0,
        )
        assert cfg.fallback.chain == ()
        assert cfg.fallback.triggers == ("rate_limit", "transient", "network", "auth")
        assert cfg.fallback.cooldown_s == DEFAULT_COOLDOWN_S == 60
        assert cfg.fallback.max_cooldown_s == DEFAULT_MAX_COOLDOWN_S == 600
        assert cfg.fallback.max_wait_s == DEFAULT_MAX_WAIT_S == 120
        assert cfg.providers == {}
        settings = cfg.provider("deepseek")
        assert settings.keys == ()
        assert settings.env_vars == ()
        assert settings.key_strategy == DEFAULT_KEY_STRATEGY == "fill_first"


def test_providers_full_section_parses():
    section = {
        "retry": {
            "max_attempts": 5,
            "base_s": 0.5,
            "cap_s": 10,
            "retry_after_cap_s": 20,
        },
        "deepseek": {
            "keys": ["env:DEEPSEEK_API_KEY_2", "DEEPSEEK_API_KEY_3"],
            "env_vars": ["DEEPSEEK_API_KEY"],
            "key_strategy": "round_robin",
        },
        "openai-compatible": {"key_strategy": " FILL_FIRST "},
        "fallback": {
            "chain": [
                {"provider": "deepseek-alt", "model": "deepseek-v4-flash"},
                {"provider": "backup", "model": "some-model"},
            ],
            "triggers": ["rate_limit", "network", "rate_limit"],
            "cooldown_s": 30,
            "max_cooldown_s": 300,
            "max_wait_s": 60,
        },
    }
    cfg = providers_config_from_dict(section)
    assert cfg.retry == RetryConfig(5, 0.5, 10.0, 20.0)
    deepseek = cfg.providers["deepseek"]
    assert deepseek.keys == ("DEEPSEEK_API_KEY_2", "DEEPSEEK_API_KEY_3")
    assert deepseek.env_vars == ("DEEPSEEK_API_KEY",)
    assert deepseek.key_names == (
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_API_KEY_2",
        "DEEPSEEK_API_KEY_3",
    )
    assert deepseek.key_strategy == "round_robin"
    assert cfg.providers["openai-compatible"].key_strategy == "fill_first"
    assert cfg.fallback.chain == (
        FallbackTarget(provider="deepseek-alt", model="deepseek-v4-flash"),
        FallbackTarget(provider="backup", model="some-model"),
    )
    assert cfg.fallback.triggers == ("rate_limit", "network")
    assert cfg.fallback.cooldown_s == 30
    assert cfg.fallback.max_cooldown_s == 300
    assert cfg.fallback.max_wait_s == 60


def test_providers_section_must_be_dict():
    for bad in ("deepseek", ["retry"], 1):
        with pytest.raises(ConfigError):
            providers_config_from_dict(bad)


@pytest.mark.parametrize(
    "data",
    [
        {"retry": {"bogus": 1}},
        {"fallback": {"bogus": 1}},
    ],
)
def test_providers_unknown_retry_keys_raise(data):
    with pytest.raises(ConfigError):
        providers_config_from_dict(data)


@pytest.mark.parametrize("value", [0, -1, 1.5, "abc", True, None])
def test_retry_max_attempts_validation(value):
    if value is None:
        assert providers_config_from_dict({"retry": {"max_attempts": value}}).retry.max_attempts == 3
        return
    with pytest.raises(ConfigError):
        providers_config_from_dict({"retry": {"max_attempts": value}})


@pytest.mark.parametrize("field", ["base_s", "cap_s", "retry_after_cap_s"])
@pytest.mark.parametrize("value", [0, -1, "abc", True, float("nan"), float("inf")])
def test_retry_seconds_validation(field, value):
    with pytest.raises(ConfigError):
        providers_config_from_dict({"retry": {field: value}})


# --- providers: триггеры и цепочка -----------------------------------------


@pytest.mark.parametrize("trigger", ["invalid", "context", "mystery", "", 1])
def test_fallback_triggers_reject_forbidden_and_unknown(trigger):
    with pytest.raises(ConfigError):
        providers_config_from_dict({"fallback": {"triggers": [trigger]}})


def test_fallback_triggers_scalar_string_raises():
    with pytest.raises(ConfigError):
        providers_config_from_dict({"fallback": {"triggers": "rate_limit"}})


def test_fallback_triggers_empty_list_allowed():
    cfg = providers_config_from_dict({"fallback": {"triggers": []}})
    assert cfg.fallback.triggers == ()


@pytest.mark.parametrize(
    "section",
    [
        {"fallback": "нет"},
        {"fallback": {"unknown": 1}},
        {"fallback": {"chain": "deepseek"}},
        {"fallback": {"chain": ["deepseek"]}},
        {"fallback": {"chain": [{"provider": "deepseek"}]}},
        {"fallback": {"chain": [{"model": "m"}]}},
        {"fallback": {"chain": [{"provider": "", "model": "m"}]}},
        {"fallback": {"chain": [{"provider": "p", "model": "   "}]}},
        {"fallback": {"chain": [{"provider": "p", "model": "m", "extra": 1}]}},
        {"fallback": {"chain": [{"provider": 1, "model": "m"}]}},
        {"fallback": {"cooldown_s": -1}},
        {"fallback": {"max_cooldown_s": -1}},
        {"fallback": {"max_wait_s": -1}},
        {"fallback": {"cooldown_s": float("nan")}},
        {"fallback": {"cooldown_s": 60, "max_cooldown_s": 30}},
    ],
)
def test_fallback_strict_validation(section):
    with pytest.raises(ConfigError):
        providers_config_from_dict(section)


def test_fallback_zero_wait_and_cooldown_allowed():
    cfg = providers_config_from_dict(
        {"fallback": {"cooldown_s": 0, "max_cooldown_s": 0, "max_wait_s": 0}}
    )
    assert cfg.fallback.cooldown_s == 0
    assert cfg.fallback.max_cooldown_s == 0
    assert cfg.fallback.max_wait_s == 0


# --- providers: настройки провайдера и ключи -------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        "deepseek",
        ["env:A"],
        {"unknown": 1},
        {"keys": "env:A"},
        {"keys": ["sk-live-secret-value"]},
        {"keys": ["env:"]},
        {"keys": ["env:1BAD"]},
        {"keys": ["DEEPSEEK API KEY"]},
        {"keys": [""]},
        {"keys": [1]},
        {"env_vars": "DEEPSEEK_API_KEY"},
        {"env_vars": ["sk-live-secret-value"]},
        {"env_vars": ["env:DEEPSEEK_API_KEY"]},
        {"key_strategy": "random"},
        {"key_strategy": 1},
    ],
)
def test_provider_settings_strict_validation(spec):
    with pytest.raises(ConfigError):
        providers_config_from_dict({"deepseek": spec})


def test_provider_key_reference_normalization_and_dedupe():
    cfg = providers_config_from_dict(
        {
            "deepseek": {
                "keys": ["env:DEEPSEEK_API_KEY_2", " DEEPSEEK_API_KEY_2 ", "DEEPSEEK_API_KEY_3"],
                "env_vars": ["DEEPSEEK_API_KEY", "DEEPSEEK_API_KEY"],
                "key_strategy": "round_robin",
            }
        }
    )
    settings = cfg.providers["deepseek"]
    assert settings.keys == ("DEEPSEEK_API_KEY_2", "DEEPSEEK_API_KEY_3")
    assert settings.env_vars == ("DEEPSEEK_API_KEY",)
    assert settings.key_names == (
        "DEEPSEEK_API_KEY",
        "DEEPSEEK_API_KEY_2",
        "DEEPSEEK_API_KEY_3",
    )


def test_provider_empty_settings_allowed():
    cfg = providers_config_from_dict({"deepseek": {}})
    assert cfg.providers["deepseek"].keys == ()
    assert cfg.providers["deepseek"].key_strategy == "fill_first"


def test_provider_name_must_be_non_empty_string():
    with pytest.raises(ConfigError):
        providers_config_from_dict({"": {}})
    with pytest.raises(ConfigError):
        providers_config_from_dict({1: {}})


# --- trace ----------------------------------------------------------------


def test_trace_defaults_are_disabled_opt_in():
    for data in (None, {}):
        cfg = trace_config_from_dict(data)
        assert isinstance(cfg, TraceConfig)
        assert cfg.enabled is False
        assert cfg.capture == "redacted"
        assert cfg.retention_days == 30
        assert cfg.max_mb == 500
        assert cfg.max_value_bytes == 2048


def test_trace_full_section_parses_and_enabled_defaults_redacted():
    cfg = trace_config_from_dict(
        {
            "enabled": "да",
            "capture": "FULL",
            "retention_days": 7,
            "max_mb": 100.5,
            "max_value_bytes": 1024,
        }
    )
    assert cfg.enabled is True
    assert cfg.capture == "full"
    assert cfg.retention_days == 7
    assert cfg.max_mb == 100.5
    assert cfg.max_value_bytes == 1024

    enabled_only = trace_config_from_dict({"enabled": True})
    assert enabled_only.enabled is True
    assert enabled_only.capture == "redacted"


@pytest.mark.parametrize("capture", ["metadata", "redacted", "full"])
def test_trace_capture_modes_accepted(capture):
    assert trace_config_from_dict({"capture": capture}).capture == capture


@pytest.mark.parametrize(
    "section",
    [
        "trace",
        {"unknown": 1},
        {"enabled": "может быть"},
        {"enabled": []},
        {"capture": "everything"},
        {"capture": 1},
        {"retention_days": 0},
        {"retention_days": -1},
        {"retention_days": 1.5},
        {"retention_days": "abc"},
        {"retention_days": True},
        {"max_mb": 0},
        {"max_mb": -1},
        {"max_mb": "abc"},
        {"max_mb": float("inf")},
        {"max_value_bytes": 0},
        {"max_value_bytes": -5},
        {"max_value_bytes": True},
    ],
)
def test_trace_strict_validation(section):
    with pytest.raises(ConfigError):
        trace_config_from_dict(section)


# --- hooks ----------------------------------------------------------------


def test_hooks_defaults():
    for data in (None, {}):
        cfg = hooks_config_from_dict(data)
        assert isinstance(cfg, HooksConfig)
        assert cfg.queue_size == 1000
        assert cfg.timeout_s == 30
        assert cfg.drain_timeout_s == 10
        assert cfg.unsupported == ()


def test_hooks_values_parse():
    cfg = hooks_config_from_dict(
        {"queue_size": 10, "timeout_s": 2.5, "drain_timeout_s": 0.5}
    )
    assert cfg.queue_size == 10
    assert cfg.timeout_s == 2.5
    assert cfg.drain_timeout_s == 0.5
    assert cfg.unsupported == ()


@pytest.mark.parametrize("key", ["command", "exec", "plugins"])
def test_hooks_unsupported_keys_remembered_not_executed(key):
    cfg = hooks_config_from_dict({key: "echo should-not-run", "queue_size": 20})
    assert cfg.unsupported == (key,)
    assert cfg.queue_size == 20


def test_hooks_all_unsupported_keys_order_is_stable():
    cfg = hooks_config_from_dict(
        {"plugins": ["x"], "command": "echo hi", "exec": ["sh", "-c", "true"]}
    )
    assert cfg.unsupported == ("command", "exec", "plugins")


@pytest.mark.parametrize("key", ["command", "exec", "plugins"])
def test_hooks_unsupported_dict_value_rejected(key):
    with pytest.raises(ConfigError):
        hooks_config_from_dict({key: {"run": "echo hi"}})


@pytest.mark.parametrize(
    "section",
    [
        "hooks",
        {"unknown": 1},
        {"queue_size": 0},
        {"queue_size": -1},
        {"queue_size": 1.5},
        {"queue_size": True},
        {"queue_size": "abc"},
        {"timeout_s": 0},
        {"timeout_s": -1},
        {"timeout_s": "abc"},
        {"timeout_s": True},
        {"drain_timeout_s": 0},
        {"drain_timeout_s": -1},
        {"drain_timeout_s": float("nan")},
    ],
)
def test_hooks_strict_validation(section):
    with pytest.raises(ConfigError):
        hooks_config_from_dict(section)


# --- paths ----------------------------------------------------------------


def test_paths_constants_and_profile_isolation(home):
    assert TRACES_DIR == "traces"
    assert STATE_DIR == "state"
    assert HEALTH_FILENAME == "health.json"

    first = resolve_home("alpha")
    second = resolve_home("beta")
    assert first != second
    assert resolve_traces_path("alpha") == first / "traces"
    assert resolve_state_path("alpha") == first / "state"
    assert resolve_health_path("alpha") == first / "state" / "health.json"
    assert resolve_traces_path("alpha") != resolve_traces_path("beta")
    assert resolve_state_path("alpha") != resolve_state_path("beta")

    # Пути только вычисляются: opt-in трасса не создаёт каталог.
    assert not resolve_traces_path("alpha").exists()
    assert not resolve_state_path("alpha").exists()
