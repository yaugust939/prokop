"""Тесты гейтов подтверждения: идемпотентность, ответ, решение, аудит."""

from __future__ import annotations

import json

import pytest

from prokop.config import Config, GatesConfig
from prokop.gates import (
    GateRuntime,
    GateStore,
    decide,
    dedupe_key,
    request,
)
from prokop.gates.store import MAX_SUBJECT
from prokop.security.audit import AuditLog
from prokop.security.policy import SecurityPolicy
from prokop.store.sessions import SessionStore


@pytest.fixture()
def session_store(home):
    store = SessionStore(home)
    yield store
    store.close()


@pytest.fixture()
def gate_store(session_store):
    return GateStore(session_store)


@pytest.fixture()
def session_id(session_store):
    return session_store.create_session(source="test")


def count(gates: GateStore, where: str = "1=1", params: tuple = ()) -> int:
    row = gates.store.connection().execute(
        f"SELECT COUNT(*) FROM gates WHERE {where}", params
    ).fetchone()
    return int(row[0])


def make_gate(gates: GateStore, session_id: str, call: str = "call-1", **kwargs) -> str:
    payload = {
        "subject": "rm -rf ./build",
        "reason": "опасная команда",
        "label": "Удалить каталог сборки",
        "trigger": "policy",
    }
    payload.update(kwargs)
    return gates.create("turn-1", session_id, "run_command", call, **payload)


# --- store: идемпотентность ------------------------------------------------


def test_create_is_idempotent_by_dedupe_key(gate_store, session_id):
    first = make_gate(gate_store, session_id, "call-1")
    again = make_gate(gate_store, session_id, "call-1", label="другая подпись")
    assert first == again
    assert count(gate_store) == 1


def test_dedupe_key_uses_session_turn_and_call():
    assert dedupe_key("s", "t", "c") == dedupe_key("s", "t", "c")
    assert dedupe_key("s", "t", "c") != dedupe_key("s", "t", "c2")
    assert dedupe_key("s", "t", "c") != dedupe_key("s", "t2", "c")
    assert dedupe_key(None, None, None) == dedupe_key("", "", "")


def test_same_call_id_in_different_turns_gives_different_gates(gate_store, session_id):
    first = make_gate(gate_store, session_id, "call-1")
    second = gate_store.create(
        "turn-2", session_id, "run_command", "call-1", subject="ls", trigger="policy"
    )
    assert first != second
    assert count(gate_store) == 2


# --- store: чтение и ответ -------------------------------------------------


def test_get_list_and_pending_for_turn(gate_store, session_id):
    first = make_gate(gate_store, session_id, "call-1")
    second = make_gate(gate_store, session_id, "call-2")
    other_turn = gate_store.create(
        "turn-2", session_id, "run_command", "call-3", subject="ls"
    )

    gate = gate_store.get(first)
    assert gate and gate["status"] == "pending"
    assert gate["tool_name"] == "run_command"
    assert gate["trigger"] == "policy"
    assert gate_store.get("нет-такого") is None

    pending = gate_store.pending_for_turn("turn-1")
    assert [row["id"] for row in pending] == [first, second]
    assert [row["id"] for row in gate_store.pending_for_turn("turn-2")] == [other_turn]

    gate_store.answer(first, True, by="user")
    assert [row["id"] for row in gate_store.list(status="approved")] == [first]
    assert len(gate_store.list(limit=10)) == 3


def test_answer_transitions_only_from_pending(gate_store, session_id):
    gate_id = make_gate(gate_store, session_id)

    result = gate_store.answer(gate_id, True, by="user", note="можно")
    assert result.changed is True
    assert result.gate["status"] == "approved"
    assert result.gate["answered_by"] == "user"
    assert result.gate["answer"] == "можно"
    assert result.gate["answered_at"]

    again = gate_store.answer(gate_id, False, by="user", note="поздно")
    assert again.changed is False
    assert again.gate["status"] == "approved"
    assert again.gate["answer"] == "можно"

    # Распаковка результата тоже работает.
    gate, changed = gate_store.answer(gate_id, False)
    assert changed is False and gate["status"] == "approved"


def test_answer_unknown_gate_is_noop(gate_store):
    result = gate_store.answer("нет-такого", True)
    assert result.changed is False
    assert result.gate is None


def test_cancel_transitions_only_from_pending(gate_store, session_id):
    gate_id = make_gate(gate_store, session_id)
    first = gate_store.cancel(gate_id, by="system", note="ход отменён")
    assert first.changed is True
    assert first.gate["status"] == "cancelled"
    assert first.gate["answer"] == "ход отменён"

    second = gate_store.cancel(gate_id, by="system")
    assert second.changed is False

    approved = make_gate(gate_store, session_id, "call-2")
    gate_store.answer(approved, True)
    assert gate_store.cancel(approved).changed is False


def test_create_masks_secrets_and_truncates_subject(gate_store, session_id):
    gate_id = make_gate(
        gate_store,
        session_id,
        subject="curl --token abc123 https://example.com",
        reason="GITHUB_TOKEN=ghp_secret",
        label="Bearer eyJhbGciOi",
    )
    gate = gate_store.get(gate_id)
    assert "abc123" not in gate["subject"]
    assert "ghp_secret" not in gate["reason"]
    assert "eyJhbGciOi" not in gate["label"]

    long_id = make_gate(gate_store, session_id, "call-long", subject="x" * (MAX_SUBJECT + 50))
    assert len(gate_store.get(long_id)["subject"]) == MAX_SUBJECT


def test_gate_survives_reopen(home, session_store, session_id):
    gates = GateStore(session_store)
    gate_id = make_gate(gates, session_id)
    gates.answer(gate_id, True, by="user")

    reopened = SessionStore(home)
    try:
        gate = GateStore(reopened).get(gate_id)
        assert gate["status"] == "approved"
        assert gate["answered_by"] == "user"
    finally:
        reopened.close()


# --- decide: правила -------------------------------------------------------


def test_request_policy_ask_creates_policy_trigger():
    req = request(
        "run_command",
        {"command": "rm -rf ./build"},
        GatesConfig(enabled=True),
        policy=SecurityPolicy.from_config({}),
    )
    assert req is not None
    assert req.trigger == "policy"
    assert req.kind == "command"
    assert req.subject == "rm -rf ./build"
    assert req.reason and req.label

    assert decide(
        "run_command",
        {"command": "rm -rf ./build"},
        GatesConfig(enabled=True),
        policy=SecurityPolicy.from_config({}),
    ) == req


def test_request_deny_gives_no_gate():
    req = request(
        "run_command",
        {"command": "rm -rf /"},
        GatesConfig(enabled=True, tools=["run_command"]),
        policy=SecurityPolicy.from_config({}),
    )
    assert req is None


def test_request_allow_without_config_gives_no_gate():
    assert (
        request(
            "run_command",
            {"command": "ls -la"},
            GatesConfig(enabled=True),
            policy=SecurityPolicy.from_config({}),
        )
        is None
    )


def test_request_config_trigger_for_listed_tool():
    req = request(
        "run_command",
        {"command": "ls -la"},
        GatesConfig(enabled=True, tools=["run_command"]),
        policy=SecurityPolicy.from_config({}),
    )
    assert req is not None
    assert req.trigger == "config"
    assert "gates.tools" in req.reason


def test_request_config_trigger_for_non_command_tool():
    req = request(
        "write_file",
        {"path": "a.txt", "content": "x"},
        GatesConfig(enabled=True, tools=["write_file"]),
        policy=SecurityPolicy.from_config({}),
    )
    assert req is not None
    assert req.trigger == "config"
    assert req.kind == "tool"
    assert "a.txt" in req.subject


def test_request_pause_on_without_ask_skips_policy_gate():
    assert (
        request(
            "run_command",
            {"command": "rm -rf ./build"},
            GatesConfig(enabled=True, pause_on=["deny"]),
            policy=SecurityPolicy.from_config({}),
        )
        is None
    )


def test_request_masks_subject_and_argv():
    req = request(
        "run_command",
        {"command": "curl --token abc123 https://x"},
        GatesConfig(enabled=True),
        policy=SecurityPolicy.from_config({}),
    )
    # Разрешённая команда без gates.tools не создаёт гейт, поэтому смотрим
    # через список инструментов.
    listed = request(
        "run_command",
        {"command": ["curl", "--token", "abc123"]},
        GatesConfig(enabled=True, tools=["run_command"]),
        policy=SecurityPolicy.from_config({}),
    )
    assert req is None
    assert listed is not None
    assert "abc123" not in listed.subject
    assert "***" in listed.subject


# --- decide: рантайм и аудит ----------------------------------------------


def runtime_config(**kwargs) -> GatesConfig:
    payload = {"enabled": True, "pause_on": ["ask"]}
    payload.update(kwargs)
    return GatesConfig.from_dict(payload)


def test_runtime_disabled_creates_nothing(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(gate_store, GatesConfig(), audit=audit)

    assert runtime.enabled is False
    assert runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "rm -rf ./build"},
        tool_call_id="call-1",
    ) is None
    assert count(gate_store) == 0
    assert audit.tail(10) == []


def test_runtime_policy_pause_writes_single_ask(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(
        gate_store,
        runtime_config(),
        audit=audit,
        policy=SecurityPolicy.from_config({}),
    )

    gate = runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "rm -rf ./build"},
        tool_call_id="call-1",
    )
    assert gate and gate["trigger"] == "policy"
    assert gate["status"] == "pending"

    records = audit.tail(10)
    assert len(records) == 1, "на паузу ровно одна запись"
    assert records[0]["decision"] == "ask"
    assert records[0]["source"] == "gate:run_command"
    assert "action" not in records[0], "запись ask, а не действие"


def test_runtime_config_pause_writes_action_not_ask(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(
        gate_store,
        runtime_config(tools=["run_command"]),
        audit=audit,
        policy=SecurityPolicy.from_config({}),
    )

    gate = runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "ls -la"},
        tool_call_id="call-1",
    )
    assert gate and gate["trigger"] == "config"

    records = audit.tail(10)
    assert len(records) == 1
    assert records[0]["kind"] == "action"
    assert records[0]["action"] == "gate.pause"
    assert records[0]["details"]["trigger"] == "config"


def test_runtime_retry_does_not_duplicate_gate_or_ask(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(
        gate_store,
        runtime_config(),
        audit=audit,
        policy=SecurityPolicy.from_config({}),
    )
    kwargs = {
        "turn_id": "turn-1",
        "session_id": session_id,
        "tool_name": "run_command",
        "args": {"command": "rm -rf ./build"},
        "tool_call_id": "call-1",
    }
    first = runtime(**kwargs)
    second = runtime(**kwargs)

    assert first["id"] == second["id"]
    assert count(gate_store) == 1
    assert len(audit.tail(10)) == 1


def test_runtime_answer_writes_single_action_and_no_extra_ask(
    gate_store, session_id, tmp_path
):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(
        gate_store,
        runtime_config(),
        audit=audit,
        policy=SecurityPolicy.from_config({}),
    )
    gate = runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "rm -rf ./build"},
        tool_call_id="call-1",
    )

    result = runtime.answer(gate["id"], True, by="agent", note="ок")
    assert result.changed is True

    records = audit.tail(10)
    actions = [row for row in records if row.get("kind") == "action"]
    asks = [row for row in records if row.get("decision") == "ask"]
    assert len(asks) == 1, "ask не дублируется ответом"
    assert [row["action"] for row in actions] == ["gate.approve"]
    assert actions[0]["actor"] == "agent"

    again = runtime.answer(gate["id"], False, by="agent")
    assert again.changed is False
    assert len(audit.tail(10)) == 2, "повторный ответ не пишет аудит"


def test_runtime_deny_records_gate_deny(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(gate_store, runtime_config(), audit=audit)
    gate = gate_store.create("turn-1", session_id, "run_command", "call-1")

    runtime.answer(gate, False, by="user")
    actions = [row for row in audit.tail(5) if row.get("kind") == "action"]
    assert [row["action"] for row in actions] == ["gate.deny"]


def test_runtime_cancel_records_action(gate_store, session_id, tmp_path):
    audit = AuditLog(tmp_path / "audit", enabled=True)
    runtime = GateRuntime(gate_store, runtime_config(), audit=audit)
    gate = gate_store.create("turn-1", session_id, "run_command", "call-1")

    assert runtime.cancel(gate, by="system").changed is True
    actions = [row for row in audit.tail(5) if row.get("kind") == "action"]
    assert [row["action"] for row in actions] == ["gate.cancel"]
    assert runtime.cancel(gate).changed is False


def test_runtime_emits_events_and_survives_broken_listener(
    gate_store, session_id, tmp_path
):
    events: list[tuple[str, dict]] = []
    runtime = GateRuntime(
        gate_store,
        runtime_config(),
        on_event=lambda event, payload: events.append((event, payload)),
        audit=AuditLog(tmp_path / "audit", enabled=True),
        policy=SecurityPolicy.from_config({}),
    )
    gate = runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "rm -rf ./build"},
        tool_call_id="call-1",
    )
    runtime.answer(gate["id"], True, by="user")
    assert [event for event, _ in events] == ["gate.pause", "gate.answer"]

    def boom(event, payload):
        raise RuntimeError("подписчик сломан")

    broken = GateRuntime(
        gate_store,
        runtime_config(),
        on_event=boom,
        audit=AuditLog(tmp_path / "audit2", enabled=True),
        policy=SecurityPolicy.from_config({}),
    )
    created = broken(
        turn_id="turn-2",
        session_id=session_id,
        tool_name="run_command",
        args={"command": "rm -rf ./build"},
        tool_call_id="call-2",
    )
    assert created is not None, "пауза записана несмотря на сбой подписчика"


def test_runtime_accepts_full_config():
    config = Config()
    config.gates = GatesConfig(enabled=True, tools=["run_command"])
    assert config.gates.enabled is True
    assert request(
        "run_command",
        {"command": "ls"},
        config,
        policy=SecurityPolicy.from_config({}),
    ).trigger == "config"


def test_gate_row_shape_matches_schema(gate_store, session_id):
    gate_id = make_gate(gate_store, session_id)
    columns = {
        row[1] for row in gate_store.store.connection().execute("PRAGMA table_info(gates)")
    }
    assert set(gate_store.get(gate_id)) <= columns
    # Значения сериализуемы: гейт уходит в журнал и handoff как JSON.
    json.dumps(gate_store.get(gate_id), ensure_ascii=False)


# --- маскировка структуры аргументов (G4) ---------------------------------


def test_request_masks_structured_arguments():
    """Значение api_key/token скрывается целиком, а не только по форме."""
    req = request(
        "write_file",
        {
            "path": "a.txt",
            "content": "x",
            "api_key": "sk-abcdefgh12345",
            "nested": {"password": "hunter2", "token": "plain-token"},
        },
        GatesConfig(enabled=True, tools=["write_file"]),
        policy=SecurityPolicy.from_config({}),
    )

    assert req is not None
    assert "sk-abcdefgh12345" not in req.subject
    assert "hunter2" not in req.subject
    assert "plain-token" not in req.subject
    assert "api_key" in req.subject
    assert req.subject.count("***") >= 3


def test_runtime_gate_subject_has_no_secret_values(gate_store, session_id, tmp_path):
    """Гейт, созданный рантаймом, и карточка handoff не содержат значения ключа."""
    from prokop.runs.export import to_handoff

    runtime = GateRuntime(
        gate_store,
        runtime_config(tools=["write_file"]),
        audit=AuditLog(tmp_path / "audit", enabled=True),
        policy=SecurityPolicy.from_config({}),
    )
    gate = runtime(
        turn_id="turn-1",
        session_id=session_id,
        tool_name="write_file",
        args={"path": "a.txt", "api_key": "sk-abcdefgh12345"},
        tool_call_id="call-1",
    )
    assert gate is not None
    assert "sk-abcdefgh12345" not in gate["subject"]
    assert "***" in gate["subject"]

    _, md_path = to_handoff(
        tmp_path,
        "run-1",
        run={"id": "run-1", "status": "paused"},
        gate=gate,
        command="prokop turns resume turn-1",
    )
    assert "sk-abcdefgh12345" not in md_path.read_text(encoding="utf-8")

