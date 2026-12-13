"""Тесты реестра задач и detached-воркера оркестратора (W9-03, W9-05).

Проверяется то, что ломается в бою: атомарная запись ``tasks.json`` под
блокировкой, взятие задачи без дублей, честные статусы и то, что воркер
ставит ``done``/``blocked`` и пишет NDJSON-лог. Бинарь opencode не
запускается: ``run_with_retry`` подменяется в тестах.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from prokop.orchestrator import tasks as reg
from prokop.orchestrator import worker
from prokop.orchestrator.collect import OrchestratorError, SessionResult
from prokop.orchestrator.spawn import SpawnConfig

#: Синтетическая фикстура потока opencode (см. test_orchestrator_collect).
FIXTURE = Path(__file__).parent / "fixtures" / "opencode_run_1.19.6.ndjson"


@pytest.fixture()
def registry_path(tmp_path: Path) -> Path:
    return tmp_path / "orchestrator" / "tasks.json"


def _create(registry_path: Path, **over):
    data = {"project": "synthetic-proj", "prompt": "синтетическая задача"}
    data.update(over)
    return reg.create(path=registry_path, **data)


# --- создать/прочитать ------------------------------------------------------


def test_create_returns_queued_task_with_prompt_file(registry_path: Path) -> None:
    task = _create(registry_path, task_id="t-1")

    assert task.task_id == "t-1"
    assert task.status == reg.STATUS_QUEUED
    assert task.prompt_hash == reg.hash_prompt("синтетическая задача")
    assert task.log_path == str(reg.log_path_for("t-1", path=registry_path))
    assert reg.prompt_path_for("t-1", path=registry_path).read_text(encoding="utf-8") == (
        "синтетическая задача"
    )
    assert registry_path.is_file()


def test_get_returns_task_or_none(registry_path: Path) -> None:
    _create(registry_path, task_id="t-2")
    assert reg.get("t-2", path=registry_path).project == "synthetic-proj"
    assert reg.get("нет-такой", path=registry_path) is None


def test_registry_fields_match_contract(registry_path: Path) -> None:
    task = _create(registry_path, task_id="t-3")
    assert set(task.to_dict()) == set(reg.FIELDS)


def test_create_rejects_duplicate_and_empty_prompt(registry_path: Path) -> None:
    _create(registry_path, task_id="t-4")
    with pytest.raises(reg.TaskError):
        _create(registry_path, task_id="t-4")
    with pytest.raises(reg.TaskError):
        _create(registry_path, prompt="   ")
    with pytest.raises(reg.TaskError):
        _create(registry_path, project="")


def test_update_rejects_unknown_field_and_bad_status(registry_path: Path) -> None:
    _create(registry_path, task_id="t-5")
    with pytest.raises(reg.TaskError):
        reg.update("t-5", path=registry_path, prompt="текст в реестре не храним")
    with pytest.raises(reg.TaskError):
        reg.update("t-5", path=registry_path, status="почти-готово")
    assert reg.update("нет-такой", path=registry_path, status=reg.STATUS_DONE) is None


# --- очередь ----------------------------------------------------------------


def test_take_next_takes_once_and_marks_running(registry_path: Path) -> None:
    _create(registry_path, task_id="t-6")
    _create(registry_path, task_id="t-7")

    first = reg.take_next(path=registry_path, pid=4242)
    second = reg.take_next(path=registry_path)

    assert first is not None and first.task_id == "t-6"
    assert first.status == reg.STATUS_RUNNING
    assert first.pid == 4242
    assert first.started_at is not None
    assert second is not None and second.task_id == "t-7"
    assert reg.take_next(path=registry_path) is None


def test_take_next_filters_by_project(registry_path: Path) -> None:
    _create(registry_path, task_id="t-8", project="proj-a")
    _create(registry_path, task_id="t-9", project="proj-b")

    taken = reg.take_next(path=registry_path, project="proj-b")
    assert taken is not None and taken.task_id == "t-9"
    assert reg.take_next(path=registry_path, project="proj-b") is None
    assert reg.get("t-8", path=registry_path).status == reg.STATUS_QUEUED


def test_mark_done_writes_final_metrics(registry_path: Path) -> None:
    _create(registry_path, task_id="t-10")
    reg.mark_running("t-10", pid=777, path=registry_path)
    done = reg.mark_done(
        "t-10",
        session_id="ses_synthetic_0001",
        cost=0.01,
        tokens_input=10,
        tokens_output=20,
        path=registry_path,
    )
    assert done is not None
    assert done.status == reg.STATUS_DONE
    assert done.pid == 777
    assert done.session_id == "ses_synthetic_0001"
    assert (done.cost, done.tokens_input, done.tokens_output) == (0.01, 10, 20)
    assert done.finished_at is not None


def test_mark_blocked_sets_status(registry_path: Path) -> None:
    _create(registry_path, task_id="t-11")
    blocked = reg.mark_blocked("t-11", path=registry_path)
    assert blocked is not None
    assert blocked.status == reg.STATUS_BLOCKED
    assert blocked.finished_at is not None


def test_list_filters_by_status_and_project(registry_path: Path) -> None:
    _create(registry_path, task_id="t-12", project="proj-a")
    _create(registry_path, task_id="t-13", project="proj-b")
    reg.mark_blocked("t-13", path=registry_path)

    assert [t.task_id for t in reg.list(path=registry_path)] == ["t-12", "t-13"]
    assert [t.task_id for t in reg.list(path=registry_path, project="proj-b")] == ["t-13"]
    assert [t.task_id for t in reg.list(path=registry_path, status=reg.STATUS_QUEUED)] == [
        "t-12"
    ]
    assert [t.task_id for t in reg.list(path=registry_path, limit=1)] == ["t-12"]
    assert reg.list(path=registry_path, status="нет-такого") == []


# --- атомарность и устойчивость --------------------------------------------


def test_registry_write_is_atomic_and_leaves_no_tmp(registry_path: Path) -> None:
    _create(registry_path, task_id="t-14")
    reg.mark_running("t-14", path=registry_path)

    payload = json.loads(registry_path.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert [t["task_id"] for t in payload["tasks"]] == ["t-14"]
    assert list(registry_path.parent.glob("*.tmp")) == []
    assert list(registry_path.parent.glob("tasks-*")) == []


def test_failed_replace_keeps_previous_registry(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(registry_path, task_id="t-15")
    before = registry_path.read_text(encoding="utf-8")

    def boom(*_args, **_kwargs):
        raise OSError("сбой записи")

    monkeypatch.setattr(reg.os, "replace", boom)
    with pytest.raises(OSError):
        _create(registry_path, task_id="t-16")

    assert registry_path.read_text(encoding="utf-8") == before
    assert list(registry_path.parent.glob("*.tmp")) == []


def test_corrupted_registry_does_not_crash(registry_path: Path) -> None:
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    registry_path.write_text("{это не json", encoding="utf-8")

    assert reg.list(path=registry_path) == []
    task = _create(registry_path, task_id="t-17")
    assert task.status == reg.STATUS_QUEUED


def test_broken_registry_is_quarantined_and_write_refused(registry_path: Path) -> None:
    """Битый ``tasks.json`` уводим в карантин, а не затираем пустым."""
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    broken_text = '{"version": 1, "tasks": [ {"task_id": "x" '
    registry_path.write_text(broken_text, encoding="utf-8")

    with pytest.raises(reg.TaskError) as excinfo:
        _create(registry_path, task_id="q-1")

    assert "повреждён" in str(excinfo.value)
    quarantined = list(registry_path.parent.glob("tasks.json.broken-*"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == broken_text
    assert not registry_path.exists()  # пустым не затёрли

    # Новый реестр создаётся нормально, карантин остаётся на месте.
    assert _create(registry_path, task_id="q-2").status == reg.STATUS_QUEUED
    assert quarantined[0].exists()


def test_default_paths_live_in_profile_home(home, monkeypatch) -> None:
    monkeypatch.setenv("PROKOP_PROFILE", "test")
    assert reg.tasks_path() == reg.tasks_dir() / "tasks.json"
    assert str(reg.tasks_dir()).replace("\\", "/").endswith("/test/orchestrator")
    assert reg.log_path_for("x").name == "x.ndjson"


def test_all_exports_are_sorted_and_unique() -> None:
    assert sorted(reg.__all__) == sorted(set(reg.__all__))
    for name in reg.__all__:
        assert hasattr(reg, name), f"нет экспорта {name}"


# --- атомарный переход статусов --------------------------------------------


def test_claim_only_from_queued(registry_path: Path) -> None:
    _create(registry_path, task_id="c-1")

    first = reg.claim("c-1", pid=111, path=registry_path)
    assert first is not None
    assert first.status == reg.STATUS_RUNNING
    assert first.pid == 111

    assert reg.claim("c-1", pid=222, path=registry_path) is None
    reg.mark_done("c-1", path=registry_path)
    assert reg.claim("c-1", path=registry_path) is None
    assert reg.claim("нет-такой", path=registry_path) is None


def test_locked_refuses_without_lock(registry_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Не взяли блокировку — тело не выполняется и записи нет."""
    monkeypatch.setattr(
        "prokop.cron.store._FileLock.acquire", lambda self: False, raising=True
    )
    executed: list[int] = []
    with pytest.raises(reg.TaskError) as excinfo:
        with reg.locked(registry_path):
            executed.append(1)

    assert "ACQUIRE_FAILED" in str(excinfo.value)
    assert executed == []
    assert not registry_path.exists()


# --- воркер -----------------------------------------------------------------


def _ok_result(**over) -> SessionResult:
    data = {
        "result": "готово",
        "session_id": "ses_synthetic_0001",
        "cost": 0.0123,
        "tokens_input": 1200,
        "tokens_output": 340,
        "events": [{"type": "result", "result": "готово"}],
    }
    data.update(over)
    return SessionResult(**data)


def test_worker_marks_done_and_writes_ndjson_log(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task = _create(registry_path, task_id="w-1")
    calls: list = []
    monkeypatch.setattr(worker, "run_with_retry", lambda cfg: calls.append(cfg) or _ok_result())

    code = worker.run_task("w-1", path=registry_path)

    assert code == worker.EXIT_DONE
    stored = reg.get("w-1", path=registry_path)
    assert stored.status == reg.STATUS_DONE
    assert stored.session_id == "ses_synthetic_0001"
    assert stored.tokens_input == 1200
    assert calls and calls[0].project == task.project

    log_lines = Path(stored.log_path).read_text(encoding="utf-8").splitlines()
    events = [json.loads(line) for line in log_lines]
    assert events[0]["type"] == "result"
    assert events[-1]["type"] == "worker.result"
    assert events[-1]["ok"] is True
    assert events[-1]["cost"] == 0.0123


def test_worker_marks_blocked_on_timeout(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(registry_path, task_id="w-2")
    monkeypatch.setattr(worker, "run_with_retry", lambda cfg: SessionResult(timed_out=True))

    assert worker.run_task("w-2", path=registry_path) == worker.EXIT_BLOCKED
    stored = reg.get("w-2", path=registry_path)
    assert stored.status == reg.STATUS_BLOCKED
    reasons = [
        json.loads(line)["reason"]
        for line in Path(stored.log_path).read_text(encoding="utf-8").splitlines()
        if json.loads(line)["type"] == "worker.blocked"
    ]
    assert reasons == ["таймаут headless-сессии"]


def test_worker_blocks_without_env_leak(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _create(registry_path, task_id="w-3")

    def raise_error(cfg):
        raise OrchestratorError("opencode не найден: задайте OPENCODE_BIN или установите npm-пакет")

    monkeypatch.setattr(worker, "run_with_retry", raise_error)

    assert worker.run_task("w-3", path=registry_path) == worker.EXIT_BLOCKED
    log_text = Path(reg.get("w-3", path=registry_path).log_path).read_text(encoding="utf-8")
    assert "worker.blocked" in log_text
    assert "C:\\Users\\" not in log_text


def test_worker_reports_missing_task(registry_path: Path, capsys) -> None:
    assert worker.run_task("нет-такой", path=registry_path) == worker.EXIT_BLOCKED
    assert "задача не найдена" in capsys.readouterr().err


def test_worker_does_not_rerun_finished_task(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Повторный ``launch``/``--task`` не даёт второго прогона задачи."""
    _create(registry_path, task_id="w-7")
    calls: list[SpawnConfig] = []
    monkeypatch.setattr(
        worker, "run_with_retry", lambda cfg: calls.append(cfg) or _ok_result()
    )

    assert worker.run_task("w-7", path=registry_path) == worker.EXIT_DONE
    assert worker.run_task("w-7", path=registry_path) == worker.EXIT_BLOCKED

    assert len(calls) == 1
    assert "уже в статусе done" in capsys.readouterr().err
    assert reg.get("w-7", path=registry_path).status == reg.STATUS_DONE


def test_worker_does_not_run_running_or_blocked_task(
    registry_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    _create(registry_path, task_id="w-8")
    _create(registry_path, task_id="w-9")
    reg.claim("w-8", pid=999, path=registry_path)      # будто работает другой процесс
    reg.mark_blocked("w-9", path=registry_path)
    calls: list[SpawnConfig] = []
    monkeypatch.setattr(
        worker, "run_with_retry", lambda cfg: calls.append(cfg) or _ok_result()
    )

    assert worker.run_task("w-8", path=registry_path) == worker.EXIT_BLOCKED
    assert worker.run_task("w-9", path=registry_path) == worker.EXIT_BLOCKED
    assert calls == []
    assert "running" in capsys.readouterr().err


def test_worker_blocks_when_prompt_file_missing(registry_path: Path) -> None:
    _create(registry_path, task_id="w-4")
    reg.prompt_path_for("w-4", path=registry_path).unlink()

    assert worker.run_task("w-4", path=registry_path) == worker.EXIT_BLOCKED
    assert reg.get("w-4", path=registry_path).status == reg.STATUS_BLOCKED


def test_worker_help_prints_usage(capsys) -> None:
    with pytest.raises(SystemExit) as excinfo:
        worker.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    assert "--task" in out and "tasks.json" in out


def test_worker_requires_task_argument() -> None:
    with pytest.raises(SystemExit) as excinfo:
        worker.main([])
    assert excinfo.value.code == 2


def test_worker_runs_real_subprocess_with_fake_opencode(
    registry_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сквозной прогон без сети: воркер → реальный процесс → разбор → done.

    Вместо opencode запускается ``sys.executable``, который в каталоге
    проекта выполняет файл ``run`` и печатает синтетическую фикстуру.
    """
    project = tmp_path / "proj"
    project.mkdir()
    (project / "run").write_text(
        "import pathlib, sys\n"
        "sys.stdout.reconfigure(encoding='utf-8')\n"
        f"sys.stdout.write(pathlib.Path(r'{FIXTURE}').read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENCODE_BIN", sys.executable)
    _create(registry_path, task_id="w-6", project=str(project))

    assert worker.run_task("w-6", path=registry_path) == worker.EXIT_DONE

    stored = reg.get("w-6", path=registry_path)
    assert stored.status == reg.STATUS_DONE
    assert stored.session_id == "ses_synthetic_0001"
    assert (stored.tokens_input, stored.tokens_output) == (1200, 340)
    assert stored.cost == 0.0123
    log_events = [
        json.loads(line)
        for line in Path(stored.log_path).read_text(encoding="utf-8").splitlines()
    ]
    assert log_events[0]["type"] == "session.start"
    assert log_events[-1]["type"] == "worker.result"


def test_launch_starts_detached_module(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    class FakeProc:
        pid = 4242

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        return FakeProc()

    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)

    assert worker.launch("w-5") == 4242
    cmd = captured["cmd"]
    assert cmd[1:] == ["-m", "prokop.orchestrator.worker", "--task", "w-5"]
    assert captured["kwargs"]["stdout"] is worker.subprocess.DEVNULL
