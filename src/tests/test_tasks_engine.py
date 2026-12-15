"""Тесты движка Task Engine (TE-03): фейковый runner и фейковые часы.

Без сети и без вызова модели: проверяются исходы ``done/failed/paused``,
изоляция ошибок runner'а, ``enabled=false``, лимит ``max_parallel``, дедлайн,
пауза/продолжение, аренда/восстановление, ``retry``, конкурентный ``claim`` и
доставка бюджетов в runner.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from prokop.tasks.config import TasksConfig
from prokop.tasks.engine import (
    OUTCOME_STATUSES,
    RunResult,
    TaskBusyError,
    TaskEngine,
    TaskRunOutcome,
    TaskRunner,
)
from prokop.tasks.model import TaskError
from prokop.tasks.store import TaskStore


# --- фейковые часы и runner ------------------------------------------------


class FakeClock:
    def __init__(self, start: str = "2026-12-15T12:00:00+00:00") -> None:
        self.current = datetime.fromisoformat(start)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


class FakeRunner:
    """Фейковый исполнитель: записывает вызовы и отдаёт сценарий по id."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.resumes: list[dict] = []
        self.run_script: dict = {}
        self.resume_script: dict = {}
        self.default_run = TaskRunOutcome(status="done", response="готово")
        self.default_resume = TaskRunOutcome(status="done", response="продолжено")
        self._lock = threading.Lock()

    def run(self, task) -> TaskRunOutcome:
        prompt_path = getattr(task, "prompt_path", None)
        record = {
            "task_id": task.task_id,
            "status": task.status,
            "title": task.title,
            "goal_file": prompt_path,
            "budget": task.budget,
            "deadline": task.deadline,
            "max_wall_s": getattr(task, "max_wall_s", None),
            "max_cost": getattr(task, "max_cost", None),
            "prompt_exists": bool(prompt_path and Path(prompt_path).exists()),
        }
        with self._lock:
            self.calls.append(record)
        item = self.run_script.get(task.task_id, self.default_run)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(task)
        return item

    def resume(self, task, *, approved: bool = True, note: str = "") -> TaskRunOutcome:
        record = {
            "task_id": task.task_id,
            "approved": approved,
            "note": note,
            "status": task.status,
            "attempts": task.attempts,
            "gate_id": task.gate_id,
            "max_wall_s": getattr(task, "max_wall_s", None),
            "budget": task.budget,
        }
        with self._lock:
            self.resumes.append(record)
        item = self.resume_script.get(task.task_id, self.default_resume)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(task)
        return item


def make_engine(
    tmp_path: Path,
    *,
    enabled: bool = True,
    runner: FakeRunner | None = None,
    clock: FakeClock | None = None,
    **config_kwargs,
) -> tuple[TaskEngine, FakeRunner, FakeClock, TaskStore]:
    store = TaskStore(root=tmp_path / "tasks")
    runner = runner or FakeRunner()
    clock = clock or FakeClock()
    defaults = dict(enabled=enabled)
    defaults.update(config_kwargs)
    config = TasksConfig(**defaults)
    engine = TaskEngine(store, config, runner, now_fn=clock)
    return engine, runner, clock, store


# --- конфигурация/протокол -------------------------------------------------


def test_engine_accepts_raw_config_dict_and_runner_protocol(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    runner = FakeRunner()
    assert isinstance(runner, TaskRunner)
    engine = TaskEngine(store, {"enabled": False}, runner)
    assert isinstance(engine.config, TasksConfig)
    assert engine.config.enabled is False
    assert TaskEngine(store, None, runner).config == TasksConfig()
    assert OUTCOME_STATUSES == ("done", "failed", "paused")


def test_outcome_and_result_to_dict():
    outcome = TaskRunOutcome(
        status="done",
        response="текст",
        session_id="s1",
        tokens_in=1,
        tokens_out=2,
        cost=0.5,
        api_calls=3,
    )
    data = outcome.to_dict()
    assert data["status"] == "done" and data["response"] == "текст"
    assert data["tokens_in"] == 1 and data["tokens_out"] == 2 and data["cost"] == 0.5
    result = RunResult(ran=False, reason="empty")
    assert result.status is None
    dumped = result.to_dict()
    assert dumped["ran"] is False and dumped["reason"] == "empty"
    assert dumped["task"] is None and dumped["outcome"] is None and dumped["status"] is None
    with pytest.raises(TaskError):
        TaskRunOutcome(status="unknown")


# --- enabled=false и локальные команды -------------------------------------


def test_disabled_engine_blocks_run_run_next_resume(tmp_path):
    engine, runner, _, store = make_engine(tmp_path, enabled=False)
    task = engine.add("t1", "Задача", "цель")
    assert task.status == "planned"
    assert [t.task_id for t in engine.list()] == ["t1"]
    assert engine.show("t1").task_id == "t1"
    assert runner.calls == [] and runner.resumes == []

    with pytest.raises(TaskError) as excinfo:
        engine.run("t1")
    assert "tasks.enabled" in str(excinfo.value)
    with pytest.raises(TaskError):
        engine.run_next()
    # waiting для resume
    store.claim("t1")
    store.mark_waiting("t1", gate_id="g1")
    with pytest.raises(TaskError):
        engine.resume("t1")
    assert runner.calls == [] and runner.resumes == []
    assert store.get("t1").status == "waiting"


def test_add_uses_config_defaults_and_validates(tmp_path):
    engine, _, _, _ = make_engine(tmp_path, max_attempts=3, review=True)
    task = engine.add("t1", "A", "g")
    assert task.max_attempts == 3
    assert task.review is True
    overridden = engine.add("t2", "B", max_attempts=1, review=False)
    assert overridden.max_attempts == 1
    assert overridden.review is False
    with pytest.raises(TaskError):
        engine.add("t3", "C", executor="graph")
    with pytest.raises(TaskError):
        engine.add("t1", "Дубль")
    assert engine.show("t1").task_id == "t1"
    with pytest.raises(TaskError):
        engine.show("missing")


# --- успех, review, поля результата ---------------------------------------


def test_success_completes_task(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add(
        "t1",
        "Собрать отчёт",
        "Собери отчёт по продажам",
        budget=1.5,
        deadline="2026-12-15T13:00:00+00:00",
    )
    runner.run_script["t1"] = TaskRunOutcome(
        status="done",
        response="Итоговый отчёт",
        session_id="s1",
        turn_id="u1",
        run_id="r1",
        tokens_in=11,
        tokens_out=22,
        cost=0.25,
        api_calls=3,
    )
    result = engine.run("t1")
    assert isinstance(result, RunResult)
    assert result.ran is True and result.reason is None
    task = result.task
    assert task.status == "completed"
    assert task.attempts == 1
    assert (task.session_id, task.turn_id, task.run_id) == ("s1", "u1", "r1")
    assert (task.tokens_in, task.tokens_out, task.cost, task.api_calls) == (11, 22, 0.25, 3)
    assert task.result_path == str(store.result_path("t1"))
    assert store.result_text("t1") == "Итоговый отчёт"
    assert len(runner.calls) == 1
    assert [e["type"] for e in store.journal.read("t1")] == [
        "task_added",
        "claimed",
        "completed",
    ]


def test_run_next_priority_and_empty(tmp_path):
    engine, runner, _, _ = make_engine(tmp_path)
    engine.add("low", "Низкий", priority=0)
    engine.add("high1", "Высокий 1", priority=5)
    engine.add("high2", "Высокий 2", priority=5)
    assert engine.next_task().task_id == "high1"

    first = engine.run_next()
    assert first.ran is True and first.task.task_id == "high1"
    second = engine.run_next()
    assert second.task.task_id == "high2"
    third = engine.run_next()
    assert third.task.task_id == "low"
    empty = engine.run_next()
    assert empty.ran is False and empty.reason == "empty"
    assert empty.task is None and empty.outcome is None
    assert engine.next_task() is None
    assert [c["task_id"] for c in runner.calls] == ["high1", "high2", "low"]


def test_review_then_accept_unblocks_dependents(tmp_path):
    engine, _, _, store = make_engine(tmp_path)
    engine.add("a", "A", review=True)
    engine.add("b", "B", needs=["a"])
    engine.add("c", "C", needs=["b"])

    result = engine.run("a")
    assert result.task.status == "review"
    assert store.result_text("a") is not None
    assert store.get("b").status == "created"
    # повторный run по review → занята/ждёт человека
    with pytest.raises(TaskBusyError):
        engine.run("a")
    # зависимая b ещё created → run_next пуст
    assert engine.run_next().reason == "empty"

    accepted = engine.accept("a", note="принято")
    assert accepted.status == "completed"
    assert accepted.note == "принято"
    assert store.get("b").status == "planned"
    assert store.get("c").status == "created"

    assert engine.run_next().task.task_id == "b"
    assert store.get("c").status == "planned"


def test_review_reject_marks_failed_and_keeps_dependents(tmp_path):
    engine, _, _, store = make_engine(tmp_path)
    engine.add("a", "A", review=True)
    engine.add("b", "B", needs=["a"])
    engine.run("a")
    rejected = engine.reject("a", "не соответствует ТЗ")
    assert rejected.status == "failed"
    assert rejected.error == "не соответствует ТЗ"
    assert store.get("b").status == "created"
    with pytest.raises(TaskError):
        engine.reject("b", "нельзя")


# --- изоляция ошибок runner'а ----------------------------------------------


def test_runner_exception_isolated_and_next_task_runs(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    canary = "sk-canary-TE03-SECRET-1234567890"
    engine.add("bad", "Плохая")
    engine.add("good", "Хорошая")
    engine.add("dep", "Зависимая", needs=["bad"])
    runner.run_script["bad"] = RuntimeError(f"сломалось: Authorization: Bearer {canary}")
    runner.run_script["good"] = TaskRunOutcome(status="done", response="ок")
    runner.default_run = TaskRunOutcome(status="done", response="ок")

    result = engine.run_next()
    assert result.ran is True
    assert result.task.task_id == "bad"
    assert result.task.status == "failed"
    assert result.task.attempts == 1
    assert result.task.finished_at is not None
    assert result.outcome.status == "failed"
    assert result.outcome.error is not None
    assert "RuntimeError" in result.outcome.error
    assert canary not in result.outcome.error
    assert result.task.error is not None and canary not in result.task.error
    assert "***" in result.task.error
    # исключение не вылетело из run_next, следующая независимая задача исполняется
    second = engine.run_next()
    assert second.ran is True and second.task.task_id == "good"
    assert second.task.status == "completed"
    # зависимая осталась created
    assert store.get("dep").status == "created"
    assert [c["task_id"] for c in runner.calls] == ["bad", "good"]


def test_explicit_run_runner_exception_returns_failed_result(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("bad", "Плохая")
    runner.run_script["bad"] = ValueError("x" * 1000 + " sk-canary-abcdefghij123456")
    result = engine.run("bad")
    assert result.ran is True
    assert result.task.status == "failed"
    assert result.outcome.status == "failed"
    assert result.task.error is not None
    assert len(result.task.error) <= 500
    assert "sk-canary" not in result.task.error
    assert "ValueError" in result.task.error
    stored = store.get("bad")
    assert stored.status == "failed" and stored.error is not None


def test_failed_outcome_stores_fields_and_error(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "A", max_attempts=2)
    runner.run_script["t1"] = TaskRunOutcome(
        status="failed",
        error="упало sk-canary-outcome-1234567890",
        session_id="s1",
        turn_id="u1",
        run_id="r1",
        tokens_in=3,
        tokens_out=4,
        cost=0.1,
        api_calls=1,
    )
    result = engine.run("t1")
    assert result.task.status == "failed"
    assert result.task.error is not None and "sk-canary" not in result.task.error
    assert "***" in result.task.error
    assert (
        result.task.tokens_in,
        result.task.tokens_out,
        result.task.cost,
        result.task.api_calls,
    ) == (3, 4, 0.1, 1)
    assert result.task.error == store.get("t1").error


@pytest.mark.parametrize("bad_outcome", [None, "строка", 42])
def test_invalid_runner_outcome_becomes_failed(tmp_path, bad_outcome):
    engine, runner, _, _ = make_engine(tmp_path)
    engine.add("t1", "A")
    runner.default_run = bad_outcome
    result = engine.run("t1")
    assert result.task.status == "failed"
    assert result.outcome.status == "failed"
    assert "TaskRunOutcome" in result.outcome.error


def test_runner_outcome_with_bad_status_raises_inside_and_isolated(tmp_path):
    engine, runner, _, _ = make_engine(tmp_path)
    engine.add("t1", "A")

    def broken(task):
        return TaskRunOutcome(status="weird")

    runner.run_script["t1"] = broken
    result = engine.run("t1")
    assert result.task.status == "failed"
    assert result.outcome.status == "failed"
    assert "TaskError" in result.outcome.error


# --- пауза и resume ---------------------------------------------------------


def test_pause_on_gate_and_resume(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "С гейтом", "цель")
    runner.run_script["t1"] = TaskRunOutcome(
        status="paused",
        gate_id="g-1",
        turn_id="u-1",
        session_id="s-1",
        run_id="r-1",
    )
    paused = engine.run("t1")
    assert paused.ran is True
    task = paused.task
    assert task.status == "waiting"
    assert (task.gate_id, task.turn_id, task.session_id, task.run_id) == (
        "g-1",
        "u-1",
        "s-1",
        "r-1",
    )
    assert task.attempts == 1
    assert task.pid is None and task.lease_until is None

    runner.resume_script["t1"] = TaskRunOutcome(status="done", response="после гейта")
    resumed = engine.resume("t1", approved=True, note="да, подтверждаю")
    assert resumed.ran is True
    assert resumed.task.status == "completed"
    assert store.result_text("t1") == "после гейта"
    assert resumed.task.attempts == 1  # продолжение того же захода
    assert len(runner.resumes) == 1
    rec = runner.resumes[0]
    assert rec["task_id"] == "t1"
    assert rec["approved"] is True
    assert rec["note"] == "да, подтверждаю"
    assert rec["status"] == "running"
    assert rec["gate_id"] == "g-1"


def test_repeated_pause_returns_to_waiting(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "Два гейта")
    runner.run_script["t1"] = TaskRunOutcome(status="paused", gate_id="g1", turn_id="u1")
    runner.resume_script["t1"] = TaskRunOutcome(status="paused", gate_id="g2", turn_id="u2")
    first = engine.run("t1")
    assert first.task.status == "waiting" and first.task.gate_id == "g1"
    second = engine.resume("t1", approved=False, note="нет")
    assert second.task.status == "waiting"
    assert second.task.gate_id == "g2"
    assert second.task.turn_id == "u2"
    assert second.task.attempts == 1
    assert runner.resumes[0]["approved"] is False
    runner.resume_script["t1"] = TaskRunOutcome(status="done", response="финал")
    third = engine.resume("t1")
    assert third.task.status == "completed"
    assert len(runner.resumes) == 2
    assert store.result_text("t1") == "финал"


def test_resume_non_waiting_raises(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("planned", "P")
    with pytest.raises(TaskError):
        engine.resume("planned")
    engine.add("running", "R")
    store.claim("running", lease_until="2099-01-01T00:00:00+00:00")
    with pytest.raises(TaskError):
        engine.resume("running")
    engine.add("done", "D")
    engine.run("done")
    with pytest.raises(TaskError):
        engine.resume("done")
    with pytest.raises(TaskError):
        engine.resume("missing")
    assert runner.resumes == []


def test_resume_runner_exception_marks_failed(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "A")
    runner.run_script["t1"] = TaskRunOutcome(status="paused", gate_id="g1")
    engine.run("t1")
    runner.resume_script["t1"] = RuntimeError("сбой продолжения")
    result = engine.resume("t1")
    assert result.ran is True
    assert result.task.status == "failed"
    assert result.task.error is not None and "RuntimeError" in result.task.error
    assert store.result_text("t1") is None


def test_resume_done_review_and_failed_outcome(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "A", review=True)
    runner.run_script["t1"] = TaskRunOutcome(status="paused", gate_id="g1")
    engine.run("t1")
    runner.resume_script["t1"] = TaskRunOutcome(status="done", response="итог")
    resumed = engine.resume("t1")
    assert resumed.task.status == "review"  # review-флаг сохраняется
    engine.accept("t1")
    assert store.get("t1").status == "completed"

    engine.add("t2", "B")
    runner.run_script["t2"] = TaskRunOutcome(status="paused", gate_id="g2")
    engine.run("t2")
    runner.resume_script["t2"] = TaskRunOutcome(status="failed", error="отказ")
    failed = engine.resume("t2")
    assert failed.task.status == "failed"
    assert failed.task.error == "отказ"


# --- аренда, recover, retry -------------------------------------------------


def test_recover_restart_marks_stale_running_interrupted(tmp_path):
    engine1, runner1, clock, store = make_engine(tmp_path, stale_after_s=60)
    engine1.add("stale", "Упавшая")
    engine1.add("fresh", "Свежая")
    engine1.add("planned", "Новая")
    # имитируем два процесса: одна аренда протухла, вторая живая
    store.claim(
        "stale",
        now=clock.current.isoformat(),
        lease_until="2026-12-15T12:01:00+00:00",
    )
    store.claim(
        "fresh",
        now=clock.current.isoformat(),
        lease_until="2026-12-15T13:00:00+00:00",
    )
    clock.advance(minutes=5)

    # «рестарт»: новый движок на том же store и новых часах
    runner2 = FakeRunner()
    engine2 = TaskEngine(
        store, TasksConfig(enabled=True, stale_after_s=60), runner2, now_fn=clock
    )
    recovered = engine2.recover()
    assert recovered == ["stale"]
    stale = store.get("stale")
    assert stale.status == "failed"
    assert stale.error == "interrupted"
    assert stale.finished_at == clock.current.isoformat()
    assert stale.pid is None and stale.lease_until is None
    # живая аренда не тронута, автоповтора нет
    assert store.get("fresh").status == "running"
    with pytest.raises(TaskError):
        engine2.run("stale")
    assert runner1.calls == [] and runner2.calls == []
    # явный retry допустим при остатке попыток (max_attempts по умолчанию 1 → нет)
    with pytest.raises(TaskError):
        engine2.retry("stale")


def test_recover_stale_happens_before_run_and_frees_slot(tmp_path):
    engine, runner, clock, store = make_engine(
        tmp_path, max_parallel=1, stale_after_s=30
    )
    engine.add("crashed", "Упавшая", max_attempts=2)
    engine.add("next", "Следующая")
    store.claim(
        "crashed",
        now=clock.current.isoformat(),
        lease_until="2026-12-15T12:00:10+00:00",
    )
    clock.advance(seconds=20)
    result = engine.run_next()
    assert result.ran is True
    assert result.task.task_id == "next"
    assert result.task.status == "completed"
    crashed = store.get("crashed")
    assert crashed.status == "failed" and crashed.error == "interrupted"
    assert runner.calls[0]["task_id"] == "next"  # упавшая не перезапускается сама


def test_retry_limit(tmp_path):
    engine, runner, _, store = make_engine(tmp_path, max_attempts=2)
    engine.add("t1", "A")
    runner.run_script["t1"] = TaskRunOutcome(status="failed", error="раз")
    engine.run("t1")
    assert store.get("t1").status == "failed"
    assert engine.retry("t1").status == "planned"
    runner.run_script["t1"] = TaskRunOutcome(status="failed", error="два")
    engine.run("t1")
    assert store.get("t1").attempts == 2
    with pytest.raises(TaskError):
        engine.retry("t1")


# --- дедлайн ----------------------------------------------------------------


def test_deadline_in_past_fails_without_runner(tmp_path):
    engine, runner, clock, store = make_engine(tmp_path)
    engine.add("t1", "Просрочена", deadline="2026-12-15T11:00:00+00:00")
    result = engine.run("t1")
    assert result.ran is False
    assert result.reason == "deadline_exceeded"
    assert result.task.status == "failed"
    assert result.task.error == "deadline_exceeded"
    assert result.task.finished_at == clock.current.isoformat()
    assert runner.calls == []
    stored = store.get("t1")
    assert stored.status == "failed" and stored.error == "deadline_exceeded"


def test_deadline_in_past_via_run_next(tmp_path):
    engine, runner, _, _ = make_engine(tmp_path)
    engine.add("t1", "Просрочена", deadline="2026-12-15T11:00:00+00:00")
    result = engine.run_next()
    assert result.ran is False and result.reason == "deadline_exceeded"
    assert result.task.task_id == "t1"
    assert result.task.status == "failed"
    assert runner.calls == []


def test_deadline_in_future_runs(tmp_path):
    engine, runner, _, _ = make_engine(tmp_path)
    engine.add("t1", "В срок", deadline="2026-12-15T13:00:00+00:00")
    result = engine.run("t1")
    assert result.ran is True and result.task.status == "completed"
    assert len(runner.calls) == 1


# --- max_parallel -----------------------------------------------------------


def test_max_parallel_limit_blocks_run_and_run_next(tmp_path):
    engine, runner, clock, store = make_engine(
        tmp_path, max_parallel=1, stale_after_s=60
    )
    engine.add("busy", "Занятая")
    engine.add("waiting", "Ждущая")
    store.claim(
        "busy",
        now=clock.current.isoformat(),
        lease_until="2026-12-15T12:10:00+00:00",
    )
    assert runner.calls == []

    next_result = engine.run_next()
    assert next_result.ran is False and next_result.reason == "limit"
    assert next_result.task is None
    run_result = engine.run("waiting")
    assert run_result.ran is False and run_result.reason == "limit"
    assert run_result.task.task_id == "waiting"
    assert store.get("waiting").status == "planned"
    assert runner.calls == []

    # после истечения аренды слот освобождается: recover + запуск
    clock.advance(minutes=20)
    after = engine.run_next()
    assert after.ran is True
    assert after.task.task_id == "waiting"
    assert after.task.status == "completed"
    assert store.get("busy").status == "failed"
    assert [c["task_id"] for c in runner.calls] == ["waiting"]


def test_resume_respects_max_parallel(tmp_path):
    engine, runner, clock, store = make_engine(
        tmp_path, max_parallel=1, stale_after_s=600
    )
    engine.add("gated", "Пауза")
    runner.run_script["gated"] = TaskRunOutcome(status="paused", gate_id="g1")
    engine.run("gated")
    engine.add("other", "Другая")
    store.claim(
        "other",
        now=clock.current.isoformat(),
        lease_until="2026-12-15T14:00:00+00:00",
    )
    result = engine.resume("gated")
    assert result.ran is False and result.reason == "limit"
    assert store.get("gated").status == "waiting"
    assert runner.resumes == []


# --- терминальные и недопустимые статусы ----------------------------------


def test_run_rejects_terminal_and_non_planned(tmp_path):
    engine, runner, _, store = make_engine(tmp_path, max_parallel=2)
    engine.add("done", "Готово")
    engine.run("done")
    calls = len(runner.calls)
    with pytest.raises(TaskError) as excinfo:
        engine.run("done")
    assert "completed" in str(excinfo.value)
    assert len(runner.calls) == calls

    engine.add("p", "Пауза")
    engine.pause("p")
    with pytest.raises(TaskError):
        engine.run("p")
    engine.add("f", "Провал")
    store.claim("f")
    store.fail("f")
    with pytest.raises(TaskError):
        engine.run("f")
    engine.add("c", "Отмена")
    engine.cancel("c")
    with pytest.raises(TaskError):
        engine.run("c")
    engine.add("base", "База")
    engine.add("dep", "Зависимая", needs=["base"])
    with pytest.raises(TaskError):
        engine.run("dep")  # created
    with pytest.raises(TaskError):
        engine.run("missing")
    # running с живой арендой → TaskBusyError (подкласс TaskError)
    engine.add("busy", "Занятая")
    store.claim("busy", lease_until="2099-01-01T00:00:00+00:00")
    with pytest.raises(TaskBusyError):
        engine.run("busy")
    # review → TaskBusyError (ждёт человека)
    engine.add("rev", "Проверка", review=True)
    engine.run("rev")
    with pytest.raises(TaskError):
        engine.run("rev")


# --- бюджеты доходят до runner ---------------------------------------------


def test_budgets_and_prompt_path_reach_runner(tmp_path):
    engine, runner, _, store = make_engine(tmp_path, max_wall_s=77)
    engine.add(
        "t1",
        "Бюджетная",
        "Текст цели для хода",
        budget=2.5,
        deadline="2026-12-16T00:00:00+00:00",
    )
    engine.run("t1")
    assert len(runner.calls) == 1
    call = runner.calls[0]
    assert call["task_id"] == "t1"
    assert call["budget"] == 2.5
    assert call["max_cost"] == 2.5
    assert call["max_wall_s"] == 77
    assert call["deadline"] == "2026-12-16T00:00:00+00:00"
    assert call["status"] == "running"
    assert call["goal_file"] == str(store.prompt_path("t1"))
    assert call["prompt_exists"] is True
    assert store.prompt_text("t1") == "Текст цели для хода"


def test_per_task_max_wall_s_overrides_config(tmp_path):
    engine, runner, _, _ = make_engine(tmp_path, max_wall_s=77)
    engine.add("t1", "Свой потолок", "цель", max_wall_s=15, budget=1.0)
    engine.add("t2", "Из конфига", "цель")
    engine.run("t1")
    engine.run("t2")
    by_id = {call["task_id"]: call for call in runner.calls}
    assert by_id["t1"]["max_wall_s"] == 15
    assert by_id["t2"]["max_wall_s"] == 77
    with pytest.raises(TaskError):
        engine.add("t3", "Плохой потолок", max_wall_s=0)


def test_runner_gets_copy_not_store_state(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("t1", "Оригинал")

    def mutate(task):
        task.title = "Подменённый"
        task.budget = 999
        task.status = "cancelled"
        return TaskRunOutcome(status="done", response="ок")

    runner.run_script["t1"] = mutate
    result = engine.run("t1")
    assert result.task.status == "completed"
    assert result.task.title == "Оригинал"
    assert store.get("t1").title == "Оригинал"


# --- конкурентный запуск ----------------------------------------------------


def test_live_lease_second_engine_does_not_start_second_turn(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    config = TasksConfig(enabled=True, stale_after_s=600)
    clock = FakeClock()
    entered = threading.Event()
    release = threading.Event()

    class BlockingRunner(FakeRunner):
        def run(self, task):
            entered.set()
            release.wait(timeout=5)
            return super().run(task)

    runner1 = BlockingRunner()
    runner2 = FakeRunner()
    engine1 = TaskEngine(store, config, runner1, now_fn=clock)
    engine2 = TaskEngine(store, config, runner2, now_fn=clock)
    engine1.add("t1", "Долгая")

    holder: dict = {}

    def first():
        holder["result"] = engine1.run("t1")

    thread = threading.Thread(target=first)
    thread.start()
    assert entered.wait(timeout=5)
    try:
        with pytest.raises(TaskBusyError):
            engine2.run("t1")
        limited = engine2.run_next()  # max_parallel=1 занят
        assert limited.ran is False and limited.reason == "limit"
        assert runner2.calls == [] and runner2.resumes == []
    finally:
        release.set()
        thread.join(timeout=5)
    assert holder["result"].task.status == "completed"
    assert len(runner1.calls) == 1
    assert store.get("t1").attempts == 1


def test_parallel_claim_same_task_only_one_runner_call(tmp_path):
    store = TaskStore(root=tmp_path / "tasks")
    config = TasksConfig(enabled=True, stale_after_s=600)
    clock = FakeClock()
    engines = [TaskEngine(store, config, FakeRunner(), now_fn=clock) for _ in range(4)]
    engines[0].add("t1", "Гонка")

    barrier = threading.Barrier(4)
    results: list = []
    errors: list = []
    lock = threading.Lock()

    def worker(engine: TaskEngine):
        barrier.wait(timeout=5)
        try:
            outcome = engine.run("t1")
            with lock:
                results.append(outcome)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(eng,)) for eng in engines]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    total_calls = sum(len(eng.runner.calls) for eng in engines)
    assert total_calls == 1
    ran = [r for r in results if r.ran]
    assert len(ran) == 1
    assert len(results) + len(errors) == 4
    for exc in errors:
        assert isinstance(exc, TaskError)
    assert store.get("t1").status == "completed"
    assert store.get("t1").attempts == 1


# --- локальные действия и выборка -------------------------------------------


def test_local_actions_delegate_to_store(tmp_path):
    engine, runner, clock, store = make_engine(tmp_path, retention_days=30)
    engine.add("p", "Пауза")
    assert engine.pause("p").status == "paused"
    assert engine.cancel("p", note="не нужно").status == "cancelled"

    engine.add("r", "Проверка", review=True)
    engine.run("r")
    rejected = engine.reject("r", "плохо")
    assert rejected.status == "failed"
    assert store.get("r").error == "плохо"

    engine.add("done", "Готово")
    engine.run("done")
    clock.advance(days=40)
    removed = sorted(engine.prune())
    assert removed == ["done", "p", "r"]
    assert store.get("done") is None
    assert runner.calls  # runner вызывался только для review-задачи r


def test_prune_uses_clock_and_config(tmp_path):
    engine, _, clock, store = make_engine(tmp_path, retention_days=30)
    engine.add("done", "Готово")
    engine.run("done")
    engine.add("active", "Активная")
    clock.advance(days=10)
    assert engine.prune() == []
    clock.advance(days=25)
    assert engine.prune() == ["done"]
    assert store.get("active") is not None
    assert engine.prune(days=1, now="2027-01-01T00:00:00+00:00") == []


def test_run_next_promotes_ready_created(tmp_path):
    engine, runner, _, store = make_engine(tmp_path)
    engine.add("a", "A")
    engine.run("a")
    engine.add("b", "B", needs=["a"])  # добавлена после complete → created
    assert store.get("b").status == "created"
    result = engine.run_next()
    assert result.ran is True
    assert result.task.task_id == "b"
    assert result.task.status == "completed"
    assert [c["task_id"] for c in runner.calls] == ["a", "b"]


def test_next_task_skips_unmet_dependencies(tmp_path):
    engine, _, _, store = make_engine(tmp_path)
    engine.add("dep", "Зависимость")
    engine.add("child", "Ребёнок", needs=["dep"], priority=9)
    # искусственно: child planned, но dep не completed (нарушение инварианта)
    payload = json.loads(store.registry_path.read_text(encoding="utf-8"))
    for item in payload["tasks"]:
        if item["task_id"] == "child":
            item["status"] = "planned"
    store.registry_path.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    assert engine.next_task().task_id == "dep"
