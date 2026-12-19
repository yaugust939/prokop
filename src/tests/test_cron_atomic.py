"""Сохранность результата cron при аварии между outbox и сохранением реестра."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from prokop.cron import ticker as ticker_module
from prokop.cron.executor import ExecutionResult
from prokop.cron.model import Job
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore, JobStoreError
from prokop.cron.ticker import Ticker, add_job

T0 = datetime(2026, 1, 1, 12, 0, 0)


class _Crash(BaseException):
    """Имитация остановки процесса (не перехватывается как ошибка магазина)."""


def _job(job_id: str = "atomic") -> Job:
    return Job(
        id=job_id,
        name=job_id,
        no_agent=True,
        script="fake",
        schedule=parse_schedule("каждые 1ч"),
        delivery_target="локально",
    )


def _outbox(home: Path, job_id: str) -> list[Path]:
    return list((home / "cron" / "outbox" / job_id).glob("*.json"))


def _outputs(home: Path, job_id: str) -> list[Path]:
    return list((home / "cron" / "outputs" / job_id).glob("*.txt"))


def _ticker(store: JobStore, home: Path, clock: dict) -> Ticker:
    return Ticker(
        store,
        home,
        now_fn=lambda: clock["now"],
        lease_seconds=30.0,
        renew_interval=3600.0,
    )


def _crashing_finalize(store: JobStore, *, use_base: bool) -> None:
    real_save = store.save

    def crashing_save(jobs):
        if any(j.run_state in ("done", "failed") for j in jobs):
            if use_base:
                raise _Crash()
            raise JobStoreError("Не удалось записать jobs.json: OSError")
        return real_save(jobs)

    store.save = crashing_save


def test_crash_after_outbox_write_recovers_done_without_rerun(home, monkeypatch):
    store = JobStore(home)
    job = _job("crash-done")
    add_job(store, job, now=T0 - timedelta(hours=2))
    calls: list[str] = []

    def fake_execute(script, **kwargs):
        calls.append(script)
        return ExecutionResult(exit_code=0, stdout="result")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    clock = {"now": T0}
    _crashing_finalize(store, use_base=True)
    with pytest.raises(_Crash):
        _ticker(store, home, clock).tick()

    # Как os._exit: outbox уже на диске, реестр всё ещё running.
    assert len(_outbox(home, job.id)) == 1
    entry = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry["payload"] == "result"
    assert entry["run_state"] == "done"
    assert store.get(job.id).run_state == "running"
    assert calls == ["fake"]

    # Реальный тик после истечения аренды: восстановление и доставка без повтора.
    store2 = JobStore(home)
    clock["now"] = T0 + timedelta(seconds=31)
    result = _ticker(store2, home, clock).tick()

    assert result.executed == []
    assert result.interrupted == []
    assert job.id in result.recovered
    assert calls == ["fake"], "эффект не повторяется"
    refreshed = store2.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None
    entry2 = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry2["status"] == "done"
    outputs = _outputs(home, job.id)
    assert len(outputs) == 1
    assert "result" in outputs[0].read_text(encoding="utf-8")


def test_save_error_on_finalize_keeps_outbox_for_next_tick(home, monkeypatch):
    store = JobStore(home)
    job = _job("save-error")
    add_job(store, job, now=T0 - timedelta(hours=2))
    calls: list[str] = []

    def fake_execute(script, **kwargs):
        calls.append(script)
        return ExecutionResult(exit_code=0, stdout="payload")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    clock = {"now": T0}
    _crashing_finalize(store, use_base=False)
    result = _ticker(store, home, clock).tick()

    assert result.store_error is not None
    assert job.id in result.executed, "эффект выполнен; результат не потерян"
    assert len(_outbox(home, job.id)) == 1
    assert store.get(job.id).run_state == "running"
    assert _outputs(home, job.id) == []

    store2 = JobStore(home)
    clock["now"] = T0 + timedelta(seconds=31)
    result2 = _ticker(store2, home, clock).tick()
    assert result2.store_error is None
    assert result2.executed == []
    assert job.id in result2.recovered
    assert calls == ["fake"]
    assert store2.get(job.id).run_state == "done"
    entry = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry["status"] == "done"
    assert len(_outputs(home, job.id)) == 1


def test_crash_after_failed_run_restores_error_count_once(home, monkeypatch):
    store = JobStore(home)
    job = _job("crash-failed")
    add_job(store, job, now=T0 - timedelta(hours=2))

    monkeypatch.setattr(
        ticker_module,
        "execute_script",
        lambda script, **kwargs: ExecutionResult(exit_code=2, stdout="", stderr="bad"),
    )
    clock = {"now": T0}
    _crashing_finalize(store, use_base=True)
    with pytest.raises(_Crash):
        _ticker(store, home, clock).tick()
    entry = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry["run_state"] == "failed"
    assert entry["run_error"] == "exit_code=2"

    store2 = JobStore(home)
    clock["now"] = T0 + timedelta(seconds=31)
    result = _ticker(store2, home, clock).tick()
    assert job.id in result.recovered
    refreshed = store2.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "exit_code=2"
    assert refreshed.error_count == 1
    entry2 = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry2["status"] == "done"

    # Повторный тик не восстанавливает и не доставляет заново.
    clock["now"] = clock["now"] + timedelta(minutes=5)
    result3 = _ticker(store2, home, clock).tick()
    assert result3.recovered == []
    assert store2.get(job.id).error_count == 1


def test_outbox_write_failure_does_not_mark_job_done(home, monkeypatch):
    store = JobStore(home)
    job = _job("outbox-fail")
    add_job(store, job, now=T0 - timedelta(hours=2))
    calls: list[str] = []

    def fake_execute(script, **kwargs):
        calls.append(script)
        return ExecutionResult(exit_code=0, stdout="payload")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)

    def broken_outbox(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Ticker, "_write_outbox", broken_outbox)
    clock = {"now": T0}
    result = _ticker(store, home, clock).tick()

    assert job.id in result.delivery_errors
    assert job.id in result.delivery_pending
    assert store.get(job.id).run_state == "running"
    assert _outbox(home, job.id) == []

    # Аренда истекла: результат не заявлен завершённым, повторного эффекта нет.
    clock["now"] = T0 + timedelta(seconds=31)
    result2 = _ticker(JobStore(home), home, clock).tick()
    assert job.id in result2.interrupted
    assert calls == ["fake"]
    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"


def test_legacy_outbox_without_result_state_stays_interrupted(home):
    store = JobStore(home)
    job = _job("legacy-running")
    add_job(store, job, now=T0 - timedelta(hours=2))
    job.run_state = "running"
    job.run_id = "oldrun"
    job.run_owner = "dead"
    job.lease_until = (T0 - timedelta(seconds=1)).isoformat()
    store.upsert(job)
    outbox = home / "cron" / "outbox" / job.id
    outbox.mkdir(parents=True)
    (outbox / "oldrun.json").write_text(
        json.dumps({"job_id": job.id, "run_id": "oldrun", "payload": "x",
                    "status": "pending", "attempts": 0}),
        encoding="utf-8",
    )
    result = _ticker(store, home, {"now": T0}).tick()
    assert job.id in result.interrupted
    assert result.recovered == []
    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"


def test_real_process_exit_after_outbox_write_recovers(home):
    store = JobStore(home)
    job = _job("proc-crash")
    marker = home / "runs.txt"
    job.script = (
        f'"{sys.executable}" -c "'
        f"open(r'{marker}','a',encoding='utf-8').write('run\\n'); print('run')\""
    )
    add_job(store, job, now=T0 - timedelta(hours=2))
    src = str(Path(ticker_module.__file__).resolve().parents[2])
    child = r"""
import os, sys
from datetime import datetime
from prokop.cron.store import JobStore
from prokop.cron.ticker import Ticker
home = sys.argv[1]
store = JobStore(home)
real_save = store.save
def crash_save(jobs):
    if any(j.run_state in ('done', 'failed') for j in jobs):
        os._exit(37)
    return real_save(jobs)
store.save = crash_save
Ticker(store, home, now_fn=lambda: datetime(2026, 1, 1, 12, 0, 0),
       lease_seconds=30.0, renew_interval=3600.0).tick()
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-c", child, str(home)], env=env,
                          capture_output=True, text=True, timeout=60, check=False)
    assert proc.returncode == 37, proc.stderr
    assert marker.read_text(encoding="utf-8").splitlines() == ["run"]
    entries = _outbox(home, job.id)
    assert len(entries) == 1
    payload = json.loads(entries[0].read_text(encoding="utf-8"))["payload"]
    assert payload.strip() == "run"
    assert store.get(job.id).run_state == "running"
    # Аварийно завершённый процесс оставил маркер блокировки (Windows);
    # на POSIX flock снимается ядром — убираем маркер и здесь.
    store.lock_path.unlink(missing_ok=True)

    store2 = JobStore(home)
    clock = {"now": T0 + timedelta(seconds=31)}
    result = _ticker(store2, home, clock).tick()
    assert job.id in result.recovered
    assert result.executed == []
    assert store2.get(job.id).run_state == "done"
    assert marker.read_text(encoding="utf-8").splitlines() == ["run"]
    assert len(_outputs(home, job.id)) == 1
    assert json.loads(entries[0].read_text(encoding="utf-8"))["status"] == "done"
