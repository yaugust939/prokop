"""Тесты устойчивости цикла хода (T08): ошибки, exec_id, счётчики, trace, hooks."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.hooks import HookDispatcher, HooksConfig, ToolResultEvent, TurnEndEvent
from prokop.loop.budgets import Budgets
from prokop.loop.errors import ErrorKind, classify_error
from prokop.loop.turn import AgentTurn
from prokop.providers.config import FallbackConfig, FallbackTarget, RetryConfig
from prokop.providers.errors import ProviderError
from prokop.providers.profile import ProviderProfile
from prokop.providers.resilient import ProviderTarget, ResilientTransport
from prokop.tools.registry import ToolRegistry
from prokop.trace.config import TraceConfig
from prokop.trace.reader import read_events
from prokop.trace.writer import TraceWriter
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")
CANARY = "sk-turn-canary-secret-123456789"


def _registry(calls: list[dict[str, Any]]):
    registry = ToolRegistry()

    def counter(text: str = "") -> str:
        calls.append({"text": text})
        return json.dumps({"ok": True, "text": text}, ensure_ascii=False)

    from prokop.tools.registry import register

    register(
        "counter",
        "core",
        {
            "description": "счётчик побочных эффектов",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            },
        },
        counter,
        registry=registry,
    )
    return registry


class FakeTransport(ModelTransport):
    def __init__(
        self,
        responses: list[Any],
        *,
        handles_retries: bool = True,
        snapshot: Optional[dict[str, Any]] = None,
        profile: Optional[ProviderProfile] = None,
    ) -> None:
        super().__init__(profile or PROFILE)
        self.responses = list(responses)
        self.calls = 0
        self.configs: list[TransportConfig] = []
        if handles_retries:
            self.handles_retries = True
        self._snapshot = snapshot
        self.retries = 0
        self.provider_switches = 0
        self.current_provider = self.profile.name
        self.max_wait_seen: list[Any] = []
        self._max_wait_s = 120.0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        self.configs.append(config)
        self.max_wait_seen.append(getattr(self, "_max_wait_s", None))
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def usage_snapshot(self):
        if self._snapshot is not None:
            return dict(self._snapshot)
        return None


def _run(turn: AgentTurn, prompt: str = "привет"):
    return asyncio.run(turn.run(prompt))


def _tool_turn_registry(calls):
    return _registry(calls)


# --- ошибки ---------------------------------------------------------------


def test_provider_error_to_error_kind_table():
    cases = {
        "rate_limit": ErrorKind.TRANSIENT,
        "transient": ErrorKind.TRANSIENT,
        "network": ErrorKind.TRANSIENT,
        "auth": ErrorKind.AUTH,
        "invalid": ErrorKind.INVALID_REQUEST,
        "context": ErrorKind.INVALID_REQUEST,
    }
    for category, expected in cases.items():
        error = ProviderError(category, status=500, message="тест")
        classified = classify_error(error)
        assert classified.kind is expected
        assert classified.retryable is (expected is ErrorKind.TRANSIENT)
    # Строковый fallback для старых тестов сохранён.
    assert classify_error(RuntimeError("429 rate limit")).kind is ErrorKind.TRANSIENT
    assert classify_error(RuntimeError("quota exceeded")).kind is ErrorKind.BILLING
    assert classify_error(ValueError("плохо")).kind is ErrorKind.LOCAL


def test_loop_turn_has_no_retry_transient():
    source = Path(__file__).resolve().parents[1] / "prokop" / "loop" / "turn.py"
    text = source.read_text(encoding="utf-8")
    assert "retry_transient" not in text
    assert "handles_retries" in text


# --- один владелец ретраев ------------------------------------------------


def test_transport_handles_retries_means_single_call_from_loop():
    transport = FakeTransport(
        [ModelResponse(content="готово")],
        handles_retries=True,
        snapshot={"retries": 2, "provider_switches": 1},
    )
    turn = AgentTurn(
        transport=transport,
        model="fake-model",
        provider="fake",
        learning=None,
    )
    result = _run(turn)
    assert result.completed is True
    assert result.final_response == "готово"
    assert transport.calls == 1, "цикл не повторяет вызов, повторы у транспорта"
    assert result.retries == 2
    assert result.provider_switches == 1
    assert result.trace_path is None


def test_legacy_transport_without_handles_retries_keeps_old_retry_path():
    transport = FakeTransport(
        [
            RuntimeError("503 overloaded"),
            RuntimeError("503 overloaded"),
            RuntimeError("503 overloaded"),
        ],
        handles_retries=False,
    )
    turn = AgentTurn(transport=transport, model="fake-model", provider="fake")
    result = _run(turn)
    assert result.failed is True
    assert result.retryable is True
    assert transport.calls == 3
    assert result.api_calls == 1


def test_provider_error_auth_marks_turn_failed_without_retry():
    transport = FakeTransport(
        [ProviderError("auth", status=401, provider="fake", message="неверный ключ")],
        handles_retries=True,
    )
    turn = AgentTurn(transport=transport, model="fake-model", provider="fake")
    result = _run(turn)
    assert result.failed is True
    assert result.retryable is False
    assert transport.calls == 1
    assert "неверный ключ" in (result.error or "")


# --- однократность инструментов и fallback --------------------------------


def test_tool_side_effect_once_when_fallback_after_execution():
    calls: list[dict[str, Any]] = []
    registry = _tool_turn_registry(calls)
    profile_primary = ProviderProfile(name="primary", api_mode="chat_completions")
    profile_backup = ProviderProfile(name="backup", api_mode="chat_completions")

    class Scripted:
        def __init__(self, profile, outcomes):
            self.profile = profile
            self.outcomes = list(outcomes)
            self.calls = 0

        async def call(self, config):
            self.calls += 1
            item = self.outcomes.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item

        async def close(self):
            return None

    primary = Scripted(
        profile_primary,
        [
            ModelResponse(
                tool_calls=[
                    {"id": "c1", "name": "counter", "arguments": {"text": "один раз"}}
                ]
            ),
            ProviderError("transient", status=500, provider="primary", message="сбой"),
        ],
    )
    backup = Scripted(profile_backup, [ModelResponse(content="ответ запасного")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=1),
        fallback=FallbackConfig(chain=(FallbackTarget("backup", "backup-model"),)),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=profile_backup,
            )
        ],
        sleep_fn=lambda delay: None,
    )
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        provider="primary",
        model="primary-model",
    )
    result = _run(turn, "сделай")
    assert result.completed is True
    assert result.final_response == "ответ запасного"
    assert len(calls) == 1, "инструмент с побочным эффектом исполнен один раз"
    assert result.provider_switches == 1
    assert result.retries == 0
    assert primary.calls == 2
    assert backup.calls == 1


def test_duplicate_exec_id_is_not_executed_twice():
    calls: list[dict[str, Any]] = []
    registry = _tool_turn_registry(calls)
    transport = FakeTransport([ModelResponse(content="ok")], handles_retries=True)
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        turn_id="turn-dup",
        model="fake-model",
        provider="fake",
    )

    async def scenario():
        first = await turn._call_tool("counter", {"text": "a"}, "c1")
        second = await turn._call_tool("counter", {"text": "a"}, "c1")
        return first, second

    first, second = asyncio.run(scenario())
    assert first == second
    assert len(calls) == 1, "повторный exec_id не исполняет инструмент"
    assert turn.executed_exec_ids == {"turn-dup:c1"}


def test_duplicate_tool_call_across_model_iterations_not_reexecuted():
    calls: list[dict[str, Any]] = []
    registry = _tool_turn_registry(calls)
    transport = FakeTransport(
        [
            ModelResponse(
                tool_calls=[
                    {"id": "c1", "name": "counter", "arguments": {"text": "a"}}
                ]
            ),
            ModelResponse(
                tool_calls=[
                    {"id": "c1", "name": "counter", "arguments": {"text": "a"}}
                ]
            ),
            ModelResponse(content="готово"),
        ],
        handles_retries=True,
    )
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        model="fake-model",
        provider="fake",
    )
    result = _run(turn)
    assert result.completed is True
    assert len(calls) == 1
    assert result.api_calls == 3


# --- трасса ---------------------------------------------------------------


def _writer(tmp_path, *, turn_id="turn-1", session_id="sess-1", capture="redacted"):
    return TraceWriter(
        tmp_path,
        session_id=session_id,
        config=TraceConfig(enabled=True, capture=capture),
        turn_id=turn_id,
        secrets=[CANARY],
    )


def test_trace_events_turn_start_model_call_tool_call_turn_end(tmp_path):
    calls: list[dict[str, Any]] = []
    registry = _tool_turn_registry(calls)
    transport = FakeTransport(
        [
            ModelResponse(
                tool_calls=[
                    {
                        "id": "c1",
                        "name": "counter",
                        "arguments": {"text": CANARY},
                    }
                ],
                usage_present=False,
            ),
            ModelResponse(
                content="финал",
                finish_reason="stop",
                tokens_in=5,
                tokens_out=7,
                usage_present=True,
            ),
        ],
        handles_retries=True,
        snapshot={"retries": 0, "provider_switches": 0},
    )
    writer = _writer(tmp_path)
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        trace_writer=writer,
        turn_id="turn-1",
        session_id="sess-1",
        model="fake-model",
        provider="fake",
        source="cli",
    )
    result = _run(turn)
    writer.close()
    assert result.trace_path == str(writer.path)
    raw = writer.path.read_text(encoding="utf-8")
    assert CANARY not in raw

    events = read_events(writer.path)
    types = [event["type"] for event in events]
    assert "turn_start" in types
    assert types.count("model_call") == 2
    assert types.count("tool_call") == 1
    assert "turn_end" in types
    assert [event["seq"] for event in events] == sorted(event["seq"] for event in events)
    assert len(set(event["seq"] for event in events)) == len(events)

    start = next(event for event in events if event["type"] == "turn_start")
    assert start["source"] == "cli"
    assert start["provider"] == "fake"
    assert start["model"] == "fake-model"
    assert "budgets" in start

    model_calls = [event for event in events if event["type"] == "model_call"]
    assert model_calls[0]["tokens_in"] is None
    assert model_calls[0]["tokens_out"] is None
    assert model_calls[1]["tokens_in"] == 5
    assert model_calls[1]["tokens_out"] == 7
    assert model_calls[1]["finish_reason"] == "stop"

    tool = next(event for event in events if event["type"] == "tool_call")
    assert tool["tool"] == "counter"
    assert tool["call_id"] == "c1"
    assert tool["exec_id"] == "turn-1:c1"
    assert tool["outcome"] == "ok"
    assert tool["policy"] == "allow"
    assert tool["arguments"]["text"] == "***"
    assert tool["result_sha256"] == hashlib.sha256(
        (json.dumps({"ok": True, "text": CANARY}, ensure_ascii=False)).encode("utf-8")
    ).hexdigest()
    assert tool["result_bytes"] == tool["result_size"] > 0
    assert tool["message_ref"] == tool["message_id"]

    end = next(event for event in events if event["type"] == "turn_end")
    assert end["status"] == "ok"
    assert end["iterations"] == 2
    assert end["tool_calls"] == 1
    assert end["retries"] == 0
    assert end["provider_switches"] == 0
    assert end["tokens_in"] == 5
    assert end["tokens_out"] == 7


def test_trace_retry_and_provider_switch_events_from_resilient(tmp_path):
    primary = FakeTransport(
        [
            ProviderError("transient", status=500, provider="primary", message="500"),
            ProviderError("transient", status=500, provider="primary", message="500"),
        ],
        handles_retries=False,
        profile=ProviderProfile(name="primary", api_mode="chat_completions"),
    )
    backup = FakeTransport(
        [ModelResponse(content="backup ok")],
        handles_retries=False,
        profile=ProviderProfile(name="backup", api_mode="chat_completions"),
    )
    resilient = ResilientTransport(
        primary,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=2, base_s=0.001, cap_s=0.002),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=backup.profile,
            )
        ],
        sleep_fn=lambda delay: None,
    )
    writer = _writer(tmp_path, turn_id="turn-rs", session_id="sess-rs")
    turn = AgentTurn(
        transport=resilient,
        trace_writer=writer,
        turn_id="turn-rs",
        session_id="sess-rs",
        model="primary-model",
        provider="primary",
    )
    result = _run(turn)
    writer.close()
    assert result.final_response == "backup ok"
    assert result.retries == 1
    assert result.provider_switches == 1
    events = read_events(writer.path)
    types = [event["type"] for event in events]
    assert "retry" in types
    assert "provider_switch" in types
    retry = next(event for event in events if event["type"] == "retry")
    assert retry["category"] == "transient"
    switch = next(event for event in events if event["type"] == "provider_switch")
    assert switch["from_provider"] == "primary"
    assert switch["to_provider"] == "backup"


def test_trace_compression_event(tmp_path):
    history = [
        ModelResponse(content="ok"),
    ]
    transport = FakeTransport([ModelResponse(content="готово")], handles_retries=True)
    writer = _writer(tmp_path, turn_id="turn-comp", session_id="sess-comp")
    from prokop.loop.messages import Message

    turn = AgentTurn(
        transport=transport,
        trace_writer=writer,
        history=[Message(role="user" if i % 2 == 0 else "assistant", content=f"m{i}") for i in range(4)],
        compress_after_messages=5,
        compress_head=0,
        compress_tail=0,
        turn_id="turn-comp",
        session_id="sess-comp",
        model="fake-model",
        provider="fake",
    )
    _run(turn)
    writer.close()
    events = read_events(writer.path)
    assert any(event["type"] == "compression" for event in events)


# --- hooks ----------------------------------------------------------------


class RecordingHooks:
    def __init__(self):
        self.events: list[Any] = []

    def emit(self, event):
        self.events.append(event)


def test_hooks_emit_tool_result_and_turn_end():
    calls: list[dict[str, Any]] = []
    registry = _tool_turn_registry(calls)
    transport = FakeTransport(
        [
            ModelResponse(
                tool_calls=[
                    {"id": "c1", "name": "counter", "arguments": {"text": "x"}}
                ]
            ),
            ModelResponse(content="готово"),
        ],
        handles_retries=True,
        snapshot={"retries": 1, "provider_switches": 2},
    )
    hooks = RecordingHooks()
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        hooks=hooks,
        model="fake-model",
        provider="fake",
    )
    result = _run(turn)
    tool_events = [event for event in hooks.events if isinstance(event, ToolResultEvent)]
    turn_events = [event for event in hooks.events if isinstance(event, TurnEndEvent)]
    assert len(tool_events) == 1
    assert tool_events[0].tool == "counter"
    assert tool_events[0].outcome == "ok"
    assert tool_events[0].message_id is not None
    assert len(turn_events) == 1
    assert turn_events[0].status == "ok"
    assert turn_events[0].iterations == result.api_calls == 2
    assert turn_events[0].retries == 1
    assert turn_events[0].provider_switches == 2
    assert turn_events[0].trace_path is None


def test_hook_exception_does_not_change_turn_result():
    class BadHooks:
        def emit(self, event):
            raise RuntimeError("hook сломан")

    transport = FakeTransport([ModelResponse(content="готово")], handles_retries=True)
    turn = AgentTurn(transport=transport, hooks=BadHooks(), model="fake-model", provider="fake")
    result = _run(turn)
    assert result.completed is True
    assert result.final_response == "готово"
    assert result.failed is False


def test_hook_error_written_to_trace(tmp_path):
    dispatcher = HookDispatcher(HooksConfig(queue_size=10, timeout_s=1.0, drain_timeout_s=1.0))
    errors: list[Any] = []

    def bad(event):
        raise RuntimeError("бум в hook")

    dispatcher.on_hook_error = lambda err: errors.append(err)
    dispatcher.register("on_turn_end", bad)
    transport = FakeTransport([ModelResponse(content="ok")], handles_retries=True)
    writer = _writer(tmp_path, turn_id="turn-hook", session_id="sess-hook")
    turn = AgentTurn(
        transport=transport,
        hooks=dispatcher,
        trace_writer=writer,
        turn_id="turn-hook",
        session_id="sess-hook",
        model="fake-model",
        provider="fake",
    )
    _run(turn)
    assert bool(dispatcher.drain(2.0)) is True
    writer.close()
    events = read_events(writer.path)
    hook_errors = [event for event in events if event["type"] == "hook_error"]
    assert hook_errors, "ошибка hook должна попасть в трассу"
    assert hook_errors[0]["error"] == "бум в hook"
    assert hook_errors[0]["event"] == "on_turn_end"
    assert errors, "прежний приёмник ошибок тоже вызван"


# --- бюджет на задержки и байт-идентичность -------------------------------


def test_wall_budget_limits_transport_wait_and_restores():
    transport = FakeTransport([ModelResponse(content="ok")], handles_retries=True)
    transport._max_wait_s = 120.0
    budgets = Budgets(run_budget_seconds=5.0)
    turn = AgentTurn(
        transport=transport,
        budgets=budgets,
        model="fake-model",
        provider="fake",
    )
    result = _run(turn)
    assert result.completed is True
    assert transport.max_wait_seen and transport.max_wait_seen[0] is not None
    assert 0.0 <= transport.max_wait_seen[0] <= 5.0
    assert transport._max_wait_s == 120.0, "после вызова исходный потолок восстановлен"


def test_messages_remain_byte_identical_without_new_sections():
    transport = FakeTransport([ModelResponse(content="ok")], handles_retries=True)
    turn = AgentTurn(
        transport=transport,
        model="fake-model",
        provider="fake",
        identity="Агент",
    )
    _run(turn, "вопрос")
    assert transport.calls == 1
    config = transport.configs[0]
    assert config.model == "fake-model"
    assert config.messages[0]["role"] == "system"
    assert config.messages[-1] == {"role": "user", "content": "вопрос"}
    assert turn._trace_writer is None


def test_hook_turn_end_scrubs_secret_from_final_response():
    transport = FakeTransport(
        [ModelResponse(content=f"ответ с секретом {CANARY}")],
        handles_retries=True,
    )
    hooks = RecordingHooks()
    turn = AgentTurn(
        transport=transport,
        hooks=hooks,
        model="fake-model",
        provider="fake",
    )
    result = _run(turn)
    assert result.completed is True
    events = [event for event in hooks.events if isinstance(event, TurnEndEvent)]
    assert len(events) == 1
    assert CANARY not in (events[0].response or "")
    assert CANARY not in (events[0].final_response or "")
    assert "***" in (events[0].response or "")


def test_budget_exhausted_turn_end_status_is_budget():
    class SlowTransport(ModelTransport):
        def __init__(self):
            super().__init__(PROFILE)
            self.handles_retries = True

        async def call(self, config):
            await asyncio.sleep(0.02)
            return ModelResponse(content="ok", usage_present=True, tokens_in=1, tokens_out=1)

    hooks = RecordingHooks()
    turn = AgentTurn(
        transport=SlowTransport(),
        budgets=Budgets(run_budget_seconds=0.001),
        hooks=hooks,
        model="fake-model",
        provider="fake",
    )
    result = _run(turn)
    assert result.completed is True
    events = [event for event in hooks.events if isinstance(event, TurnEndEvent)]
    assert len(events) == 1
    assert events[0].status == "budget"
