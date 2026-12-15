"""Тесты модели Task Engine: статусы, переходы, зависимости, сериализация.

Без сети и без обращения к модели: только чистая модель задач.
"""

from __future__ import annotations

import pytest

from prokop.tasks import (
    EXECUTORS,
    FIELDS,
    STATUSES,
    TERMINAL,
    TRANSITIONS,
    Task,
    TaskError,
    can_transition,
    dependencies_ready,
    hash_goal,
    initial_status,
    validate_dependencies,
    validate_task_id,
    validate_transition,
)


def make_task(task_id: str = "t1", **kwargs) -> Task:
    kwargs.setdefault("title", "Задача")
    return Task(task_id=task_id, **kwargs)


# --- статусы и таблица переходов ------------------------------------------


def test_nine_statuses_and_three_terminal():
    assert len(STATUSES) == 9
    assert set(STATUSES) == {
        "created",
        "planned",
        "running",
        "waiting",
        "review",
        "completed",
        "failed",
        "cancelled",
        "paused",
    }
    assert TERMINAL == {"completed", "failed", "cancelled"}
    assert set(TRANSITIONS) == set(STATUSES)
    assert TRANSITIONS["completed"] == frozenset()
    assert TRANSITIONS["cancelled"] == frozenset()


def test_transition_table_matches_plan():
    assert TRANSITIONS["created"] == {"planned", "paused", "cancelled"}
    assert TRANSITIONS["planned"] == {"running", "paused", "cancelled"}
    assert TRANSITIONS["running"] == {"waiting", "review", "completed", "failed"}
    assert TRANSITIONS["waiting"] == {"running"}
    assert TRANSITIONS["review"] == {"completed", "failed", "cancelled"}
    assert TRANSITIONS["failed"] == {"planned"}
    assert TRANSITIONS["paused"] == {"created", "planned", "cancelled"}


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("created", "planned"),
        ("created", "paused"),
        ("created", "cancelled"),
        ("planned", "running"),
        ("planned", "paused"),
        ("planned", "cancelled"),
        ("running", "waiting"),
        ("running", "review"),
        ("running", "completed"),
        ("running", "failed"),
        ("waiting", "running"),
        ("review", "completed"),
        ("review", "failed"),
        ("review", "cancelled"),
        ("paused", "created"),
        ("paused", "planned"),
        ("paused", "cancelled"),
    ],
)
def test_allowed_transitions_pass(source, target):
    task = make_task(status=source, attempts=0, max_attempts=3)
    validate_transition(task, target)
    assert can_transition(task, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("created", "running"),
        ("created", "completed"),
        ("planned", "completed"),
        ("planned", "review"),
        ("running", "planned"),
        ("running", "paused"),
        ("running", "cancelled"),
        ("waiting", "completed"),
        ("waiting", "cancelled"),
        ("review", "planned"),
        ("completed", "planned"),
        ("completed", "failed"),
        ("cancelled", "planned"),
        ("paused", "running"),
        ("failed", "running"),
        ("failed", "cancelled"),
    ],
)
def test_forbidden_transitions_raise(source, target):
    task = make_task(status=source, attempts=0, max_attempts=3)
    with pytest.raises(TaskError):
        validate_transition(task, target)
    assert not can_transition(task, target)


def test_transition_to_same_or_unknown_status_rejected():
    task = make_task(status="planned")
    with pytest.raises(TaskError):
        validate_transition(task, "planned")
    with pytest.raises(TaskError):
        validate_transition(task, "done")


# --- условные переходы -----------------------------------------------------


def test_initial_status_depends_on_needs():
    assert initial_status([]) == "planned"
    assert initial_status(None) == "planned"
    assert initial_status(["a"]) == "created"


def test_created_to_planned_waits_for_completed_needs():
    dep = make_task("a", status="planned")
    task = make_task("b", needs=["a"])
    tasks = {"a": dep, "b": task}
    with pytest.raises(TaskError):
        validate_transition(task, "planned", dependencies=tasks)
    dep.status = "running"
    with pytest.raises(TaskError):
        validate_transition(task, "planned", dependencies=tasks)
    dep.status = "completed"
    validate_transition(task, "planned", dependencies=tasks)
    assert can_transition(task, "planned", dependencies=tasks)


def test_created_to_planned_without_dependencies_map_skips_readiness():
    task = make_task("b", needs=["a"])
    validate_transition(task, "planned")


def test_retry_failed_requires_attempts_left():
    task = make_task("a", status="failed", attempts=1, max_attempts=2)
    validate_transition(task, "planned")
    task.attempts = 2
    with pytest.raises(TaskError):
        validate_transition(task, "planned")
    assert not can_transition(task, "planned")


def test_retry_failed_checks_needs_when_dependencies_given():
    dep = make_task("z", status="running")
    task = make_task("a", status="failed", attempts=1, max_attempts=3, needs=["z"])
    tasks = {"z": dep, "a": task}
    assert not dependencies_ready(task, tasks)
    with pytest.raises(TaskError):
        validate_transition(task, "planned", dependencies=tasks)
    dep.status = "completed"
    validate_transition(task, "planned", dependencies=tasks)


def test_dependencies_ready_missing_dep_is_not_ready():
    task = make_task("a", needs=["ghost"])
    assert not dependencies_ready(task, {})


# --- id, цель, модель ------------------------------------------------------


@pytest.mark.parametrize("good", ["a", "task-1", "A.b_c-9", "x" * 64, "0abc"])
def test_validate_task_id_accepts(good):
    assert validate_task_id(good) == good


@pytest.mark.parametrize(
    "bad",
    ["", "..", "a..b", "../x", "-abc", ".abc", "_abc", "a/b", "a\\b", "a b", "x" * 65, "задача", None, 7],
)
def test_validate_task_id_rejects(bad):
    with pytest.raises(TaskError):
        validate_task_id(bad)


def test_hash_goal_is_sha256_16():
    digest = hash_goal("сделай отчёт")
    assert len(digest) == 16
    assert digest == digest.lower()
    assert digest == hash_goal("сделай отчёт")
    assert hash_goal("сделай отчёт") != hash_goal("сделай отчёт!")
    with pytest.raises(TaskError):
        hash_goal(None)  # type: ignore[arg-type]


def test_task_defaults_and_fields():
    task = make_task()
    assert task.status == "created"
    assert task.executor == "turn"
    assert task.needs == []
    assert task.attempts == 0
    assert task.max_attempts == 1
    assert task.review is False
    assert task.priority == 0
    assert task.acceptance is None
    assert task.tokens_in == task.tokens_out == task.api_calls == 0
    assert task.cost == 0.0
    assert EXECUTORS == ("turn",)
    for name in (
        "task_id",
        "title",
        "prompt_hash",
        "status",
        "priority",
        "needs",
        "executor",
        "attempts",
        "max_attempts",
        "review",
        "deadline",
        "budget",
        "session_id",
        "turn_id",
        "run_id",
        "gate_id",
        "pid",
        "lease_until",
        "started_at",
        "finished_at",
        "created_at",
        "updated_at",
        "result_path",
        "error",
        "tokens_in",
        "tokens_out",
        "cost",
        "api_calls",
        "note",
        "acceptance",
    ):
        assert name in FIELDS
    assert set(task.to_dict()) == set(FIELDS)
    assert list(task.to_dict()) == list(FIELDS)


def test_task_rejects_bad_fields():
    with pytest.raises(TaskError):
        make_task(task_id="..")
    with pytest.raises(TaskError):
        Task(task_id="a", title="   ")
    with pytest.raises(TaskError):
        make_task(status="done")
    with pytest.raises(TaskError):
        make_task(executor="graph")
    with pytest.raises(TaskError):
        make_task(executor="shell")
    with pytest.raises(TaskError):
        make_task(executor="subagent")
    with pytest.raises(TaskError):
        make_task("a", needs=["a"])  # self-dependency
    with pytest.raises(TaskError):
        make_task(needs=["a", "a"])
    with pytest.raises(TaskError):
        make_task(needs="a")  # type: ignore[arg-type]
    with pytest.raises(TaskError):
        make_task(attempts=3, max_attempts=2)
    with pytest.raises(TaskError):
        make_task(max_attempts=0)
    with pytest.raises(TaskError):
        make_task(review="да")  # type: ignore[arg-type]
    with pytest.raises(TaskError):
        make_task(cost=-1)
    with pytest.raises(TaskError):
        make_task(tokens_in=-1)
    with pytest.raises(TaskError):
        make_task(priority=-1)
    with pytest.raises(TaskError):
        make_task(pid=0)


# --- сериализация ----------------------------------------------------------


def test_task_roundtrip():
    task = Task(
        task_id="task-1",
        title="Собрать отчёт",
        prompt_hash=hash_goal("Собрать отчёт"),
        status="planned",
        priority=2,
        needs=["base"],
        attempts=1,
        max_attempts=3,
        review=True,
        deadline="2026-12-31T00:00:00+00:00",
        budget=1.5,
        acceptance="Отчёт с выводами",
        session_id="s1",
        turn_id="u1",
        run_id="r1",
        gate_id="g1",
        pid=4242,
        lease_until="2026-12-15T13:00:00+00:00",
        started_at="2026-12-15T12:00:00+00:00",
        finished_at=None,
        created_at="2026-12-15T11:00:00+00:00",
        updated_at="2026-12-15T12:00:00+00:00",
        result_path="results/task-1.md",
        error=None,
        tokens_in=10,
        tokens_out=20,
        cost=0.25,
        api_calls=2,
        note="ок",
    )
    data = task.to_dict()
    assert Task.from_dict(data) == task
    # список needs не разделяется между экземплярами
    data["needs"].append("x")
    assert task.needs == ["base"]


def test_from_dict_is_strict():
    base = make_task().to_dict()
    with pytest.raises(TaskError):
        Task.from_dict({**base, "bogus": 1})
    with pytest.raises(TaskError):
        Task.from_dict("не словарь")
    with pytest.raises(TaskError):
        Task.from_dict({k: v for k, v in base.items() if k != "task_id"})
    with pytest.raises(TaskError):
        Task.from_dict({k: v for k, v in base.items() if k != "title"})
    with pytest.raises(TaskError):
        Task.from_dict({**base, "status": "done"})
    with pytest.raises(TaskError):
        Task.from_dict({**base, "needs": "a"})
    # минимальная запись допустима, необязательные поля берут умолчания
    minimal = Task.from_dict({"task_id": "a", "title": "A"})
    assert minimal.status == "created"


# --- зависимости (DAG) -----------------------------------------------------


def test_validate_dependencies_accepts_dag():
    a = make_task("a")
    b = make_task("b", needs=["a"])
    c = make_task("c", needs=["a", "b"])
    validate_dependencies({"a": a, "b": b, "c": c})


def test_validate_dependencies_rejects_missing_self_and_cycles():
    a = make_task("a", needs=["ghost"])
    with pytest.raises(TaskError):
        validate_dependencies({"a": a})

    a = make_task("a")
    b = make_task("b", needs=["a"])
    c = make_task("c", needs=["b", "a"])
    a.needs = ["c"]
    with pytest.raises(TaskError):
        validate_dependencies({"a": a, "b": b, "c": c})

    self_task = make_task("d")
    self_task.needs = ["d"]
    with pytest.raises(TaskError):
        validate_dependencies({"d": self_task})

    mismatch = make_task("x")
    with pytest.raises(TaskError):
        validate_dependencies({"y": mismatch})
