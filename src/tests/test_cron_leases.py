"""Тесты аренды (lease) запусков cron: владелец, продление, восстановление, fencing.

Все сценарии детерминированы: часы передаются через ``now_fn``, а исполнение
скрипта подменяется синхронной заглушкой. Фоновое продление проверяется через
наблюдаемое изменение ``lease_until`` с щедрым таймаутом ожидания.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta

import pytest

from prokop.cron import ticker as ticker_module
from prokop.cron.executor import ExecutionResult
from prokop.cron.model import Job
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore, JobStoreError
from prokop.cron.ticker import Ticker, add_job


def _clock(start: datetime):
    holder = {"now": start}
    return holder, lambda: holder["now"]


def _job(job_id: str = "job", *, schedule: str = "каждые 1ч") -> Job:
    return Job(
        id=job_id,
        name=job_id,
        no_agent=True,
        script="fake",
        schedule=parse_schedule(schedule),
        delivery_target="локально",
    )


def _outputs(home, job_id: str):
    return list((home / "cron" / "outputs" / job_id).glob("*.txt"))


def _outbox(home, job_id: str):
    return list((home / "cron" / "outbox" / job_id).glob("*.json"))


# --- claim: уникальный владелец и срок аренды от clock ---------------------


def test_claim_assigns_unique_owner_and_lease_from_clock(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    jobs = [_job("j1"), _job("j2")]
    for job in jobs:
        add_job(store, job, now=t0 - timedelta(hours=2))

    seen: dict[str, tuple[str, str, str]] = {}

    def fake_execute(script, **kwargs):
        for current in store.load():
            if current.run_state == "running":
                seen.setdefault(
                    current.id,
                    (current.run_state, current.run_owner, current.lease_until),
                )
        return ExecutionResult(exit_code=0, stdout=f"out-{script}")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    ticker = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    )
    result = ticker.tick()

    assert sorted(result.executed) == ["j1", "j2"]
    expected_until = (t0 + timedelta(seconds=30)).isoformat()
    for job in jobs:
        state, owner, lease_until = seen[job.id]
        assert state == "running"
        assert owner, "у запуска должен быть уникальный владелец"
        assert lease_until == expected_until
    owners = [seen[job.id][1] for job in jobs]
    assert len(set(owners)) == len(owners), "владельцы запусков должны различаться"

    for job in jobs:
        refreshed = store.get(job.id)
        assert refreshed.run_state == "done"
        assert refreshed.run_owner is None
        assert refreshed.lease_until is None
        assert refreshed.run_error is None


# --- второй тик не перебивает живой запуск ---------------------------------


def test_second_tick_does_not_interrupt_live_lease(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("live")
    add_job(store, job, now=t0 - timedelta(hours=2))
    observed: dict[str, object] = {}

    def fake_execute(script, **kwargs):
        if script == "never":
            pytest.fail("второй тик не должен запускать живое задание")
        other = Ticker(
            store,
            home,
            now_fn=lambda: t0 + timedelta(seconds=1),
            lease_seconds=30.0,
            renew_interval=3600.0,
        )
        observed["second"] = other.tick()
        mid = store.get(job.id)
        observed["mid"] = (mid.run_state, mid.run_id, mid.run_owner, mid.lease_until)
        return ExecutionResult(exit_code=0, stdout="ok")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    first = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    )
    result = first.tick()

    assert result.executed == [job.id]
    second = observed["second"]
    assert second.executed == []
    assert second.interrupted == []
    assert job.id in second.active

    mid_state, _mid_run_id, mid_owner, mid_until = observed["mid"]
    assert mid_state == "running", "живой запуск не должен быть помечен failed"
    assert mid_owner
    assert mid_until == (t0 + timedelta(seconds=30)).isoformat()

    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_error is None
    assert len(_outputs(home, job.id)) == 1


# --- восстановление после истечения аренды ---------------------------------


def test_expired_lease_is_recovered_without_rerun(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("expired")
    job.next_run = (t0 + timedelta(minutes=30)).isoformat()
    job.run_id = "r-old"
    job.run_state = "running"
    job.run_started_at = (t0 - timedelta(minutes=5)).isoformat()
    job.run_owner = "123:oldowner"
    job.lease_until = (t0 - timedelta(seconds=1)).isoformat()
    store.upsert(job)

    called: list[str] = []

    def fake_execute(script, **kwargs):
        called.append(script)
        return ExecutionResult(exit_code=0, stdout="must-not-run")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert job.id in result.interrupted
    assert result.executed == []
    assert called == [], "истёкший запуск восстанавливается без повторного эффекта"

    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"
    assert refreshed.run_id == "r-old"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None
    assert refreshed.next_run == (t0 + timedelta(minutes=30)).isoformat()
    assert _outputs(home, job.id) == []


# --- legacy без полей аренды ------------------------------------------------


def test_legacy_job_without_lease_fields_reads_as_idle(home):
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
    assert job.run_owner is None
    assert job.lease_until is None


def test_legacy_running_without_lease_is_still_interrupted(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("legacy-running")
    job.next_run = (t0 + timedelta(minutes=30)).isoformat()
    job.run_id = "deadbeef"
    job.run_state = "running"
    job.run_started_at = (t0 - timedelta(minutes=5)).isoformat()
    store.upsert(job)

    monkeypatch.setattr(
        ticker_module,
        "execute_script",
        lambda *args, **kwargs: pytest.fail("legacy running не перезапускается"),
    )
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert job.id in result.interrupted
    assert result.executed == []
    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None


# --- продление аренды во время долгого запуска -----------------------------


def test_lease_is_renewed_while_script_runs(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("long")
    add_job(store, job, now=t0 - timedelta(hours=2))
    observed: dict[str, object] = {}
    lease_seconds = 30.0
    saved = threading.Event()
    wanted = (t0 + timedelta(seconds=25 + lease_seconds)).isoformat()
    save = store.save

    def observe_save(jobs):
        save(jobs)
        if any(j.id == job.id and j.lease_until == wanted for j in jobs):
            saved.set()

    monkeypatch.setattr(store, "save", observe_save)

    def fake_execute(script, **kwargs):
        initial = store.get(job.id)
        observed["initial"] = initial.lease_until

        holder["now"] = t0 + timedelta(seconds=25)
        if not saved.wait(5.0):
            observed["timeout"] = True
            return ExecutionResult(exit_code=1, stdout="timeout")
        with store.locked():
            observed["renewed"] = store.get(job.id).lease_until

        # t0+31: исходная аренда уже истекла, продлённая ещё действует.
        holder["now"] = t0 + timedelta(seconds=31)
        other = Ticker(
            store,
            home,
            now_fn=clock,
            lease_seconds=lease_seconds,
            renew_interval=3600.0,
        )
        observed["second"] = other.tick()
        return ExecutionResult(exit_code=0, stdout="ok")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=lease_seconds,
        renew_interval=0.01,
    ).tick()

    assert "timeout" not in observed, "фон не продлил lease_until"
    assert observed["initial"] == (t0 + timedelta(seconds=lease_seconds)).isoformat()
    assert observed["renewed"] == (
        t0 + timedelta(seconds=25 + lease_seconds)
    ).isoformat()
    second = observed["second"]
    assert second.interrupted == []
    assert job.id in second.active
    assert result.executed == [job.id]

    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None


# --- защита от stale completion --------------------------------------------


def test_stale_completion_is_rejected_after_lease_recovery(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("stale-recovered")
    add_job(store, job, now=t0 - timedelta(hours=2))
    observed: dict[str, object] = {}

    def fake_execute(script, **kwargs):
        # Аренда истекла, пока скрипт «завис»; второй тик её восстанавливает.
        holder["now"] = t0 + timedelta(seconds=90)
        recovered = Ticker(
            store,
            home,
            now_fn=clock,
            lease_seconds=30.0,
            renew_interval=3600.0,
        )
        observed["recover"] = recovered.tick()
        return ExecutionResult(exit_code=0, stdout="stale-output")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    recover_result = observed["recover"]
    assert job.id in recover_result.interrupted
    assert job.id in result.stale_completions

    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None
    assert _outbox(home, job.id) == [], "stale completion не должен писать outbox"
    assert _outputs(home, job.id) == [], "stale completion не должен доставляться"


def test_stale_completion_cannot_clobber_new_owner(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("fenced", schedule="каждые 1м")
    add_job(store, job, now=t0 - timedelta(minutes=2))
    observed: dict[str, object] = {"calls": 0}

    def fake_execute(script, **kwargs):
        observed["calls"] = int(observed["calls"]) + 1
        if observed["calls"] == 1:
            initial = store.get(job.id)
            observed["first_run_id"] = initial.run_id
            observed["first_owner"] = initial.run_owner

            holder["now"] = t0 + timedelta(minutes=5)
            other = Ticker(
                store,
                home,
                now_fn=clock,
                lease_seconds=30.0,
                renew_interval=3600.0,
            )
            observed["recover"] = other.tick()
            observed["takeover"] = Ticker(
                store,
                home,
                now_fn=clock,
                lease_seconds=30.0,
                renew_interval=3600.0,
            ).tick()
            return ExecutionResult(exit_code=0, stdout="old-stale")

        return ExecutionResult(exit_code=0, stdout="new-fresh")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    first = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    )
    result_first = first.tick()

    assert observed["calls"] == 2, "после истечения аренды новый владелец берёт запуск"
    assert job.id in observed["recover"].interrupted
    assert observed["takeover"].executed == [job.id]
    assert job.id in result_first.stale_completions

    refreshed = store.get(job.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_error is None
    assert refreshed.run_id != observed["first_run_id"]
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None

    outbox = _outbox(home, job.id)
    assert len(outbox) == 1, "остаётся только запись нового владельца"
    assert refreshed.run_id in outbox[0].name
    outputs = _outputs(home, job.id)
    assert len(outputs) == 1
    assert "new-fresh" in outputs[0].read_text(encoding="utf-8")
    assert "old-stale" not in outputs[0].read_text(encoding="utf-8")


# --- блокеры ревью: поштучный claim, expiry, save/outbox, фактические часы ---


def test_two_due_jobs_are_claimed_one_by_one_with_fresh_leases(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    first = _job("first")
    second = _job("second")
    add_job(store, first, now=t0 - timedelta(hours=2))
    add_job(store, second, now=t0 - timedelta(hours=2))
    snapshots: list[list[tuple[str, str, str]]] = []

    def fake_execute(script, **kwargs):
        running = [j for j in store.load() if j.run_state == "running"]
        snapshots.append(
            [(j.id, j.run_state, j.lease_until or "") for j in running]
        )
        if len(snapshots) == 1:
            holder["now"] = t0 + timedelta(seconds=40)
        return ExecutionResult(exit_code=0, stdout=f"out-{script}")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    # Пока исполняется первое, второе ещё не заclaimлено (нет чужой аренды).
    assert snapshots[0] == [("first", "running", (t0 + timedelta(seconds=30)).isoformat())]

    # Долгий первый истёк без продления → не успешен, восстановлен как interrupted.
    assert "first" in result.interrupted
    assert store.get(first.id).run_state == "failed"
    assert store.get(first.id).run_error == "interrupted"
    assert _outbox(home, first.id) == []
    assert _outputs(home, first.id) == []

    # Второе получает свежую аренду в момент своего фактического claim (t0+40).
    assert snapshots[1] == [
        ("second", "running", (t0 + timedelta(seconds=70)).isoformat())
    ]
    assert "second" in result.executed
    refreshed = store.get(second.id)
    assert refreshed.run_state == "done"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None
    assert len(_outputs(home, second.id)) == 1


def test_second_due_job_claimed_by_another_tick_is_not_run_again(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    first = _job("first")
    second = _job("second")
    add_job(store, first, now=t0 - timedelta(hours=2))
    add_job(store, second, now=t0 - timedelta(hours=2))
    calls: list[str] = []
    seen: dict[str, object] = {}

    def fake_execute(script, **kwargs):
        calls.append(script)
        if len(calls) == 1:
            other = Ticker(
                store,
                home,
                now_fn=lambda: t0,
                lease_seconds=30.0,
                renew_interval=3600.0,
            )
            seen["other"] = other.tick()
        return ExecutionResult(exit_code=0, stdout=f"out-{script}")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    other = seen["other"]
    assert other.executed == [second.id]
    assert result.executed == [first.id], "второй уже выполнен другим тиком"
    assert calls == ["fake", "fake"]
    assert len(_outputs(home, second.id)) == 1
    assert result.interrupted == []


def test_expired_lease_is_not_completed_successfully_without_recovery(
    home, monkeypatch
):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("expired-finalize")
    add_job(store, job, now=t0 - timedelta(hours=2))

    def fake_execute(script, **kwargs):
        holder["now"] = t0 + timedelta(seconds=90)
        return ExecutionResult(exit_code=0, stdout="must-not-succeed")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    refreshed = store.get(job.id)
    assert refreshed.run_state == "failed"
    assert refreshed.run_error == "interrupted"
    assert refreshed.run_owner is None
    assert refreshed.lease_until is None
    assert job.id in result.interrupted
    assert job.id in result.stale_completions
    assert _outbox(home, job.id) == []
    assert _outputs(home, job.id) == []


def test_expired_lease_is_not_renewed(home):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("expired-renew")
    job.run_id = "r1"
    job.run_state = "running"
    job.run_owner = "owner"
    job.lease_until = (t0 - timedelta(seconds=1)).isoformat()
    job.next_run = (t0 + timedelta(hours=1)).isoformat()
    store.upsert(job)

    ticker = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    )
    assert ticker._renew_lease(job.id, "r1", "owner") is False
    refreshed = store.get(job.id)
    assert refreshed.run_state == "running"
    assert refreshed.run_owner == "owner"
    assert refreshed.lease_until == (t0 - timedelta(seconds=1)).isoformat()


def test_finalize_load_error_does_not_write_outbox(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("load-error")
    add_job(store, job, now=t0 - timedelta(hours=2))
    flag = {"after_effect": False, "failed": False}
    real_load = store.load

    def fake_execute(script, **kwargs):
        flag["after_effect"] = True
        return ExecutionResult(exit_code=0, stdout="payload")

    def flaky_load():
        if flag["after_effect"] and not flag["failed"]:
            flag["failed"] = True
            raise JobStoreError("Не удалось прочитать jobs.json: OSError")
        return real_load()

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    monkeypatch.setattr(store, "load", flaky_load)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert result.store_error is not None
    assert flag["failed"] is True
    assert _outbox(home, job.id) == []
    assert _outputs(home, job.id) == []
    assert store.get(job.id).run_state == "running"


def test_finalize_save_error_keeps_outbox_for_recovery(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    job = _job("save-error")
    add_job(store, job, now=t0 - timedelta(hours=2))
    flag = {"after_effect": False, "failed": False}
    real_save = store.save

    def fake_execute(script, **kwargs):
        flag["after_effect"] = True
        return ExecutionResult(exit_code=0, stdout="payload")

    def flaky_save(jobs):
        if flag["after_effect"] and not flag["failed"]:
            flag["failed"] = True
            raise JobStoreError("Не удалось записать jobs.json: OSError")
        return real_save(jobs)

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    monkeypatch.setattr(store, "save", flaky_save)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert result.store_error is not None
    assert flag["failed"] is True
    # 0.29.0: outbox пишется до сохранения реестра, поэтому результат не потерян.
    assert len(_outbox(home, job.id)) == 1
    assert _outputs(home, job.id) == []
    persisted = JobStore(home).get(job.id)
    assert persisted.run_state == "running"


def test_save_error_on_finalize_leaves_next_due_job_unclaimed(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    first = _job("first")
    second = _job("second")
    for job in (first, second):
        add_job(store, job, now=t0 - timedelta(hours=2))
    next_before = {job.id: store.get(job.id).next_run for job in (first, second)}
    flag = {"after_effect": False, "failed": False}
    ran: list[str] = []
    real_save = store.save

    def fake_execute(script, **kwargs):
        ran.append(script)
        flag["after_effect"] = True
        return ExecutionResult(exit_code=0, stdout="payload")

    def flaky_save(jobs):
        if flag["after_effect"] and not flag["failed"]:
            flag["failed"] = True
            raise JobStoreError("Не удалось записать jobs.json: OSError")
        return real_save(jobs)

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    monkeypatch.setattr(store, "save", flaky_save)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert result.store_error is not None
    assert ran == ["fake"], "второй скрипт не должен исполняться после ошибки магазина"
    persisted_second = store.get(second.id)
    assert persisted_second.run_state == "idle"
    assert persisted_second.run_id is None
    assert persisted_second.run_owner is None
    assert persisted_second.next_run == next_before[second.id]


def test_tick_does_not_save_store_when_only_active_or_no_changes(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    active = _job("active")
    active.next_run = (t0 + timedelta(minutes=30)).isoformat()
    active.run_id = "r1"
    active.run_state = "running"
    active.run_owner = "owner"
    active.lease_until = (t0 + timedelta(seconds=30)).isoformat()
    future = _job("future")
    future.next_run = (t0 + timedelta(minutes=30)).isoformat()
    paused = _job("paused")
    paused.paused = True
    paused.next_run = (t0 - timedelta(minutes=1)).isoformat()
    store.upsert(active)
    store.upsert(future)
    store.upsert(paused)
    before = store.path.read_bytes()
    saves: list[int] = []
    real_save = store.save

    def counting_save(jobs):
        saves.append(1)
        return real_save(jobs)

    monkeypatch.setattr(store, "save", counting_save)
    result = Ticker(
        store,
        home,
        now_fn=lambda: t0,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert active.id in result.active
    assert paused.id in result.skipped_paused
    assert saves == [], "тик без изменений не должен перезаписывать реестр"
    assert store.path.read_bytes() == before


def test_stale_completion_does_not_save_store(home, monkeypatch):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("stale-no-save")
    add_job(store, job, now=t0 - timedelta(hours=2))
    flag = {"after_effect": False}
    saves_after_effect: list[int] = []
    real_save = store.save

    def counting_save(jobs):
        if flag["after_effect"]:
            saves_after_effect.append(1)
        return real_save(jobs)

    def fake_execute(script, **kwargs):
        holder["now"] = t0 + timedelta(seconds=90)
        recovered = Ticker(
            store,
            home,
            now_fn=clock,
            lease_seconds=30.0,
            renew_interval=3600.0,
        )
        recovered.tick()
        flag["after_effect"] = True
        return ExecutionResult(exit_code=0, stdout="stale")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    monkeypatch.setattr(store, "save", counting_save)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert job.id in result.stale_completions
    assert saves_after_effect == [], "stale completion не должен сохранять реестр"


def test_completion_uses_clock_after_effect_for_outbox_and_delivery(
    home, monkeypatch
):
    store = JobStore(home)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    holder, clock = _clock(t0)
    job = _job("post-effect-clock")
    add_job(store, job, now=t0 - timedelta(hours=2))

    def fake_execute(script, **kwargs):
        holder["now"] = t0 + timedelta(seconds=15)
        return ExecutionResult(exit_code=0, stdout="result")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = Ticker(
        store,
        home,
        now_fn=clock,
        lease_seconds=30.0,
        renew_interval=3600.0,
    ).tick()

    assert result.executed == [job.id]
    entry = json.loads(_outbox(home, job.id)[0].read_text(encoding="utf-8"))
    assert entry["status"] == "done"
    assert entry["created_at"] == (t0 + timedelta(seconds=15)).isoformat()
    assert entry["last_attempt_at"] == (t0 + timedelta(seconds=15)).isoformat()
    assert entry["updated_at"] == (t0 + timedelta(seconds=15)).isoformat()
