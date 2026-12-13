"""Тесты прогонов: журнал, курсор, состояние хода и экспорт."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from prokop.loop.messages import Message
from prokop.paths import (
    HANDOFF_DIR,
    JOURNAL_DIR,
    RUNS_DIR,
    resolve_handoff_path,
    resolve_journal_path,
    resolve_runs_path,
)
from prokop.runs import export, state
from prokop.runs.state import TurnState
from prokop.runs.store import RunError, RunStore, log_path_for
from prokop.store.sessions import SessionStore


@pytest.fixture()
def session_store(home):
    store = SessionStore(home)
    yield store
    store.close()


@pytest.fixture()
def run_store(home, session_store):
    return RunStore(home, session_store)


@pytest.fixture()
def run_id(run_store, session_store):
    session_id = session_store.create_session(source="test")
    return run_store.start("turn-1", session_id)


def lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


# --- пути ------------------------------------------------------------------


def test_paths_resolve_runs_journal_handoff(home):
    """Каталоги прогонов/журнала/handoff — подкаталоги профиля."""
    assert RUNS_DIR == "runs" and JOURNAL_DIR == "journal" and HANDOFF_DIR == "handoff"
    profile_home = home / "test"
    assert resolve_runs_path() == profile_home / RUNS_DIR
    assert resolve_journal_path() == profile_home / JOURNAL_DIR
    assert resolve_handoff_path() == profile_home / HANDOFF_DIR
    assert log_path_for(home, "abc") == home / RUNS_DIR / "abc.jsonl"


# --- прогон ----------------------------------------------------------------


def test_start_creates_run_and_log(run_store, run_id, home):
    run = run_store.get(run_id)
    assert run["status"] == "running"
    assert run["turn_id"] == "turn-1"
    assert (run["cursor"], run["events"]) == (0, 0)
    assert Path(run["log_path"]).exists()
    assert run_store.log_path(run_id) == Path(run["log_path"])
    assert run_store.get("нет-такого") is None


def test_append_assigns_seq_and_masks(run_store, run_id):
    assert run_store.append(run_id, "tool.call", command="curl --token abc123") == 1
    assert (
        run_store.append(
            run_id,
            "tool.result",
            output="Authorization: Bearer eyJhbGciOi",
            api_key="sk-1234567890",
        )
        == 2
    )

    raw = Path(run_store.get(run_id)["log_path"]).read_text(encoding="utf-8")
    assert "abc123" not in raw
    assert "eyJhbGciOi" not in raw
    assert "sk-1234567890" not in raw
    assert "***" in raw

    run = run_store.get(run_id)
    assert run["events"] == 2
    events, _ = run_store.read_since(run_id, 0)
    assert [event["seq"] for event in events] == [1, 2]
    assert [event["type"] for event in events] == ["tool.call", "tool.result"]
    assert all(event["ts"] for event in events)


def test_append_unknown_run_raises(run_store):
    with pytest.raises(RunError):
        run_store.append("нет-такого", "event")


def test_read_since_is_incremental(run_store, run_id):
    for index in range(3):
        run_store.append(run_id, "step", index=index)

    events, offset = run_store.read_since(run_id, 0)
    assert len(events) == 3
    assert offset > 0

    again, same_offset = run_store.read_since(run_id, offset)
    assert again == []
    assert same_offset == offset, "второй раз — тот же offset"

    run_store.append(run_id, "step", index=3)
    fresh, new_offset = run_store.read_since(run_id, offset)
    assert [event["seq"] for event in fresh] == [4]
    assert new_offset > offset


def test_read_since_does_not_consume_partial_tail(run_store, run_id):
    run_store.append(run_id, "step", index=0)
    path = Path(run_store.get(run_id)["log_path"])
    _, offset = run_store.read_since(run_id, 0)

    with open(path, "ab") as handle:
        handle.write(b'{"seq": 2, "ty')

    events, same_offset = run_store.read_since(run_id, offset)
    assert events == []
    assert same_offset == offset, "неполная строка не съедается"

    with open(path, "ab") as handle:
        handle.write(b'pe": "manual"}\n')

    completed, new_offset = run_store.read_since(run_id, offset)
    assert [event["type"] for event in completed] == ["manual"]
    assert new_offset > offset


def test_set_cursor_and_finish(run_store, run_id):
    assert run_store.set_cursor(run_id, 42) is True
    assert run_store.get(run_id)["cursor"] == 42
    assert run_store.set_cursor("нет-такого", 1) is False

    assert run_store.finish(run_id, "completed") is True
    assert run_store.get(run_id)["status"] == "completed"
    assert run_store.finish("нет-такого") is False
    with pytest.raises(RunError):
        run_store.finish(run_id, "неизвестно")


def test_list_runs(run_store, session_store):
    first = run_store.start("turn-1", None)
    second = run_store.start("turn-2", None)
    run_store.finish(first, "completed")

    assert {run["id"] for run in run_store.list(limit=10)} == {first, second}
    assert [run["id"] for run in run_store.list(status="completed")] == [first]
    assert len(run_store.list(limit=1)) == 1


# --- состояние хода --------------------------------------------------------


def sample_messages() -> list[Message]:
    return [
        Message(role="user", content="сделай отчёт"),
        Message(
            role="assistant",
            content=None,
            tool_calls=[{"id": "call-1", "name": "run_command", "arguments": "{}"}],
            reasoning="нужен терминал",
        ),
        Message(role="tool", content="готово", tool_name="run_command", tool_call_id="call-1"),
    ]


def test_turn_state_save_and_load(session_store):
    turn = TurnState.new(
        "turn-1",
        session_id="sess-1",
        run_id="run-1",
        messages=sample_messages(),
    )
    state.save(session_store, turn)
    created_at = turn.created_at
    assert created_at

    loaded = state.load(session_store, "turn-1")
    assert loaded is not None
    assert loaded.status == "running"
    assert loaded.session_id == "sess-1"
    assert loaded.run_id == "run-1"
    assert [message.role for message in loaded.messages] == ["user", "assistant", "tool"]
    assert loaded.messages[1].tool_calls == [
        {"id": "call-1", "name": "run_command", "arguments": "{}"}
    ]
    assert loaded.messages[1].reasoning == "нужен терминал"
    assert loaded.messages[2].tool_call_id == "call-1"
    assert loaded.created_at == created_at

    # Повторное сохранение обновляет ход, но не переписывает created_at.
    loaded.state = {"plan": ["a"]}
    state.save(session_store, loaded)
    again = state.load(session_store, "turn-1")
    assert again.created_at == created_at
    assert again.state == {"plan": ["a"]}
    assert state.load(session_store, "нет-такого") is None


def test_claim_is_conditional(session_store):
    state.save(session_store, TurnState.new("turn-1", session_id="sess-1"))

    assert state.claim(
        session_store, "turn-1", "running", "paused", gate_id="gate-1"
    ) is True
    paused = state.load(session_store, "turn-1")
    assert paused.status == "paused"
    assert paused.gate_id == "gate-1"
    assert paused.ended_at is None

    # Повторный переход из running уже невозможен.
    assert state.claim(session_store, "turn-1", "running", "completed") is False

    assert state.claim(
        session_store, "turn-1", "paused", "completed", end_reason="готово"
    ) is True
    done = state.load(session_store, "turn-1")
    assert done.status == "completed"
    assert done.end_reason == "готово"
    assert done.ended_at, "терминальный статус закрывает ход"

    assert state.claim(session_store, "нет-такого", "running", "completed") is False


def test_claim_rejects_unknown_status_and_fields(session_store):
    with pytest.raises(ValueError):
        state.claim(session_store, "turn-1", "running", "queued")
    with pytest.raises(ValueError):
        state.claim(session_store, "turn-1", "queued", "running")
    with pytest.raises(TypeError):
        state.claim(session_store, "turn-1", "running", "paused", messages=[])


def test_message_roundtrip_ignores_garbage():
    assert state.load_messages(None) == []
    assert state.load_messages("") == []
    assert state.load_messages("не json") == []
    assert state.load_messages('[1, {"x": 2}, {"role": ""}]') == []

    message = Message(role="user", content="привет")
    assert state.message_from_dict(state.message_to_dict(message)) == message
    assert state.message_from_dict(None) is None
    assert state.message_from_dict({"role": 42}) is None


# --- экспорт ---------------------------------------------------------------


def events_fixture() -> list[dict]:
    return [
        {"seq": 1, "ts": "2026-01-01T00:00:00+00:00", "type": "turn.start"},
        {
            "seq": 2,
            "ts": "2026-01-01T00:00:01+00:00",
            "type": "tool.call",
            "tool_name": "run_command",
            "command": "deploy --token abc123",
        },
    ]


def test_to_journal_is_deterministic(home):
    first = export.to_journal(home, "run-1", events_fixture())
    digest_one = hashlib.sha256(first.read_bytes()).hexdigest()

    second = export.to_journal(home, "run-1", events_fixture())
    digest_two = hashlib.sha256(second.read_bytes()).hexdigest()

    assert first == second
    assert digest_one == digest_two, "два экспорта дают одинаковый sha256"
    assert len(lines(first)) == 2
    assert export.journal_path(home, "run-1") == first


def test_to_journal_masks_secrets(home):
    path = export.to_journal(
        home,
        "run-2",
        [
            {
                "seq": 1,
                "type": "tool.result",
                "output": "sk-abcdefgh12345 Bearer eyJhbGciOi",
                "token": "plain-secret-value",
            }
        ],
    )
    text = path.read_text(encoding="utf-8")
    assert "sk-abcdefgh12345" not in text
    assert "eyJhbGciOi" not in text
    assert "plain-secret-value" not in text
    assert "***" in text
    # Перезапись, а не дозапись: повторный экспорт с другим набором короче.
    export.to_journal(home, "run-2", [{"seq": 1, "type": "only"}])
    assert len(lines(path)) == 1


def test_to_handoff_writes_json_and_md(home):
    run = {
        "id": "run-3",
        "turn_id": "turn-3",
        "session_id": "sess-3",
        "status": "paused",
        "cursor": 10,
        "events": 5,
        "log_path": "logs/run-3.jsonl",
        "updated_at": "2026-01-01T00:00:02+00:00",
    }
    gate = {
        "id": "gate-1",
        "label": "Подтвердить run_command",
        "trigger": "policy",
        "reason": "опасная команда",
        "subject": "rm -rf ./build",
        "status": "pending",
    }
    json_path, md_path = export.to_handoff(
        home,
        "run-3",
        run=run,
        state={"id": "turn-3", "status": "paused", "gate_id": "gate-1"},
        gate=gate,
        events=events_fixture(),
        command="prokop run resume run-3",
    )

    assert json_path.exists() and md_path.exists()
    assert json_path == home / HANDOFF_DIR / "run-3.json"
    assert md_path == home / HANDOFF_DIR / "run-3.md"

    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["run_id"] == "run-3"
    assert payload["status"] == "paused"
    assert payload["pending_gate"]["id"] == "gate-1"
    assert payload["turn"]["gate_id"] == "gate-1"
    assert payload["command"] == "prokop run resume run-3"
    assert [event["seq"] for event in payload["events"]] == [1, 2]

    text = md_path.read_text(encoding="utf-8")
    assert "run-3" in text
    assert "paused" in text
    assert "Подтвердить run_command" in text
    assert "prokop run resume run-3" in text
    assert "abc123" not in text, "секрет из события не попадает в карточку"


def test_to_handoff_limits_events_and_masks_hidden_values(home):
    json_path, md_path = export.to_handoff(
        home,
        "run-4",
        run={"id": "run-4", "status": "paused"},
        gate={"id": "gate-2", "subject": "curl --token abc123", "label": "Bearer eyJhbGciOi"},
        events=events_fixture(),
        limit=1,
        command="prokop run resume run-4",
    )
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert [event["seq"] for event in payload["events"]] == [2]
    assert "eyJhbGciOi" not in json_path.read_text(encoding="utf-8")
    assert "abc123" not in json_path.read_text(encoding="utf-8")
    assert "eyJhbGciOi" not in md_path.read_text(encoding="utf-8")


def test_handoff_without_gate_and_events(home):
    json_path, md_path = export.to_handoff(
        home, "run-5", run={"id": "run-5", "status": "completed"}
    )
    payload = json.loads(json_path.read_text(encoding="utf-8"))
    assert payload["pending_gate"] is None
    assert payload["events"] == []
    assert "Ожиданий нет" in md_path.read_text(encoding="utf-8")


# --- терминальный статус хода (G4) ----------------------------------------


def test_claim_sets_ended_at_and_save_does_not_wipe_it(session_store):
    """Финал через claim проставляет ended_at; save не затирает его NULL-ом."""
    state.save(session_store, TurnState.new("turn-1", session_id="sess-1"))

    assert state.claim(session_store, "turn-1", "running", "completed") is True
    finished = state.load(session_store, "turn-1")
    assert finished.status == "completed"
    assert finished.ended_at, "терминальный статус закрывает ход"

    # Повторное сохранение объекта без ended_at (как после load+save) его не теряет.
    fresh = TurnState.new("turn-1", session_id="sess-1")
    fresh.status = "completed"
    state.save(session_store, fresh)
    again = state.load(session_store, "turn-1")
    assert again.ended_at == finished.ended_at

    # Явный ended_at и причина по-прежнему записываются.
    labelled = TurnState.new("turn-1")
    labelled.status = "failed"
    labelled.ended_at = "2026-01-01T00:00:00+00:00"
    labelled.end_reason = "ошибка модели"
    state.save(session_store, labelled)
    final = state.load(session_store, "turn-1")
    assert final.ended_at == "2026-01-01T00:00:00+00:00"
    assert final.end_reason == "ошибка модели"

