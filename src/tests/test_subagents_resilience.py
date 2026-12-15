"""Тесты устойчивости субагентов (T12): ResilientTransport, ключи, трасса."""

from __future__ import annotations

import asyncio

import pytest

from prokop.config import Config
from prokop.providers.config import (
    ProviderSettings,
    ProvidersConfig,
    RetryConfig,
)
from prokop.providers.errors import ProviderError, key_id_of
from prokop.providers.profile import ProviderProfile
from prokop.providers.resilient import ResilientTransport
from prokop.subagents import child as child_mod
from prokop.subagents.child import (
    build_child_transport,
    build_child_turn,
    run_child,
)
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import ChildSpec, SubagentStatus
from prokop.subagents.runtime import CountingTransport, SessionRuntime
from prokop.trace.config import TraceConfig
from prokop.trace.reader import read_events
from prokop.trace.writer import TraceWriter
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

KEY1 = "sk-child-key-one-123456"
KEY2 = "sk-child-key-two-987654"
CANARY = "sk-child-canary-secret-123456789"


class _ScriptedTransport(ModelTransport):
    def __init__(self, *outcomes, profile=None):
        super().__init__(profile or ProviderProfile(name="fake"))
        self.outcomes = list(outcomes)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        item = self.outcomes.pop(0) if self.outcomes else ModelResponse(content="ok")
        if isinstance(item, BaseException):
            raise item
        return item


def _profile(env_vars=None) -> ProviderProfile:
    return ProviderProfile(
        name="deepseek",
        api_mode="chat_completions",
        env_vars=list(env_vars or []),
        base_url="https://deepseek.example.invalid/v1",
    )


def _cfg() -> TransportConfig:
    return TransportConfig(model="deepseek-chat", messages=[{"role": "user", "content": "hi"}])


# --- build_child_transport: ResilientTransport, повторы и ключи -----------


def test_build_child_transport_wraps_resilient_without_chain():
    profile = _profile(["K1"])
    transport = build_child_transport(
        profile,
        api_key=KEY1,
        env={"K1": KEY1},
        providers_config=ProvidersConfig(),
    )
    assert isinstance(transport, ResilientTransport)
    assert transport.handles_retries is True
    assert len(transport.targets) == 1, "цепочка провайдеров у ребёнка не строится"
    assert transport.fallback.chain == ()


def test_child_transport_retries_503_three_times_without_network(monkeypatch):
    created: list[Any] = []

    class FakeHTTP:
        def __init__(self, profile, api_key=None, timeout=None, **kwargs):
            self.profile = profile
            self.api_key = api_key
            self.calls = 0
            created.append(self)

        async def call(self, config):
            self.calls += 1
            raise ProviderError(
                "transient", status=503, provider="deepseek", message="overloaded"
            )

        async def close(self):
            return None

    monkeypatch.setattr(child_mod, "ChatCompletionsTransport", FakeHTTP)
    profile = _profile(["K1"])
    config = ProvidersConfig(
        retry=RetryConfig(max_attempts=3, base_s=0.001, cap_s=0.002)
    )
    transport = build_child_transport(
        profile,
        api_key=KEY1,
        env={"K1": KEY1},
        providers_config=config,
        sleep_fn=lambda delay: None,
    )
    with pytest.raises(ProviderError) as excinfo:
        asyncio.run(transport.call(_cfg()))
    assert excinfo.value.category == "transient"
    assert len(created) == 1
    assert created[0].calls == 3
    assert transport.retries == 2
    assert transport.provider_switches == 0


def test_child_transport_rotates_keys_on_429(monkeypatch):
    created: list[Any] = []
    keys_used: list[Any] = []

    class FakeHTTP:
        def __init__(self, profile, api_key=None, timeout=None, **kwargs):
            self.profile = profile
            self.api_key = api_key
            created.append(self)

        async def call(self, config):
            keys_used.append(self.api_key)
            if self.api_key == KEY1:
                raise ProviderError(
                    "rate_limit",
                    status=429,
                    provider="deepseek",
                    key_id=key_id_of(KEY1),
                    message="limit",
                )
            return ModelResponse(content="ok", usage_present=True, tokens_in=1, tokens_out=1)

        async def close(self):
            return None

    monkeypatch.setattr(child_mod, "ChatCompletionsTransport", FakeHTTP)
    profile = _profile(["K1", "K2"])
    config = ProvidersConfig(
        retry=RetryConfig(max_attempts=3, retry_after_cap_s=60.0),
        providers={"deepseek": ProviderSettings()},
    )
    sleeps: list[float] = []
    transport = build_child_transport(
        profile,
        env={"K1": KEY1, "K2": KEY2},
        providers_config=config,
        sleep_fn=sleeps.append,
    )
    response = asyncio.run(transport.call(_cfg()))
    assert response.content == "ok"
    assert keys_used == [KEY1, KEY2]
    assert sleeps == [], "ротация ключа без ожидания"
    assert transport.retries == 1
    assert transport.provider_switches == 0


def test_child_provider_error_maps_to_failed_status():
    profile = _profile()
    transport = _ScriptedTransport(
        ProviderError("auth", status=401, provider="deepseek", message="bad key"),
        profile=profile,
    )
    spec = ChildSpec(goal="g", config=SubagentsConfig())
    result = asyncio.run(run_child(spec, profile=profile, transport=transport))
    assert result.status == SubagentStatus.FAILED.value
    assert result.error and "bad key" in result.error


# --- трасса подагента ------------------------------------------------------


def test_child_trace_gets_parent_turn_id_and_depth(tmp_path):
    writer = TraceWriter(
        tmp_path,
        session_id="child-session",
        config=TraceConfig(enabled=True),
        secrets=[CANARY],
    )
    profile = _profile()
    transport = _ScriptedTransport(
        ModelResponse(content="готово", usage_present=True, tokens_in=2, tokens_out=3),
        profile=profile,
    )
    spec = ChildSpec(
        goal="сделай",
        config=SubagentsConfig(),
        depth=2,
    )
    result = asyncio.run(
        run_child(
            spec,
            profile=profile,
            transport=transport,
            trace_writer=writer,
            parent_turn_id="parent-turn-1",
            depth=2,
        )
    )
    writer.close()
    assert result.status == SubagentStatus.DONE.value
    events = read_events(writer.path)
    assert events
    assert all(event["parent_turn_id"] == "parent-turn-1" for event in events)
    assert all(event["depth"] == 2 for event in events)
    types = [event["type"] for event in events]
    assert "turn_start" in types
    assert "model_call" in types
    assert "turn_end" in types


def test_build_child_turn_passes_depth_from_spec():
    profile = _profile()
    spec = ChildSpec(goal="g", config=SubagentsConfig(), depth=3)
    turn = build_child_turn(
        spec,
        profile=profile,
        transport=_ScriptedTransport(ModelResponse(content="ok"), profile=profile),
        parent_turn_id="parent-x",
    )
    assert turn.depth == 3
    assert turn.parent_turn_id == "parent-x"
    assert turn.source == "subagent"


# --- runtime ---------------------------------------------------------------


def test_runtime_default_factory_wraps_resilient_and_passes_providers_config():
    config = Config.from_dict(
        {"providers": {"retry": {"max_attempts": 2, "base_s": 0.01, "cap_s": 0.02}}}
    )
    runtime = SessionRuntime(
        config,
        profile=_profile(["K1"]),
        api_key=KEY1,
    )
    transport = runtime._build_transport(runtime.profile, KEY1, "deepseek-chat")
    assert isinstance(transport, ResilientTransport)
    wrapped = CountingTransport(transport)
    assert wrapped.handles_retries is True
    assert wrapped.retries == 0
    assert wrapped.usage_snapshot()["retries"] == 0


def test_runtime_custom_transport_factory_unchanged():
    calls: list[tuple[str, Any]] = []

    def factory(profile, api_key=None):
        calls.append((profile.name, api_key))
        return _ScriptedTransport(ModelResponse(content="ok"), profile=profile)

    runtime = SessionRuntime(
        Config(),
        profile=_profile(["K1"]),
        api_key=KEY1,
        transport_factory=factory,
    )
    transport = runtime._build_transport(runtime.profile, KEY1, "m")
    assert isinstance(transport, _ScriptedTransport)
    assert len(calls) == 1
    assert calls[0][0] == "deepseek"
