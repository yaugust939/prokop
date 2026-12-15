"""Модель задачи Task Engine: статусы, переходы, проверки и сериализация.

Task Engine (0.15.0) — отдельная очередь задач профиля
(``<профиль>/tasks/``). Реестр ``orchestrator/tasks.json`` и его очередь не
участвуют: другой пакет, другой каталог, другие статусы.

Статусы (9): ``created``, ``planned``, ``running``, ``waiting``, ``review``,
``completed``, ``failed``, ``cancelled``, ``paused``. Терминальные —
``completed``, ``failed``, ``cancelled`` (повторный запуск возможен только
через явный ``retry`` из ``failed``).

Таблица переходов жёсткая (:data:`TRANSITIONS`); условные переходы проверяет
:func:`validate_transition`:

- ``created → planned`` — только когда все ``needs`` в статусе ``completed``;
- ``failed → planned`` (retry) — только при ``attempts < max_attempts`` и
  готовых ``needs``.

Сериализация строгая: неизвестное поле в ``from_dict`` — :class:`TaskError`.
Текст цели в задаче не хранится — только ``prompt_hash`` (sha256[:16]).
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional

#: Статусы задачи.
STATUS_CREATED = "created"
STATUS_PLANNED = "planned"
STATUS_RUNNING = "running"
STATUS_WAITING = "waiting"
STATUS_REVIEW = "review"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"
STATUS_PAUSED = "paused"

#: Допустимые статусы (9).
STATUSES: tuple[str, ...] = (
    STATUS_CREATED,
    STATUS_PLANNED,
    STATUS_RUNNING,
    STATUS_WAITING,
    STATUS_REVIEW,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_CANCELLED,
    STATUS_PAUSED,
)

#: Терминальные статусы: автоматических переходов из них нет.
TERMINAL: frozenset[str] = frozenset(
    {STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED}
)

#: Жёсткая таблица безусловных переходов ``из → допустимые цели``.
#:
#: Условные переходы (``created → planned`` и ``failed → planned``) в таблице
#: есть, но дополнительно проверяются :func:`validate_transition`: готовность
#: зависимостей и запас попыток.
TRANSITIONS: dict[str, frozenset[str]] = {
    STATUS_CREATED: frozenset({STATUS_PLANNED, STATUS_PAUSED, STATUS_CANCELLED}),
    STATUS_PLANNED: frozenset({STATUS_RUNNING, STATUS_PAUSED, STATUS_CANCELLED}),
    STATUS_RUNNING: frozenset(
        {STATUS_WAITING, STATUS_REVIEW, STATUS_COMPLETED, STATUS_FAILED}
    ),
    STATUS_WAITING: frozenset({STATUS_RUNNING}),
    STATUS_REVIEW: frozenset({STATUS_COMPLETED, STATUS_FAILED, STATUS_CANCELLED}),
    STATUS_COMPLETED: frozenset(),
    STATUS_FAILED: frozenset({STATUS_PLANNED}),
    STATUS_CANCELLED: frozenset(),
    STATUS_PAUSED: frozenset({STATUS_CREATED, STATUS_PLANNED, STATUS_CANCELLED}),
}

#: Исполнители задачи. В 0.15.0 — только ``turn`` (один существующий ход);
#: ``graph``/``subagent``/shell — вне 0.15.0.
EXECUTORS: tuple[str, ...] = ("turn",)
DEFAULT_EXECUTOR = "turn"

#: Значения по умолчанию для числовых и флаговых полей.
DEFAULT_PRIORITY = 0
DEFAULT_MAX_ATTEMPTS = 1
DEFAULT_TITLE = ""

#: Полный набор полей записи задачи (порядок канонический).
FIELDS: tuple[str, ...] = (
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
    "max_wall_s",
    "acceptance",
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
)

#: Идентификатор задачи: латиница/цифры, затем до 63 знаков ``.``/``_``/``-``.
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class TaskError(ValueError):
    """Ошибка модели/перехода задачи (неверный id, статус, зависимости)."""


def validate_task_id(task_id: Any) -> str:
    """Проверить ``task_id``: ``[A-Za-z0-9][A-Za-z0-9._-]{0,63}``, без ``..``.

    Возвращает проверенный id для удобства цепочек; при нарушении —
    :class:`TaskError`. Пути (``/``, ``\\``) и ``..`` запрещены: id входит в
    имена файлов каталога ``<профиль>/tasks/``.
    """
    if not isinstance(task_id, str):
        raise TaskError(f"task_id должен быть строкой, получено {type(task_id).__name__}")
    if not _TASK_ID_RE.match(task_id) or ".." in task_id:
        raise TaskError(
            "недопустимый task_id "
            f"{task_id!r}: ожидается [A-Za-z0-9][A-Za-z0-9._-]{{0,63}} без '..'"
        )
    return task_id


def hash_goal(goal: str) -> str:
    """Короткий хеш цели/промпта задачи: ``sha256[:16]`` (как ``hash_prompt``)."""
    if not isinstance(goal, str):
        raise TaskError(f"цель задачи должна быть строкой, получено {type(goal).__name__}")
    return hashlib.sha256(goal.encode("utf-8")).hexdigest()[:16]


def initial_status(needs: Optional[Iterable[str]] = None) -> str:
    """Начальный статус новой задачи: без ``needs`` — ``planned``, с ними — ``created``."""
    return STATUS_PLANNED if not list(needs or ()) else STATUS_CREATED


def dependencies_ready(task: "Task", tasks: Mapping[str, "Task"]) -> bool:
    """Все ли зависимости задачи выполнены (``needs`` в статусе ``completed``).

    Отсутствующая в ``tasks`` зависимость считается невыполненной: задача не
    должна стартовать по ссылке на исчезнувшую запись.
    """
    for dep in task.needs:
        other = tasks.get(dep)
        if other is None or other.status != STATUS_COMPLETED:
            return False
    return True


def validate_dependencies(tasks: Mapping[str, "Task"]) -> None:
    """Проверить граф зависимостей набора задач: существование, self, циклы (DAG).

    Для проверки новой задачи до записи добавьте её в копию словаря:
    ``validate_dependencies({**existing, task.task_id: task})``.
    """
    for task_id, task in tasks.items():
        if task.task_id != task_id:
            raise TaskError(
                f"ключ {task_id!r} не совпадает с task_id задачи {task.task_id!r}"
            )
        if task_id in task.needs:
            raise TaskError(f"задача {task_id!r} зависит от самой себя")
        for dep in task.needs:
            if dep not in tasks:
                raise TaskError(
                    f"задача {task_id!r} ссылается на несуществующую зависимость {dep!r}"
                )

    # Поиск цикла трёхцветным DFS: 0 — не посещена, 1 — в стеке, 2 — закрыта.
    color: dict[str, int] = {task_id: 0 for task_id in tasks}

    def visit(node: str, path: list[str]) -> None:
        color[node] = 1
        for dep in tasks[node].needs:
            if color.get(dep) == 1:
                if dep in path:
                    cycle = " -> ".join(path[path.index(dep):] + [dep])
                else:
                    cycle = f"{node} -> {dep}"
                raise TaskError(f"цикл зависимостей задач: {cycle}")
            if color.get(dep) == 0:
                visit(dep, path + [dep])
        color[node] = 2

    for task_id in sorted(tasks):
        if color[task_id] == 0:
            visit(task_id, [task_id])


def _is_int(value: Any) -> bool:
    """Целое, но не ``bool`` (``True``/``False`` — не число)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class Task:
    """Запись задачи Task Engine.

    Поля — см. :data:`FIELDS`; ``acceptance`` — опциональное метаданное поле
    (критерий приёмки текстом), ``needs`` — список id задач-зависимостей.
    """

    task_id: str
    title: str = DEFAULT_TITLE
    prompt_hash: str = ""
    status: str = STATUS_CREATED
    priority: int = DEFAULT_PRIORITY
    needs: list[str] = field(default_factory=list)
    executor: str = DEFAULT_EXECUTOR
    attempts: int = 0
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    review: bool = False
    deadline: Optional[str] = None
    budget: Optional[float] = None
    #: Потолок настенных секунд на ход (``None`` — из секции ``tasks``).
    max_wall_s: Optional[int] = None
    acceptance: Optional[str] = None
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    run_id: Optional[str] = None
    gate_id: Optional[str] = None
    pid: Optional[int] = None
    lease_until: Optional[str] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    result_path: Optional[str] = None
    error: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    api_calls: int = 0
    note: Optional[str] = None

    def __post_init__(self) -> None:
        self.task_id = validate_task_id(self.task_id)
        if not isinstance(self.title, str) or not self.title.strip():
            raise TaskError("title задачи должен быть непустой строкой")
        if self.status not in STATUSES:
            raise TaskError(
                f"неизвестный статус {self.status!r}: допустимы {', '.join(STATUSES)}"
            )
        if self.executor not in EXECUTORS:
            raise TaskError(
                f"неизвестный исполнитель {self.executor!r}: в 0.15.0 допустим только "
                f"{', '.join(EXECUTORS)}"
            )
        if isinstance(self.needs, (list, tuple)):
            self.needs = list(self.needs)
        else:
            raise TaskError("needs задачи должен быть списком идентификаторов")
        seen: set[str] = set()
        for dep in self.needs:
            validate_task_id(dep)
            if dep == self.task_id:
                raise TaskError(f"задача {self.task_id!r} не может зависеть от себя")
            if dep in seen:
                raise TaskError(f"зависимость {dep!r} указана дважды")
            seen.add(dep)
        if not isinstance(self.prompt_hash, str):
            raise TaskError("prompt_hash должен быть строкой")
        if not _is_int(self.priority) or self.priority < 0:
            raise TaskError(f"priority должен быть целым >= 0, получено {self.priority!r}")
        if not _is_int(self.attempts) or self.attempts < 0:
            raise TaskError(f"attempts должен быть целым >= 0, получено {self.attempts!r}")
        if not _is_int(self.max_attempts) or self.max_attempts < 1:
            raise TaskError(
                f"max_attempts должен быть целым >= 1, получено {self.max_attempts!r}"
            )
        if self.attempts > self.max_attempts:
            raise TaskError(
                f"attempts {self.attempts} больше max_attempts {self.max_attempts}"
            )
        if not isinstance(self.review, bool):
            raise TaskError(f"review должен быть логическим, получено {self.review!r}")
        for name in (
            "deadline",
            "session_id",
            "turn_id",
            "run_id",
            "gate_id",
            "lease_until",
            "started_at",
            "finished_at",
            "created_at",
            "updated_at",
            "result_path",
            "error",
            "note",
            "acceptance",
        ):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise TaskError(f"{name} должен быть строкой или null, получено {value!r}")
        if self.pid is not None and (not _is_int(self.pid) or self.pid <= 0):
            raise TaskError(f"pid должен быть целым > 0 или null, получено {self.pid!r}")
        for name in ("tokens_in", "tokens_out", "api_calls"):
            value = getattr(self, name)
            if not _is_int(value) or value < 0:
                raise TaskError(f"{name} должен быть целым >= 0, получено {value!r}")
        if not _is_number(self.cost) or not math.isfinite(self.cost) or self.cost < 0:
            raise TaskError(f"cost должен быть числом >= 0, получено {self.cost!r}")
        self.cost = float(self.cost)
        if self.budget is not None:
            if (
                not _is_number(self.budget)
                or not math.isfinite(self.budget)
                or self.budget < 0
            ):
                raise TaskError(f"budget должен быть числом >= 0 или null, получено {self.budget!r}")
            self.budget = float(self.budget)
        if self.max_wall_s is not None and (
            not _is_int(self.max_wall_s) or self.max_wall_s <= 0
        ):
            raise TaskError(
                f"max_wall_s должен быть целым > 0 или null, получено {self.max_wall_s!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        """Словарь всех полей в каноническом порядке :data:`FIELDS`."""
        data: dict[str, Any] = {}
        for name in FIELDS:
            value = getattr(self, name)
            if name == "needs":
                value = list(value)
            data[name] = value
        return data

    @classmethod
    def from_dict(cls, data: Any) -> "Task":
        """Строгий разбор записи: не-dict, неизвестные поля и мусор — ошибка."""
        if not isinstance(data, dict):
            raise TaskError(
                f"запись задачи должна быть словарём, получено {type(data).__name__}"
            )
        unknown = sorted(set(data) - set(FIELDS))
        if unknown:
            raise TaskError(f"задача: неизвестные поля {', '.join(unknown)}")
        if "task_id" not in data:
            raise TaskError("задача: отсутствует обязательное поле task_id")
        if "title" not in data:
            raise TaskError("задача: отсутствует обязательное поле title")
        kwargs = {name: data[name] for name in FIELDS if name in data}
        return cls(**kwargs)


def can_transition(
    task: Task,
    target: str,
    *,
    dependencies: Optional[Mapping[str, Task]] = None,
) -> bool:
    """Разрешён ли переход задачи в ``target`` (см. :func:`validate_transition`)."""
    try:
        validate_transition(task, target, dependencies=dependencies)
    except TaskError:
        return False
    return True


def validate_transition(
    task: Task,
    target: str,
    *,
    dependencies: Optional[Mapping[str, Task]] = None,
) -> None:
    """Проверить переход ``task.status → target``; нарушение — :class:`TaskError`.

    Условные правила:

    - ``created → planned``: при переданных ``dependencies`` все ``needs``
      должны быть в статусе ``completed``;
    - ``failed → planned`` (retry): ``attempts < max_attempts`` и (при
      переданных ``dependencies``) готовые ``needs``.
    """
    if target not in STATUSES:
        raise TaskError(
            f"неизвестный целевой статус {target!r}: допустимы {', '.join(STATUSES)}"
        )
    if target == task.status:
        raise TaskError(f"задача {task.task_id!r} уже в статусе {target!r}")
    allowed = TRANSITIONS.get(task.status, frozenset())
    if target not in allowed:
        raise TaskError(
            f"переход {task.status} → {target} запрещён для задачи {task.task_id!r}"
        )
    if task.status == STATUS_FAILED and target == STATUS_PLANNED:
        if task.attempts >= task.max_attempts:
            raise TaskError(
                f"задача {task.task_id!r}: попытки исчерпаны "
                f"({task.attempts}/{task.max_attempts}), retry запрещён"
            )
    if target == STATUS_PLANNED and task.status in (STATUS_CREATED, STATUS_FAILED):
        if dependencies is not None and not dependencies_ready(task, dependencies):
            waiting = [
                dep
                for dep in task.needs
                if dependencies.get(dep) is None
                or dependencies[dep].status != STATUS_COMPLETED
            ]
            raise TaskError(
                f"задача {task.task_id!r}: зависимости не выполнены: "
                f"{', '.join(waiting)}"
            )
