"""Тесты повторов и терминальных состояний outbox доставки cron (0.26).

Проверяется только локальная доставка/заглушки, без сети. Время задаётся
через ``Ticker(now_fn=...)`` и управляемую переменную ``clock``.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from prokop.cron import delivery as delivery_module
from prokop.cron import ticker as ticker_module
from prokop.cron.delivery import DeliveryError
from prokop.cron.executor import ExecutionResult
from prokop.cron.model import Job
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore
from prokop.cron.ticker import OutboxPolicy, Ticker, add_job

T0 = datetime(2026, 1, 1, 12, 0, 0)


def _outbox_file(home: Path, job_id: str, run_id: str) -> Path:
    return Path(home) / "cron" / "outbox" / job_id / f"{run_id}.json"


def _write_entry(home: Path, job_id: str, run_id: str, **fields) -> Path:
    path = _outbox_file(home, job_id, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "job_id": job_id,
        "job_name": "задание",
        "run_id": run_id,
        "target": "локально",
        "payload": "результат",
        "status": "pending",
        "attempts": 0,
        "created_at": T0.isoformat(),
        "updated_at": T0.isoformat(),
        "delivered_path": None,
        "last_error": None,
    }
    entry.update(fields)
    path.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _read_entry(home: Path, job_id: str, run_id: str) -> dict:
    return json.loads(_outbox_file(home, job_id, run_id).read_text(encoding="utf-8"))


def _policy(**overrides) -> OutboxPolicy:
    base = {
        "max_attempts": 5,
        "base_backoff_seconds": 10.0,
        "max_backoff_seconds": 60.0,
        "ttl_seconds": 3600.0,
        "sending_lease_seconds": 60.0,
    }
    base.update(overrides)
    return OutboxPolicy(**base)


def _ticker(home: Path, clock: dict, policy: OutboxPolicy) -> Ticker:
    return Ticker(
        JobStore(home),
        home,
        now_fn=lambda: clock["now"],
        outbox_policy=policy,
    )


def test_outbox_policy_backoff_without_jitter():
    policy = _policy(base_backoff_seconds=10.0, max_backoff_seconds=60.0)

    assert policy.backoff_seconds(1) == 10.0
    assert policy.backoff_seconds(2) == 20.0
    assert policy.backoff_seconds(3) == 40.0
    assert policy.backoff_seconds(4) == 60.0
    assert policy.backoff_seconds(10) == 60.0


def test_outbox_backoff_persists_attempts_and_next_attempt(home, monkeypatch):
    policy = _policy()
    _write_entry(home, "j1", "r1")
    calls: list[str] = []

    def failing(job_arg, payload, *, home):
        calls.append(job_arg.id)
        raise DeliveryError("канал недоступен")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    clock = {"now": T0}

    result = _ticker(home, clock, policy).tick()
    assert calls == ["j1"]
    assert "j1" in result.delivery_errors
    assert "j1" in result.delivery_pending
    assert result.delivery_exhausted == []
    entry = _read_entry(home, "j1", "r1")
    assert entry["status"] == "failed"
    assert entry["attempts"] == 1
    assert entry["last_attempt_at"] == T0.isoformat()
    assert entry["next_attempt_at"] == (T0 + timedelta(seconds=10)).isoformat()
    assert entry["updated_at"] == T0.isoformat()
    assert "DeliveryError" in (entry["last_error"] or "")
    assert entry["duplicate_possible"] is False

    # До next_attempt_at повтор не выполняется, но запись остаётся pending.
    clock["now"] = T0 + timedelta(seconds=9)
    result_not_due = _ticker(home, clock, policy).tick()
    assert calls == ["j1"]
    assert result_not_due.delivery_errors == []
    assert "j1" in result_not_due.delivery_pending

    # Ровно в срок — вторая попытка, задержка 20 с (экспоненциальный backoff).
    clock["now"] = T0 + timedelta(seconds=10)
    result2 = _ticker(home, clock, policy).tick()
    assert calls == ["j1", "j1"]
    assert "j1" in result2.delivery_errors
    entry = _read_entry(home, "j1", "r1")
    assert entry["attempts"] == 2
    assert entry["next_attempt_at"] == (clock["now"] + timedelta(seconds=20)).isoformat()

    # Третья попытка: задержка 40 с.
    clock["now"] = T0 + timedelta(seconds=30)
    _ticker(home, clock, policy).tick()
    entry = _read_entry(home, "j1", "r1")
    assert entry["attempts"] == 3
    assert entry["next_attempt_at"] == (clock["now"] + timedelta(seconds=40)).isoformat()

    # Перезапуск: новый экземпляр тикера читает persisted attempts/next_attempt_at.
    clock["now"] = T0 + timedelta(seconds=69)
    _ticker(home, clock, policy).tick()
    assert len(calls) == 3
    clock["now"] = T0 + timedelta(seconds=70)
    _ticker(home, clock, policy).tick()
    assert len(calls) == 4
    entry = _read_entry(home, "j1", "r1")
    assert entry["attempts"] == 4
    # Четвёртая задержка ограничена потолком 60 с.
    assert entry["next_attempt_at"] == (clock["now"] + timedelta(seconds=60)).isoformat()


def test_outbox_max_attempts_gives_diagnosable_terminal_state(home, monkeypatch):
    policy = _policy(max_attempts=3, base_backoff_seconds=1.0, max_backoff_seconds=60.0)
    _write_entry(home, "j1", "r1")
    calls: list[str] = []

    def failing(job_arg, payload, *, home):
        calls.append(job_arg.id)
        raise DeliveryError("канал недоступен")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    clock = {"now": T0}

    _ticker(home, clock, policy).tick()
    clock["now"] = T0 + timedelta(seconds=1)
    _ticker(home, clock, policy).tick()
    clock["now"] = T0 + timedelta(seconds=3)
    result = _ticker(home, clock, policy).tick()

    assert calls == ["j1", "j1", "j1"]
    assert "j1" in result.delivery_errors
    assert "j1" in result.delivery_exhausted
    assert "j1" not in result.delivery_pending
    assert any("max_attempts" in warning for warning in result.warnings)

    entry = _read_entry(home, "j1", "r1")
    assert entry["status"] == "dead"
    assert entry["terminal_reason"] == "max_attempts"
    assert entry["terminal_at"] == clock["now"].isoformat()
    assert entry["attempts"] == 3
    assert entry["next_attempt_at"] is None
    assert "DeliveryError" in (entry["last_error"] or "")

    # Терминальная запись больше не отправляется, но остаётся диагностируемой.
    clock["now"] = T0 + timedelta(hours=2)
    result2 = _ticker(home, clock, policy).tick()
    assert len(calls) == 3
    assert result2.delivery_errors == []
    assert result2.delivery_pending == []
    assert result2.delivery_exhausted == ["j1"]
    assert _read_entry(home, "j1", "r1")["status"] == "dead"


def test_outbox_ttl_stops_retries_with_terminal_reason(home, monkeypatch):
    policy = _policy(
        max_attempts=10,
        base_backoff_seconds=5.0,
        max_backoff_seconds=100.0,
        ttl_seconds=12.0,
    )
    _write_entry(home, "j1", "r1")

    def failing(job_arg, payload, *, home):
        raise DeliveryError("канал недоступен")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    clock = {"now": T0}

    _ticker(home, clock, policy).tick()
    clock["now"] = T0 + timedelta(seconds=5)
    result = _ticker(home, clock, policy).tick()

    # Следующий повтор (t0+15) уже за пределами TTL (t0+12) — прекращаем.
    assert "j1" in result.delivery_exhausted
    assert "j1" not in result.delivery_pending
    entry = _read_entry(home, "j1", "r1")
    assert entry["status"] == "dead"
    assert entry["terminal_reason"] == "ttl_expired"
    assert entry["terminal_at"] == clock["now"].isoformat()
    assert entry["next_attempt_at"] is None
    assert entry["attempts"] == 2


def test_outbox_ttl_expires_untried_entry(home, monkeypatch):
    policy = _policy(ttl_seconds=100.0)
    _write_entry(home, "j1", "r1", created_at=T0.isoformat())
    calls: list[str] = []

    def fake_deliver(job_arg, payload, *, home):
        calls.append(job_arg.id)
        return "path"

    monkeypatch.setattr(delivery_module, "deliver_result", fake_deliver)
    clock = {"now": T0 + timedelta(seconds=100)}
    result = _ticker(home, clock, policy).tick()

    assert calls == []
    assert "j1" in result.delivery_exhausted
    assert "j1" not in result.delivery_pending
    assert result.delivery_errors == []
    entry = _read_entry(home, "j1", "r1")
    assert entry["status"] == "dead"
    assert entry["terminal_reason"] == "ttl_expired"
    assert entry["attempts"] == 0
    assert any("ttl_expired" in warning for warning in result.warnings)


def test_outbox_restart_continues_after_backoff_and_delivers(home, monkeypatch):
    policy = _policy(base_backoff_seconds=10.0)
    _write_entry(home, "j1", "r1", payload="после рестарта")
    real_deliver = delivery_module.deliver_result
    state = {"fail": True}

    def flaky(job_arg, payload, *, home):
        if state["fail"]:
            raise DeliveryError("временный сбой")
        return real_deliver(job_arg, payload, home=home)

    monkeypatch.setattr(delivery_module, "deliver_result", flaky)
    clock = {"now": T0}
    _ticker(home, clock, policy).tick()

    # Рестарт до срока повтора — попытки не тратятся.
    state["fail"] = False
    clock["now"] = T0 + timedelta(seconds=5)
    _ticker(home, clock, policy).tick()
    outputs = list((home / "cron" / "outputs" / "j1").glob("*.txt"))
    assert outputs == []

    # Рестарт после срока — доставка завершается, счётчик попыток накоплен.
    clock["now"] = T0 + timedelta(seconds=10)
    result = _ticker(home, clock, policy).tick()
    assert result.delivery_errors == []
    assert result.delivery_pending == []
    outputs = list((home / "cron" / "outputs" / "j1").glob("*.txt"))
    assert len(outputs) == 1
    assert outputs[0].read_text(encoding="utf-8") == "после рестарта"
    entry = _read_entry(home, "j1", "r1")
    assert entry["status"] == "done"
    assert entry["attempts"] == 2
    assert entry["next_attempt_at"] is None
    assert entry["delivered_path"]
    assert entry["terminal_reason"] is None


def test_outbox_legacy_entries_without_new_fields_are_retried(home):
    # Запись в формате 0.24/старше: без next_attempt_at/terminal_*/claim/флага дубля.
    legacy_failed = {
        "job_id": "leg",
        "job_name": "старое",
        "run_id": "r1",
        "target": "локально",
        "payload": "legacy-result",
        "status": "failed",
        "attempts": 1,
        "created_at": T0.isoformat(),
        "updated_at": T0.isoformat(),
        "delivered_path": None,
        "last_error": "DeliveryError: old",
    }
    path = _outbox_file(home, "leg", "r1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(legacy_failed, ensure_ascii=False), encoding="utf-8")

    # Совсем старая запись без attempts/created_at/updated_at.
    old_pending = {
        "job_id": "old",
        "job_name": "древнее",
        "run_id": "r2",
        "target": "local",
        "payload": "old-result",
        "status": "pending",
    }
    old_path = _outbox_file(home, "old", "r2")
    old_path.parent.mkdir(parents=True, exist_ok=True)
    old_path.write_text(json.dumps(old_pending, ensure_ascii=False), encoding="utf-8")

    # Уже доставленная legacy-запись не трогается.
    done_legacy = {
        "job_id": "done",
        "job_name": "готово",
        "run_id": "r3",
        "target": "локально",
        "payload": "done-result",
        "status": "done",
        "attempts": 1,
        "created_at": T0.isoformat(),
        "updated_at": T0.isoformat(),
        "delivered_path": "x",
        "last_error": None,
    }
    done_path = _outbox_file(home, "done", "r3")
    done_path.parent.mkdir(parents=True, exist_ok=True)
    done_path.write_text(json.dumps(done_legacy, ensure_ascii=False), encoding="utf-8")
    done_before = done_path.read_bytes()

    clock = {"now": T0 + timedelta(seconds=30)}
    result = _ticker(home, clock, _policy()).tick()

    assert result.delivery_errors == []
    assert result.delivery_pending == []
    assert result.delivery_exhausted == []

    entry = _read_entry(home, "leg", "r1")
    assert entry["status"] == "done"
    assert entry["attempts"] == 2
    assert entry["duplicate_possible"] is False
    assert entry["next_attempt_at"] is None
    assert entry.get("claim_id") is None
    assert (home / "cron" / "outputs" / "leg" / "r1.txt").read_text(
        encoding="utf-8"
    ) == "legacy-result"

    old_entry = _read_entry(home, "old", "r2")
    assert old_entry["status"] == "done"
    assert old_entry["attempts"] == 1
    assert old_entry["created_at"], "legacy-запись нормализуется при записи"
    assert (home / "cron" / "outputs" / "old" / "r2.txt").read_text(
        encoding="utf-8"
    ) == "old-result"

    assert done_path.read_bytes() == done_before
    assert not (home / "cron" / "outputs" / "done").exists()


def test_outbox_parallel_senders_claim_entry_once(home, monkeypatch):
    policy = _policy(sending_lease_seconds=60.0)
    _write_entry(home, "par", "r1", payload="один раз")
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []
    snapshots: list[dict] = []

    def blocking_deliver(job_arg, payload, *, home):
        calls.append(job_arg.id)
        entry_path = _outbox_file(home, job_arg.id, job_arg.run_id or "")
        snapshots.append(json.loads(entry_path.read_text(encoding="utf-8")))
        started.set()
        assert release.wait(timeout=10)
        return str(Path(home) / "delivered.txt")

    monkeypatch.setattr(delivery_module, "deliver_result", blocking_deliver)
    clock = {"now": T0}
    first_results = []
    errors: list[BaseException] = []

    def run_first():
        try:
            first_results.append(_ticker(home, clock, policy).tick())
        except Exception as exc:  # noqa: BLE001 - pragma: no cover - диагностика потока
            errors.append(exc)

    thread = threading.Thread(target=run_first)
    thread.start()
    try:
        assert started.wait(timeout=10), "первый отправитель не дошёл до доставки"

        # Пока первый отправитель «в полёте», запись уже persisted как sending.
        assert snapshots and snapshots[0]["status"] == "sending"
        assert snapshots[0]["attempts"] == 1
        assert snapshots[0]["claim_id"]

        # Второй отправитель видит живой claim и не отправляет дубль.
        second = _ticker(home, clock, policy).tick()
        assert calls == ["par"]
        assert second.delivery_errors == []
        assert "par" in second.delivery_pending
        assert second.delivery_exhausted == []
    finally:
        release.set()
        thread.join(timeout=10)

    assert errors == []
    assert len(calls) == 1
    assert not thread.is_alive()
    assert first_results and first_results[0].delivery_errors == []
    entry = _read_entry(home, "par", "r1")
    assert entry["status"] == "done"
    assert entry["attempts"] == 1
    assert entry["claim_id"] is None
    assert entry["delivered_path"].endswith("delivered.txt")


def test_outbox_crash_after_send_marks_possible_duplicate(home):
    policy = _policy(
        base_backoff_seconds=10.0,
        max_attempts=5,
        sending_lease_seconds=30.0,
    )
    _write_entry(
        home,
        "crash",
        "r1",
        payload="после падения",
        status="sending",
        attempts=1,
        last_attempt_at=T0.isoformat(),
        next_attempt_at=None,
        claim_id="dead-sender",
        claimed_at=T0.isoformat(),
        duplicate_possible=False,
    )
    clock = {"now": T0 + timedelta(seconds=31)}

    # Аренда отправителя истекла: фиксируем потерю отправителя и возможный дубль.
    result = _ticker(home, clock, policy).tick()
    assert not list((home / "cron" / "outputs" / "crash").glob("*.txt"))
    assert "crash" in result.delivery_errors
    assert "crash" in result.delivery_pending
    assert result.delivery_exhausted == []
    assert any("дубл" in warning.lower() for warning in result.warnings)
    entry = _read_entry(home, "crash", "r1")
    assert entry["status"] == "failed"
    assert entry["attempts"] == 1
    assert entry["duplicate_possible"] is True
    assert entry["last_error"] and "sender_lost" in entry["last_error"]
    assert entry["claim_id"] is None
    assert entry["claimed_at"] is None
    assert entry["next_attempt_at"] == (clock["now"] + timedelta(seconds=10)).isoformat()

    # Повтор после backoff выполняется at-least-once; флаг возможного дубля сохранён.
    clock["now"] = clock["now"] + timedelta(seconds=10)
    result2 = _ticker(home, clock, policy).tick()
    assert result2.delivery_errors == []
    assert result2.delivery_pending == []
    outputs = list((home / "cron" / "outputs" / "crash").glob("*.txt"))
    assert len(outputs) == 1
    assert outputs[0].read_text(encoding="utf-8") == "после падения"
    entry = _read_entry(home, "crash", "r1")
    assert entry["status"] == "done"
    assert entry["attempts"] == 2
    assert entry["duplicate_possible"] is True
    assert entry["delivered_path"]


def test_outbox_crashed_after_send_at_limit_is_exhausted(home, monkeypatch):
    policy = _policy(max_attempts=2, sending_lease_seconds=30.0)
    _write_entry(
        home,
        "crash2",
        "r1",
        status="sending",
        attempts=2,
        claim_id="dead-sender",
        claimed_at=T0.isoformat(),
        last_attempt_at=T0.isoformat(),
        next_attempt_at=None,
        duplicate_possible=False,
    )
    calls: list[str] = []

    def fake_deliver(job_arg, payload, *, home):
        calls.append(job_arg.id)
        return "path"

    monkeypatch.setattr(delivery_module, "deliver_result", fake_deliver)
    clock = {"now": T0 + timedelta(seconds=31)}
    result = _ticker(home, clock, policy).tick()

    assert calls == []
    assert "crash2" in result.delivery_exhausted
    assert "crash2" not in result.delivery_pending
    entry = _read_entry(home, "crash2", "r1")
    assert entry["status"] == "dead"
    assert entry["terminal_reason"] == "max_attempts"
    assert entry["duplicate_possible"] is True
    assert entry["claim_id"] is None


def test_outbox_corrupt_entry_does_not_block_other_entries(home):
    bad = _outbox_file(home, "bad", "r1")
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text("{not json", encoding="utf-8")
    _write_entry(home, "good", "r1", payload="ok")

    clock = {"now": T0}
    result = _ticker(home, clock, _policy()).tick()

    assert result.delivery_errors == []
    entry = _read_entry(home, "good", "r1")
    assert entry["status"] == "done"
    assert (home / "cron" / "outputs" / "good" / "r1.txt").read_text(
        encoding="utf-8"
    ) == "ok"


def test_tick_result_has_delivery_exhausted_field(home):
    clock = {"now": T0}
    result = _ticker(home, clock, _policy()).tick()
    assert result.delivery_exhausted == []


def test_outbox_long_delivery_backoff_counts_from_error_moment(home, monkeypatch):
    policy = _policy(base_backoff_seconds=10.0)
    _write_entry(home, "long", "r1")
    clock = {"now": T0}
    calls: list[str] = []

    def slow_failing(job_arg, payload, *, home):
        calls.append(job_arg.id)
        # Доставка «заняла» 100 секунд и упала уже после этого момента.
        clock["now"] = T0 + timedelta(seconds=100)
        raise DeliveryError("канал недоступен")

    monkeypatch.setattr(delivery_module, "deliver_result", slow_failing)
    result = _ticker(home, clock, policy).tick()

    assert calls == ["long"]
    assert "long" in result.delivery_errors
    entry = _read_entry(home, "long", "r1")
    assert entry["last_attempt_at"] == T0.isoformat()
    assert entry["updated_at"] == (T0 + timedelta(seconds=100)).isoformat()
    # Backoff отсчитан от момента ошибки, а не от старта тика.
    assert entry["next_attempt_at"] == (T0 + timedelta(seconds=110)).isoformat()

    # Через 105 с после старта, но до 110 с после ошибки, повтора ещё нет.
    clock["now"] = T0 + timedelta(seconds=105)
    result2 = _ticker(home, clock, policy).tick()
    assert len(calls) == 1
    assert result2.delivery_errors == []
    assert "long" in result2.delivery_pending


def test_outbox_claim_uses_clock_at_claim_not_tick_start(home, monkeypatch):
    store = JobStore(home)
    job = Job(
        id="clocked",
        name="часы",
        no_agent=True,
        script="ignored",
        schedule=parse_schedule("1м"),
        delivery_target="локально",
    )
    add_job(store, job, now=T0 - timedelta(minutes=1))
    clock = {"now": T0}

    def fake_execute(script, **kwargs):
        # Скрипт выполняется 50 секунд: финализация и claim идут уже позже.
        clock["now"] = T0 + timedelta(seconds=50)
        return ExecutionResult(exit_code=0, stdout="clocked")

    monkeypatch.setattr(ticker_module, "execute_script", fake_execute)
    result = _ticker(home, clock, _policy()).tick()

    assert "clocked" in result.executed
    refreshed = store.get("clocked")
    assert refreshed.run_id
    entry = _read_entry(home, "clocked", refreshed.run_id)
    expected = (T0 + timedelta(seconds=50)).isoformat()
    assert entry["status"] == "done"
    assert entry["created_at"] == expected
    assert entry["last_attempt_at"] == expected
    assert entry["updated_at"] == expected


def test_outbox_timezone_aware_legacy_timestamps_are_compatible(home):
    _write_entry(
        home,
        "tz",
        "r1",
        status="failed",
        attempts=1,
        created_at=T0.isoformat(),
        next_attempt_at="2000-01-01T00:00:00Z",
        last_attempt_at="2025-12-31T21:00:00+03:00",
        updated_at="2000-01-01T00:00:00Z",
    )
    clock = {"now": T0}
    result = _ticker(home, clock, _policy()).tick()

    assert result.delivery_errors == []
    entry = _read_entry(home, "tz", "r1")
    assert entry["status"] == "done"
    assert entry["attempts"] == 2
    assert (home / "cron" / "outputs" / "tz" / "r1.txt").read_text(
        encoding="utf-8"
    ) == "результат"


def test_outbox_timezone_aware_stale_sending_recovers(home):
    _write_entry(
        home,
        "tzs",
        "r1",
        status="sending",
        attempts=1,
        created_at=T0.isoformat(),
        claimed_at="2000-01-01T00:00:00Z",
        last_attempt_at="2000-01-01T00:00:00Z",
        claim_id="dead-sender",
    )
    clock = {"now": T0}
    result = _ticker(home, clock, _policy()).tick()

    assert "tzs" in result.delivery_errors
    entry = _read_entry(home, "tzs", "r1")
    assert entry["status"] == "failed"
    assert entry["duplicate_possible"] is True
    assert entry["next_attempt_at"] == (T0 + timedelta(seconds=10)).isoformat()


def test_outbox_aware_now_with_naive_legacy_timestamps(home):
    _write_entry(
        home,
        "tzn",
        "r1",
        status="failed",
        attempts=1,
        created_at=T0.isoformat(),
        next_attempt_at=T0.isoformat(),
    )
    clock = {"now": T0.replace(tzinfo=UTC)}
    result = _ticker(home, clock, _policy()).tick()

    assert result.delivery_errors == []
    assert _read_entry(home, "tzn", "r1")["status"] == "done"


def test_outbox_done_dead_and_not_due_entries_skip_global_lock(home, monkeypatch):
    _write_entry(home, "done1", "r1", status="done", attempts=1, delivered_path="x")
    _write_entry(
        home,
        "dead1",
        "r1",
        status="dead",
        attempts=5,
        terminal_reason="max_attempts",
        terminal_at=T0.isoformat(),
    )
    _write_entry(
        home,
        "wait1",
        "r1",
        status="failed",
        attempts=1,
        created_at=T0.isoformat(),
        next_attempt_at=(T0 + timedelta(seconds=100)).isoformat(),
    )
    original = Ticker._outbox_locked
    calls = {"n": 0}

    @contextmanager
    def counting(self):
        calls["n"] += 1
        with original(self):
            yield

    monkeypatch.setattr(Ticker, "_outbox_locked", counting)
    clock = {"now": T0}
    result = _ticker(home, clock, _policy()).tick()

    assert calls["n"] == 0, "done/dead/не-по-сроку не должны брать global lock"
    assert result.delivery_pending == ["wait1"]
    assert result.delivery_exhausted == ["dead1"]
    assert result.delivery_errors == []


def test_outbox_last_error_stores_only_exception_class(home, monkeypatch):
    _write_entry(home, "sec", "r1")

    class SecretFailure(Exception):
        pass

    def failing(job_arg, payload, *, home):
        raise SecretFailure("Authorization: Bearer SECRET_TOKEN_123")

    monkeypatch.setattr(delivery_module, "deliver_result", failing)
    clock = {"now": T0}
    _ticker(home, clock, _policy()).tick()

    entry = _read_entry(home, "sec", "r1")
    assert entry["last_error"] == "SecretFailure"
    raw = _outbox_file(home, "sec", "r1").read_text(encoding="utf-8")
    assert "SECRET_TOKEN_123" not in raw
    assert "Bearer" not in raw
