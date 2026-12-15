"""Тесты области хода (``prokop.tools.scope``) и привязки в ``AgentTurn``.

Проверяются: bind/reset/current, контекстный менеджер и вложенные области,
привязка ``turn_id``/``session_id`` в ``AgentTurn.run``/``resume`` (включая
сброс при исключении), счётчик вызовов K в области хода, байт-стабильность
системного промпта. Сеть не используется (FakeTransport).
"""

from __future__ import annotations

import asyncio
import json

import pytest

from prokop.loop.system_prompt import build_system_prompt, prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.tools.registry import Tool, ToolRegistry
from prokop.tools.scope import (
    TurnScope,
    bind_turn_scope,
    current_turn_scope,
    reset_turn_scope,
)
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.providers.profile import ProviderProfile


class FakeTransport(ModelTransport):
    def __init__(self, responses):
        super().__init__(ProviderProfile(name="fake"))
        self.responses = list(responses)

    async def call(self, config: TransportConfig) -> ModelResponse:
        if not self.responses:
            return ModelResponse(content="пусто")
        return self.responses.pop(0)


def _capture_registry(captured):
    registry = ToolRegistry()

    def handler(**_kwargs):
        scope = current_turn_scope()
        captured.append(
            None
            if scope is None
            else (scope.turn_id, scope.session_id, scope.calls)
        )
        if scope is not None:
            scope.calls += 1
        return json.dumps({"ok": True})

    registry.register(
        Tool(
            name="capture_scope",
            toolset="core",
            schema={
                "description": "Захватить область хода",
                "parameters": {"type": "object", "properties": {}},
            },
            handler=handler,
        )
    )
    return registry


@pytest.fixture(autouse=True)
def _reset_scope():
    reset_turn_scope()
    yield
    reset_turn_scope()


# --- tools/scope.py --------------------------------------------------------


def test_scope_bind_current_and_reset():
    assert current_turn_scope() is None
    binding = bind_turn_scope("turn-1", "sess-1")
    scope = current_turn_scope()
    assert isinstance(scope, TurnScope)
    assert (scope.turn_id, scope.session_id, scope.calls) == ("turn-1", "sess-1", 0)
    scope.calls += 3
    assert current_turn_scope().calls == 3
    reset_turn_scope(binding)
    assert current_turn_scope() is None


def test_scope_context_manager_and_nested_restore():
    with bind_turn_scope("outer", "s-outer"):
        outer = current_turn_scope()
        assert outer is not None and outer.turn_id == "outer"
        with bind_turn_scope("inner") as inner:
            assert inner is not None
            assert inner.turn_id == "inner"
            assert inner.session_id is None
        restored = current_turn_scope()
        assert restored is outer
        assert restored.turn_id == "outer" and restored.session_id == "s-outer"
    assert current_turn_scope() is None


def test_scope_reset_without_token_clears():
    bind_turn_scope("t")
    assert current_turn_scope() is not None
    reset_turn_scope()
    assert current_turn_scope() is None


def test_scope_empty_session_becomes_none_and_calls_set():
    binding = bind_turn_scope("t1", "", calls=4)
    scope = current_turn_scope()
    assert scope is not None
    assert scope.session_id is None
    assert scope.calls == 4
    scope.reset_calls()
    assert scope.calls == 0
    reset_turn_scope(binding)


# --- AgentTurn.run / resume ------------------------------------------------


def test_agent_turn_run_binds_scope_and_resets_after():
    captured: list = []
    registry = _capture_registry(captured)
    transport = FakeTransport(
        [
            ModelResponse(
                content=None,
                tool_calls=[
                    {"id": "c1", "name": "capture_scope", "arguments": {}}
                ],
            ),
            ModelResponse(content="готово"),
        ]
    )
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        tool_schemas=[registry.get("capture_scope").openai_schema()],
        model="m",
        provider="fake",
        turn_id="turn-run-1",
        session_id="session-run-1",
    )
    assert current_turn_scope() is None
    result = asyncio.run(turn.run("привет"))
    assert result.completed is True
    assert result.final_response == "готово"
    assert captured == [("turn-run-1", "session-run-1", 0)]
    assert current_turn_scope() is None


def test_agent_turn_run_without_session_id_has_none_session():
    captured: list = []
    registry = _capture_registry(captured)
    transport = FakeTransport(
        [
            ModelResponse(
                content=None,
                tool_calls=[
                    {"id": "c1", "name": "capture_scope", "arguments": {}}
                ],
            ),
            ModelResponse(content="ok"),
        ]
    )
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        model="m",
        provider="fake",
        turn_id="turn-no-session",
    )
    asyncio.run(turn.run("привет"))
    assert captured == [("turn-no-session", None, 0)]
    assert current_turn_scope() is None


def test_agent_turn_run_resets_scope_on_exception():
    transport = FakeTransport([])
    turn = AgentTurn(
        transport=transport, model="m", provider="fake", turn_id="turn-boom", session_id="s"
    )

    async def boom(_result):
        raise RuntimeError("boom")

    turn._loop = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        asyncio.run(turn.run("вопрос"))
    assert current_turn_scope() is None


def test_agent_turn_resume_binds_scope_and_resets_after():
    captured: list = []
    registry = _capture_registry(captured)
    transport = FakeTransport([ModelResponse(content="готово")])
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        tool_schemas=[registry.get("capture_scope").openai_schema()],
        model="m",
        provider="fake",
        turn_id="turn-resume-1",
        session_id="session-resume-1",
    )
    turn._unfinished_calls = lambda: [("capture_scope", {}, "call-1")]  # type: ignore[method-assign]
    assert current_turn_scope() is None
    result = asyncio.run(turn.resume(approved=True))
    assert result.final_response == "готово"
    assert captured == [("turn-resume-1", "session-resume-1", 0)]
    assert current_turn_scope() is None


def test_agent_turn_resume_resets_scope_on_exception():
    transport = FakeTransport([])
    turn = AgentTurn(
        transport=transport, model="m", provider="fake", turn_id="turn-resume-boom"
    )

    def broken():
        raise RuntimeError("unfinished boom")

    turn._unfinished_calls = broken  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        asyncio.run(turn.resume(approved=True))
    assert current_turn_scope() is None


def test_scope_calls_counter_persists_between_tools_within_one_turn():
    captured: list = []
    registry = _capture_registry(captured)
    transport = FakeTransport(
        [
            ModelResponse(
                content=None,
                tool_calls=[
                    {"id": "c1", "name": "capture_scope", "arguments": {}}
                ],
            ),
            ModelResponse(
                content=None,
                tool_calls=[
                    {"id": "c2", "name": "capture_scope", "arguments": {}}
                ],
            ),
            ModelResponse(content="готово"),
        ]
    )
    turn = AgentTurn(
        transport=transport,
        tool_registry=registry,
        tool_schemas=[registry.get("capture_scope").openai_schema()],
        model="m",
        provider="fake",
        turn_id="turn-two-tools",
        session_id="s",
    )
    asyncio.run(turn.run("привет"))
    # Одна и та же область хода на оба вызова, счётчик между вызовами жив.
    assert captured[0] == ("turn-two-tools", "s", 0)
    assert captured[1] == ("turn-two-tools", "s", 1)
    assert current_turn_scope() is None


# --- системный промпт не меняется -----------------------------------------


def test_system_prompt_bytes_stable_and_independent_of_scope():
    expected = "Агент\n\nМодель: m1; провайдер: p1; платформа: cli."
    state = build_system_prompt(identity="Агент", model="m1", provider="p1")
    assert state.content == expected
    assert state.hash == prompt_hash(expected)
    with bind_turn_scope("turn-x", "session-x") as scope:
        assert scope is not None
        again = build_system_prompt(identity="Агент", model="m1", provider="p1")
        assert again.content == expected
        assert again.hash == state.hash
    assert "web" not in expected.lower()
