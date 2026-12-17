"""Тесты секции ``router`` и прайса (строгий разбор, без сети)."""

from __future__ import annotations

import pytest

from prokop.config import Config, ConfigError, load_config, save_config
from prokop.providers.registry import ProviderRegistry
from prokop.routing.config import (
    BudgetConfig,
    ModelSpecConfig,
    RouterConfig,
    router_config_from_dict,
)
from prokop.routing.pricing import Price, price_of


@pytest.fixture()
def registry():
    reg = ProviderRegistry()
    reg.discover()
    return reg


def _valid_section(**overrides):
    section = {
        "enabled": True,
        "long_context_tokens": 24000,
        "fallback_on": ["transient", "billing"],
        "models": {
            "deepseek-chat": {
                "provider": "deepseek",
                "context_length": 128000,
                "vision": False,
                "input_per_1k": 0.3,
                "output_per_1k": 1.2,
                "max_tokens": 4096,
            },
            "deepseek-vl": {
                "provider": "deepseek",
                "vision": True,
                "input_per_1k": 0.5,
                "output_per_1k": 1.5,
            },
            "deepseek-reasoner": {
                "provider": "deepseek",
                "input_per_1k": 0.6,
                "output_per_1k": 2.2,
                "reasoning_effort": "high",
            },
        },
        "routes": {
            "text": ["deepseek-chat"],
            "code": ["deepseek-reasoner", "deepseek-chat"],
            "long_context": ["deepseek-chat"],
            "tools": ["deepseek-chat"],
            "vision": ["deepseek-vl"],
            "subagent": ["deepseek-chat"],
        },
        "budget": {
            "session_limit": None,
            "daily_limit": None,
            "on_exhausted": "refuse",
        },
    }
    section.update(overrides)
    return section


# --- Config (сырая секция) ------------------------------------------------


def test_config_without_router_section_is_disabled():
    assert Config.from_dict({}).router == {}
    assert Config.from_dict(None).router == {}
    assert Config().to_dict()["router"] == {}
    cfg = router_config_from_dict(Config.from_dict({}).router)
    assert isinstance(cfg, RouterConfig)
    assert cfg.enabled is False
    assert cfg.long_context_tokens == 24000
    assert cfg.fallback_on == ("transient", "billing")
    assert cfg.budget == BudgetConfig()
    assert cfg.budget.on_exhausted == "refuse"


def test_config_from_empty_dict_does_not_fail():
    config = Config.from_dict({})
    assert config.router == {}
    assert config.model.provider is None


def test_config_rejects_scalar_router_section():
    with pytest.raises(ConfigError):
        Config.from_dict({"router": "включить"})
    with pytest.raises(ConfigError):
        Config.from_dict({"router": ["deepseek-chat"]})
    with pytest.raises(ConfigError):
        router_config_from_dict("включить")


def test_config_keeps_unknown_router_keys_raw_for_strict_layer():
    config = Config.from_dict({"router": {"enabled": True, "routes": {}}})
    assert config.router["enabled"] is True
    with pytest.raises(ConfigError):
        router_config_from_dict(config.router)


def test_valid_section_parses_full_contract():
    cfg = router_config_from_dict(_valid_section(), registry=None)
    assert cfg.enabled is True
    assert cfg.long_context_tokens == 24000
    assert cfg.fallback_on == ("transient", "billing")
    assert set(cfg.models) == {"deepseek-chat", "deepseek-vl", "deepseek-reasoner"}
    chat = cfg.models["deepseek-chat"]
    assert chat.provider == "deepseek"
    assert chat.context_length == 128000
    assert chat.vision is False
    assert chat.input_per_1k == 0.3
    assert chat.output_per_1k == 1.2
    assert chat.max_tokens == 4096
    assert chat.temperature is None
    assert chat.reasoning_effort is None
    assert cfg.models["deepseek-vl"].vision is True
    assert cfg.models["deepseek-reasoner"].reasoning_effort == "high"
    assert cfg.routes["code"] == ("deepseek-reasoner", "deepseek-chat")
    assert cfg.chain("vision") == ("deepseek-vl",)
    assert cfg.chain("missing-kind") == ("deepseek-chat",)
    assert cfg.budget.session_limit is None
    assert cfg.budget.daily_limit is None
    assert cfg.budget.on_exhausted == "refuse"
    assert cfg.budget.active is False


def test_model_reasoning_effort_is_normalized_and_nullable():
    section = _valid_section()
    section["models"]["deepseek-chat"]["reasoning_effort"] = "  HIGH "
    section["models"]["deepseek-vl"]["reasoning_effort"] = ""
    section["models"]["deepseek-reasoner"]["reasoning_effort"] = None
    cfg = router_config_from_dict(section)
    assert cfg.models["deepseek-chat"].reasoning_effort == "high"
    assert cfg.models["deepseek-vl"].reasoning_effort is None
    assert cfg.models["deepseek-reasoner"].reasoning_effort is None


def test_model_reasoning_effort_rejects_unknown_value():
    for bad in ("ultra", 5, ["high"]):
        section = _valid_section()
        section["models"]["deepseek-chat"]["reasoning_effort"] = bad
        with pytest.raises(ConfigError) as exc:
            router_config_from_dict(section)
        assert str(exc.value).startswith(
            "router.models.deepseek-chat.reasoning_effort:"
        )


def test_unknown_top_level_key_raises():
    with pytest.raises(ConfigError):
        router_config_from_dict(_valid_section(routez={}))


def test_unknown_model_key_raises():
    section = _valid_section()
    section["models"]["deepseek-chat"]["contxt_length"] = 128000
    with pytest.raises(ConfigError) as exc:
        router_config_from_dict(section)
    assert "contxt_length" in str(exc.value)


def test_unknown_budget_key_raises():
    section = _valid_section()
    section["budget"]["day_limit"] = 10.0
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


def test_unknown_task_kind_in_routes_raises():
    section = _valid_section()
    section["routes"]["audio"] = ["deepseek-chat"]
    with pytest.raises(ConfigError) as exc:
        router_config_from_dict(section)
    assert "audio" in str(exc.value)


def test_route_model_missing_from_models_raises():
    section = _valid_section()
    section["routes"]["text"] = ["ghost"]
    with pytest.raises(ConfigError) as exc:
        router_config_from_dict(section)
    assert "ghost" in str(exc.value)


def test_unknown_provider_with_registry_raises(registry):
    section = _valid_section()
    section["models"]["deepseek-chat"]["provider"] = "ghost-provider"
    with pytest.raises(ConfigError) as exc:
        router_config_from_dict(section, registry=registry)
    assert "ghost-provider" in str(exc.value)


def test_known_provider_and_alias_pass_registry(registry):
    section = _valid_section()
    section["models"]["deepseek-chat"]["provider"] = "deepseek"
    section["models"]["deepseek-vl"]["provider"] = "openai"  # псевдоним openai-compatible
    cfg = router_config_from_dict(section, registry=registry)
    assert cfg.models["deepseek-vl"].provider == "openai"


def test_unknown_provider_without_registry_is_not_checked():
    section = _valid_section()
    section["models"]["deepseek-chat"]["provider"] = "any-name"
    cfg = router_config_from_dict(section)
    assert cfg.models["deepseek-chat"].provider == "any-name"


def test_missing_provider_raises():
    section = _valid_section()
    del section["models"]["deepseek-chat"]["provider"]
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


def test_scalar_model_spec_raises():
    section = _valid_section()
    section["models"]["deepseek-chat"] = "deepseek"
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


@pytest.mark.parametrize(
    "prices",
    [
        {"input_per_1k": 1.0},
        {"output_per_1k": 2.0},
        {"input_per_1k": 1.0, "output_per_1k": None},
        {"input_per_1k": None, "output_per_1k": 2.0},
        {"input_per_1k": -1.0, "output_per_1k": 2.0},
        {"input_per_1k": 1.0, "output_per_1k": -2.0},
        {"input_per_1k": "abc", "output_per_1k": 2.0},
        {"input_per_1k": True, "output_per_1k": 2.0},
    ],
)
def test_incomplete_or_negative_price_raises(prices):
    section = _valid_section()
    spec = section["models"]["deepseek-chat"]
    spec.pop("input_per_1k", None)
    spec.pop("output_per_1k", None)
    spec.update(prices)
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


def test_missing_price_is_none_not_zero():
    section = _valid_section()
    spec = section["models"]["deepseek-chat"]
    spec.pop("input_per_1k")
    spec.pop("output_per_1k")
    cfg = router_config_from_dict(section)
    model = cfg.models["deepseek-chat"]
    assert model.input_per_1k is None
    assert model.output_per_1k is None
    assert price_of(model) is None


def test_local_in_fallback_on_raises():
    with pytest.raises(ConfigError) as exc:
        router_config_from_dict(_valid_section(fallback_on=["transient", "local"]))
    assert "local" in str(exc.value)


def test_unknown_fallback_kind_raises():
    with pytest.raises(ConfigError):
        router_config_from_dict(_valid_section(fallback_on=["mystery"]))


def test_fallback_on_scalar_string_raises():
    with pytest.raises(ConfigError):
        router_config_from_dict(_valid_section(fallback_on="transient"))


def test_on_exhausted_invalid_raises():
    section = _valid_section()
    section["budget"]["on_exhausted"] = "allow"
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


def test_on_exhausted_downgrade_accepted():
    section = _valid_section()
    section["budget"] = {"session_limit": 10.0, "daily_limit": 50.0, "on_exhausted": "downgrade"}
    cfg = router_config_from_dict(section)
    assert cfg.budget.on_exhausted == "downgrade"
    assert cfg.budget.session_limit == 10.0
    assert cfg.budget.daily_limit == 50.0
    assert cfg.budget.active is True


@pytest.mark.parametrize("limit", [0, -1, "abc", True, float("nan")])
def test_invalid_budget_limit_raises(limit):
    section = _valid_section()
    section["budget"]["session_limit"] = limit
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


@pytest.mark.parametrize("value", [0, -5, "много", 1.5, True])
def test_invalid_long_context_tokens_raises(value):
    with pytest.raises(ConfigError):
        router_config_from_dict(_valid_section(long_context_tokens=value))


def test_enabled_requires_models_and_text_route():
    section = _valid_section()
    section["models"] = {}
    section["routes"] = {}
    with pytest.raises(ConfigError):
        router_config_from_dict(section)

    section = _valid_section()
    del section["routes"]["text"]
    with pytest.raises(ConfigError):
        router_config_from_dict(section)


def test_disabled_section_may_have_partial_content():
    cfg = router_config_from_dict({"enabled": False})
    assert cfg.enabled is False
    assert cfg.models == {}
    assert cfg.routes == {}


def test_router_section_roundtrip_through_yaml(home):
    section = _valid_section()
    config = Config.from_dict({"router": section})
    save_config(config, home)
    loaded = load_config(home)
    assert loaded.router == section
    cfg = router_config_from_dict(loaded.router)
    assert cfg.enabled is True
    assert cfg.routes["code"] == ("deepseek-reasoner", "deepseek-chat")
    assert price_of(cfg.models["deepseek-chat"]) == Price(0.3, 1.2)


# --- Price ---------------------------------------------------------------


def test_price_cost_formula():
    price = Price(input_per_1k=1.0, output_per_1k=2.0)
    assert price.cost(1000, 500) == 2.0
    assert price.cost(0, 0) == 0.0
    assert price.cost(2000, 1000) == 4.0


def test_price_cost_clamps_negative_tokens():
    price = Price(input_per_1k=1.0, output_per_1k=2.0)
    assert price.cost(-100, -50) == 0.0


def test_price_of_mapping_and_model_spec():
    assert price_of({"input_per_1k": 1.0, "output_per_1k": 2.0}) == Price(1.0, 2.0)
    assert price_of({"input_per_1k": 1.0}) is None
    spec = ModelSpecConfig(name="m", provider="deepseek", input_per_1k=0.3, output_per_1k=1.2)
    assert price_of(spec) == Price(0.3, 1.2)
    no_price = ModelSpecConfig(name="free", provider="ollama")
    assert price_of(no_price) is None
    assert price_of(None) is None
