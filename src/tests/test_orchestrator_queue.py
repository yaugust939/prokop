"""Тесты файловой очереди оркестратора: семафор и сериализация по проекту (W9-15).

Очередь живёт в ``tasks.json``; здесь проверяется то, что ломается в бою:
больше ``PROKOP_ORCH_MAX_PARALLEL`` задач одновременно не бежит, два прогона
одного проекта не пересекаются, а параллельные диспетчеры не берут одну
задачу дважды.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from prokop.orchestrator import queue as q
from prokop.orchestrator import tasks as reg


@pytest.fixture()
def registry_path(tmp_path: Path) -> Path:
    return tmp_path / "orchestrator" / "tasks.json"


def _add(registry_path: Path, task_id: str, project: str = "proj-default") -> reg.Task:
    return q.enqueue(
        project=project,
        prompt=f"задача {task_id}",
        task_id=task_id,
        path=registry_path,
    )


# --- лимит параллельности --------------------------------------------------


def test_max_parallel_default_env_and_ceiling(monkeypatch) -> None:
    monkeypatch.delenv(q.ENV_MAX_PARALLEL, raising=False)
    assert q.max_parallel() == 2

    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "3")
    assert q.max_parallel() == 3

    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "99")
    assert q.max_parallel() == 3, "потолок — 3 одновременных spawn"

    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "0")
    assert q.max_parallel() == 1

    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "мусор")
    assert q.max_parallel() == 2, "мусор в env не должен ронять очередь"

    assert q.max_parallel(1) == 1, "явный аргумент сильнее переменной окружения"


def test_take_respects_semaphore(registry_path: Path, monkeypatch) -> None:
    """Лимит 2: третья задача ждёт в ``queued`` до освобождения слота."""
    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "2")
    for task_id, project in (("t1", "p1"), ("t2", "p2"), ("t3", "p3")):
        _add(registry_path, task_id, project)

    first = q.take(path=registry_path, pid=101)
    second = q.take(path=registry_path, pid=102)
    third = q.take(path=registry_path, pid=103)

    assert [first.task_id, second.task_id] == ["t1", "t2"]
    assert first.status == reg.STATUS_RUNNING and first.pid == 101
    assert first.started_at, "у взятой задачи должно быть время старта"
    assert third is None, "третий слот не выдаётся — лимит 2"

    state = q.state(path=registry_path)
    assert (state.limit, state.running, state.queued) == (2, 2, 1)
    assert state.free_slots == 0 and state.saturated
    assert state.next_task == "t3"

    assert q.complete("t1", path=registry_path).status == reg.STATUS_DONE
    nxt = q.take(path=registry_path, pid=103)
    assert nxt is not None and nxt.task_id == "t3"
    assert q.state(path=registry_path).running == 2


def test_take_serializes_one_project(registry_path: Path, monkeypatch) -> None:
    """Два проекта идут параллельно, два таска одного проекта — по очереди."""
    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "3")
    _add(registry_path, "a1", "proj-a")
    _add(registry_path, "b1", "proj-b")
    _add(registry_path, "a2", "proj-a")
    _add(registry_path, "b2", "proj-b")

    assert q.take(path=registry_path, pid=1).task_id == "a1"
    assert q.take(path=registry_path, pid=2).task_id == "b1"
    # лимит 3, но оба проекта заняты — третью задачу брать нельзя
    assert q.take(path=registry_path, pid=3) is None

    state = q.state(path=registry_path)
    assert state.running == 2 and state.queued == 2
    assert state.running_by_project == {"proj-a": 1, "proj-b": 1}
    assert state.next_task is None

    q.complete("a1", path=registry_path)
    assert q.take(path=registry_path, pid=3).task_id == "a2"
    q.complete("b1", path=registry_path)
    assert q.take(path=registry_path, pid=4).task_id == "b2"
    assert q.state(path=registry_path).running_by_project == {"proj-a": 1, "proj-b": 1}


def test_parallel_workers_never_exceed_limit(registry_path: Path, monkeypatch) -> None:
    """``Barrier``: два воркера держат задачи одновременно, третий ждёт."""
    monkeypatch.setenv(q.ENV_MAX_PARALLEL, "2")
    for index in range(3):
        _add(registry_path, f"t{index}", f"proj-{index}")

    started = threading.Barrier(3)   # два воркера + основной поток
    finish = threading.Barrier(3)
    taken: list[str] = []
    errors: list[BaseException] = []

    def worker(pid: int) -> None:
        try:
            task = q.take(path=registry_path, pid=pid)
            assert task is not None, "слот должен был достаться"
            taken.append(task.task_id)
            started.wait(timeout=20)   # оба воркера одновременно в running
            finish.wait(timeout=20)
            q.complete(task.task_id, path=registry_path)
        except BaseException as exc:  # noqa: BLE001 - ошибку вернём в основной поток
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(500 + i,)) for i in range(2)]
    for thread in threads:
        thread.start()

    started.wait(timeout=20)
    state = q.state(path=registry_path)
    assert state.running == 2, "оба воркера держат задачу одновременно"
    assert state.queued == 1
    assert q.take(path=registry_path, pid=999) is None, "лимит 2 не превышается"

    finish.wait(timeout=20)
    for thread in threads:
        thread.join(timeout=20)
        assert not thread.is_alive()

    assert not errors, errors
    assert set(taken) == {"t0", "t1"}
    rest = q.take(path=registry_path, pid=999)
    assert rest is not None and rest.task_id == "t2"


def test_concurrent_take_no_duplicates(registry_path: Path) -> None:
    """Четыре диспетчера одновременно: ровно три задачи, без дублей."""
    for index in range(4):
        _add(registry_path, f"c{index}", f"proj-{index}")

    barrier = threading.Barrier(4)
    taken: list[str] = []
    errors: list[BaseException] = []

    def worker(pid: int) -> None:
        try:
            barrier.wait(timeout=20)
            task = q.take(path=registry_path, pid=pid, limit=3)
            if task is not None:
                taken.append(task.task_id)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(700 + i,)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert not errors, errors
    assert len(taken) == 3, taken
    assert len(set(taken)) == 3, "одна задача не должна достаться дважды"
    assert q.state(path=registry_path).running == 3


# --- итоговые статусы ------------------------------------------------------


def test_complete_supports_done_blocked_failed(registry_path: Path) -> None:
    _add(registry_path, "x1", "p1")
    _add(registry_path, "x2", "p2")
    _add(registry_path, "x3", "p3")

    first = q.take(path=registry_path, pid=11, limit=3)
    done = q.complete(
        first.task_id,
        session_id="ses_test1",
        cost=0.25,
        tokens_input=10,
        tokens_output=5,
        path=registry_path,
    )
    assert done.status == reg.STATUS_DONE
    assert done.finished_at and done.session_id == "ses_test1"
    assert done.cost == pytest.approx(0.25)

    second = q.take(path=registry_path, pid=12, limit=3)
    blocked = q.complete(
        second.task_id, status=reg.STATUS_BLOCKED, note="orphan_killed", path=registry_path
    )
    assert blocked.status == reg.STATUS_BLOCKED
    assert blocked.note == "orphan_killed"
    assert blocked.finished_at

    third = q.take(path=registry_path, pid=13, limit=3)
    failed = q.complete(third.task_id, status=reg.STATUS_FAILED, path=registry_path)
    assert failed.status == reg.STATUS_FAILED

    assert q.complete("нет-такой", path=registry_path) is None
    with pytest.raises(reg.TaskError):
        q.complete(third.task_id, status=reg.STATUS_RUNNING, path=registry_path)


def test_enqueue_writes_prompt_and_queued_status(registry_path: Path) -> None:
    task = _add(registry_path, "e1", "proj-e")
    assert task.status == reg.STATUS_QUEUED
    assert reg.prompt_path_for("e1", path=registry_path).read_text(encoding="utf-8") == (
        "задача e1"
    )
    assert q.state(path=registry_path).to_dict()["next_task"] == "e1"
