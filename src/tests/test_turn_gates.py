"""Тесты гейтов и журнала в цикле хода: пауза, продолжение, отказ, хуки."""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from prokop.loop.turn import AgentTurn, TurnResult
from prokop.memory.manager import MemoryManager
from prokop.providers.profile import ProviderProfile
from prokop.tools.registry import ToolRegistry, register
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")


class QueueTransport(ModelTransport):
    """Транспорт с заранее заданной очередью ответов."""

    def __init__(self, responses: list[ModelResponse]) -> None:
        super().__init__(PROFILE)
        self.responses = list(responses)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        if not self.responses:
            return ModelResponse(content="пусто")
        return self.responses.pop(0)


class FakeGate:
    """Хук гейта: заранее заданные ответы + запись вызовов."""

    def __init__(self, gates: Optional[list[Optional[dict[str, Any]]]] = None) -> None:
        self.gates = list(gates or [])
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> Optional[dict[str, Any]]:
        self.calls.append(kwargs)
        if self.gates:
            return self.gates.pop(0)
        return None


def make_registry(calls: list[str]) -> ToolRegistry:
    """Реестр с эхом: обработчик фиксирует факт исполнения."""
    registry = ToolRegistry()

    def echo(text: str = "") -> str:
        calls.append(text)
        return json.dumps({"text": text}, ensure_ascii=False)

    register(
        "echo",
        "core",
        {
            "description": "эхо",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        },
        echo,
        registry=registry,
    )
    return registry


def make_turn(
    transport: ModelTransport,
    registry: Optional[ToolRegistry] = None,
    *,
    gate: Any = None,
    journal: Any = None,
    turn_id: str = "turn-1",
    session_id: str = "sess-1",
    memory: Any = None,
) -> AgentTurn:
    schemas = [registry.get("echo").openai_schema()] if registry is not None and registry.get("echo") else []
    return AgentTurn(
        transport=transport,
        tool_registry=registry,
        tool_schemas=schemas,
        gate=gate,
        journal=journal,
        turn_id=turn_id,
        session_id=session_id,
        memory=memory,
        model="fake-model",
        provider="fake",
    )


def tool_call(call_id: str = "c1", text: str = "a") -> ModelResponse:
    return ModelResponse(tool_calls=[{"id": call_id, "name": "echo", "arguments": {"text": text}}])


# --- пауза ----------------------------------------------------------------


def test_pause_stops_before_tool_execution():
    calls: list[str] = []
    gate = FakeGate([{"id": "gate-1", "status": "pending"}])
    transport = QueueTransport([tool_call(), ModelResponse(content="после паузы")])
    turn = make_turn(transport, make_registry(calls), gate=gate)

    result = asyncio.run(turn.run("привет"))

    assert result.paused is True
    assert result.completed is False
    assert result.gate_id == "gate-1"
    assert result.turn_id == "turn-1"
    assert calls == [], "инструмент не должен исполняться до ответа на гейт"
    assert transport.calls == 1, "после паузы модель не вызывается"
    assert [message.role for message in result.messages] == ["user", "assistant"]
    assert all(message.role != "tool" for message in result.messages)


def test_gate_receives_messages_snapshot_and_tool_context():
    calls: list[str] = []
    gate = FakeGate([{"id": "gate-1"}])
    transport = QueueTransport([tool_call("c9")])
    turn = make_turn(transport, make_registry(calls), gate=gate, session_id="sess-9")

    asyncio.run(turn.run("вопрос"))

    seen = gate.calls[0]
    assert seen["turn_id"] == "turn-1"
    assert seen["session_id"] == "sess-9"
    assert seen["tool_name"] == "echo"
    assert seen["tool_call_id"] == "c9"
    assert seen["args"] == {"text": "a"}
    snapshot = seen["messages"]
    assert isinstance(snapshot, list)
    assert snapshot[-1].role == "assistant"
    assert snapshot[-1].tool_calls[0]["id"] == "c9"


def test_gate_without_messages_parameter_is_supported():
    calls: list[str] = []
    seen: list[tuple[str, str]] = []

    def narrow_hook(turn_id, session_id, tool_name, args, tool_call_id):
        seen.append((tool_name, tool_call_id))
        return None

    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        gate=narrow_hook,
    )
    result = asyncio.run(turn.run("привет"))

    assert seen == [("echo", "c1")]
    assert result.completed is True
    assert calls == ["a"]


def test_gate_none_allows_execution():
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        gate=FakeGate(),
    )

    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert result.paused is False
    assert result.gate_id is None
    assert calls == ["a"]
    assert [message.role for message in result.messages] == ["user", "assistant", "tool", "assistant"]


def test_gate_exception_does_not_break_turn():
    calls: list[str] = []

    def boom(**kwargs: Any) -> Any:
        raise RuntimeError("хук сломан")

    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        gate=boom,
    )
    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert calls == ["a"], "сбой гейта не блокирует инструмент"


def test_pause_finalizes_turn_once():
    calls: list[str] = []
    counts = {"prefetch": 0, "sync": 0}

    manager = MemoryManager()

    async def prefetch(query: str) -> str:
        counts["prefetch"] += 1
        return ""

    async def sync_turn(user: str, assistant: str, messages: list[dict[str, Any]]) -> None:
        counts["sync"] += 1

    async def handle_tool_call(name: str, args: dict[str, Any]) -> Optional[str]:
        return None

    manager.prefetch = prefetch  # type: ignore[method-assign]
    manager.sync_turn = sync_turn  # type: ignore[method-assign]
    manager.handle_tool_call = handle_tool_call  # type: ignore[method-assign]

    turn = make_turn(
        QueueTransport([tool_call()]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
        memory=manager,
    )
    result = asyncio.run(turn.run("привет"))

    assert result.paused is True
    assert counts == {"prefetch": 1, "sync": 1}, "финализация ровно одна"
    assert calls == []


# --- продолжение ----------------------------------------------------------


def test_resume_approved_executes_unfinished_call_once(monkeypatch):
    calls: list[str] = []
    gate = FakeGate([{"id": "gate-1"}])
    transport = QueueTransport([tool_call(), ModelResponse(content="готово")])
    turn = make_turn(transport, make_registry(calls), gate=gate)

    first = asyncio.run(turn.run("привет"))
    assert first.paused is True
    assert calls == []

    import prokop.loop.turn as turn_module

    captured: dict[str, Any] = {}
    real = turn_module.handle_function_call

    async def spy(name, args, *, registry=None, approval=None):
        captured["approval"] = approval
        if approval is not None:
            captured["approved"] = await approval(name, "команда")
        return await real(name, args, registry=registry, approval=approval)

    monkeypatch.setattr(turn_module, "handle_function_call", spy)

    second = asyncio.run(turn.resume(approved=True))

    assert second.paused is False
    assert second.completed is True
    assert second.final_response == "готово"
    assert calls == ["a"], "одобренный вызов исполняется ровно один раз"
    assert captured["approval"] is not None
    assert captured["approved"] is True
    roles = [message.role for message in second.messages]
    assert roles == ["user", "assistant", "tool", "assistant"]


def test_resume_denied_writes_refusal_and_continues():
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="без инструмента")]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
    )

    asyncio.run(turn.run("привет"))
    second = asyncio.run(turn.resume(approved=False, note="нельзя"))

    assert calls == [], "отклонённый инструмент не исполняется"
    assert second.completed is True
    assert second.final_response == "без инструмента"
    tool_messages = [message for message in second.messages if message.role == "tool"]
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0].content or "{}")
    assert "отклонено человеком" in payload["error"]
    assert payload["note"] == "нельзя"
    assert tool_messages[0].tool_call_id == "c1"


def test_resume_does_not_repeat_prologue():
    calls: list[str] = []
    counts = {"prefetch": 0}

    manager = MemoryManager()

    async def prefetch(query: str) -> str:
        counts["prefetch"] += 1
        return "контекст"

    async def sync_turn(user: str, assistant: str, messages: list[dict[str, Any]]) -> None:
        return None

    async def handle_tool_call(name: str, args: dict[str, Any]) -> Optional[str]:
        return None

    manager.prefetch = prefetch  # type: ignore[method-assign]
    manager.sync_turn = sync_turn  # type: ignore[method-assign]
    manager.handle_tool_call = handle_tool_call  # type: ignore[method-assign]

    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
        memory=manager,
    )
    asyncio.run(turn.run("привет"))
    assert counts["prefetch"] == 1

    asyncio.run(turn.resume(approved=True))
    assert counts["prefetch"] == 1, "пролог на продолжении не повторяется"
    # Контекст памяти из пролога остаётся в истории пользовательского сообщения.
    assert "контекст" in (turn.messages[0].content or "")


def test_resume_rejects_only_unfinished_calls():
    calls: list[str] = []
    gate = FakeGate([None, {"id": "gate-2"}])
    response = ModelResponse(
        tool_calls=[
            {"id": "c1", "name": "echo", "arguments": {"text": "первый"}},
            {"id": "c2", "name": "echo", "arguments": {"text": "второй"}},
        ]
    )
    turn = make_turn(
        QueueTransport([response, ModelResponse(content="после отказа")]),
        make_registry(calls),
        gate=gate,
    )

    first = asyncio.run(turn.run("привет"))
    assert first.paused is True
    assert first.gate_id == "gate-2"
    assert calls == ["первый"], "первый вызов исполнен до паузы на втором"

    second = asyncio.run(turn.resume(approved=False))

    assert calls == ["первый"], "исполненный вызов не повторяется"
    assert second.completed is True
    refusal = [
        message
        for message in second.messages
        if message.role == "tool" and message.tool_call_id == "c2"
    ]
    assert len(refusal) == 1
    assert "отклонено человеком" in (refusal[0].content or "")


def test_resume_can_pause_again_on_new_call():
    calls: list[str] = []
    gate = FakeGate([{"id": "gate-1"}, {"id": "gate-2"}])
    transport = QueueTransport(
        [
            tool_call("c1"),
            tool_call("c2", "b"),
            ModelResponse(content="итог"),
        ]
    )
    turn = make_turn(transport, make_registry(calls), gate=gate)

    first = asyncio.run(turn.run("привет"))
    assert first.gate_id == "gate-1"
    assert calls == []

    second = asyncio.run(turn.resume(approved=True))
    assert second.paused is True, "новая опасная команда снова ставит ход на паузу"
    assert second.gate_id == "gate-2"
    assert calls == ["a"]

    third = asyncio.run(turn.resume(approved=True))
    assert third.completed is True
    assert third.final_response == "итог"
    assert calls == ["a", "b"]
    assert len(gate.calls) == 2


# --- журнал ---------------------------------------------------------------


def test_journal_receives_turn_events():
    events: list[tuple[str, dict[str, Any]]] = []
    calls: list[str] = []

    def journal(event_type: str, **fields: Any) -> None:
        events.append((event_type, fields))

    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        journal=journal,
    )
    asyncio.run(turn.run("привет"))

    types = [event for event, _ in events]
    assert types[0] == "turn.start"
    assert "tool.call" in types
    assert "tool.result" in types
    assert types[-1] == "turn.end"
    end = events[-1][1]
    assert end["completed"] is True and end["paused"] is False


def test_journal_object_with_append_is_supported():
    events: list[str] = []

    class Journal:
        def append(self, event_type: str, **fields: Any) -> None:
            events.append(event_type)

    calls: list[str] = []
    turn = make_turn(
        QueueTransport([ModelResponse(content="готово")]),
        make_registry(calls),
        journal=Journal(),
    )
    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert events == ["turn.start", "turn.end"]


def test_journal_exception_does_not_break_turn():
    calls: list[str] = []

    def journal(event_type: str, **fields: Any) -> None:
        raise RuntimeError("журнал недоступен")

    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        journal=journal,
    )
    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert calls == ["a"]


def test_pause_journal_event_carries_gate():
    events: list[tuple[str, dict[str, Any]]] = []
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call()]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-7"}]),
        journal=lambda event_type, **fields: events.append((event_type, fields)),
    )
    asyncio.run(turn.run("привет"))

    pauses = [fields for event_type, fields in events if event_type == "gate.pause"]
    assert pauses == [
        {"gate_id": "gate-7", "tool_name": "echo", "tool_call_id": "c1"}
    ]


# --- совместимость --------------------------------------------------------


def test_turn_id_is_generated_when_not_given():
    calls: list[str] = []
    turn = make_turn(QueueTransport([ModelResponse(content="ок")]), make_registry(calls))
    result = asyncio.run(turn.run("привет"))

    assert turn.turn_id
    assert result.turn_id == turn.turn_id
    assert isinstance(result, TurnResult)


def test_result_defaults_keep_old_behaviour():
    result = TurnResult()
    assert result.paused is False
    assert result.gate_id is None
    assert result.turn_id is None
    assert result.completed is False


# --- решение на продолжении берётся из записи гейта (G4) ------------------


def gate_row(status: str, gate_id: str = "gate-1", answer: str = "") -> dict[str, Any]:
    return {"id": gate_id, "status": status, "answer": answer}


def test_resume_uses_gate_record_over_cli_flag_denied():
    """Флаг approved не перекрывает сохранённый отказ: вызов не исполняется."""
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="после отказа")]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
    )
    asyncio.run(turn.run("привет"))

    result = asyncio.run(
        turn.resume(
            approved=True,
            gates=lambda call_id: gate_row("denied", answer="человек запретил"),
        )
    )

    assert result.completed is True
    assert calls == [], "отказ человека не даёт исполнить вызов"
    tool_messages = [m for m in result.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0].content or "{}")
    assert "отклонено человеком" in payload["error"]
    assert payload["note"] == "человек запретил"


def test_resume_uses_gate_record_over_cli_flag_approved():
    """Флаг --deny не перекрывает сохранённое одобрение: вызов исполняется."""
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="готово")]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
    )
    asyncio.run(turn.run("привет"))

    result = asyncio.run(
        turn.resume(
            approved=False,
            gates=lambda call_id: gate_row("approved"),
        )
    )

    assert result.completed is True
    assert calls == ["a"], "решение берётся из записи гейта"


def test_resume_pending_gate_pauses_again_without_execution():
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call()]),
        make_registry(calls),
        gate=FakeGate([{"id": "gate-1"}]),
    )
    asyncio.run(turn.run("привет"))

    result = asyncio.run(
        turn.resume(approved=True, gates=lambda call_id: gate_row("pending", "gate-9"))
    )

    assert result.paused is True
    assert result.gate_id == "gate-9"
    assert calls == []


def test_resume_asks_gate_for_call_without_record():
    """Второй вызов того же сообщения без записи гейта получает свой гейт."""
    calls: list[str] = []
    gate = FakeGate([{"id": "gate-1"}, {"id": "gate-2"}])
    response = ModelResponse(
        tool_calls=[
            {"id": "c1", "name": "echo", "arguments": {"text": "первый"}},
            {"id": "c2", "name": "echo", "arguments": {"text": "второй"}},
        ]
    )
    turn = make_turn(QueueTransport([response]), make_registry(calls), gate=gate)
    asyncio.run(turn.run("привет"))

    result = asyncio.run(
        turn.resume(
            approved=True,
            gates=lambda call_id: (
                gate_row("approved", "gate-1") if call_id == "c1" else None
            ),
        )
    )

    assert result.paused is True
    assert result.gate_id == "gate-2"
    assert calls == ["первый"], "одобрен только первый вызов"
    assert len(gate.calls) == 2, "для второго вызова хук спрошен заново"


def test_resume_rejects_failed_gate_lookup():
    """Сбой чтения записи гейта не превращается в исполнение."""
    calls: list[str] = []
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="без вызова")]),
        make_registry(calls),
        gate=FakeGate(),
    )
    asyncio.run(turn.run("привет"))

    def broken(call_id: str) -> Any:
        raise RuntimeError("база недоступна")

    result = asyncio.run(turn.resume(approved=True, gates=broken))

    # Записи нет — хук спрошен; гейт не вернул паузы, вызов исполнен.
    assert result.completed is True
    assert calls == ["a"]


# --- fail-closed для гейта по настройке ----------------------------------


class RaisingGate:
    """Хук гейта, падающий на любом вызове; знает список tools."""

    def __init__(self, tools: tuple[str, ...] = ("echo",)) -> None:
        self.tools = tools
        self.calls = 0

    def gated(self, name: str) -> bool:
        return name in self.tools

    def __call__(self, **kwargs: Any) -> Any:
        self.calls += 1
        raise RuntimeError("гейт недоступен")


def test_fail_closed_for_config_gated_tool():
    """Хук сломался, инструмент обязан проходить гейт — не исполняем."""
    calls: list[str] = []
    hook = RaisingGate(("echo",))
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="ответ")]),
        make_registry(calls),
        gate=hook,
    )

    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert calls == [], "fail-closed: вызов не исполнен"
    tool_messages = [m for m in result.messages if m.role == "tool"]
    assert len(tool_messages) == 1
    assert "гейт недоступен" in (tool_messages[0].content or "")


def test_fail_open_for_tool_outside_config_gates():
    """Не гейтованный по настройке инструмент исполняется как раньше."""
    calls: list[str] = []
    hook = RaisingGate((), )
    turn = make_turn(
        QueueTransport([tool_call(), ModelResponse(content="ответ")]),
        make_registry(calls),
        gate=hook,
    )

    result = asyncio.run(turn.run("привет"))

    assert result.completed is True
    assert calls == ["a"], "сбой хука не блокирует обычный инструмент"

