"""Файловая очередь оркестратора поверх ``orchestrator/tasks.json``.

Отдельного ``queue.json`` нет: очередь — это состояние реестра задач
(``queued → running → done|blocked|failed``), а правила допуска живут здесь.
Два ограничителя:

- **семафор** — не больше ``PROKOP_ORCH_MAX_PARALLEL`` задач одновременно в
  ``running`` (по умолчанию 2, предел 3): каждый прогон — отдельный
  процесс ``opencode``, и считать/греть больше трёх параллельно незачем;
- **сериализация по проекту** — у одного проекта одновременно не больше одной
  задачи: два headless-прогона в одном каталоге мешают друг другу и общему
  ``opencode.db``.

``take()`` под одной блокировкой (``tasks.transaction``) читает реестр,
выбирает первую допустимую ``queued``-задачу, переводит её в ``running`` и
пишет файл. Поэтому два диспетчера не возьмут одну задачу дважды и не
превысят лимит: выбор и запись атомарны.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from prokop.orchestrator import tasks
from prokop.orchestrator.tasks import (
    DEFAULT_AGENT,
    STATUS_BLOCKED,
    STATUS_DONE,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    Task,
)

#: Переменная окружения с лимитом одновременных spawn.
ENV_MAX_PARALLEL = "PROKOP_ORCH_MAX_PARALLEL"

#: Лимит по умолчанию и потолок (больше трёх параллельных сессий не нужно).
DEFAULT_MAX_PARALLEL = 2
MAX_PARALLEL_CEILING = 3

#: Статусы, которыми задача закрывается (в отличие от ``queued``/``running``).
FINAL_STATUSES: tuple[str, ...] = (STATUS_DONE, STATUS_BLOCKED, STATUS_FAILED)


def _now() -> str:
    """Текущее время в ISO 8601 (UTC, секунды) — как в реестре задач."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def max_parallel(limit: Optional[int] = None) -> int:
    """Лимит одновременных spawn: аргумент → ``PROKOP_ORCH_MAX_PARALLEL`` → 2.

    Значение зажимается в ``1..MAX_PARALLEL_CEILING``; мусор в переменной
    окружения не роняет очередь — берётся значение по умолчанию.
    """
    value: Optional[int] = limit
    if value is None:
        raw = os.environ.get(ENV_MAX_PARALLEL)
        if raw is not None and raw.strip():
            try:
                value = int(raw.strip())
            except ValueError:
                value = None
    if value is None:
        value = DEFAULT_MAX_PARALLEL
    return max(1, min(int(value), MAX_PARALLEL_CEILING))


@dataclass(frozen=True)
class QueueState:
    """Срез очереди: занятость слотов и проектов."""

    limit: int
    queued: int
    running: int
    free_slots: int
    running_by_project: dict[str, int] = field(default_factory=dict)
    next_task: Optional[str] = None

    @property
    def saturated(self) -> bool:
        """Все слоты заняты — новых запусков не будет."""
        return self.free_slots <= 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "limit": self.limit,
            "queued": self.queued,
            "running": self.running,
            "free_slots": self.free_slots,
            "running_by_project": dict(self.running_by_project),
            "next_task": self.next_task,
        }


def _busy_projects(items: list[Task]) -> set[str]:
    """Проекты, у которых уже есть ``running``-задача."""
    return {task.project for task in items if task.status == STATUS_RUNNING}


def _eligible(
    items: list[Task], busy: set[str], *, project: Optional[str]
) -> Optional[Task]:
    """Первая ``queued``-задача, которую можно запустить (порядок добавления)."""
    for task in items:
        if task.status != STATUS_QUEUED:
            continue
        if project is not None and task.project != project:
            continue
        if task.project in busy:
            continue
        return task
    return None


def state(*, path: Optional[Path] = None, limit: Optional[int] = None) -> QueueState:
    """Текущее состояние очереди: лимит, счётчики, кто следующий."""
    cap = max_parallel(limit)
    items = tasks.list(path=path)
    running = [task for task in items if task.status == STATUS_RUNNING]
    queued = [task for task in items if task.status == STATUS_QUEUED]
    running_by_project: dict[str, int] = {}
    for task in running:
        running_by_project[task.project] = running_by_project.get(task.project, 0) + 1
    next_task = _eligible(items, _busy_projects(items), project=None)
    return QueueState(
        limit=cap,
        queued=len(queued),
        running=len(running),
        free_slots=max(0, cap - len(running)),
        running_by_project=running_by_project,
        next_task=next_task.task_id if next_task is not None else None,
    )


def enqueue(
    *,
    project: str,
    prompt: str,
    agent: str = DEFAULT_AGENT,
    task_id: Optional[str] = None,
    path: Optional[Path] = None,
) -> Task:
    """Поставить задачу в очередь (``queued``) — запись через реестр задач."""
    return tasks.create(
        project=project,
        prompt=prompt,
        agent=agent,
        task_id=task_id,
        path=path,
    )


def take(
    *,
    path: Optional[Path] = None,
    limit: Optional[int] = None,
    pid: Optional[int] = None,
    project: Optional[str] = None,
) -> Optional[Task]:
    """Атомарно взять следующую задачу с учётом семафора и занятости проекта.

    Возвращает ``running``-задачу либо ``None``: очередь пуста, свободных
    слотов нет или у проекта уже идёт задача. Задача, взятая здесь, получает
    ``status: running``, ``started_at`` и ``pid`` (если передан).
    """
    cap = max_parallel(limit)
    with tasks.transaction(path) as items:
        running = [task for task in items if task.status == STATUS_RUNNING]
        if len(running) >= cap:
            return None
        candidate = _eligible(items, _busy_projects(items), project=project)
        if candidate is None:
            return None
        candidate.status = STATUS_RUNNING
        candidate.started_at = candidate.started_at or _now()
        if pid is not None:
            candidate.pid = int(pid)
        return candidate


def complete(
    task_id: str,
    *,
    status: str = STATUS_DONE,
    session_id: Optional[str] = None,
    cost: Optional[float] = None,
    tokens_input: Optional[int] = None,
    tokens_output: Optional[int] = None,
    note: Optional[str] = None,
    path: Optional[Path] = None,
) -> Optional[Task]:
    """Закрыть ``running``-задачу итоговым статусом (по умолчанию ``done``).

    Допустимы только итоговые статусы ``done``/``blocked``/``failed``:
    вернуть задачу в ``queued`` или ``running`` через очередь нельзя — для
    повторного прогона создаётся новая задача. ``note`` — короткая пометка
    исхода (например ``orphan_killed``).
    """
    if status not in FINAL_STATUSES:
        raise tasks.TaskError(
            f"недопустимый итоговый статус: {status} (ожидался один из {FINAL_STATUSES})"
        )
    changes: dict[str, Any] = {"status": status, "finished_at": _now()}
    if session_id is not None:
        changes["session_id"] = session_id
    if cost is not None:
        changes["cost"] = cost
    if tokens_input is not None:
        changes["tokens_input"] = tokens_input
    if tokens_output is not None:
        changes["tokens_output"] = tokens_output
    if note is not None:
        changes["note"] = note
    return tasks.update(task_id, path=path, **changes)


__all__ = [
    "DEFAULT_MAX_PARALLEL",
    "ENV_MAX_PARALLEL",
    "FINAL_STATUSES",
    "MAX_PARALLEL_CEILING",
    "QueueState",
    "complete",
    "enqueue",
    "max_parallel",
    "state",
    "take",
]
