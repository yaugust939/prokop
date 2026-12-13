"""T8: durability гейтов и журнала — каждый шаг отдельным процессом.

Сценарий A6 проверяется через границу процесса: шаги ``pause``, ``pending``,
``show``, ``resume`` и экспорт запускаются подпроцессами
:mod:`tests.fakes.gate_child` с профилем из ``PROKOP_HOME``. Переживание
перезапуска — это пауза в ``state.db``, ответ на гейт из нового процесса,
однократное исполнение инструмента и неизменность журнала при повторе.

Что фиксируется отдельно:

- system-prompt на продолжении (тот же sha256 и ни одного лишнего
  user-сообщения) — продолжение не должно терять пролог;
- ``read_since`` не теряет и не дублирует события между процессами,
  включая недописанную хвостовую строку и параллельных писателей.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from prokop.runs.store import RunStore
from prokop.store.sessions import SessionStore

#: Каталог пакета (для ``PYTHONPATH`` дочернего процесса).
SRC = Path(__file__).resolve().parents[1]
#: Фейковый процесс CLI: настоящий ``prokop`` с подменённым транспортом.
CHILD = Path(__file__).resolve().parent / "fakes" / "gate_child.py"
#: Имя профиля в ``PROKOP_HOME``.
PROFILE = "durability"
#: Значение ключа модели: не должно попасть ни в один журнал.
API_KEY = "sk-durability-secret-0f8c"
#: Промпт хода (совпадает с ``gate_child.PROMPT``).
PROMPT = "подтверди запуск проверки"
#: Идентификатор вызова инструмента в сценарии.
TOOL_CALL_ID = "call-1"
#: Предел ожидания дочернего процесса.
TIMEOUT = 180


@dataclass
class DurabilityProfile:
    """Профиль на диске плюс окружение дочерних процессов."""

    env: dict[str, str]
    home: Path
    fixture: Path
    workspace: Path


def _config_text() -> str:
    return (
        "model:\n"
        "  provider: deepseek\n"
        "  model: deepseek-chat\n"
        "  api_key_env: DEEPSEEK_API_KEY\n"
        "toolsets:\n"
        "  enabled: [coding]\n"
        "learning:\n"
        "  enabled: false\n"
        "gates:\n"
        "  enabled: true\n"
        "  tools: [run_command]\n"
    )


def make_profile(tmp_path: Path) -> DurabilityProfile:
    """Профиль с гейтами на ``run_command`` и скриптом ответов модели."""
    home_root = tmp_path / "home"
    home = home_root / PROFILE
    home.mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fixture = tmp_path / "fixture"
    fixture.mkdir()

    (home / "config.yaml").write_text(_config_text(), encoding="utf-8")
    # Команда — безопасная argv-пара: политика её разрешает, пауза идёт по
    # gates.tools. Скрипт модели: вызов инструмента, затем финальный ответ.
    command = [sys.executable, "-c", "print(1)"]
    script = [
        {"tool_calls": [{"id": TOOL_CALL_ID, "name": "run_command", "arguments": {"command": command}}]},
        {"content": "Готово: команда выполнена"},
    ]
    (fixture / "script.json").write_text(json.dumps(script, ensure_ascii=False), encoding="utf-8")

    env = {
        **os.environ,
        "PROKOP_HOME": str(home_root),
        "PROKOP_PROFILE": PROFILE,
        "PROKOP_WORKSPACE": str(workspace),
        "PROKOP_TEST_FIXTURE": str(fixture),
        "DEEPSEEK_API_KEY": API_KEY,
        "PYTHONPATH": str(SRC),
        "PYTHONIOENCODING": "utf-8",
    }
    return DurabilityProfile(env=env, home=home, fixture=fixture, workspace=workspace)


@pytest.fixture()
def profile(tmp_path: Path) -> DurabilityProfile:
    return make_profile(tmp_path)


def run_child(profile: DurabilityProfile, *args: str) -> subprocess.CompletedProcess[str]:
    """Один шаг сценария — отдельный процесс CLI."""
    return subprocess.run(
        [sys.executable, str(CHILD), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=profile.env,
        cwd=str(profile.workspace),
        timeout=TIMEOUT,
    )


def spawn_child(profile: DurabilityProfile, *args: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(CHILD), *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=profile.env,
        cwd=str(profile.workspace),
    )


def payload(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """JSON-вывод команды (``--json``)."""
    assert result.stdout.strip(), f"пустой вывод, stderr: {result.stderr}"
    return json.loads(result.stdout)


def db_connect(profile: DurabilityProfile) -> sqlite3.Connection:
    conn = sqlite3.connect(str(profile.home / "state.db"))
    conn.row_factory = sqlite3.Row
    return conn


def db_row(profile: DurabilityProfile, query: str, params: tuple[Any, ...]) -> dict[str, Any]:
    conn = db_connect(profile)
    try:
        row = conn.execute(query, params).fetchone()
    finally:
        conn.close()
    assert row is not None, f"нет записи по запросу {query}"
    return dict(row)


def journal_events(profile: DurabilityProfile, run_id: str) -> list[dict[str, Any]]:
    path = profile.home / "runs" / f"{run_id}.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def security_rows(profile: DurabilityProfile) -> list[dict[str, Any]]:
    path = profile.home / "logs" / "security.jsonl"
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# --- A6: пауза переживает границу процесса ---------------------------------


def test_a6_pause_persists_and_resume_completes_once(profile):
    """Шаги 1-4: пауза в state.db, ответ из нового процесса, один прогон."""
    # 1. Процесс A: ход встаёт на гейт, код возврата 3.
    first = run_child(profile, "pause")
    assert first.returncode == 3, first.stderr
    paused = payload(first)
    assert paused["status"] == "paused"
    assert paused["command"] == f"prokop turns resume {paused['turn_id']}"
    turn_id, gate_id, run_id = paused["turn_id"], paused["gate_id"], paused["run_id"]

    # Состояние лежит в state.db, а не только в памяти процесса A.
    turn = db_row(profile, "SELECT * FROM turns WHERE id = ?", (turn_id,))
    assert turn["status"] == "paused"
    assert turn["gate_id"] == gate_id
    assert turn["run_id"] == run_id
    messages = json.loads(turn["messages"])
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert messages[-1]["tool_calls"][0]["id"] == TOOL_CALL_ID
    assert not [m for m in messages if m["role"] == "tool"], "до ответа инструмент не исполнялся"

    run = db_row(profile, "SELECT * FROM runs WHERE id = ?", (run_id,))
    assert run["status"] == "paused"
    gate = db_row(profile, "SELECT * FROM gates WHERE id = ?", (gate_id,))
    assert gate["status"] == "pending"
    assert gate["turn_id"] == turn_id
    assert "run_command" == gate["tool_name"]

    # 2. Процесс B: ровно один ожидающий гейт, ход на паузе.
    pending = payload(run_child(profile, "pending"))
    assert pending["count"] == 1
    assert [row["id"] for row in pending["gates"]] == [gate_id]

    shown = payload(run_child(profile, "show", turn_id))
    assert shown["turn"]["status"] == "paused"
    assert shown["pending_gates"] == [gate_id]

    # 3. Процесс C: одобрение и продолжение.
    resumed = run_child(profile, "resume", turn_id)
    assert resumed.returncode == 0, resumed.stderr
    done = payload(resumed)
    assert done["status"] == "completed"
    assert done["response"] == "Готово: команда выполнена"
    assert done["gate_id"] is None

    events = journal_events(profile, run_id)
    tool_results = [
        event
        for event in events
        if event["type"] == "tool.result" and event.get("tool_call_id") == TOOL_CALL_ID
    ]
    tool_calls = [
        event
        for event in events
        if event["type"] == "tool.call" and event.get("tool_call_id") == TOOL_CALL_ID
    ]
    assert len(tool_calls) == 1, "инструмент вызван ровно один раз"
    assert len(tool_results) == 1, "результат инструмента записан ровно один раз"

    turn = db_row(profile, "SELECT * FROM turns WHERE id = ?", (turn_id,))
    assert turn["status"] == "completed"
    assert turn["gate_id"] is None
    messages = json.loads(turn["messages"])
    tool_messages = [
        m for m in messages if m["role"] == "tool" and m["tool_call_id"] == TOOL_CALL_ID
    ]
    assert len(tool_messages) == 1, "исполнение однократно: одно tool-сообщение"
    executed = json.loads(tool_messages[0]["content"])
    assert executed["ok"] is True
    assert executed["output"].strip() == "1"
    assert db_row(profile, "SELECT * FROM runs WHERE id = ?", (run_id,))["status"] == "completed"
    assert db_row(profile, "SELECT * FROM gates WHERE id = ?", (gate_id,))["status"] == "approved"

    # 4. Повторный resume: ход уже закрыт, журнал не растёт.
    log_path = profile.home / "runs" / f"{run_id}.jsonl"
    size_before = log_path.stat().st_size
    events_before = len(events)
    again = run_child(profile, "resume", turn_id)
    assert again.returncode == 1, "повторное продолжение — не ошибка исполнения"
    assert "не на паузе" in again.stderr
    assert log_path.stat().st_size == size_before, "событий в log.jsonl не прибавилось"
    assert len(journal_events(profile, run_id)) == events_before
    assert db_row(profile, "SELECT * FROM turns WHERE id = ?", (turn_id,))["status"] == "completed"
    assert payload(run_child(profile, "show", turn_id))["pending_gates"] == []


# --- ответ на гейт отдельным процессом --------------------------------------


def test_gate_approved_in_one_process_resumes_in_another(profile):
    """Ответ на гейт и продолжение — разные процессы, ответ не дублируется."""
    paused = payload(run_child(profile, "pause"))
    gate_id = paused["gate_id"]

    answered = run_child(profile, "approve", gate_id)
    assert answered.returncode == 0, answered.stderr
    assert payload(answered) == {"gate_id": gate_id, "status": "approved", "changed": True}

    # Ответ на гейт сам ход не продолжает: он всё ещё на паузе.
    assert payload(run_child(profile, "show", paused["turn_id"]))["turn"]["status"] == "paused"

    resumed = payload(run_child(profile, "resume", paused["turn_id"]))
    assert resumed["status"] == "completed"
    assert resumed["response"] == "Готово: команда выполнена"

    actions = [row.get("action") for row in security_rows(profile) if row.get("kind") == "action"]
    assert actions == ["gate.pause", "gate.approve"], "второй approve не пишется"
    assert db_row(profile, "SELECT * FROM gates WHERE id = ?", (gate_id,))["status"] == "approved"

    turn = db_row(profile, "SELECT * FROM turns WHERE id = ?", (paused["turn_id"],))
    messages = json.loads(turn["messages"])
    assert len([m for m in messages if m["role"] == "tool"]) == 1


# --- приёмка боковых артефактов: аудит и экспорт ----------------------------


def test_audit_writes_one_pause_and_one_approve_without_duplicates(profile):
    """Шаг 5: одна запись о паузе, один ``gate.approve``, повторов нет."""
    paused = payload(run_child(profile, "pause"))
    assert run_child(profile, "resume", paused["turn_id"]).returncode == 0

    rows = security_rows(profile)
    actions = [row.get("action") for row in rows if row.get("kind") == "action"]
    assert actions == ["gate.pause", "gate.approve"]

    # Пресетная команда разрешена политикой (classify_command -> ALLOWED):
    # пауза идёт по gates.tools, поэтому о паузе пишется действие gate.pause,
    # а решения ask в журнале нет. Инвариант «одна запись о паузе» проверяем
    # по обоим видам триггера.
    asks = [row for row in rows if row.get("decision") == "ask"]
    ask_sync = [row for row in rows if row.get("source") == "gate:run_command"]
    pause_records = [
        row for row in rows if row.get("action") == "gate.pause" or row.get("decision") == "ask"
    ]
    assert len(pause_records) == 1, "ровно одна запись о паузе"
    assert asks == [] and ask_sync == []
    decisions = [row.get("decision") for row in rows if row.get("decision")]
    assert decisions == ["allow"], "исполнение одобренной команды разрешено политикой"

    audit_path = profile.home / "logs" / "security.jsonl"
    before = audit_path.read_bytes()
    again = run_child(profile, "resume", paused["turn_id"])
    assert again.returncode == 1
    assert audit_path.read_bytes() == before, "повторный ответ не пишет аудит"


def test_runs_export_journal_and_handoff_have_no_secrets(profile):
    """Шаг 6: экспорт обоих форматов, секретов в файлах нет."""
    paused = payload(run_child(profile, "pause"))
    assert run_child(profile, "resume", paused["turn_id"]).returncode == 0

    handoff = payload(run_child(profile, "export", paused["run_id"], "handoff"))
    journal = payload(run_child(profile, "export", paused["run_id"], "journal"))
    files = [Path(item) for item in [*handoff["paths"], *journal["paths"]]]
    assert len(files) == 3
    for path in files:
        assert path.exists() and path.stat().st_size > 0, f"нет файла экспорта: {path}"

    journal_path = Path(journal["paths"][0])
    assert journal_path.name == f"{paused['run_id']}.jsonl", "журнал назван по прогону"
    assert len(journal_path.read_text(encoding="utf-8").splitlines()) == journal["events"]
    assert journal["events"] >= 5

    inspected = [path.read_text(encoding="utf-8") for path in files]
    inspected.append((profile.home / "logs" / "security.jsonl").read_text(encoding="utf-8"))
    run_row = db_row(profile, "SELECT * FROM runs WHERE id = ?", (paused["run_id"],))
    inspected.append(Path(run_row["log_path"]).read_text(encoding="utf-8"))
    for text in inspected:
        assert API_KEY not in text, "ключ модели не попадает в артефакты"
        assert "DEEPSEEK_API_KEY" not in text, "имя переменной с ключом не раскрывается"


# --- system-prompt на продолжении ------------------------------------------


def test_resume_sends_system_prompt_without_duplicate_user(profile):
    """Продолжение уходит в модель с тем же system-промптом и без дубля user."""
    paused = payload(run_child(profile, "pause"))
    assert run_child(profile, "resume", paused["turn_id"]).returncode == 0

    requests = [
        json.loads(line)
        for line in (profile.fixture / "requests.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(requests) == 2, "по одному вызову модели на процесс"
    initial, resumed = requests
    initial_system = [m for m in initial["messages"] if m["role"] == "system"]
    assert len(initial_system) == 1, "обычный ход начинается с system-промпта"

    resumed_roles = [m["role"] for m in resumed["messages"]]
    resumed_system = [m for m in resumed["messages"] if m["role"] == "system"]
    assert resumed_system, (
        "продолжение ушло в модель без system-промпта; роли запроса: "
        f"{resumed_roles}"
    )
    assert resumed_roles[0] == "system"
    assert resumed_system[0]["content"] == initial_system[0]["content"], "промпт байт-в-байт"
    initial_hash = hashlib.sha256(initial_system[0]["content"].encode("utf-8")).hexdigest()
    resumed_hash = hashlib.sha256(resumed_system[0]["content"].encode("utf-8")).hexdigest()
    assert resumed_hash == initial_hash, "sha256 system-промпта совпадает с обычным ходом"

    users = [m for m in resumed["messages"] if m["role"] == "user"]
    assert len(users) == 1, "user-сообщение не дублируется на продолжении"
    assert users[0]["content"] == PROMPT
    tool_messages = [m for m in resumed["messages"] if m["role"] == "tool"]
    assert len(tool_messages) == 1
    assert tool_messages[0]["tool_call_id"] == TOOL_CALL_ID


# --- журнал: read_since между процессами ------------------------------------


def test_journal_read_since_is_lossless_between_processes(profile):
    """События из двух процессов читаются ровно один раз, без потерь."""
    paused = payload(run_child(profile, "pause"))
    run_id = paused["run_id"]
    store = SessionStore(profile.home)
    try:
        runs = RunStore(profile.home, store)
        first, offset = runs.read_since(run_id, 0)
        assert first
        assert [event["seq"] for event in first] == list(range(1, len(first) + 1))
        repeated, offset_again = runs.read_since(run_id, 0)
        assert offset_again == offset
        assert [event["seq"] for event in repeated] == [event["seq"] for event in first]
        assert runs.read_since(run_id, offset) == ([], offset)

        # Продолжение — другой процесс: хвост виден ровно с прежнего offset.
        assert run_child(profile, "resume", paused["turn_id"]).returncode == 0
        tail, new_offset = runs.read_since(run_id, offset)
        assert tail, "события продолжения не потеряны"
        assert tail[0]["seq"] == first[-1]["seq"] + 1
        assert new_offset > offset
        assert runs.read_since(run_id, new_offset) == ([], new_offset)

        total, end = runs.read_since(run_id, 0)
        run = runs.get(run_id)
        assert len(total) == int(run["events"]), "прочитано столько же, сколько записано"
        assert [event["seq"] for event in total] == list(range(1, len(total) + 1))
        assert [event["seq"] for event in first + tail] == [event["seq"] for event in total]
    finally:
        store.close()


def test_journal_read_since_waits_for_complete_line(profile):
    """Недописанная хвостовая строка не съедается и не теряется."""
    paused = payload(run_child(profile, "pause"))
    run_id = paused["run_id"]
    path = profile.home / "runs" / f"{run_id}.jsonl"
    store = SessionStore(profile.home)
    try:
        runs = RunStore(profile.home, store)
        events, offset = runs.read_since(run_id, 0)
        assert events

        with open(path, "ab") as handle:
            handle.write(b'{"seq": 999, "type": "probe"')
        partial, kept = runs.read_since(run_id, offset)
        assert partial == [], "недописанная строка не читается"
        assert kept == offset, "offset остаётся до начала хвоста"

        with open(path, "ab") as handle:
            handle.write(b', "ok": true}\n')
        done, after = runs.read_since(run_id, offset)
        assert [event["seq"] for event in done] == [999]
        assert after > offset
    finally:
        store.close()


def test_journal_parallel_writers_keep_seq_unique(profile):
    """Параллельные процессы не выдают одинаковый ``seq`` и не теряют строк."""
    paused = payload(run_child(profile, "pause"))
    run_id = paused["run_id"]
    per_process = 8
    store = SessionStore(profile.home)
    try:
        base, _ = RunStore(profile.home, store).read_since(run_id, 0)
    finally:
        store.close()

    processes = [spawn_child(profile, "append", run_id, str(per_process)) for _ in range(3)]
    outputs = [process.communicate(timeout=TIMEOUT) for process in processes]
    seqs: list[int] = []
    for process, (out, err) in zip(processes, outputs):
        assert process.returncode == 0, err
        seqs.extend(json.loads(out)["seqs"])

    expected = len(base) + 3 * per_process
    assert len(seqs) == len(set(seqs)) == 3 * per_process, "seq не повторяются"
    assert sorted(seqs) == list(range(len(base) + 1, expected + 1))
    events = journal_events(profile, run_id)
    assert len(events) == expected, "ни одна строка не потеряна"
    assert [event["seq"] for event in events] == list(range(1, expected + 1))