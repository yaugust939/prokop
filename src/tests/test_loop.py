"""Тесты цикла агента."""

from __future__ import annotations

import asyncio

import pytest

from prokop.loop.messages import Message, clone_messages, fix_role_alternation, to_api_messages
from prokop.loop.budgets import Budgets, WIND_DOWN_NOTE
from prokop.loop.control import TurnControl
from prokop.loop.compressor import compress_context, plan_compression, is_summary, SUMMARY_PREFIX
from prokop.loop.errors import classify_error, ErrorKind, retry_transient
from prokop.loop.lease import SessionLease, LeaseLostError
from prokop.loop.system_prompt import build_system_prompt, is_stale, prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.store.sessions import SessionStore
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.providers.profile import ProviderProfile


class FakeTransport(ModelTransport):
    """Транспорт, выдающий заранее заданную очередь ответов."""

    def __init__(self, responses: list[ModelResponse]):
        super().__init__(ProviderProfile(name="fake"))
        self.responses = list(responses)
        self.calls = 0
        self.configs: list[TransportConfig] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        self.configs.append(config)
        if not self.responses:
            return ModelResponse(content="пусто")
        return self.responses.pop(0)


def test_clone_messages_fixes_role_alternation():
    messages = [
        Message(role="user", content="а"),
        Message(role="user", content="б"),
        Message(role="assistant", content="в"),
    ]
    fixed = fix_role_alternation(messages)
    assert [m.role for m in fixed] == ["user", "assistant"]
    assert fixed[0].content == "а\nб"


def test_reasoning_not_serialized_into_api():
    messages = [Message(role="assistant", content="ответ", reasoning="секретные мысли")]
    api = to_api_messages(messages)
    assert api[0]["content"] == "ответ"
    assert "reasoning" not in api[0]


def test_turn_passes_reasoning_effort_to_transport_config():
    transport = FakeTransport([ModelResponse(content="ответ")])
    turn = AgentTurn(
        transport=transport,
        model="m1",
        provider="fake",
        reasoning_effort="high",
    )
    result = asyncio.run(turn.run("вопрос"))

    assert result.completed
    assert turn.reasoning_effort == "high"
    assert transport.configs[0].reasoning_effort == "high"


def test_turn_reasoning_effort_defaults_to_none():
    transport = FakeTransport([ModelResponse(content="ответ")])
    turn = AgentTurn(transport=transport, model="m1", provider="fake")
    result = asyncio.run(turn.run("вопрос"))

    assert result.completed
    assert turn.reasoning_effort is None
    assert transport.configs[0].reasoning_effort is None


def test_turn_does_not_send_reasoning_to_api():
    history = [
        Message(role="user", content="раньше"),
        Message(role="assistant", content="ответ", reasoning="секретные мысли"),
    ]
    transport = FakeTransport(
        [ModelResponse(content="новый ответ", reasoning="новые мысли")]
    )
    turn = AgentTurn(
        transport=transport,
        history=history,
        model="m1",
        provider="fake",
        reasoning_effort="medium",
    )
    asyncio.run(turn.run("вопрос"))

    api = transport.configs[0].messages
    assert all("reasoning" not in item for item in api)
    assert "секретные мысли" not in str(api)
    assert "новые мысли" not in str(api)
    assert api[-1] == {"role": "user", "content": "вопрос"}


def test_tool_calls_serialized_in_openai_format():
    messages = [
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c1", "name": "multiply", "arguments": {"a": 17, "b": 23}}],
        )
    ]
    api = to_api_messages(messages)
    tc = api[0]["tool_calls"][0]
    assert tc["id"] == "c1"
    assert tc["type"] == "function"
    assert tc["function"]["name"] == "multiply"
    # arguments уходит в API как JSON-строка, а не как объект
    assert tc["function"]["arguments"] == '{"a": 17, "b": 23}'


def test_thinking_only_dropped():
    messages = [
        Message(role="user", content="вопрос"),
        Message(role="assistant", reasoning="только мысли"),
        Message(role="assistant", content="ответ"),
    ]
    api = to_api_messages(messages)
    assert len(api) == 2
    assert api[1]["content"] == "ответ"


def test_iteration_budget_grace_call():
    budgets = Budgets(iteration_budget=1)
    budgets.start()
    assert budgets.can_call_model()
    budgets.consume_iteration()
    assert budgets.grace_allowed
    assert budgets.can_call_model()  # грациозный вызов
    budgets.consume_iteration()
    assert not budgets.can_call_model()


def test_wind_down_note_once():
    budgets = Budgets(run_budget_seconds=0.0001)
    budgets.start()
    import time

    time.sleep(0.001)
    note = budgets.wind_down_note()
    assert note == WIND_DOWN_NOTE
    assert budgets.wind_down_note() is None  # только один раз


def test_turn_consumes_cost_and_stops_at_request_budget():
    """Ход считает рубли по фактическим токенам и обрывается по ``cost_budget``."""
    responses = [
        ModelResponse(
            content=None,
            tool_calls=[{"id": "c1", "name": "missing_tool", "arguments": {}}],
            tokens_in=1000,
            tokens_out=1000,
        ),
        ModelResponse(content="второй ответ", tokens_in=1000, tokens_out=1000),
    ]
    budgets = Budgets(iteration_budget=10, cost_budget=1.5)

    turn = AgentTurn(
        transport=FakeTransport(responses),
        budgets=budgets,
        model="m1",
        provider="fake",
        cost_per_1k_in=1.0,
        cost_per_1k_out=1.0,
    )
    result = asyncio.run(turn.run("вопрос"))

    # Один вызов стоил 2 ₽: потолок 1,5 ₽ исчерпан, второго вызова нет.
    assert result.api_calls == 1
    assert budgets.cost_used == 2.0
    assert budgets.cost_exceeded()


def test_steer_merges_and_redirect():
    control = TurnControl()
    control.steer_text("первая подсказка")
    control.steer_text("вторая подсказка")
    merged = control.take_steer()
    assert "первая подсказка" in merged and "вторая подсказка" in merged
    assert control.take_steer() is None

    control.redirect("сделай иначе")
    assert control.redirect_pending
    assert control.take_redirect() == "сделай иначе"
    assert not control.redirect_pending


def test_compression_protects_head_tail_and_pairs():
    messages = [
        Message(role="user", content="старт"),
        Message(role="assistant", tool_calls=[{"id": "1", "name": "t", "arguments": {}}]),
        Message(role="tool", content="результат", tool_call_id="1"),
        Message(role="user", content="середина"),
        Message(role="assistant", content="хвост-1"),
        Message(role="user", content="хвост-2"),
    ]
    plan = plan_compression(messages, head_protected=1, tail_protected=2)
    # Пара вызов/результат не разрезается: середина включает позиции 1 и 2 целиком.
    assert 1 in plan.summary_positions and 2 in plan.summary_positions
    compressed = asyncio.run(compress_context(messages, head_protected=1, tail_protected=2))
    assert compressed[0].content == "старт"
    assert compressed[-1].content == "хвост-2"
    summary = [m for m in compressed if is_summary(m.content)]
    assert len(summary) == 1


def test_error_classification():
    assert classify_error(RuntimeError("429 rate limit")).kind is ErrorKind.TRANSIENT
    assert classify_error(RuntimeError("quota exceeded")).kind is ErrorKind.BILLING
    assert classify_error(ValueError("плохо")).kind is ErrorKind.LOCAL
    transient = classify_error(asyncio.TimeoutError())
    assert transient.retryable is True


def test_retry_transient_local_not_retried():
    attempts = 0

    async def factory():
        nonlocal attempts
        attempts += 1
        raise ValueError("локальная")

    async def main():
        try:
            await retry_transient(factory, max_attempts=3, sleep=lambda s: asyncio.sleep(0))
        except ValueError:
            pass

    asyncio.run(main())
    assert attempts == 1  # локальная ошибка не ретраится


def test_system_prompt_stable_and_stale_check():
    state = build_system_prompt(identity="Я агент", model="m1", provider="p1")
    assert state.content is not None
    assert not is_stale(state, model="m1", provider="p1", platform="cli")
    assert is_stale(state, model="m2", provider="p1", platform="cli")
    assert prompt_hash(state.content) == state.hash


def test_turn_executes_tools_then_final_answer():
    responses = [
        ModelResponse(
            tool_calls=[{"id": "c1", "name": "echo", "arguments": {"text": "ок"}}],
            tokens_in=100,
            tokens_out=10,
        ),
        ModelResponse(content="финальный ответ", tokens_in=150, tokens_out=20),
    ]
    from prokop.tools.registry import ToolRegistry, register
    import json

    registry = ToolRegistry()
    register("echo", "core",
             {"description": "эхо", "parameters": {"type": "object", "properties": {"text": {"type": "string"}}}},
             lambda text="": json.dumps({"text": text}), registry=registry)

    turn = AgentTurn(
        transport=FakeTransport(responses),
        tool_registry=registry,
        tool_schemas=[registry.get("echo").openai_schema()],
        model="m1",
        provider="fake",
    )
    result = asyncio.run(turn.run("сделай эхо"))
    assert result.completed
    assert result.final_response == "финальный ответ"
    assert result.api_calls == 2
    assert result.tokens_in == 250
    assert result.tokens_out == 30
    assert result.tool_calls == 1
    assert result.wall_s >= 0.0
    roles = [m.role for m in result.messages]
    assert roles == ["user", "assistant", "tool", "assistant"]


def test_turn_redirect_accumulates_without_tool_calls():
    responses = [
        ModelResponse(
            content="частично",
            tool_calls=[{"id": "c1", "name": "echo", "arguments": {"text": "ок"}}],
            tokens_in=100,
            tokens_out=10,
        ),
        ModelResponse(content="готово", tokens_in=50, tokens_out=5),
    ]
    control = TurnControl()
    control.redirect("правка")
    turn = AgentTurn(
        transport=FakeTransport(responses),
        control=control,
        model="m1",
        provider="fake",
    )
    result = asyncio.run(turn.run("сделай работу"))
    assert result.api_calls == 2
    assert result.tool_calls == 0
    assert result.tokens_in == 150
    assert result.tokens_out == 15
    assert result.completed is True
    assert result.final_response == "готово"
    pairs = [(m.role, m.content) for m in result.messages]
    assert ("assistant", "частично") in pairs
    assert ("user", "правка") in pairs
    assert ("assistant", "готово") in pairs
    assert all(m.role != "tool" for m in result.messages)


def test_turn_interrupt_stops_loop():
    responses = [ModelResponse(tool_calls=[{"id": "c1", "name": "echo", "arguments": {}}])] * 5
    control = TurnControl()
    turn = AgentTurn(transport=FakeTransport(responses), control=control, model="m1", provider="fake")
    control.interrupt()
    result = asyncio.run(turn.run("начни работу"))
    assert result.interrupted


def test_lease_serializes_sessions(home):
    store = SessionStore(home)
    sid = store.create_session()
    with SessionLease(store, sid, owner="первый"):
        with pytest.raises(LeaseLostError):
            SessionLease(store, sid, owner="второй").__enter__()
    # После освобождения аренда доступна снова.
    with SessionLease(store, sid, owner="второй") as lease:
        assert lease.held
    store.close()


# --- learning loop в цикле хода (M-3) --------------------------------------


def _tool_call_responses() -> list[ModelResponse]:
    """5 ответов с tool-calls (8 вызовов) и финальный ответ."""
    responses = []
    for index in range(5):
        count = 2 if index < 3 else 1
        responses.append(
            ModelResponse(
                tool_calls=[
                    {"id": f"c{index}-{n}", "name": "echo", "arguments": {}}
                    for n in range(count)
                ]
            )
        )
    responses.append(ModelResponse(content="финальный ответ"))
    return responses


def test_turn_learning_nudge_in_history_but_not_in_api():
    from prokop.learning.nudge import NUDGE_TOOL_NAME, NudgeHook, is_nudge_message

    turn = AgentTurn(
        transport=FakeTransport(_tool_call_responses()),
        learning=NudgeHook(),
        model="m1",
        provider="fake",
    )
    result = asyncio.run(turn.run("сложная работа"))

    last = result.messages[-1]
    assert is_nudge_message(last)
    assert last.tool_name == NUDGE_TOOL_NAME
    # Nudge не уходит провайдеру: ни в запросе, ни в системном промпте.
    api = turn._api_messages()
    assert all(message.get("name") != NUDGE_TOOL_NAME for message in api)
    assert result.final_response == "финальный ответ"


def test_turn_without_learning_has_no_nudge():
    from prokop.learning.nudge import is_nudge_message

    turn = AgentTurn(
        transport=FakeTransport(_tool_call_responses()),
        model="m1",
        provider="fake",
    )
    result = asyncio.run(turn.run("сложная работа"))
    assert not any(is_nudge_message(message) for message in result.messages)
    assert [m.role for m in result.messages].count("tool") == 8


# --- W4: границы компрессии ------------------------------------------------


def test_compression_head_boundary_keeps_tool_pair():
    """Голова не заканчивается между вызовом и его результатом."""
    messages = [
        Message(role="user", content="старт"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c1", "name": "echo", "arguments": {}}],
        ),
        Message(role="tool", content="результат", tool_call_id="c1"),
        Message(role="user", content="три"),
        Message(role="assistant", content="четыре"),
        Message(role="user", content="пять"),
        Message(role="assistant", content="шесть"),
        Message(role="user", content="семь"),
    ]
    plan = plan_compression(messages, head_protected=2, tail_protected=2)
    # head=2 разрезал бы пару (1, 2) — доводим до 3.
    assert plan.head_count == 3
    assert 1 not in plan.summary_positions and 2 not in plan.summary_positions

    compressed = asyncio.run(
        compress_context(messages, head_protected=2, tail_protected=2)
    )
    assert [m.role for m in compressed[:3]] == ["user", "assistant", "tool"]
    assert is_summary(compressed[3].content)
    assert compressed[-1].content == "семь"


def test_compression_tail_count_recomputed_after_shift():
    """Хвост считается от выровненной середины: дублей нет."""
    messages = [
        Message(role="user", content="ноль"),
        Message(role="user", content="один"),
        Message(role="user", content="два"),
        Message(role="user", content="три"),
        Message(role="user", content="четыре"),
        Message(role="user", content="пять"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c1", "name": "echo", "arguments": {}}],
        ),
        Message(role="tool", content="результат-пары", tool_call_id="c1"),
        Message(role="user", content="последнее"),
    ]
    plan = plan_compression(messages, head_protected=1, tail_protected=2)
    # Boundary 7 разрезал пару (6, 7): середина уехала на 8, хвост — один.
    assert plan.tail_count == 1
    assert plan.summary_positions[-1] == 7

    compressed = asyncio.run(
        compress_context(messages, head_protected=1, tail_protected=2)
    )
    contents = [m.content for m in compressed]
    assert contents == ["ноль", compressed[1].content, "последнее"]
    assert sum(1 for text in contents if text == "последнее") == 1
    assert "результат-пары" not in contents


def test_compression_with_empty_middle_returns_same_history():
    messages = [
        Message(role="user", content="а"),
        Message(role="assistant", content="б"),
        Message(role="user", content="в"),
    ]
    plan = plan_compression(messages, head_protected=2, tail_protected=8)
    assert plan.summary_positions == []
    compressed = asyncio.run(
        compress_context(messages, head_protected=2, tail_protected=8)
    )
    assert compressed == messages
