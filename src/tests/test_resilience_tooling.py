"""Тесты оснастки устойчивости (T11.4): мини-сервер, chaos, replay."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from fakes.resilience import (
    FaultInjectingTransport,
    MiniChatServer,
    ReplayCaptureError,
    ReplayTransport,
)
from prokop.loop.turn import AgentTurn
from prokop.providers.config import FallbackConfig, FallbackTarget, RetryConfig
from prokop.providers.errors import ProviderError
from prokop.providers.factory import build_provider_transport
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.providers.resilient import ProviderTarget, ResilientTransport
from prokop.trace.reader import read_events
from prokop.trace.writer import TraceWriter
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

KEY1 = "sk-tooling-key-one-111111"
KEY2 = "sk-tooling-key-two-222222"


def _transport_config() -> TransportConfig:
    return TransportConfig(
        model="test-model",
        messages=[{"role": "user", "content": "привет"}],
    )


def _profile(name: str, base_url: str, env_vars: list[str]) -> ProviderProfile:
    return ProviderProfile(
        name=name,
        api_mode="chat_completions",
        env_vars=env_vars,
        base_url=f"{base_url}",
    )


# --- мини-сервер + chaos 500 -> backup через настоящий HTTP-транспорт --------


def test_mini_server_500_switches_to_backup():
    with MiniChatServer() as primary_srv, MiniChatServer() as backup_srv:
        primary_srv.enqueue_error(500, text="upstream down")
        primary_srv.enqueue_error(500, text="upstream down")
        backup_srv.enqueue("ответ запасного", model="backup-model")

        primary_profile = _profile(
            "primary", primary_srv.url, ["PRIMARY_API_KEY"]
        )
        backup_profile = _profile(
            "backup", backup_srv.url, ["BACKUP_API_KEY"]
        )
        registry = ProviderRegistry()
        registry.register(primary_profile)
        registry.register(backup_profile)
        env = {"PRIMARY_API_KEY": KEY1, "BACKUP_API_KEY": KEY2}

        transport = build_provider_transport(
            profile=primary_profile,
            model="primary-model",
            env=env,
            providers_config={
                "retry": {"max_attempts": 2, "base_s": 0.001, "cap_s": 0.002},
                "fallback": {
                    "chain": [{"provider": "backup", "model": "backup-model"}],
                    "max_wait_s": 5,
                },
            },
            registry=registry,
            sleep_fn=lambda delay: None,
            now_fn=lambda: 100.0,
        )

        async def scenario():
            try:
                response = await transport.call(_transport_config())
                await transport.close()
                return response
            finally:
                await transport.close()

        response = asyncio.run(scenario())
        assert response.content == "ответ запасного"
        assert len(primary_srv.requests) == 2
        assert len(backup_srv.requests) == 1
        assert backup_srv.requests[0]["headers"]["authorization"] == f"Bearer {KEY2}"
        assert transport.retries == 1
        assert transport.provider_switches == 1


def test_mini_server_429_rotates_key_without_provider_switch():
    with MiniChatServer() as primary_srv:
        primary_srv.enqueue_error(
            429, text="rate limit", headers={"Retry-After": "1"}
        )
        primary_srv.enqueue("ответ вторым ключом")

        primary_profile = _profile(
            "primary", primary_srv.url, ["PRIMARY_API_KEY"]
        )
        registry = ProviderRegistry()
        registry.register(primary_profile)
        env = {"PRIMARY_API_KEY": KEY1, "PRIMARY_KEY_2": KEY2}

        transport = build_provider_transport(
            profile=primary_profile,
            model="primary-model",
            env=env,
            providers_config={
                "retry": {"max_attempts": 3, "base_s": 0.001, "cap_s": 0.002},
                "primary": {"keys": ["env:PRIMARY_KEY_2"]},
            },
            registry=registry,
            sleep_fn=lambda delay: None,
            now_fn=lambda: 100.0,
        )

        async def scenario():
            try:
                return await transport.call(_transport_config())
            finally:
                await transport.close()

        response = asyncio.run(scenario())
        assert response.content == "ответ вторым ключом"
        assert len(primary_srv.requests) == 2
        assert (
            primary_srv.requests[0]["headers"]["authorization"] == f"Bearer {KEY1}"
        )
        assert (
            primary_srv.requests[1]["headers"]["authorization"] == f"Bearer {KEY2}"
        )
        assert transport.provider_switches == 0
        assert transport.retries == 1


# --- FaultInjectingTransport -------------------------------------------------


class _InnerTransport(ModelTransport):
    def __init__(self, profile: ProviderProfile) -> None:
        super().__init__(profile)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content="inner ok")


def test_fault_injecting_transport_script_and_delegation():
    profile = ProviderProfile(name="faulty")
    inner = _InnerTransport(profile)
    fault = FaultInjectingTransport(
        inner,
        [
            {"category": "rate_limit", "status": 429, "retry_after": 3.0},
            ProviderError("transient", status=503),
            ModelResponse(content="scripted"),
            None,
        ],
    )

    async def scenario():
        results = []
        for _ in range(2):
            with pytest.raises(ProviderError) as excinfo:
                await fault.call(_transport_config())
            results.append(excinfo.value.category)
        results.append((await fault.call(_transport_config())).content)
        results.append((await fault.call(_transport_config())).content)
        return results

    results = asyncio.run(scenario())
    assert results[:2] == ["rate_limit", "transient"]
    assert results[2] == "scripted"
    assert results[3] == "inner ok"
    assert fault.calls == 4
    assert inner.calls == 1


def test_fault_injecting_transport_inside_resilient_transport():
    primary_profile = ProviderProfile(name="primary")
    backup_profile = ProviderProfile(name="backup")
    inner = _InnerTransport(primary_profile)
    script = [
        {"category": "transient", "status": 500},
        {"category": "transient", "status": 500},
        ModelResponse(content="backup after 500"),
    ]
    faulty = FaultInjectingTransport(inner, script)
    backup_inner = _InnerTransport(backup_profile)
    backup_faulty = FaultInjectingTransport(
        backup_inner, [ModelResponse(content="backup after 500")]
    )
    transport = ResilientTransport(
        faulty,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=2, base_s=0.001, cap_s=0.002),
        fallback=FallbackConfig(
            chain=(FallbackTarget("backup", "backup-model"),),
            max_wait_s=5,
        ),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup_faulty,
                profile=backup_profile,
            )
        ],
        sleep_fn=lambda delay: None,
        now_fn=lambda: 100.0,
    )

    async def scenario():
        try:
            return await transport.call(_transport_config())
        finally:
            await transport.close()

    response = asyncio.run(scenario())
    assert response.content == "backup after 500"
    assert faulty.calls == 2
    assert backup_faulty.calls == 1
    assert inner.calls == 0


# --- ReplayTransport ---------------------------------------------------------


def _write_model_trace(path: Path, *, capture: str, with_response: bool) -> None:
    writer = TraceWriter(path.parent, session_id=path.stem, capture=capture)
    writer.write(
        "turn_start",
        source="cli",
        provider="replay",
        model="replay-model",
    )
    fields = {
        "provider": "replay",
        "model": "replay-model",
        "key_id": None,
        "attempt": 1,
        "latency_ms": 1.0,
        "tokens_in": 3,
        "tokens_out": 2,
        "finish_reason": "stop",
        "error_category": None,
    }
    if with_response:
        fields["response"] = {
            "content": "финал из трассы",
            "tool_calls": [],
            "finish_reason": "stop",
            "tokens_in": 3,
            "tokens_out": 2,
            "usage_present": True,
        }
    writer.write("model_call", **fields)
    writer.write(
        "turn_end",
        status="ok",
        iterations=1,
        wall_s=0.01,
        tokens_in=3,
        tokens_out=2,
        tool_calls=0,
        retries=0,
        provider_switches=0,
    )
    writer.close()


def test_replay_transport_reproduces_turn_from_real_full_trace(tmp_path):
    class _OneShot(ModelTransport):
        def __init__(self, profile):
            super().__init__(profile)
            self.calls = 0

        async def call(self, config):
            self.calls += 1
            return ModelResponse(
                content="финал из трассы",
                finish_reason="stop",
                tokens_in=3,
                tokens_out=2,
                usage_present=True,
            )

    profile = ProviderProfile(name="replay")
    trace_path = tmp_path / "traces" / "sess-replay.jsonl"
    writer = TraceWriter(
        trace_path.parent,
        session_id="sess-replay",
        capture="full",
        secrets=["sk-replay-canary-123456789"],
    )
    original = AgentTurn(
        transport=_OneShot(profile),
        provider="replay",
        model="replay-model",
        identity="Полезный ассистент.",
        session_id="sess-replay",
        turn_id="turn-replay",
        trace_writer=writer,
    )
    first = asyncio.run(original.run("привет"))
    writer.close()
    events = [
        event for event in read_events(trace_path) if event["type"] == "model_call"
    ]
    assert events and isinstance(events[0].get("response"), dict)
    assert events[0]["response"]["content"] == "финал из трассы"

    replay = ReplayTransport(trace_path)
    second_turn = AgentTurn(
        transport=replay,
        provider="replay",
        model="replay-model",
        identity="Полезный ассистент.",
    )
    second = asyncio.run(second_turn.run("привет"))
    assert first.completed is True
    assert second.completed is True
    assert second.final_response == first.final_response == "финал из трассы"
    assert second.api_calls == first.api_calls
    assert replay.calls == 1


def test_replay_transport_refuses_redacted_trace(tmp_path):
    trace_path = tmp_path / "traces" / "sess-redacted.jsonl"
    _write_model_trace(trace_path, capture="redacted", with_response=False)
    with pytest.raises(ReplayCaptureError) as excinfo:
        ReplayTransport(trace_path)
    assert "trace.capture: full" in str(excinfo.value)


def test_replay_transport_reports_exhausted_script(tmp_path):
    trace_path = tmp_path / "traces" / "sess-one.jsonl"
    _write_model_trace(trace_path, capture="full", with_response=True)
    replay = ReplayTransport(trace_path)
    first = asyncio.run(replay.call(_transport_config()))
    assert first.content == "финал из трассы"
    with pytest.raises(ProviderError):
        asyncio.run(replay.call(_transport_config()))


def test_http_transport_usage_contract_zero_plus_usage_present():
    from prokop.transport.http_transport import ChatCompletionsTransport

    profile = ProviderProfile(name="contract", api_mode="chat_completions")
    transport = ChatCompletionsTransport(profile, api_key="sk-contract-key-123456")
    parsed = transport._parse(
        {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
    )
    assert parsed.usage_present is False
    assert parsed.tokens_in == 0 and parsed.tokens_out == 0
    with_usage = transport._parse(
        {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2},
        }
    )
    assert with_usage.usage_present is True
    assert with_usage.tokens_in == 4 and with_usage.tokens_out == 2
