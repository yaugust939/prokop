"""Тесты планировщика (обвес, Фаза 1)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

#: Интерпретатор текущего окружения: команды `python` на Linux нет.
PYTHON = f'"{sys.executable}"'

from prokop.cron.model import Job, JobError, validate_job, new_job_id
from prokop.cron.schedule import (
    ScheduleKind,
    ScheduleError,
    parse_schedule,
    next_run,
)
from prokop.cron.store import JobStore, JobStoreError
from prokop.cron.ticker import Ticker, add_job, GRACE_SECONDS
from prokop.cron.executor import ExecutionResult
from prokop.cron.delivery import resolve_delivery, LocalDelivery, DeliveryError


# --- модель и валидация ---------------------------------------------------


def test_validate_job_empty_payload():
    job = Job(id="1", name="x")
    with pytest.raises(JobError):
        validate_job(job)


def test_validate_job_no_agent_requires_script():
    job = Job(id="1", name="x", no_agent=True, prompt="текст",
              schedule=parse_schedule("5м"))
    with pytest.raises(JobError):
        validate_job(job)


def test_validate_job_requires_schedule():
    job = Job(id="1", name="x", prompt="текст", delivery_target="opencode")
    with pytest.raises(JobError):
        validate_job(job)


def test_validate_job_rejects_prompt_only_local_target():
    job = Job(id="1", name="x", prompt="текст", schedule=parse_schedule("5м"))
    with pytest.raises(JobError) as excinfo:
        validate_job(job)
    assert "opencode" in str(excinfo.value)


def test_validate_job_accepts_prompt_only_opencode_target():
    job = Job(id="1", name="x", prompt="текст",
              schedule=parse_schedule("5м"), delivery_target="opencode:kladez")
    validate_job(job)


@pytest.mark.parametrize(
    "target",
    ["source", "источник", "all", "все", "telegram:chat", ""],
)
def test_validate_job_rejects_unsupported_target(target):
    job = Job(id="1", name="x", script="echo hi", no_agent=True,
              schedule=parse_schedule("5м"), delivery_target=target)
    with pytest.raises(JobError) as excinfo:
        validate_job(job)
    assert "доставк" in str(excinfo.value)


def test_validate_job_accepts_script_local_target():
    job = Job(id="1", name="x", script="echo hi", no_agent=True,
              schedule=parse_schedule("5м"), delivery_target="локально")
    validate_job(job)


def test_job_dict_roundtrip():
    job = Job(id="abc", name="ночной отчёт", prompt="собери отчёт",
              schedule=parse_schedule("каждые 2ч"),
              delivery_target="локально", run_id="r1", run_state="done")
    restored = Job.from_dict(job.to_dict())
    assert restored.name == "ночной отчёт"
    assert restored.schedule.kind is ScheduleKind.INTERVAL
    assert restored.schedule.minutes == 120
    assert restored.run_id == "r1"
    assert restored.run_state == "done"


def test_legacy_job_json_reads_as_idle():
    legacy = {
        "id": "old",
        "name": "старое",
        "prompt": "p",
        "schedule": {
            "kind": "interval",
            "minutes": 5,
            "cron_expr": None,
            "at": None,
            "display": "каждые 5 м",
        },
        "delivery_target": "локально",
    }
    job = Job.from_dict(legacy)
    assert job.run_state == "idle"
    assert job.run_id is None
    assert job.run_started_at is None
    assert job.run_error is None


# --- разбор расписаний ----------------------------------------------------


def test_parse_duration():
    spec = parse_schedule("30м")
    assert spec.kind is ScheduleKind.ONCE
    assert spec.minutes == 30
    assert parse_schedule("2h").minutes == 120
    assert parse_schedule("1д").minutes == 1440


def test_parse_every():
    spec = parse_schedule("каждые 2ч")
    assert spec.kind is ScheduleKind.INTERVAL
    assert spec.minutes == 120


def test_parse_cron():
    spec = parse_schedule("*/5 * * * *")
    assert spec.kind is ScheduleKind.CRON
    assert spec.cron_expr == "*/5 * * * *"


def test_parse_iso():
    spec = parse_schedule("2030-01-01T09:00:00")
    assert spec.kind is ScheduleKind.AT
    assert spec.at == "2030-01-01T09:00:00"


def test_parse_rejects_arbitrary_phrase():
    with pytest.raises(ScheduleError):
        parse_schedule("каждый понедельник 9 утра")


def test_parse_rejects_bad_cron():
    with pytest.raises(ScheduleError):
        parse_schedule("99 * * * *")


# --- вычисление следующего запуска ----------------------------------------


def test_next_run_once_and_interval():
    now = datetime(2026, 1, 1, 12, 0, 0)
    once = parse_schedule("30м")
    assert next_run(once, now) == now + timedelta(minutes=30)
    interval = parse_schedule("каждые 1ч")
    assert next_run(interval, now) == now + timedelta(hours=1)


def test_next_run_at():
    spec = parse_schedule("2030-01-01T09:00:00")
    assert next_run(spec, datetime.now()) == datetime(2030, 1, 1, 9, 0, 0)


def test_next_run_cron():
    # «Каждые 15 минут» → следующий кратный 15 момент.
    spec = parse_schedule("*/15 * * * *")
    nxt = next_run(spec, datetime(2026, 1, 1, 12, 3, 0))
    assert nxt == datetime(2026, 1, 1, 12, 15, 0)


# --- магазин --------------------------------------------------------------


def test_store_atomic_roundtrip(home):
    store = JobStore(home)
    job = Job(id=new_job_id(), name="тест", prompt="текст",
              schedule=parse_schedule("5м"))
    store.upsert(job)
    loaded = store.load()
    assert len(loaded) == 1
    assert loaded[0].name == "тест"
    # Обновление не плодит дубли.
    job.name = "обновлено"
    store.upsert(job)
    assert len(store.load()) == 1
    assert store.get(job.id).name == "обновлено"
    assert store.remove(job.id) is True
    assert store.load() == []


def test_store_backup_keeps_previous_valid_snapshot(home):
    store = JobStore(home)
    first = Job(id="j1", name="первое", script="echo 1", no_agent=True,
                schedule=parse_schedule("5м"))
    store.upsert(first)
    assert not store.backup_path.exists(), "первому сохранению неоткуда брать копию"

    second = Job(id="j2", name="второе", script="echo 2", no_agent=True,
                 schedule=parse_schedule("5м"))
    store.upsert(second)
    assert store.backup_path.exists()
    backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
    assert [item["id"] for item in backup["jobs"]] == ["j1"]
    assert {job.id for job in store.load()} == {"j1", "j2"}


def test_store_corrupt_raises_and_upsert_remove_do_not_overwrite(home):
    store = JobStore(home)
    good = Job(id="good", name="норм", script="echo ok", no_agent=True,
               schedule=parse_schedule("5м"))
    store.upsert(good)
    store.upsert(good)  # появляется резервная копия предыдущего валидного файла
    garbage = b'{"jobs": [ {broken'
    store.path.write_bytes(garbage)

    with pytest.raises(JobStoreError) as excinfo:
        store.load()
    assert "JSONDecodeError" in str(excinfo.value)

    other = Job(id="other", name="новое", script="echo x", no_agent=True,
                schedule=parse_schedule("5м"))
    with pytest.raises(JobStoreError):
        store.upsert(other)
    assert store.path.read_bytes() == garbage

    with pytest.raises(JobStoreError):
        store.remove("good")
    assert store.path.read_bytes() == garbage
    assert store.backup_path.exists(), "резервная копия не должна затираться"
    backup = json.loads(store.backup_path.read_text(encoding="utf-8"))
    assert [item["id"] for item in backup["jobs"]] == ["good"]


def test_store_unavailable_raises_job_store_error(home, monkeypatch):
    store = JobStore(home)
    job = Job(id="j1", name="x", script="echo", no_agent=True,
              schedule=parse_schedule("5м"))
    store.upsert(job)
    before = store.path.read_bytes()
    real_read = Path.read_text

    def broken_read(self, *args, **kwargs):
        if self == store.path:
            raise OSError("диск недоступен")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", broken_read)
    with pytest.raises(JobStoreError) as excinfo:
        store.load()
    assert "OSError" in str(excinfo.value)
    assert store.path.read_bytes() == before


# --- тикер ----------------------------------------------------------------


def _script_job(home, script, *, delivery_target="локально", **kwargs):
    store = JobStore(home)
    job = Job(id=new_job_id(), name="w", no_agent=True, script=script,
              schedule=parse_schedule("1м"), delivery_target=delivery_target,
              **kwargs)
    return store, add_job(store, job)


def test_ticker_executes_script_and_delivers(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'result\')"')
    future = datetime.now() + timedelta(minutes=2)
    ticker = Ticker(store, home, now_fn=lambda: future)
    result = ticker.tick()
    assert job.id in result.executed
    outputs = list((home / "cron" / "outputs" / job.id).glob("*.txt"))
    assert len(outputs) == 1
    assert "result" in outputs[0].read_text(encoding="utf-8")


def test_ticker_silent_run_no_delivery(home):
    store, job = _script_job(home, f'{PYTHON} -c "pass"')
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert job.id in result.quiet
    assert not list((home / "cron" / "outputs" / job.id).glob("*"))


def test_ticker_error_delivers_watchdog_message(home):
    store, job = _script_job(home, f'{PYTHON} -c "import sys; sys.exit(3)"')
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert job.id in result.errors
    outputs = list((home / "cron" / "outputs" / job.id).glob("*.txt"))
    assert len(outputs) == 1
    assert "вотчдог" in outputs[0].read_text(encoding="utf-8")


def test_ticker_interval_catchup_consolidates(home):
    store = JobStore(home)
    job = Job(id=new_job_id(), name="w", no_agent=True, script=f'{PYTHON} -c "pass"',
              schedule=parse_schedule("каждые 1м"), delivery_target="локально")
    job = add_job(store, job)
    # Пропущено много периодов — догон один, следующий запуск от «сейчас».
    far_future = datetime.now() + timedelta(hours=5)
    Ticker(store, home, now_fn=lambda: far_future).tick()
    refreshed = store.get(job.id)
    expected_next = far_future + timedelta(minutes=1)
    assert datetime.fromisoformat(refreshed.next_run) == expected_next


def test_ticker_one_shot_grace_window(home):
    # Разовое пропущено дальше льготного окна — истекает, не исполняется.
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"')
    job.schedule = parse_schedule("1м")
    job.next_run = (datetime.now() - timedelta(seconds=GRACE_SECONDS + 60)).isoformat()
    store.upsert(job)
    result = Ticker(store, home, now_fn=datetime.now).tick()
    assert job.id in result.expired
    assert job.id not in result.executed


def test_ticker_paused_skipped(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"', paused=True)
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert job.id in result.skipped_paused
    assert job.id not in result.executed


def test_ticker_one_shot_completes(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"')
    job.schedule = parse_schedule("1м")
    job.next_run = (datetime.now() - timedelta(seconds=1)).isoformat()
    store.upsert(job)
    Ticker(store, home, now_fn=datetime.now).tick()
    assert store.get(job.id).next_run is None


# --- надёжность магазина и состояния запуска --------------------------------


def test_ticker_corrupt_store_is_not_overwritten(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"')
    store.upsert(job)  # резервная копия предыдущего валидного файла
    garbage = b"{this is not json"
    store.path.write_bytes(garbage)
    backup_before = store.backup_path.read_bytes() if store.backup_path.exists() else None
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert result.store_error is not None
    assert "JSONDecodeError" in result.store_error
    assert result.executed == []
    assert store.path.read_bytes() == garbage
    if backup_before is not None:
        assert store.backup_path.read_bytes() == backup_before


def test_ticker_unavailable_store_does_not_save(home, monkeypatch):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"')
    before = store.path.read_bytes()
    real_read = Path.read_text

    def broken_read(self, *args, **kwargs):
        if self == store.path:
            raise OSError("нет доступа")
        return real_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", broken_read)
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert result.store_error is not None
    assert "OSError" in result.store_error
    assert result.executed == []
    assert store.path.read_bytes() == before


def test_ticker_records_run_state_and_outbox_done(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'result\')"')
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()

    assert job.id in result.executed
    assert result.delivery_errors == []
    assert result.delivery_pending == []

    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_id
    assert refreshed.run_started_at
    assert refreshed.run_error is None

    outbox_files = list((home / "cron" / "outbox" / job.id).glob("*.json"))
    assert len(outbox_files) == 1
    entry = json.loads(outbox_files[0].read_text(encoding="utf-8"))
    assert entry["run_id"] == refreshed.run_id
    assert entry["target"] == "локально"
    assert entry["status"] == "done"
    assert "result" in entry["payload"]
    assert entry["delivered_path"]


def test_ticker_delivery_failure_keeps_executed_and_retries(home, monkeypatch):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'result\')"')
    from prokop.cron import delivery as delivery_module

    real_deliver = delivery_module.deliver_result

    def failing(job_arg, payload, *, home):
        raise DeliveryError("канал недоступен")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    clock = {"now": datetime.now() + timedelta(minutes=2)}
    result = Ticker(store, home, now_fn=lambda: clock["now"]).tick()

    assert job.id in result.executed, "факт выполнения не теряется из-за доставки"
    assert job.id in result.delivery_errors
    assert job.id in result.delivery_pending

    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.error_count == 0
    outbox_files = list((home / "cron" / "outbox" / job.id).glob("*.json"))
    assert len(outbox_files) == 1
    entry = json.loads(outbox_files[0].read_text(encoding="utf-8"))
    assert entry["status"] == "failed"
    assert "DeliveryError" in (entry["last_error"] or "")
    assert not list((home / "cron" / "outputs" / job.id).glob("*.txt"))

    # Следующий тик после backoff: расписание не наступило, outbox повторяет доставку.
    monkeypatch.setattr(delivery_module, "deliver_result", real_deliver)
    clock["now"] = clock["now"] + timedelta(hours=1)
    result2 = Ticker(store, home, now_fn=lambda: clock["now"]).tick()
    assert result2.executed == []
    assert result2.delivery_errors == []
    assert result2.delivery_pending == []

    entry2 = json.loads(outbox_files[0].read_text(encoding="utf-8"))
    assert entry2["status"] == "done"
    assert int(entry2["attempts"]) == 2
    outputs = list((home / "cron" / "outputs" / job.id).glob("*.txt"))
    assert len(outputs) == 1
    assert "result" in outputs[0].read_text(encoding="utf-8")


def test_ticker_unsupported_delivery_not_swallowed(home):
    store, job = _script_job(
        home, f'{PYTHON} -c "print(\'ok\')"', delivery_target="источник"
    )
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert job.id in result.executed
    assert job.id in result.delivery_errors
    assert job.id in result.delivery_pending
    entry = json.loads(
        next((home / "cron" / "outbox" / job.id).glob("*.json")).read_text(encoding="utf-8")
    )
    assert entry["status"] == "failed"
    assert "DeliveryError" in (entry["last_error"] or "")


def test_ticker_does_not_hold_store_lock_during_script(home, monkeypatch):
    store, job = _script_job(home, "ignored")
    from prokop.cron import ticker as ticker_module

    lock_free = {"ok": False}

    def fake_execute(script, **kwargs):
        # Если бы тик держал блокировку во время выполнения — был бы LockError.
        with store.locked(timeout=0.5):
            lock_free["ok"] = True
        return ExecutionResult(exit_code=0, stdout="ok")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    future = datetime.now() + timedelta(minutes=2)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert lock_free["ok"] is True
    assert job.id in result.executed


def test_ticker_marks_interrupted_running_job_without_rerun(home):
    store, job = _script_job(home, f'{PYTHON} -c "print(\'x\')"')
    job.run_state = "running"
    job.run_id = "deadbeef"
    job.run_started_at = datetime.now().isoformat()
    job.next_run = (datetime.now() + timedelta(minutes=10)).isoformat()
    store.upsert(job)

    result = Ticker(store, home, now_fn=datetime.now).tick()
    assert job.id in result.interrupted
    assert job.id not in result.executed
    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"


def test_ticker_legacy_prompt_only_stays_queued(home):
    store = JobStore(home)
    job = Job(id=new_job_id(), name="legacy", prompt="p",
              schedule=parse_schedule("каждые 1ч"), delivery_target="локально")
    job = add_job(store, job, now=datetime(2026, 1, 1, 10, 0, 0))
    original_next = job.next_run

    future = datetime(2026, 1, 1, 12, 0, 0)
    result = Ticker(store, home, now_fn=lambda: future).tick()
    assert job.id in result.deferred_agent
    assert job.id not in result.executed
    assert result.warnings
    refreshed = store.get(job.id)
    assert refreshed.next_run == original_next, "расписание legacy-задания не двигаем"
    assert refreshed.run_state == "idle"


# --- доставка -------------------------------------------------------------


def test_resolve_delivery_local():
    assert isinstance(resolve_delivery("локально"), LocalDelivery)
    assert isinstance(resolve_delivery("local"), LocalDelivery)


def test_resolve_delivery_future_strategies_stub():
    strategy = resolve_delivery("источник")
    with pytest.raises(DeliveryError):
        strategy.deliver(Job(id="x", name="y"), "payload", home=None)


# --- файловая блокировка (регресс G4: потеря записей) ----------------------


def test_file_lock_excludes_and_releases(tmp_path):
    from prokop.cron.store import _FileLock

    path = tmp_path / "x.lock"
    first = _FileLock(path, timeout=1.0)
    second = _FileLock(path, timeout=0.2)

    assert first.acquire() is True
    assert second.acquire() is False  # занято

    first.release()
    assert second.acquire() is True
    second.release()


def test_file_lock_retries_when_marker_vanishes(tmp_path, monkeypatch):
    """Пропавший маркер — повод повторить, а не «сдаться без блокировки»."""
    import os as os_module

    from prokop.cron import store as store_module
    from prokop.cron.store import _FileLock

    if os_module.name != "nt":
        pytest.skip("ветка маркера проверяется на Windows")

    path = tmp_path / "x.lock"
    real_open = os_module.open
    state = {"failed": False}

    def flaky_open(target, flags, *args, **kwargs):
        if not state["failed"] and str(target) == str(path) and flags & os_module.O_EXCL:
            state["failed"] = True
            # Маркер «был» и исчез: stat() ниже упадёт FileNotFoundError.
            raise FileExistsError(17, "маркер есть")
        return real_open(target, flags, *args, **kwargs)

    monkeypatch.setattr(store_module.os, "open", flaky_open)

    lock = _FileLock(path, timeout=2.0)
    assert lock.acquire() is True
    assert state["failed"] is True
    lock.release()


def test_file_lock_keeps_marker_on_posix(tmp_path):
    """На POSIX lock-файл не удаляем: иначе flock на удалённом inode."""
    import os as os_module

    from prokop.cron.store import _FileLock

    if os_module.name == "nt":
        pytest.skip("на Windows маркер обязан исчезать")

    path = tmp_path / "x.lock"
    lock = _FileLock(path, timeout=1.0)
    assert lock.acquire() is True
    lock.release()
    assert path.exists()


def test_job_store_lock_refuses_body(tmp_path, monkeypatch):
    from prokop.cron.store import LockError

    monkeypatch.setattr("prokop.cron.store._FileLock.acquire", lambda self: False)
    store = JobStore(tmp_path)
    executed = []
    with pytest.raises(LockError) as excinfo:
        with store.locked():
            executed.append(1)

    assert "ACQUIRE_FAILED" in str(excinfo.value)
    assert executed == []
