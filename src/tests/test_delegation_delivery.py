"""Тесты сессионного насоса доставки сводок (W10-5).

Проверяют: медленный ребёнок не блокирует родительский ход (``pending == 1``
после готовности), сводка доставляется отдельным ходом **после** пары
``assistant(tool_calls) → tool`` без вставок, повторный drain пуст, ``chat``
живёт одним событийным циклом, одноразовый ``turn`` доставляет сводки в рамках
``tree_wall_seconds``/``delivery_max_turns`` и отменяет зависших детей без сирот.
"""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.config import Config
from prokop.loop.messages import Message
from prokop.providers.registry import ProviderRegistry
from prokop.providers.profile import ProviderProfile
from prokop.subagents.model import SubagentResult, SubagentStatus
from prokop.subagents.pump import deliver_pending, format_completion
from prokop.subagents.runtime import SessionRuntime
from prokop.subagents.tool import bind_engine, current_engine, make_delegation_tool, reset_engine
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")


def delivery_config(**subagents: Any) -> Config:
    values: dict[str, Any] = {
        "enabled": True,
        "max_depth": 2,
        "child_iteration_budget": 3,
        "delivery_max_turns": 3,
        "tree_wall_seconds": None,
    }
    values.update(subagents)
    return Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "subagents": values,
        }
    )


class GatedTransport(ModelTransport):
    """Транспорт ребёнка: ждёт ``Event`` (медленный ребёнок без ``sleep``)."""

    def __init__(
        self,
        gate: asyncio.Event,
        *,
        profile: ProviderProfile = PROFILE,
        content: str = "итог",
    ) -> None:
        super().__init__(profile)
        self.gate = gate
        self.content = content
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        await self.gate.wait()
        return ModelResponse(content=self.content, tokens_in=4, tokens_out=2)


def make_runtime(gate: asyncio.Event, config: Optional[Config] = None) -> SessionRuntime:
    return SessionRuntime(
        config or delivery_config(),
        profile=PROFILE,
        parent_model="m",
        transport_factory=lambda profile, api_key=None: GatedTransport(gate, profile=profile),
    )


# --- 1. медленный ребёнок не держит родителя --------------------------------


def test_slow_child_does_not_block_parent_and_pending_is_one():
    async def scenario():
        gate = asyncio.Event()
        runtime = make_runtime(gate)
        token = bind_engine(runtime.engine)
        try:
            receipt = json.loads(
                await make_delegation_tool().handler(action="spawn", goal="долгая")
            )
            # Родительский ход уже получил квитанцию, ребёнок ещё работает.
            while_running = (runtime.pending(), runtime.active_children())
            gate.set()
            await runtime.wait_children()
        finally:
            reset_engine(token)
        return receipt, while_running, runtime.pending()

    receipt, while_running, pending = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert while_running == (0, 1)
    assert pending == 1


# --- 2. порядок сводки в истории -------------------------------------------


def test_summary_goes_after_tool_pair_and_repeat_drain_is_empty():
    runtime = make_runtime(asyncio.Event())
    history = [
        Message(role="user", content="задача"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "c1", "name": "delegate", "arguments": {"action": "spawn"}}],
        ),
        Message(
            role="tool",
            content='{"ok": true}',
            tool_call_id="c1",
            tool_name="delegate",
        ),
    ]
    runtime.requeue(
        [
            SubagentResult(
                goal="подзадача",
                summary="готово",
                status=SubagentStatus.DONE.value,
                subagent_id="ab12",
                api_calls=1,
            )
        ]
    )
    seen: dict[str, Any] = {}

    async def run_turn(prompt: str, hist: list[Any]) -> Any:
        seen["prompt"] = prompt
        seen["roles"] = [message.role for message in hist]
        return SimpleNamespace(
            messages=[
                *hist,
                Message(role="user", content=prompt),
                Message(role="assistant", content="принял сводку"),
            ]
        )

    delivered = asyncio.run(deliver_pending(runtime, run_turn, history, 3))

    assert len(delivered) == 1
    assert [message.role for message in history] == [
        "user",
        "assistant",
        "tool",
        "user",
        "assistant",
    ]
    # Пара tool_calls → tool не разорвана, вставок нет.
    assert history[1].tool_calls
    assert history[2].tool_name == "delegate"
    summary_message = history[3]
    assert "Субагент ab12" in (summary_message.content or "")
    assert "готово" in (summary_message.content or "")
    assert seen["roles"] == ["user", "assistant", "tool"]
    assert seen["prompt"] == summary_message.content
    # Очередь вычерпана: повторный drain пуст.
    assert runtime.pending() == 0
    assert asyncio.run(deliver_pending(runtime, run_turn, history, 3)) == []


def test_deliver_respects_limit_and_requeues_rest():
    runtime = make_runtime(asyncio.Event())
    runtime.requeue(
        [
            SubagentResult(goal=f"g{i}", summary=f"s{i}", status=SubagentStatus.DONE.value)
            for i in range(3)
        ]
    )

    async def run_turn(prompt: str, hist: list[Any]) -> Any:
        return SimpleNamespace(messages=list(hist))

    history: list[Any] = []
    first = asyncio.run(deliver_pending(runtime, run_turn, history, 1))
    assert len(first) == 1
    assert runtime.pending() == 2
    second = asyncio.run(deliver_pending(runtime, run_turn, history, 5))
    assert len(second) == 2
    assert runtime.pending() == 0


def test_format_completion_reports_status_goal_summary_error():
    done = SubagentResult(
        goal="цель",
        summary="итог",
        status=SubagentStatus.DONE.value,
        subagent_id="ab",
    )
    text = format_completion(done)
    assert "ab" in text and "done" in text and "цель" in text and "итог" in text

    failed = SubagentResult(
        goal="цель", status=SubagentStatus.FAILED.value, error="boom"
    )
    assert "Ошибка: boom" in format_completion(failed)


# --- 3. один событийный цикл на сессию -------------------------------------


@dataclass
class EchoResult:
    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    wall_s: float = 0.0


class EchoTurn:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> EchoResult:
        return EchoResult(
            final_response=f"эхо: {prompt}",
            messages=[
                Message(role="user", content=prompt),
                Message(role="assistant", content=f"эхо: {prompt}"),
            ],
        )


class EchoTransport(ModelTransport):
    def __init__(self, profile: ProviderProfile = PROFILE, **_: Any) -> None:
        super().__init__(profile)

    async def call(self, config: TransportConfig) -> ModelResponse:
        return ModelResponse(content="ok")


def make_ctx(
    tmp_path,
    stdin_text: str = "",
    *,
    config: Optional[Config] = None,
    turn_factory: Any = EchoTurn,
    transport: Any = None,
) -> Context:
    return Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": "k"},
        stdin=io.StringIO(stdin_text),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: config or Config.from_dict(
            {"model": {"provider": "deepseek", "model": "deepseek-chat"}}
        ),
        transport_factory=EchoTransport,
        turn_factory=turn_factory,
        subagents_transport_factory=transport,
    )


def test_chat_uses_one_asyncio_run_for_whole_session(tmp_path, monkeypatch):
    calls = {"n": 0}
    real_run = asyncio.run

    def counting(coro):
        calls["n"] += 1
        return real_run(coro)

    monkeypatch.setattr(commands.asyncio, "run", counting)
    ctx = make_ctx(tmp_path, "один\nдва\nexit\n")

    result = commands.chat(ctx)

    assert result.data["turns"] == 2
    assert calls["n"] == 1
    assert "эхо: один" in ctx.stdout.getvalue()
    assert "эхо: два" in ctx.stdout.getvalue()


# --- 4. одноразовый turn: доставка и отмена ---------------------------------


class SpawningTurn:
    """Родительский ход порождает ребёнка; ход-доставка просто отвечает."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> EchoResult:
        if prompt == "старт":
            engine = current_engine()
            if engine is not None:
                await engine.delegate(goal="подзадача")
        return EchoResult(
            final_response=f"эхо: {prompt}",
            messages=[
                Message(role="user", content=prompt),
                Message(role="assistant", content=f"эхо: {prompt}"),
            ],
        )


def test_turn_delivers_completed_child_as_extra_turn(tmp_path):
    gate = asyncio.Event()
    gate.set()
    ctx = make_ctx(
        tmp_path,
        config=delivery_config(tree_wall_seconds=1.0, delivery_max_turns=2),
        turn_factory=SpawningTurn,
        transport=lambda profile, api_key=None: GatedTransport(gate, profile=profile),
    )

    result = commands.turn(ctx, "старт")

    subagents = result.data["usage"]["subagents"]
    assert result.data["delivered"] == 1
    assert subagents["spawned"] == 1
    assert subagents["statuses"] == {SubagentStatus.DONE.value: 1}
    assert subagents["delivered"] == 1
    assert subagents["lost"] == 0
    assert "Субагент" in result.text  # сводка ушла пользовательским сообщением


def test_turn_cancels_hanging_children_without_orphans(tmp_path, monkeypatch):
    captured: dict[str, SessionRuntime] = {}
    real_build = commands.build_session_runtime

    def spy(*args: Any, **kwargs: Any) -> Optional[SessionRuntime]:
        runtime = real_build(*args, **kwargs)
        if runtime is not None:
            captured["runtime"] = runtime
        return runtime

    monkeypatch.setattr(commands, "build_session_runtime", spy)
    gate = asyncio.Event()  # не выставляется: ребёнок висит
    ctx = make_ctx(
        tmp_path,
        config=delivery_config(tree_wall_seconds=0.1, delivery_max_turns=2),
        turn_factory=SpawningTurn,
        transport=lambda profile, api_key=None: GatedTransport(gate, profile=profile),
    )

    result = commands.turn(ctx, "старт")

    runtime = captured["runtime"]
    subagents = result.data["usage"]["subagents"]
    assert subagents["spawned"] == 1
    assert subagents["statuses"] == {SubagentStatus.STOPPED.value: 1}
    assert result.data["delivered"] == 0
    # Сирот нет: живых детей не осталось, все задачи завершены.
    assert runtime.active_children() == 0


def test_deliver_waiting_times_out_and_keeps_order():
    """deliver_waiting ждёт готовую сводку и доставляет её первой."""

    async def scenario():
        gate = asyncio.Event()
        runtime = make_runtime(gate, delivery_config(tree_wall_seconds=1.0))
        token = bind_engine(runtime.engine)
        try:
            await make_delegation_tool().handler(action="spawn", goal="g")
            gate.set()
        finally:
            reset_engine(token)
        history: list[Any] = []
        prompts: list[str] = []

        async def run_turn(prompt: str, hist: list[Any]) -> Any:
            prompts.append(prompt)
            return SimpleNamespace(
                messages=[*hist, Message(role="user", content=prompt)]
            )

        from prokop.subagents.pump import deliver_waiting

        delivered = await deliver_waiting(
            runtime, run_turn, history, limit=1, timeout=1.0
        )
        return delivered, prompts, runtime.pending()

    delivered, prompts, pending = asyncio.run(scenario())
    assert len(delivered) == 1
    assert prompts and prompts[0].startswith("Субагент")
    assert pending == 0


def test_delivery_and_lost_counters():
    """Доставленное считается, а готовое-недоставленное — в ``lost``."""

    async def scenario():
        gate = asyncio.Event()
        gate.set()
        runtime = make_runtime(gate)
        token = bind_engine(runtime.engine)
        try:
            handler = make_delegation_tool().handler
            await handler(action="spawn", goal="a")
            await handler(action="spawn", goal="b")
            await runtime.wait_children()
        finally:
            reset_engine(token)
        history: list[Any] = []

        async def run_turn(prompt: str, hist: list[Any]) -> Any:
            return SimpleNamespace(
                messages=[*hist, Message(role="user", content=prompt)]
            )

        delivered = await deliver_pending(runtime, run_turn, history, 1)
        after = runtime.snapshot()
        await runtime.aclose()
        return len(delivered), after, runtime.snapshot(), runtime.pending()

    count, after, closed, pending = asyncio.run(scenario())
    assert count == 1
    assert after["delivered"] == 1
    assert after["lost"] == 0
    assert closed["lost"] == 1  # вторая готовая сводка не потерялась молча
    assert pending == 0
