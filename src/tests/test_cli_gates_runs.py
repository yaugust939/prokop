"""Тесты CLI гейтов, ходов и прогонов (M2): пауза, ответ, экспорт."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import EXIT_PAUSED, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.loop.turn import AgentTurn
from prokop.runs import export as run_export
from prokop.runs import state as turn_state
from prokop.runs.store import RunStore
from prokop.security.audit import AuditLog
from prokop.store.sessions import SessionStore
from prokop.transport.base import ModelResponse

#: Опасная по политике, но безобидная при исполнении команда.
DANGEROUS = "eval echo hi"


class ScriptedTransport:
    """Транспорт с общей очередью ответов (для хода и продолжения)."""

    def __init__(self, queue: list[ModelResponse]) -> None:
        self.queue = queue
        self.closed = False

    async def call(self, config: Any) -> ModelResponse:
        if not self.queue:
            return ModelResponse(content="пусто")
        return self.queue.pop(0)

    async def close(self) -> None:
        self.closed = True


def make_config(*, gates: bool = True, toolsets: tuple[str, ...] = ("coding",)) -> Config:
    config = Config()
    config.model.provider = "deepseek"
    config.model.model = "deepseek-chat"
    config.gates.enabled = gates
    config.toolsets.enabled = list(toolsets)
    return config


def make_ctx(
    tmp_path: Path,
    queue: list[ModelResponse],
    *,
    config: Optional[Config] = None,
    env: Optional[dict[str, str]] = None,
) -> Context:
    """Контекст с временным профилем, фейковым транспортом и реальным циклом."""
    cfg = config or make_config()
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": "k"},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: cfg,
        transport_factory=lambda *args, **kwargs: ScriptedTransport(queue),
        turn_factory=AgentTurn,
    )
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def out_json(ctx: Context) -> dict[str, Any]:
    return json.loads(out(ctx))


def tool_call(command: str = DANGEROUS, call_id: str = "c1") -> ModelResponse:
    return ModelResponse(
        tool_calls=[
            {"id": call_id, "name": "run_command", "arguments": {"command": command}}
        ]
    )


def open_stores(ctx: Context) -> tuple[SessionStore, RunStore]:
    store = SessionStore(ctx.home)
    return store, ctx.run_store_factory(ctx.home, store)


def pause_turn(ctx: Context) -> dict[str, Any]:
    """Выполнить ход до паузы и вернуть JSON-полезную нагрузку."""
    assert main(["--json", "turn", "запусти проверку", "--gate"], context=ctx) == EXIT_PAUSED
    return out_json(ctx)


# --- пауза ----------------------------------------------------------------


def test_exit_paused_constant():
    assert EXIT_PAUSED == 3


def test_turn_gate_pauses_with_exit_3(tmp_path):
    queue = [tool_call(), ModelResponse(content="не должно дойти")]
    ctx = make_ctx(tmp_path, queue)

    payload = pause_turn(ctx)

    assert payload["status"] == "paused"
    assert payload["turn_id"]
    assert payload["gate_id"]
    assert "Подтвердить" in payload["question"] or "eval" in payload["question"]
    assert payload["command"] == f"prokop turns resume {payload['turn_id']}"
    assert queue, "после паузы модель не вызывалась"
    # Человеку напечатан вопрос и команда продолжения.
    assert payload["turn_id"] in out(ctx)


def test_pause_persists_turn_run_and_gate_without_tool_result(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    payload = pause_turn(ctx)

    store, run_store = open_stores(ctx)
    try:
        state = turn_state.load(store, payload["turn_id"])
        assert state is not None
        assert state.status == "paused"
        assert state.gate_id == payload["gate_id"]
        assert state.run_id == payload["run_id"]

        roles = [message.role for message in state.messages]
        assert roles == ["user", "assistant"], "инструмент не исполнялся"
        assert state.messages[-1].tool_calls[0]["id"] == "c1"

        gate = ctx.gate_store_factory(store).get(payload["gate_id"])
        assert gate["status"] == "pending"
        assert gate["trigger"] == "policy"
        assert gate["turn_id"] == payload["turn_id"]

        run = run_store.get(payload["run_id"])
        assert run["status"] == "paused"
        events, _ = run_store.read_since(payload["run_id"], 0)
        types = [event["type"] for event in events]
        assert "gate.pause" in types and types[-1] == "turn.end"
        assert any(event.get("paused") for event in events if event["type"] == "turn.end")
    finally:
        store.close()


def test_turn_without_gate_flag_keeps_old_behaviour(tmp_path):
    """Гейты выключены (--no-gate): паузы нет, диспетчер спрашивает как раньше."""
    queue = [tool_call(), ModelResponse(content="после отказа")]
    ctx = make_ctx(tmp_path, queue)

    assert main(["--json", "turn", "запусти", "--no-gate"], context=ctx) == EXIT_OK
    payload = out_json(ctx)
    assert payload["response"] == "после отказа"
    assert "status" not in payload or payload.get("status") == "completed"

    store, run_store = open_stores(ctx)
    try:
        assert ctx.gate_store_factory(store).list() == []
        assert run_store.list() == [], "без гейтов прогон не заводится"
    finally:
        store.close()


def test_turn_gate_flag_overrides_disabled_config(tmp_path):
    config = make_config(gates=False)
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")], config=config)

    assert main(["--json", "turn", "запусти", "--gate"], context=ctx) == EXIT_PAUSED
    assert out_json(ctx)["status"] == "paused"


# --- гейты: список, показ, ответ ------------------------------------------


def test_gates_list_and_show(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert main(["--json", "gates", "list"], context=ctx) == EXIT_OK
    listed = out_json(ctx)
    assert listed["count"] == 1
    assert listed["gates"][0]["id"] == paused["gate_id"]
    assert listed["gates"][0]["status"] == "pending"

    ctx.stdout = io.StringIO()
    assert main(["--json", "gates", "show", paused["gate_id"]], context=ctx) == EXIT_OK
    shown = out_json(ctx)
    assert shown["gate"]["id"] == paused["gate_id"]
    assert shown["gate"]["tool_name"] == "run_command"


def test_gates_answer_writes_audit_and_is_idempotent(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert main(["--json", "gates", "answer", paused["gate_id"]], context=ctx) == EXIT_OK
    first = out_json(ctx)
    assert first == {"gate_id": paused["gate_id"], "status": "approved", "changed": True}

    audit = AuditLog(ctx.home)
    records = audit.tail(10)
    actions = [row for row in records if row.get("kind") == "action"]
    assert [row["action"] for row in actions] == ["gate.approve"]
    asks = [row for row in records if row.get("decision") == "ask"]
    assert len(asks) == 1, "ответ не дублирует ask"

    ctx.stdout = io.StringIO()
    assert main(["--json", "gates", "answer", paused["gate_id"]], context=ctx) == EXIT_OK
    second = out_json(ctx)
    assert second == {"gate_id": paused["gate_id"], "status": "approved", "changed": False}
    assert len(AuditLog(ctx.home).tail(10)) == 2, "повторный ответ не пишет аудит"


def test_gates_answer_deny(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert (
        main(
            ["--json", "gates", "answer", paused["gate_id"], "--deny", "--note", "нельзя"],
            context=ctx,
        )
        == EXIT_OK
    )
    payload = out_json(ctx)
    assert payload["status"] == "denied"

    actions = [
        row["action"]
        for row in AuditLog(ctx.home).tail(10)
        if row.get("kind") == "action"
    ]
    assert actions == ["gate.deny"]


def test_gates_answer_unknown_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, [])
    assert main(["gates", "answer", "нет-такого"], context=ctx) == EXIT_USAGE
    assert "не найден" in ctx.stderr.getvalue()


def test_gates_help_rc_zero(tmp_path, capsys):
    ctx = make_ctx(tmp_path, [])
    assert main(["gates", "--help"], context=ctx) == EXIT_OK
    assert "gates" in capsys.readouterr().out


# --- ходы: список, показ, продолжение -------------------------------------


def test_turns_list_and_show(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert main(["--json", "turns", "list"], context=ctx) == EXIT_OK
    listed = out_json(ctx)
    assert listed["count"] == 1
    assert listed["turns"][0]["id"] == paused["turn_id"]
    assert listed["turns"][0]["status"] == "paused"

    ctx.stdout = io.StringIO()
    assert main(["--json", "turns", "show", paused["turn_id"]], context=ctx) == EXIT_OK
    shown = out_json(ctx)
    assert shown["turn"]["status"] == "paused"
    assert shown["turn"]["gate_id"] == paused["gate_id"]
    assert shown["pending_gates"] == [paused["gate_id"]]
    assert shown["turn"]["messages"] == 2


def test_turns_resume_denied_completes_without_execution(tmp_path):
    queue = [tool_call(), ModelResponse(content="готово без инструмента")]
    ctx = make_ctx(tmp_path, queue)
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert (
        main(
            ["--json", "turns", "resume", paused["turn_id"], "--deny"],
            context=ctx,
        )
        == EXIT_OK
    )
    payload = out_json(ctx)
    assert payload["status"] == "completed"
    assert payload["response"] == "готово без инструмента"
    assert payload["turn_id"] == paused["turn_id"]

    store, run_store = open_stores(ctx)
    try:
        state = turn_state.load(store, paused["turn_id"])
        assert state.status == "completed"
        assert state.gate_id is None
        tool_messages = [m for m in state.messages if m.role == "tool"]
        assert len(tool_messages) == 1
        assert "отклонено человеком" in (tool_messages[0].content or "")

        gate = ctx.gate_store_factory(store).get(paused["gate_id"])
        assert gate["status"] == "denied"
        assert "eval" not in (tool_messages[0].content or "")

        assert run_store.get(paused["run_id"])["status"] == "completed"
    finally:
        store.close()

    actions = [
        row["action"]
        for row in AuditLog(ctx.home).tail(10)
        if row.get("kind") == "action"
    ]
    assert actions == ["gate.deny"]


def test_turns_resume_requires_paused_turn(tmp_path):
    ctx = make_ctx(tmp_path, [ModelResponse(content="ответ")])
    assert main(["turns", "resume", "нет-такого"], context=ctx) == EXIT_USAGE
    assert "не найден" in ctx.stderr.getvalue()

    # Завершённый ход продолжать нечем: статус не paused.
    store = SessionStore(ctx.home)
    try:
        finished = turn_state.TurnState.new("turn-done", "sess-1")
        finished.status = "completed"
        turn_state.save(store, finished)
    finally:
        store.close()

    ctx.stderr = io.StringIO()
    assert main(["turns", "resume", "turn-done"], context=ctx) == EXIT_USAGE
    assert "не на паузе" in ctx.stderr.getvalue()


# --- прогоны: список, показ, экспорт --------------------------------------


def test_runs_list_and_show(tmp_path):
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert main(["--json", "runs", "list"], context=ctx) == EXIT_OK
    listed = out_json(ctx)
    assert listed["count"] == 1
    assert listed["runs"][0]["id"] == paused["run_id"]
    assert listed["runs"][0]["status"] == "paused"

    ctx.stdout = io.StringIO()
    assert main(["--json", "runs", "show", paused["run_id"]], context=ctx) == EXIT_OK
    shown = out_json(ctx)
    assert shown["run"]["id"] == paused["run_id"]
    assert shown["events"], "события от курсора не пусты"


def test_runs_export_journal_and_handoff(tmp_path):
    ctx = make_ctx(
        tmp_path,
        [tool_call("eval echo --token abc123"), ModelResponse(content="ответ")],
    )
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "runs", "export", paused["run_id"], "--to", "journal"], context=ctx)
        == EXIT_OK
    )
    journal = out_json(ctx)
    journal_path = Path(journal["paths"][0])
    assert journal_path.exists()
    assert journal["events"] >= 3
    text = journal_path.read_text(encoding="utf-8")
    assert "gate.pause" in text
    assert "abc123" not in text, "секрет из команды не попадает в журнал"

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "runs", "export", paused["run_id"], "--to", "handoff"], context=ctx)
        == EXIT_OK
    )
    handoff = out_json(ctx)
    json_path, md_path = (Path(item) for item in handoff["paths"])
    assert json_path.exists() and md_path.exists()
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["run_id"] == paused["run_id"]
    assert payload["pending_gate"]["id"] == paused["gate_id"]
    assert payload["command"] == f"prokop turns resume {paused['turn_id']}"
    combined = json_path.read_text(encoding="utf-8") + md_path.read_text(encoding="utf-8")
    assert "abc123" not in combined

    # Второй экспорт журнала детерминирован (тот же sha256).
    import hashlib

    first = hashlib.sha256(journal_path.read_bytes()).hexdigest()
    ctx.stdout = io.StringIO()
    assert (
        main(["runs", "export", paused["run_id"], "--to", "journal"], context=ctx)
        == EXIT_OK
    )
    assert hashlib.sha256(journal_path.read_bytes()).hexdigest() == first


def test_runs_export_unknown_run_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, [])
    assert main(["runs", "export", "нет-такого"], context=ctx) == EXIT_USAGE
    assert "не найден" in ctx.stderr.getvalue()


def test_runs_help_rc_zero(tmp_path, capsys):
    ctx = make_ctx(tmp_path, [])
    assert main(["runs", "--help"], context=ctx) == EXIT_OK
    assert "runs" in capsys.readouterr().out


def test_run_store_factories_are_injectable(tmp_path):
    """Фабрики хранилищ в Context подменяемы: тесты не зависят от диска."""
    calls: list[str] = []
    ctx = make_ctx(tmp_path, [])

    def gate_factory(store: SessionStore) -> Any:
        calls.append("gate")
        return commands.GateStore(store)

    def run_factory(home: Path, store: SessionStore) -> Any:
        calls.append("run")
        return RunStore(home, store)

    ctx.gate_store_factory = gate_factory
    ctx.run_store_factory = run_factory
    assert main(["--json", "gates", "list"], context=ctx) == EXIT_OK
    assert calls == ["gate"]


def test_paths_used_by_cli_export_are_profile_dirs(tmp_path):
    """Экспорт кладёт файлы в journal/ и handoff/ профиля."""
    ctx = make_ctx(tmp_path, [tool_call(), ModelResponse(content="ответ")])
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    main(["runs", "export", paused["run_id"]], context=ctx)
    ctx.stdout = io.StringIO()
    main(["runs", "export", paused["run_id"], "--to", "handoff"], context=ctx)

    assert (ctx.home / run_export.JOURNAL_DIR / f"{paused['run_id']}.jsonl").exists()
    assert (ctx.home / run_export.HANDOFF_DIR / f"{paused['run_id']}.json").exists()


# --- A6: один ask на policy-ASK гейт (пауза + resume) ---------------------


def read_audit(path: Path) -> list[dict[str, Any]]:
    """Записи журнала безопасности (битые строки пропускаются)."""
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


@pytest.fixture()
def isolated_profile(home):
    """Профиль процесса = профиль контекста: гейт и диспетчер пишут в один журнал."""
    from prokop.security import audit as audit_mod
    from prokop.security import policy as policy_mod

    policy_mod.reset_policy()
    audit_mod.reset_audit()
    yield home
    policy_mod.reset_policy()
    audit_mod.reset_audit()


def test_policy_ask_recorded_once_across_pause_and_resume(isolated_profile, tmp_path):
    """policy-ASK: после turn --gate + turns resume ровно один ask и один gate.approve."""
    queue = [tool_call(DANGEROUS), ModelResponse(content="готово")]
    ctx = make_ctx(tmp_path, queue)
    ctx.home = isolated_profile / "test"

    paused = pause_turn(ctx)

    audit_path = ctx.home / "logs" / "security.jsonl"
    assert [row.get("decision") for row in read_audit(audit_path)] == ["ask"]

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "turns", "resume", paused["turn_id"]], context=ctx)
        == EXIT_OK
    )
    assert out_json(ctx)["status"] == "completed"

    rows = read_audit(audit_path)
    asks = [row for row in rows if row.get("decision") == "ask"]
    approvals = [
        row
        for row in rows
        if row.get("kind") == "action" and row.get("action") == "gate.approve"
    ]
    assert len(asks) == 1, rows
    assert len(approvals) == 1, rows
    assert len(rows) == 2, "лишних решений на один гейт нет"

    store = SessionStore(ctx.home)
    try:
        state = turn_state.load(store, paused["turn_id"])
        assert state.status == "completed"
        tool_messages = [m for m in state.messages if m.role == "tool"]
        assert len(tool_messages) == 1, "одобренный вызов исполнен один раз"
        assert "отклонено" not in (tool_messages[0].content or "")
    finally:
        store.close()

    ctx.stderr = io.StringIO()
    assert main(["turns", "resume", paused["turn_id"]], context=ctx) == EXIT_USAGE
    assert len(read_audit(audit_path)) == 2, "повторный resume не пишет аудит"


def test_config_trigger_resume_writes_no_ask(isolated_profile, tmp_path):
    """gates.tools (trigger=config): в журнале нет ask, только pause/approve/allow."""
    config = make_config()
    config.gates.tools = ["run_command"]
    queue = [tool_call(["python", "--version"]), ModelResponse(content="готово")]
    ctx = make_ctx(tmp_path, queue, config=config)
    ctx.home = isolated_profile / "test"

    paused = pause_turn(ctx)
    audit_path = ctx.home / "logs" / "security.jsonl"
    initial = read_audit(audit_path)
    assert all(row.get("decision") != "ask" for row in initial)

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "turns", "resume", paused["turn_id"]], context=ctx)
        == EXIT_OK
    )

    rows = read_audit(audit_path)
    assert [row for row in rows if row.get("decision") == "ask"] == []
    actions = [row["action"] for row in rows if row.get("kind") == "action"]
    assert actions == ["gate.pause", "gate.approve"]
    assert [row["decision"] for row in rows if "decision" in row] == ["allow"]


def test_resume_passes_preapproved_approval_to_dispatcher(monkeypatch, tmp_path):
    """Продолжение идёт с предодобрением: диспетчер не спрашивает повторно."""
    import prokop.loop.turn as turn_module

    seen: list[Any] = []
    real = turn_module.handle_function_call

    async def spy(name, args, *, registry=None, approval=None):
        seen.append(approval)
        return await real(name, args, registry=registry, approval=approval)

    monkeypatch.setattr(turn_module, "handle_function_call", spy)

    queue = [tool_call(DANGEROUS), ModelResponse(content="готово")]
    ctx = make_ctx(tmp_path, queue)
    paused = pause_turn(ctx)
    ctx.stdout = io.StringIO()
    assert main(["turns", "resume", paused["turn_id"]], context=ctx) == EXIT_OK

    assert seen, "инструмент исполнялся"
    assert all(getattr(item, "__prokop_preapproved__", False) for item in seen)


# --- G4: решение берётся из записи гейта ----------------------------------


def run_event_types(ctx: Context, run_id: str) -> list[str]:
    store = SessionStore(ctx.home)
    try:
        events, _ = RunStore(ctx.home, store).read_since(run_id, 0)
    finally:
        store.close()
    return [event["type"] for event in events]


def test_resume_after_denied_gate_does_not_execute(isolated_profile, tmp_path):
    """CRITICAL: gates answer --deny → turns resume не исполняет инструмент."""
    queue = [tool_call(DANGEROUS), ModelResponse(content="готово без инструмента")]
    ctx = make_ctx(tmp_path, queue)
    ctx.home = isolated_profile / "test"
    paused = pause_turn(ctx)

    ctx.stdout = io.StringIO()
    assert (
        main(
            ["--json", "gates", "answer", paused["gate_id"], "--deny", "--note", "нельзя"],
            context=ctx,
        )
        == EXIT_OK
    )

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "turns", "resume", paused["turn_id"]], context=ctx)
        == EXIT_OK
    )
    payload = out_json(ctx)
    assert payload["status"] == "completed"

    store = SessionStore(ctx.home)
    try:
        state = turn_state.load(store, paused["turn_id"])
        assert state.status == "completed"
        assert state.ended_at, "терминальный статус закрывает ход"
        assert state.end_reason == "resume"
        tool_messages = [m for m in state.messages if m.role == "tool"]
        assert len(tool_messages) == 1
        assert "отклонено человеком" in (tool_messages[0].content or "")
        denied_gate = ctx.gate_store_factory(store).get(paused["gate_id"])
        assert denied_gate["status"] == "denied"
    finally:
        store.close()

    types = run_event_types(ctx, paused["run_id"])
    assert "tool.call" not in types, "отклонённый вызов не исполнялся"
    assert "gate.pause" in types


def test_second_call_gets_its_own_gate_on_resume(isolated_profile, tmp_path):
    """HIGH: одно одобрение не закрывает все tool_call одного сообщения."""
    config = make_config()
    config.gates.tools = ["run_command"]
    response = ModelResponse(
        tool_calls=[
            {
                "id": "c1",
                "name": "run_command",
                "arguments": {"command": ["python", "--version"]},
            },
            {
                "id": "c2",
                "name": "run_command",
                "arguments": {"command": ["python", "--version"]},
            },
        ]
    )
    queue = [response, ModelResponse(content="итог")]
    ctx = make_ctx(tmp_path, queue, config=config)
    ctx.home = isolated_profile / "test"

    paused = pause_turn(ctx)
    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "gates", "answer", paused["gate_id"]], context=ctx) == EXIT_OK
    )

    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "turns", "resume", paused["turn_id"]], context=ctx)
        == EXIT_PAUSED
    )
    second = out_json(ctx)
    assert second["status"] == "paused"
    assert second["gate_id"] and second["gate_id"] != paused["gate_id"]

    store = SessionStore(ctx.home)
    try:
        gates = ctx.gate_store_factory(store).list(limit=10)
        assert len(gates) == 2, "на каждый вызов свой гейт"
        statuses = {gate["id"]: gate["status"] for gate in gates}
        assert statuses[paused["gate_id"]] == "approved"
        assert statuses[second["gate_id"]] == "pending"
        state = turn_state.load(store, paused["turn_id"])
        assert state.status == "paused"
        executed = [
            m.tool_call_id for m in state.messages if m.role == "tool"
        ]
        assert executed == ["c1"], "исполнен только одобренный вызов"
    finally:
        store.close()

    types = run_event_types(ctx, paused["run_id"])
    assert types.count("tool.call") == 1

    # Отказ на второй гейт завершает ход без второго исполнения.
    ctx.stdout = io.StringIO()
    assert (
        main(
            ["--json", "gates", "answer", second["gate_id"], "--deny"], context=ctx
        )
        == EXIT_OK
    )
    ctx.stdout = io.StringIO()
    assert (
        main(["--json", "turns", "resume", paused["turn_id"]], context=ctx)
        == EXIT_OK
    )
    assert out_json(ctx)["status"] == "completed"

    store = SessionStore(ctx.home)
    try:
        state = turn_state.load(store, paused["turn_id"])
        results = {m.tool_call_id: m.content for m in state.messages if m.role == "tool"}
        assert set(results) == {"c1", "c2"}
        assert "отклонено человеком" in (results["c2"] or "")
    finally:
        store.close()
    assert run_event_types(ctx, paused["run_id"]).count("tool.call") == 1


def test_runs_disabled_does_not_create_run(tmp_path):
    """runs.enabled=false: гейт работает, прогон и журнал не заводятся."""
    config = make_config()
    config.runs.enabled = False
    ctx = make_ctx(
        tmp_path, [tool_call(), ModelResponse(content="ответ")], config=config
    )

    paused = pause_turn(ctx)
    assert paused["run_id"] is None

    store, run_store = open_stores(ctx)
    try:
        assert run_store.list() == []
        state = turn_state.load(store, paused["turn_id"])
        assert state.run_id is None
        assert state.status == "paused"
        assert (ctx.home / "runs").exists() is False
    finally:
        store.close()
