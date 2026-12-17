"""Тесты слоя провайдеров."""

from __future__ import annotations

import logging

import pytest

from prokop.providers.profile import ProviderProfile, API_MODES
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.providers.registry import (
    ProviderRegistry,
    resolve_provider_by_url,
)


def _profile(name: str, **kwargs) -> ProviderProfile:
    return ProviderProfile(name=name, **kwargs)


def test_profile_rejects_unknown_api_mode():
    try:
        _profile("x", api_mode="nonexistent")
    except ValueError:
        pass
    else:
        raise AssertionError("ожидался ValueError")


def test_registry_last_wins_user_over_builtin():
    reg = ProviderRegistry()
    reg.register(_profile("p1", display_name="builtin"), ProviderRegistry.PRIORITY_BUILTIN)
    reg.register(_profile("p1", display_name="user"), ProviderRegistry.PRIORITY_USER)
    assert reg.get("p1").display_name == "user"


def test_registry_entrypoint_loses_to_builtin():
    reg = ProviderRegistry()
    reg.register(_profile("p1", display_name="builtin"), ProviderRegistry.PRIORITY_BUILTIN)
    reg.register(_profile("p1", display_name="pip"), ProviderRegistry.PRIORITY_ENTRYPOINT)
    assert reg.get("p1").display_name == "builtin"


def test_registry_lookup_by_alias():
    reg = ProviderRegistry()
    reg.register(_profile("main", aliases=["alias1", "alias2"]))
    assert reg.get("alias2").name == "main"
    assert reg.get("missing") is None


def test_resolve_provider_by_url_exact_hostname():
    reg = ProviderRegistry()
    reg.register(_profile("exact", hostname="api.example.com"))
    found = resolve_provider_by_url(reg, "https://api.example.com/v1")
    assert found is not None and found.name == "exact"
    # Подмена хоста подстрокой не проходит (точное сравнение).
    spoof = resolve_provider_by_url(reg, "https://api.example.com.evil.com/v1")
    assert spoof is None


def test_builtin_discovery_and_aux_config():
    reg = ProviderRegistry()
    reg.discover()
    assert reg.get("openai-compatible") is not None
    assert "openai" in [a for p in reg.list() for a in p.aliases]


# --- контракт reasoning -----------------------------------------------------


class _DummyTransport(ModelTransport):
    async def call(self, config: TransportConfig) -> ModelResponse:  # pragma: no cover
        return ModelResponse(content="ok")


def _cfg(**kwargs) -> TransportConfig:
    base = {"model": "m", "messages": [{"role": "user", "content": "secret-prompt-body"}]}
    base.update(kwargs)
    return TransportConfig(**base)  # type: ignore[arg-type]


def test_profile_reasoning_defaults_backward_compatible():
    profile = ProviderProfile(name="custom")
    assert profile.supports_reasoning is False
    assert profile.reasoning_effort_field == "reasoning_effort"
    assert profile.reasoning_effort_values == ("low", "medium", "high")


def test_profile_reasoning_validation_and_list_normalization():
    profile = ProviderProfile(
        name="p",
        supports_reasoning=True,
        reasoning_effort_values=["low", "high"],
    )
    assert profile.reasoning_effort_values == ("low", "high")

    with pytest.raises(ValueError):
        ProviderProfile(name="p", reasoning_effort_field="")
    with pytest.raises(ValueError):
        ProviderProfile(name="p", reasoning_effort_field="   ")
    with pytest.raises(ValueError):
        ProviderProfile(name="p", reasoning_effort_field=123)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ProviderProfile(name="p", supports_reasoning=True, reasoning_effort_values=())
    with pytest.raises(ValueError):
        ProviderProfile(name="p", reasoning_effort_values=("low", ""))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ProviderProfile(name="p", reasoning_effort_values="low")  # type: ignore[arg-type]
    trimmed = ProviderProfile(
        name="p",
        supports_reasoning=True,
        reasoning_effort_field=" thinking_effort ",
        reasoning_effort_values=[" HIGH ", "Low"],
    )
    assert trimmed.reasoning_effort_field == "thinking_effort"
    assert trimmed.reasoning_effort_values == ("high", "low")
    for reserved in ("model", "messages", "tools", "max_tokens", "temperature"):
        with pytest.raises(ValueError):
            ProviderProfile(name="p", reasoning_effort_field=reserved)


def test_builtin_reasoning_support_flags():
    from prokop.providers.builtin import BUILTIN_PROFILES

    by_name = {p.name: p for p in BUILTIN_PROFILES}
    for name in ("openai-compatible", "openrouter", "deepseek", "gigachat"):
        assert by_name[name].supports_reasoning is True, name
    for name in ("anthropic-messages", "ollama"):
        assert by_name[name].supports_reasoning is False, name


def test_prepare_request_sends_reasoning_effort_for_supported_profile():
    transport = _DummyTransport(_profile("x", supports_reasoning=True))
    body = transport.prepare_request(_cfg(reasoning_effort="high"))
    assert body["reasoning_effort"] == "high"


def test_prepare_request_custom_reasoning_field():
    transport = _DummyTransport(
        _profile("x", supports_reasoning=True, reasoning_effort_field="thinking_effort")
    )
    body = transport.prepare_request(_cfg(reasoning_effort="high"))
    assert body["thinking_effort"] == "high"
    assert "reasoning_effort" not in body


def test_prepare_request_reasoning_normalizes_value():
    transport = _DummyTransport(_profile("x", supports_reasoning=True))
    body = transport.prepare_request(_cfg(reasoning_effort="  HIGH "))
    assert body["reasoning_effort"] == "high"


def test_prepare_request_unsupported_profile_omits_field_and_warns(caplog):
    secret = "sk-canary-secret-token"
    transport = _DummyTransport(_profile("ollama"))
    cfg = TransportConfig(
        model="m",
        messages=[{"role": "user", "content": "private message text"}],
        tools=[{"type": "function", "function": {"name": "t", "description": secret}}],
        reasoning_effort="high",
    )
    with caplog.at_level(logging.WARNING, logger="prokop.transport.base"):
        body = transport.prepare_request(cfg)
    assert "reasoning_effort" not in body
    assert any("не поддержан профилем ollama" in r.getMessage() for r in caplog.records)
    combined = "\n".join(r.getMessage() for r in caplog.records)
    assert secret not in combined
    assert "private message text" not in combined


def test_prepare_request_unsupported_value_omits_field_and_warns(caplog):
    transport = _DummyTransport(_profile("x", supports_reasoning=True))
    with caplog.at_level(logging.WARNING, logger="prokop.transport.base"):
        body = transport.prepare_request(_cfg(reasoning_effort="ultra"))
    assert "reasoning_effort" not in body
    assert any("ultra" in r.getMessage() for r in caplog.records)


def test_prepare_request_no_reasoning_no_field_no_warning(caplog):
    transport = _DummyTransport(_profile("x", supports_reasoning=True))
    with caplog.at_level(logging.WARNING, logger="prokop.transport.base"):
        body = transport.prepare_request(_cfg())
    assert "reasoning_effort" not in body
    assert not [r for r in caplog.records if "reasoning_effort" in r.getMessage()]
