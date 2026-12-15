"""Тесты hooks жизненного цикла в TUI и гейтвее (T10)."""

from __future__ import annotations

import asyncio
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli.commands import Context
from prokop.config import Config
from prokop.gateway.auth import SenderGate
from prokop.gateway.cache import AgentCache
from prokop.gateway.engine import Gateway, HandleOutcome
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.hooks.events import SessionEndEvent, TurnEndEvent
from prokop.providers.registry import ProviderRegistry
from prokop.tui import app as tui_app


class Recorder:
    def __init__(self) -> None:
        self.events: list[Any] = []

    def emit(self, event: Any) -> None:
        self.events.append(event)


class RaisingHooks:
    def emit(self, event: Any) -> None:
        raise RuntimeError("hooks сломаны")


# --- TUI -------------------------------------------------------------------


@dataclass
class _FakeTurnResult:
    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None

    def __post_init__(self) -> None:
        if self.messages is None:
            self.messages = []


class _FakeTransport:
    def __init__(self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0) -> None:
        self.profile = profile
        self.api_key = api_key

    async def call(self, config: Any) -> Any:
        raise AssertionError("TUI-тест не вызывает настоящий транспорт")

    async def close(self) -> None:
        pass


class _FakeTurn:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> _FakeTurnResult:
        return _FakeTurnResult(final_response=f"эхо: {prompt}", messages=[])


def _tui_ctx(tmp_path: Path) -> Context:
    def loader(home: Path) -> Config:
        config = Config()
        config.model.provider = "deepseek"
        config.model.model = "deepseek-chat"
        return config

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": "k"},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        transport_factory=_FakeTransport,  # type: ignore[assignment]
        turn_factory=_FakeTurn,  # type: ignore[assignment]
    )
    return ctx


def _reader(lines: list[str]):
    pending = list(lines)

    def read_line(state: Any) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read_line


def _deepseek_profile():
    registry = ProviderRegistry()
    registry.discover()
    return registry.get("deepseek")


def test_tui_new_and_exit_emit_session_end(tmp_path):
    ctx = _tui_ctx(tmp_path)
    hooks = Recorder()
    tui_app._loop(
        ctx,
        _deepseek_profile(),
        "k",
        "deepseek-chat",
        read_line=_reader(["привет", "/new", "второй", "/quit"]),
        hooks=hooks,
    )
    events = [event for event in hooks.events if isinstance(event, SessionEndEvent)]
    assert len(events) == 2
    assert events[0].reason == "new"
    assert events[0].turns == 1
    assert events[0].session_id
    assert events[1].reason == "exit"
    assert events[1].turns == 1
    assert events[1].session_id and events[1].session_id != events[0].session_id
    assert events[0].source == "tui"
    assert "эхо: привет" in ctx.stdout.getvalue()
    assert "эхо: второй" in ctx.stdout.getvalue()


def test_tui_exit_on_eof_emits_session_end(tmp_path):
    ctx = _tui_ctx(tmp_path)
    hooks = Recorder()
    tui_app._loop(
        ctx,
        _deepseek_profile(),
        "k",
        "deepseek-chat",
        read_line=_reader(["один"]),
        lifecycle_hooks=hooks,
    )
    events = [event for event in hooks.events if isinstance(event, SessionEndEvent)]
    assert len(events) == 1
    assert events[0].reason == "exit"
    assert events[0].turns == 1
    assert events[0].session_id


def test_tui_hook_error_does_not_break_turn(tmp_path):
    ctx = _tui_ctx(tmp_path)
    tui_app._loop(
        ctx,
        _deepseek_profile(),
        "k",
        "deepseek-chat",
        read_line=_reader(["привет", "/quit"]),
        hooks=RaisingHooks(),
    )
    assert "эхо: привет" in ctx.stdout.getvalue()


# --- Gateway ---------------------------------------------------------------


@dataclass
class _Result:
    final_response: str = "ответ"
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 5
    tokens_out: int = 7
    api_calls: int = 2
    tool_calls: int = 1
    retries: int = 1
    provider_switches: int = 2
    wall_s: float = 0.5
    trace_path: Optional[str] = "/tmp/trace.jsonl"


def _event(text: str = "привет", *, user: str = "u1") -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author(user, "Пользователь"),
        source=Source(platform="telegram", chat_type="dm", chat_id="100"),
    )


def _gateway(run_turn=None, **kwargs) -> Gateway:
    async def default_turn(session: str, text: str) -> _Result:
        return _Result()

    return Gateway(
        run_turn or default_turn,
        authorizer=SenderGate(allow_all=True),
        **kwargs,
    )


def test_gateway_emits_turn_end_after_turn():
    hooks = Recorder()
    gateway = _gateway(lifecycle_hooks=hooks)
    event = _event()
    result = asyncio.run(gateway.handle(event))
    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ"
    turn_events = [item for item in hooks.events if isinstance(item, TurnEndEvent)]
    assert len(turn_events) == 1
    event_obj = turn_events[0]
    assert event_obj.session_id == event.session_key
    assert event_obj.status == "ok"
    assert event_obj.iterations == 2
    assert event_obj.tool_calls == 1
    assert event_obj.tokens_in == 5
    assert event_obj.tokens_out == 7
    assert event_obj.retries == 1
    assert event_obj.provider_switches == 2
    assert event_obj.trace_path == "/tmp/trace.jsonl"
    assert event_obj.source == "gateway"


def test_gateway_control_new_emits_session_end_with_turns():
    hooks = Recorder()
    gateway = _gateway(lifecycle_hooks=hooks)
    event = _event()
    asyncio.run(gateway.handle(event))
    asyncio.run(gateway.handle(event))
    control = asyncio.run(gateway.handle(_event("/new")))
    assert control.outcome is HandleOutcome.CONTROL
    sessions = [item for item in hooks.events if isinstance(item, SessionEndEvent)]
    # /new вошёл после двух ходов (запись /new сама ход не запускает).
    assert sessions[-1].reason == "new"
    assert sessions[-1].session_id == event.session_key
    assert sessions[-1].turns == 2
    assert sessions[-1].source == "gateway"


def test_gateway_reset_emits_session_end():
    hooks = Recorder()
    gateway = _gateway(lifecycle_hooks=hooks)
    event = _event()
    asyncio.run(gateway.handle(event))
    asyncio.run(gateway.handle(_event("/reset")))
    sessions = [item for item in hooks.events if isinstance(item, SessionEndEvent)]
    assert sessions[-1].reason == "reset"
    assert sessions[-1].turns == 1


def test_gateway_stop_emits_session_end_for_known_sessions(tmp_path):
    hooks = Recorder()
    event = _event()

    async def run_turn(session: str, text: str) -> _Result:
        return _Result()

    runtime = GatewayRuntime(
        [],
        run_turn=run_turn,
        state=GatewayState(),
        state_path=tmp_path / "state.json",
        authorizer=SenderGate(allow_all=True),
        lifecycle_hooks=hooks,
    )
    asyncio.run(runtime.gateway.handle(event))
    asyncio.run(runtime.stop())
    sessions = [item for item in hooks.events if isinstance(item, SessionEndEvent)]
    assert sessions
    assert sessions[-1].session_id == event.session_key
    assert sessions[-1].reason == "stop"
    assert sessions[-1].turns == 1


def test_gateway_accepts_hooks_alias_for_lifecycle():
    hooks = Recorder()
    gateway = _gateway(hooks=hooks)
    asyncio.run(gateway.handle(_event()))
    assert any(isinstance(item, TurnEndEvent) for item in hooks.events)


def test_gateway_eviction_emits_session_end():
    hooks = Recorder()
    cache = AgentCache(max_size=1)
    gateway = _gateway(lifecycle_hooks=hooks, cache=cache, agent_factory=lambda session: object())
    # Два агента в кэше размера 1 вытесняют первого.
    cache.put("telegram:dm:1", object())
    cache.put("telegram:dm:2", object())
    sessions = [item for item in hooks.events if isinstance(item, SessionEndEvent)]
    assert sessions
    assert sessions[0].session_id == "telegram:dm:1"
    assert sessions[0].reason == "evicted"
    gateway.cache.clear()


def test_tui_writes_trace_and_passes_hooks_to_turn(tmp_path):
    from prokop.trace.reader import read_events
    from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

    class AnswerTransport(ModelTransport):
        def __init__(self, profile, api_key=None, timeout=0.0, **kwargs):
            super().__init__(profile)

        async def call(self, config: TransportConfig) -> ModelResponse:
            return ModelResponse(
                content="ответ tui",
                usage_present=True,
                tokens_in=1,
                tokens_out=1,
            )

        async def close(self) -> None:
            return None

    def loader(home: Path) -> Config:
        config = Config()
        config.model.provider = "deepseek"
        config.model.model = "deepseek-chat"
        config.trace = {"enabled": True, "capture": "redacted"}
        return config

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": "sk-tui-secret-123456"},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        transport_factory=AnswerTransport,
    )
    hooks = Recorder()
    tui_app._loop(
        ctx,
        _deepseek_profile(),
        "sk-tui-secret-123456",
        "deepseek-chat",
        read_line=_reader(["привет", "/quit"]),
        hooks=hooks,
    )
    files = list((tmp_path / "home" / "traces").glob("*.jsonl"))
    assert len(files) == 1
    events = read_events(files[0])
    assert any(e["type"] == "turn_start" and e["source"] == "cli" for e in events)
    assert any(e["type"] == "model_call" for e in events)
    assert any(isinstance(item, TurnEndEvent) for item in hooks.events), (
        "hooks должны прокидываться в AgentTurn из TUI"
    )
    assert any(isinstance(item, SessionEndEvent) for item in hooks.events)


def test_gateway_hook_error_does_not_break_turn():
    gateway = _gateway(lifecycle_hooks=RaisingHooks())
    result = asyncio.run(gateway.handle(_event()))
    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ"
