"""Тесты хранилища и журнала Task Engine (TE-02).

Без сети и без вызова модели: реестр ``tasks.json``, файлы ``prompts/``,
``results/``, ``journal/<id>.jsonl``, блокировка, конкурентный claim, карантин
битого реестра, переходы и маскирование секретов.
"""

from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from prokop.lockfile import FileLock, LockError
from prokop.tasks.journal import TaskJournal, journal_path
from prokop.tasks.model import TaskError
from prokop.tasks.store import RegistryState, TaskStore, TaskStoreError


# --- помощники -------------------------------------------------------------


def make_store(tmp_path: Path, **kwargs) -> TaskStore:
    return TaskStore(root=tmp_path / "tasks", **kwargs)


def registry_text(store: TaskStore) -> str:
    return store.registry_path.read_text(encoding="utf-8")


def journal_text(store: TaskStore, task_id: str) -> str:
    return store.journal_path(task_id).read_text(encoding="utf-8")


# --- каталог, формат реестра, атомарность ---------------------------------


def test_store_uses_profile_tasks_path(home):
    store = TaskStore(profile="test")
    assert store.root.resolve() == (home / "test" / "tasks").resolve()
    assert store.registry_path.name == "tasks.json"
    assert store.lock_path.name == "tasks.lock"
    # чтение пустого профиля не создаёт каталог
    assert store.list() == []
    assert store.get("missing") is None
    assert not store.root.exists()


def test_empty_store_and_registry_format(tmp_path):
    store = make_store(tmp_path)
    task = store.add("t1", "Первая задача", "сделай отчёт", now="2026-12-15T10:00:00+00:00")
    assert task.status == "planned"
    assert task.prompt_hash != ""
    data = json.loads(registry_text(store))
    assert data["version"] == 1
    assert isinstance(data["seq"], int) and data["seq"] >= 1
    assert isinstance(data["tasks"], list) and len(data["tasks"]) == 1
    assert data["tasks"][0]["task_id"] == "t1"
    assert data["tasks"][0]["created_at"] == "2026-12-15T10:00:00+00:00"
    assert task.created_at == "2026-12-15T10:00:00+00:00"
    assert task.updated_at == "2026-12-15T10:00:00+00:00"


def test_atomic_write_leaves_no_tmp_files(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "A", "goal")
    store.claim("t1")
    store.complete("t1", result="готово")
    leftovers = [p.name for p in store.root.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    # реестр читается как валидный JSON
    assert json.loads(registry_text(store))["tasks"][0]["status"] == "completed"


def test_add_with_needs_goes_created_without_needs_planned(tmp_path):
    store = make_store(tmp_path)
    base = store.add("base", "База")
    child = store.add("child", "Ребёнок", needs=["base"])
    assert base.status == "planned"
    assert child.status == "created"
    assert child.needs == ["base"]


# --- копии, list, сортировка ----------------------------------------------


def test_returns_copies_not_internal_state(tmp_path):
    store = make_store(tmp_path)
    added = store.add("t1", "A")
    added.status = "completed"
    added.needs.append("ghost")
    assert store.get("t1").status == "planned"
    assert store.get("t1").needs == []
    listed = store.list()
    listed[0].status = "failed"
    assert store.get("t1").status == "planned"


def test_list_sorts_by_priority_desc_then_add_order(tmp_path):
    store = make_store(tmp_path)
    store.add("p0", "ноль", priority=0)
    store.add("p5a", "пять-1", priority=5)
    store.add("p1", "один", priority=1)
    store.add("p5b", "пять-2", priority=5)
    ids = [task.task_id for task in store.list()]
    assert ids == ["p5a", "p5b", "p1", "p0"]
    assert [t.task_id for t in store.list(limit=2)] == ["p5a", "p5b"]
    assert [t.task_id for t in store.list(status="planned")] == ids
    assert store.list(status="running") == []
    with pytest.raises(TaskError):
        store.list(status="bogus")
    with pytest.raises(TaskError):
        store.list(limit=-1)


# --- блокировка и конкурентность ------------------------------------------


def test_lock_busy_rejects_operation(tmp_path):
    store = make_store(tmp_path, lock_timeout=0.05)
    store.add("t1", "A")
    before = registry_text(store)
    with FileLock(store.lock_path, timeout=1.0):
        with pytest.raises(LockError):
            store.add("t2", "B")
        with pytest.raises(LockError):
            store.claim("t1")
    # реестр не изменился, пока блокировка была занята
    assert registry_text(store) == before
    assert store.get("t2") is None


def test_parallel_adds_are_serialized(tmp_path):
    root = tmp_path / "tasks"

    def worker(index: int) -> None:
        store = TaskStore(root=root)
        for n in range(5):
            store.add(f"w{index}-{n}", f"Задача {index}-{n}")

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(worker, range(4)))

    store = TaskStore(root=root)
    tasks = store.list()
    assert len(tasks) == 20
    data = json.loads(registry_text(store))
    assert data["seq"] == 20  # одно событие task_added на задачу, seq без дублей
    seqs = [event["seq"] for event in store.journal.read("w0-0")]
    assert seqs == [s for s in seqs if isinstance(s, int)] and len(seqs) == 1


def test_concurrent_claim_only_one_wins(tmp_path):
    root = tmp_path / "tasks"
    setup = TaskStore(root=root)
    setup.add("t1", "Одна задача")

    def worker(_: int):
        store = TaskStore(root=root)
        try:
            return store.claim("t1", lease_until="2099-01-01T00:00:00+00:00")
        except TaskError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    task = setup.get("t1")
    assert task.status == "running"
    assert task.attempts == 1
    assert task.pid == winners[0].pid
    data = json.loads(registry_text(setup))
    running = [t for t in data["tasks"] if t["status"] == "running"]
    assert len(running) == 1


# --- карантин битого реестра ----------------------------------------------


def test_broken_json_is_quarantined_and_write_rejected(tmp_path):
    store = make_store(tmp_path)
    root = store.root
    root.mkdir(parents=True)
    store.registry_path.write_text("{это не json", encoding="utf-8")

    with pytest.raises(TaskStoreError) as excinfo:
        store.add("t1", "Новая")
    assert "карантин" in str(excinfo.value)
    broken = list(root.glob("tasks.json.broken-*"))
    assert len(broken) == 1
    assert broken[0].read_text(encoding="utf-8") == "{это не json"
    assert not store.registry_path.exists()
    assert store.get("t1") is None


def test_broken_schema_is_quarantined(tmp_path):
    store = make_store(tmp_path)
    store.root.mkdir(parents=True)
    store.registry_path.write_text(
        json.dumps({"version": 99, "seq": 0, "tasks": []}), encoding="utf-8"
    )
    with pytest.raises(TaskStoreError):
        store.list()
    assert len(list(store.root.glob("tasks.json.broken-*"))) == 1


def test_broken_cycle_is_quarantined(tmp_path):
    store = make_store(tmp_path)
    store.root.mkdir(parents=True)
    data = {
        "version": 1,
        "seq": 2,
        "tasks": [
            {"task_id": "a", "title": "A", "needs": ["b"]},
            {"task_id": "b", "title": "B", "needs": ["a"]},
        ],
    }
    store.registry_path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(TaskStoreError):
        store.list()
    assert len(list(store.root.glob("tasks.json.broken-*"))) == 1


def test_broken_non_strict_continues_with_empty_registry(tmp_path):
    store = make_store(tmp_path, strict=False)
    store.root.mkdir(parents=True)
    store.registry_path.write_text("битый", encoding="utf-8")
    task = store.add("t1", "После карантина")
    assert task.status == "planned"
    assert len(list(store.root.glob("tasks.json.broken-*"))) == 1
    assert store.get("t1").title == "После карантина"


# --- зависимости и лимит ---------------------------------------------------


@pytest.mark.parametrize(
    "needs",
    [["ghost"], ["self"], "base"],
)
def test_add_rejects_bad_dependencies_without_touching_registry(tmp_path, needs):
    store = make_store(tmp_path)
    store.add("base", "База")
    before = registry_text(store)
    with pytest.raises(TaskError):
        if needs == ["self"]:
            store.add("self", "Сам", needs=["self"])
        else:
            store.add("t1", "Новая", needs=needs)
    assert registry_text(store) == before
    assert store.get("t1") is None


def test_max_tasks_limit(tmp_path):
    store = make_store(tmp_path, max_tasks=2)
    store.add("a", "A")
    store.add("b", "B")
    before = registry_text(store)
    with pytest.raises(TaskError) as excinfo:
        store.add("c", "C")
    assert "max_tasks" in str(excinfo.value)
    assert registry_text(store) == before


def test_duplicate_id_rejected(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    with pytest.raises(TaskError):
        store.add("a", "Снова")
    assert len(store.list()) == 1


# --- переходы --------------------------------------------------------------


def test_dependencies_promotion_in_same_transaction(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.add("b", "B", needs=["a"])
    store.add("c", "C", needs=["b"])
    assert store.promote_ready() == []
    assert store.get("b").status == "created"
    with pytest.raises(TaskError):
        store.claim("b")

    store.claim("a", lease_until="2099-01-01T00:00:00+00:00")
    done = store.complete("a", result="результат A")
    assert done.status == "completed"
    # b продвинулась в той же транзакции, что и complete
    assert store.get("b").status == "planned"
    assert store.get("c").status == "created"
    events = store.journal.read("b")
    assert events[-1]["type"] == "planned"
    assert events[-1]["from_status"] == "created"
    assert events[-1]["to_status"] == "planned"

    store.claim("b")
    store.complete("b")
    assert store.get("c").status == "planned"


def test_promote_ready_public(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.add("b", "B", needs=["a"])
    store.claim("a")
    store.complete("a")
    store.add("d", "D", needs=["a"])
    # d добавлена уже после complete(a): статус created, публичный promote её двигает
    assert store.get("d").status == "created"
    assert store.promote_ready() == ["d"]
    assert store.get("d").status == "planned"
    assert store.promote_ready() == []


def test_running_to_completed_with_fields(tmp_path):
    store = make_store(tmp_path)
    task = store.add("t1", "A", goal="цель")
    claimed = store.claim(
        "t1",
        pid=4242,
        lease_until="2099-01-01T00:00:00+00:00",
        now="2026-12-15T12:00:00+00:00",
    )
    assert claimed.status == "running"
    assert claimed.attempts == 1
    assert claimed.pid == 4242
    assert claimed.started_at == "2026-12-15T12:00:00+00:00"
    done = store.complete(
        "t1",
        result="итог хода",
        session_id="s1",
        turn_id="u1",
        run_id="r1",
        tokens_in=10,
        tokens_out=20,
        cost=0.5,
        api_calls=2,
        note="ок",
        now="2026-12-15T12:01:00+00:00",
    )
    assert done.status == "completed"
    assert done.finished_at == "2026-12-15T12:01:00+00:00"
    assert (done.session_id, done.turn_id, done.run_id) == ("s1", "u1", "r1")
    assert (done.tokens_in, done.tokens_out, done.cost, done.api_calls) == (10, 20, 0.5, 2)
    assert done.pid is None and done.lease_until is None
    assert done.result_path == str(store.result_path("t1"))
    assert store.result_text("t1") == "итог хода"
    assert Path(done.result_path).read_text(encoding="utf-8") == "итог хода"
    # завершённую нельзя ни запустить, ни завершить ещё раз
    with pytest.raises(TaskError):
        store.claim("t1")
    with pytest.raises(TaskError):
        store.complete("t1")


def test_review_accept_and_reject(tmp_path):
    store = make_store(tmp_path)
    store.add("r1", "На проверку", review=True)
    store.add("dep", "Зависимая", needs=["r1"])
    store.claim("r1")
    task = store.complete("r1", result="черновик")
    assert task.status == "review"
    assert store.get("dep").status == "created"
    with pytest.raises(TaskError):
        store.claim("r1")
    accepted = store.accept("r1", note="принято")
    assert accepted.status == "completed"
    assert store.get("dep").status == "planned"
    assert accepted.note == "принято"

    store.add("r2", "Отклонить", review=True)
    store.claim("r2")
    store.complete("r2", result="плохо")
    rejected = store.reject("r2", error="не соответствует", note="вернуть")
    assert rejected.status == "failed"
    assert rejected.error == "не соответствует"
    with pytest.raises(TaskError):
        store.accept("r2")


def test_fail_and_retry_limits(tmp_path):
    store = make_store(tmp_path)
    store.add("f1", "Провал", max_attempts=2)
    store.claim("f1")
    failed = store.fail("f1", error="сбой", tokens_in=3)
    assert failed.status == "failed"
    assert failed.error == "сбой"
    assert failed.tokens_in == 3
    assert failed.finished_at is not None
    with pytest.raises(TaskError):
        store.resume_to_running("f1")

    retried = store.retry("f1")
    assert retried.status == "planned"
    assert retried.error is None
    assert retried.attempts == 1  # attempts не сбрасывается
    store.claim("f1")
    assert store.get("f1").attempts == 2
    store.fail("f1")
    with pytest.raises(TaskError):
        store.retry("f1")  # попытки исчерпаны (2/2)


def test_retry_waits_for_dependencies(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.add("b", "B", needs=["a"], max_attempts=2)
    # b в created, но принудительно переведём сценарий: a complete → b planned
    store.claim("a")
    store.complete("a")
    assert store.get("b").status == "planned"
    store.claim("b")
    store.fail("b")
    # новая зависимость: не готова → retry отказ
    store.add("x", "X")
    store.add("y", "Y", needs=["x"], max_attempts=2)
    data = json.loads(registry_text(store))
    for item in data["tasks"]:
        if item["task_id"] == "y":
            item["status"] = "failed"
    store.registry_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(TaskError):
        store.retry("y")
    # после выполнения x retry разрешён
    store.claim("x")
    store.complete("x")
    # y остался failed (complete не трогает failed), но now retry проходит
    assert store.get("y").status == "failed"
    assert store.retry("y").status == "planned"


def test_waiting_and_resume(tmp_path):
    store = make_store(tmp_path)
    store.add("w1", "С гейтом")
    store.claim("w1", lease_until="2099-01-01T00:00:00+00:00")
    waiting = store.mark_waiting(
        "w1", gate_id="g1", turn_id="u1", session_id="s1", run_id="r1"
    )
    assert waiting.status == "waiting"
    assert (waiting.gate_id, waiting.turn_id, waiting.session_id, waiting.run_id) == (
        "g1",
        "u1",
        "s1",
        "r1",
    )
    assert waiting.pid is None and waiting.lease_until is None
    with pytest.raises(TaskError):
        store.claim("w1")
    with pytest.raises(TaskError):
        store.complete("w1")

    resumed = store.resume_to_running(
        "w1", pid=777, lease_until="2099-01-01T00:00:00+00:00"
    )
    assert resumed.status == "running"
    assert resumed.attempts == 1  # продолжение того же захода
    assert resumed.pid == 777
    done = store.complete("w1")
    assert done.status == "completed"


def test_pause_and_resume_paused(tmp_path):
    store = make_store(tmp_path)
    store.add("p1", "Пауза")
    paused = store.pause("p1", note="подождать")
    assert paused.status == "paused"
    assert paused.note == "подождать"
    assert store.resume_paused("p1").status == "planned"


def test_pause_only_from_created_or_planned(tmp_path):
    store = make_store(tmp_path)
    store.add("p1", "A")
    store.claim("p1")
    with pytest.raises(TaskError):
        store.pause("p1")
    store.complete("p1")
    with pytest.raises(TaskError):
        store.pause("p1")


def test_paused_with_unmet_needs_resumes_to_created(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.add("b", "B", needs=["a"])
    store.pause("b")
    assert store.resume_paused("b").status == "created"


def test_paused_with_met_needs_resumes_to_planned(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.claim("a")
    store.complete("a")
    store.add("b", "B", needs=["a"])
    assert store.get("b").status == "created"
    store.promote_ready()
    assert store.get("b").status == "planned"
    store.pause("b")
    assert store.resume_paused("b").status == "planned"


def test_cancel_allowed_and_forbidden(tmp_path):
    store = make_store(tmp_path)
    for tid, needs in (("c1", []), ("c2", []), ("c3", []), ("c4", []), ("c5", []), ("c6", [])):
        store.add(tid, tid, needs=needs)
    # created → cancelled
    store.add("dep", "D")
    store.add("child", "C", needs=["dep"])
    assert store.cancel("child").status == "cancelled"
    # planned → cancelled
    assert store.cancel("c1").status == "cancelled"
    # paused → cancelled
    store.pause("c2")
    assert store.cancel("c2").status == "cancelled"
    # review → cancelled
    store.add("r", "R", review=True)
    store.claim("r")
    store.complete("r")
    assert store.cancel("r").status == "cancelled"
    # running → нельзя
    store.claim("c3")
    with pytest.raises(TaskError):
        store.cancel("c3")
    # waiting → нельзя
    store.mark_waiting("c3")
    with pytest.raises(TaskError):
        store.cancel("c3")
    # завершённая → нельзя
    with pytest.raises(TaskError):
        store.cancel("c1")
    # complete по отменённой → нельзя
    with pytest.raises(TaskError):
        store.complete("r")


def test_invalid_transitions_raise(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "A")
    with pytest.raises(TaskError):
        store.complete("t1")  # planned → completed
    with pytest.raises(TaskError):
        store.fail("t1")
    with pytest.raises(TaskError):
        store.mark_waiting("t1")
    with pytest.raises(TaskError):
        store.accept("t1")
    with pytest.raises(TaskError):
        store.reject("t1")
    with pytest.raises(TaskError):
        store.resume_to_running("t1")
    with pytest.raises(TaskError):
        store.resume_paused("t1")
    with pytest.raises(TaskError):
        store.retry("t1")
    with pytest.raises(TaskError):
        store.claim("missing")
    with pytest.raises(TaskError):
        store.get("../bad")


# --- журнал, seq, goal/result, секреты -------------------------------------


def test_journal_fields_and_seq_grows(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "A", goal="цель")
    store.claim("t1")
    store.complete("t1", result="ответ")
    events = store.journal.read("t1")
    types = [event["type"] for event in events]
    assert types == ["task_added", "claimed", "completed"]
    seqs = [event["seq"] for event in events]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs) == 3
    assert seqs == [1, 2, 3]
    for event in events:
        assert set(["seq", "ts", "type", "task_id", "from_status", "to_status"]).issubset(event)
        assert event["task_id"] == "t1"
    assert events[0]["from_status"] is None and events[0]["to_status"] == "planned"
    assert events[1]["from_status"] == "planned" and events[1]["to_status"] == "running"
    assert events[2]["from_status"] == "running" and events[2]["to_status"] == "completed"
    data = json.loads(registry_text(store))
    assert data["seq"] == 3
    # сырой JSONL: по одной валидной JSON-строке на событие
    lines = journal_text(store, "t1").strip().splitlines()
    assert len(lines) == 3
    for line in lines:
        assert isinstance(json.loads(line), dict)


def test_journal_seq_global_across_tasks(tmp_path):
    store = make_store(tmp_path)
    store.add("a", "A")
    store.add("b", "B")
    store.claim("a")
    events_a = store.journal.read("a")
    events_b = store.journal.read("b")
    all_seqs = sorted(e["seq"] for e in events_a + events_b)
    assert all_seqs == [1, 2, 3]
    assert store.journal.path("b") == journal_path(store.root, "b")


def test_goal_in_prompt_file_result_in_results(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "Заголовок", "Текст цели полностью")
    assert store.prompt_text("t1") == "Текст цели полностью"
    assert store.prompt_path("t1").read_text(encoding="utf-8") == "Текст цели полностью"
    store.claim("t1")
    store.complete("t1", result="Текст результата")
    assert store.result_text("t1") == "Текст результата"
    assert store.result_path("t1").parent.name == "results"


def test_secrets_canary_not_in_registry_or_journal(tmp_path, caplog):
    store = make_store(tmp_path)
    canary = "sk-canary-TE02-SECRET-ABCDEF123456"
    store.add(
        "t1",
        "Задача с секретом",
        f"сделай с ключом {canary}",
        note=canary,
        max_attempts=2,
    )
    store.claim("t1")
    failed = store.fail(
        "t1", error=f"упало: Authorization: Bearer {canary}", note=canary
    )
    assert failed.error is not None and canary not in failed.error
    assert "***" in failed.error
    store.retry("t1")
    store.claim("t1")
    store.complete("t1", result="готово", note=f"sk-{canary}")

    registry = registry_text(store)
    assert canary not in registry
    assert "sk-canary" not in registry
    assert '"goal"' not in registry
    journal = journal_text(store, "t1")
    assert canary not in journal
    assert "sk-canary" not in journal
    task = store.get("t1")
    assert task is not None
    assert task.note is not None and canary not in task.note
    assert "***" in task.note
    # сырой goal лежит только в prompts/<id>.txt
    assert store.prompt_text("t1") == f"сделай с ключом {canary}"
    for record in caplog.records:
        assert canary not in record.getMessage()


def test_error_and_note_truncated_to_500(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "A", note="n" * 900)
    assert len(store.get("t1").note) == 500
    store.claim("t1")
    long_error = "e" * 1000
    failed = store.fail("t1", error=long_error)
    assert len(failed.error) == 500
    assert failed.error == "e" * 500


def test_journal_failure_does_not_lose_task_data(tmp_path, caplog, monkeypatch):
    store = make_store(tmp_path)
    store.root.mkdir(parents=True, exist_ok=True)
    (store.root / "journal").write_text("занято файлом", encoding="utf-8")
    canary = "sk-canary-journal-fail-123456"
    with caplog.at_level(logging.WARNING):
        task = store.add("t1", "A", f"цель {canary}", note=canary)
    assert task.task_id == "t1"
    assert store.get("t1") is not None
    assert canary not in registry_text(store)
    assert any("не записан" in record.getMessage() for record in caplog.records)
    assert all(canary not in record.getMessage() for record in caplog.records)


def test_journal_append_returns_none_on_failure(tmp_path, caplog):
    journal = TaskJournal(tmp_path / "tasks")
    root = tmp_path / "tasks"
    root.mkdir(parents=True, exist_ok=True)
    (root / "journal").write_text("file", encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert journal.append("t1", "task_added", seq=1, ts="2026-12-15T00:00:00+00:00") is None
        assert journal.read("t1") == []
    assert any("не записан" in record.getMessage() for record in caplog.records)


def test_journal_read_returns_empty_on_oserror(tmp_path, caplog, monkeypatch):
    journal = TaskJournal(tmp_path / "tasks")

    def raise_permission_error(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr("builtins.open", raise_permission_error)
    with caplog.at_level(logging.WARNING):
        assert journal.read("t1") == []
    assert any(
        "не прочитан" in record.getMessage() and "PermissionError" in record.getMessage()
        for record in caplog.records
    )
    assert not any("denied" in record.getMessage() for record in caplog.records)


# --- recover_stale и prune -------------------------------------------------


def test_recover_stale_only_expired_running(tmp_path):
    store = make_store(tmp_path)
    store.add("old", "Старая", max_attempts=2)
    store.add("fresh", "Свежая")
    store.add("wait", "Ожидает")
    store.claim("old", lease_until="2026-01-01T00:00:00+00:00")
    store.claim("fresh", lease_until="2026-06-01T00:00:00+00:00")
    store.claim("wait", lease_until="2026-01-01T00:00:00+00:00")
    store.mark_waiting("wait")

    recovered = store.recover_stale(now="2026-03-01T00:00:00+00:00")
    assert recovered == ["old"]
    old = store.get("old")
    assert old.status == "failed"
    assert old.error == "interrupted"
    assert old.finished_at == "2026-03-01T00:00:00+00:00"
    assert old.pid is None and old.lease_until is None
    assert store.get("fresh").status == "running"
    assert store.get("wait").status == "waiting"
    # без автоповтора: повторный recover ничего не делает, задача осталась failed
    assert store.recover_stale(now="2026-03-01T00:00:00+00:00") == []
    assert store.get("old").status == "failed"
    # retry разрешён при остатке попыток
    retried = store.retry("old")
    assert retried.status == "planned"
    assert retried.attempts == 1


def test_recover_stale_without_attempts_left(tmp_path):
    store = make_store(tmp_path)
    store.add("one", "Одна попытка")
    store.claim("one", lease_until="2026-01-01T00:00:00+00:00")
    assert store.recover_stale(now="2026-02-01T00:00:00+00:00") == ["one"]
    with pytest.raises(TaskError):
        store.retry("one")


def test_recover_stale_skips_running_without_lease(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "Без аренды")
    store.claim("t1")  # lease_until не задан
    assert store.recover_stale(now="2099-01-01T00:00:00+00:00") == []
    assert store.get("t1").status == "running"


def test_prune_removes_only_old_terminal(tmp_path):
    store = make_store(tmp_path)
    old = "2026-01-01T00:00:00+00:00"
    now = "2026-03-01T00:00:00+00:00"
    store.add("done", "Завершена", now=old)
    store.claim("done", now=old)
    store.complete("done", now=old)
    store.add("failed", "Провалена", now=old)
    store.claim("failed", now=old)
    store.fail("failed", now=old)
    store.add("active", "Активная", now=old)
    store.add("recent", "Недавняя", now="2026-02-20T00:00:00+00:00")
    store.claim("recent", now="2026-02-20T00:00:00+00:00")
    store.complete("recent", now="2026-02-20T00:00:00+00:00")

    removed = store.prune(days=30, now=now)
    assert sorted(removed) == ["done", "failed"]
    assert store.get("done") is None and store.get("failed") is None
    assert store.get("active") is not None
    assert store.get("recent") is not None
    # файлы результатов/промптов не удаляются
    assert store.prune(days=30, now=now) == []
    with pytest.raises(TaskError):
        store.prune(days=0)


def test_read_does_not_create_tmp_or_journal_garbage(tmp_path):
    store = make_store(tmp_path)
    store.add("t1", "A")
    files = sorted(p.name for p in store.root.iterdir())
    # на POSIX lock-файл остаётся, на Windows удаляется; .tmp быть не должно
    assert all(not name.endswith(".tmp") for name in files)
    assert store.list()[0].task_id == "t1"
