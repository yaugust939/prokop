"""Task Engine (0.15.0): очередь задач профиля (``<профиль>/tasks/``).

Пакет отдельный от ``orchestrator`` (реестр ``orchestrator/tasks.json`` и его
очередь не участвуют). Здесь — только модель и конфигурация; хранилище,
журнал и движок подключаются отдельными модулями (``tasks.store``,
``tasks.journal``, ``tasks.engine``) и здесь не импортируются.
"""

from __future__ import annotations

from prokop.tasks.config import TasksConfig, tasks_config_from_dict
from prokop.tasks.model import (
    DEFAULT_EXECUTOR,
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

__all__ = [
    "DEFAULT_EXECUTOR",
    "EXECUTORS",
    "FIELDS",
    "STATUSES",
    "TERMINAL",
    "TRANSITIONS",
    "Task",
    "TaskError",
    "TasksConfig",
    "can_transition",
    "dependencies_ready",
    "hash_goal",
    "initial_status",
    "tasks_config_from_dict",
    "validate_dependencies",
    "validate_task_id",
    "validate_transition",
]
