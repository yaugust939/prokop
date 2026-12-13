"""Реестр задач оркестратора (этап 2 — очередь и воркеры).

Состояние очереди живёт в одном JSON-файле ``~/.prokop/<профиль>/orchestrator/
tasks.json``. Запись атомарная (временный файл + ``os.replace``) и идёт под
межпроцессной блокировкой ``_FileLock`` (паттерн ``prokop/cron/store.py``):
воркер и диспетчер работают в разных процессах и не должны терять задачи.

Поля задачи:
``task_id, project, agent, prompt_hash, status, pid, session_id, cost,
tokens_input, tokens_output, started_at, finished_at, log_path``.

Сам промпт в реестре не хранится — только его хеш: текст лежит рядом в
``orchestrator/prompts/<task_id>.txt`` (путь выводится из ``task_id``).
Так реестр остаётся маленьким и не тащит содержимое задач в логи.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.cron.store import LOCK_TIMEOUT_SECONDS, _FileLock
from prokop.home import home_dir

#: Имя переменной окружения с корнем штаба (используется тестами через home).
TASKS_FILENAME = "tasks.json"
LOCK_FILENAME = "tasks.lock"
PROMPTS_DIRNAME = "prompts"
LOGS_DIRNAME = "logs"

#: Агент по умолчанию для задачи без явного исполнителя.
DEFAULT_AGENT = "прокопий"

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_DONE = "done"
STATUS_BLOCKED = "blocked"
STATUS_FAILED = "failed"

#: Допустимые статусы задачи (W9: без ``timeout`` — таймаут это ``blocked``).
STATUSES: tuple[str, ...] = (
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_DONE,
    STATUS_BLOCKED,
    STATUS_FAILED,
)

#: Полный набор полей записи реестра.
FIELDS: tuple[str, ...] = (
    "task_id",
    "project",
    "agent",
    "prompt_hash",
    "status",
    "pid",
    "session_id",
    "cost",
    "tokens_input",
    "tokens_output",
    "started_at",
    "finished_at",
    "log_path",
)

#: Поля, которые можно менять через ``update`` (``task_id`` — ключ, не поле).
_UPDATABLE = frozenset(FIELDS) - {"task_id"}


class TaskError(Exception):
    """Ошибка реестра задач (неверный статус, дубль id, пустой промпт)."""


def _now() -> str:
    """Текущее время в ISO 8601 (UTC, секунды)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def hash_prompt(prompt: str) -> str:
    """Короткий хеш промпта (sha256, 16 hex): сверка без хранения текста."""
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()[:16]


@dataclass
class Task:
    """Запись реестра задач."""

    task_id: str
    project: str
    agent: str = DEFAULT_AGENT
    prompt_hash: str = ""
    status: str = STATUS_QUEUED
    pid: Optional[int] = None
    session_id: Optional[str] = None
    cost: Optional[float] = None
    tokens_input: Optional[int] = None
    tokens_output: Optional[int] = None
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    log_path: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        known = {k: data[k] for k in FIELDS if k in data}
        if "task_id" not in known or "project" not in known:
            raise TaskError("в записи задачи нет task_id/project")
        return cls(**known)


# --- пути ------------------------------------------------------------------


def tasks_dir() -> Path:
    """Каталог оркестратора в домашнем каталоге профиля."""
    return home_dir() / "orchestrator"


def tasks_path() -> Path:
    """Путь реестра задач по умолчанию (``orchestrator/tasks.json``)."""
    return tasks_dir() / TASKS_FILENAME


def log_path_for(task_id: str, *, path: Optional[Path] = None) -> Path:
    """Путь NDJSON-лога задачи (рядом с реестром)."""
    registry = Path(path) if path else tasks_path()
    return registry.parent / LOGS_DIRNAME / f"{task_id}.ndjson"


def prompt_path_for(task_id: str, *, path: Optional[Path] = None) -> Path:
    """Путь файла с промптом задачи (рядом с реестром)."""
    registry = Path(path) if path else tasks_path()
    return registry.parent / PROMPTS_DIRNAME / f"{task_id}.txt"


def _lock_path(path: Path) -> Path:
    return path.parent / LOCK_FILENAME


# --- чтение/запись ---------------------------------------------------------


@contextmanager
def locked(path: Optional[Path] = None, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Межпроцессная блокировка реестра (по образцу ``JobStore.locked``)."""
    registry = Path(path) if path else tasks_path()
    registry.parent.mkdir(parents=True, exist_ok=True)
    lock = _FileLock(_lock_path(registry), timeout=timeout)
    acquired = lock.acquire()
    try:
        yield
    finally:
        if acquired:
            lock.release()


def _load(path: Path) -> builtins.list[Task]:
    """Прочитать реестр; битый файл трактуется как пустой (graceful degrade)."""
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return []
    items = data.get("tasks") if isinstance(data, dict) else data
    if not isinstance(items, builtins.list):
        return []
    tasks: builtins.list[Task] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            tasks.append(Task.from_dict(item))
        except TaskError:
            continue
    return tasks


def _save(path: Path, tasks: builtins.list[Task]) -> None:
    """Атомарно записать реестр (tmp + ``os.replace``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"version": 1, "tasks": [t.to_dict() for t in tasks]}
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


# --- операции --------------------------------------------------------------


def create(
    *,
    project: str,
    prompt: str,
    agent: str = DEFAULT_AGENT,
    task_id: Optional[str] = None,
    path: Optional[Path] = None,
) -> Task:
    """Создать задачу в статусе ``queued`` (промпт — в отдельный файл)."""
    project = (project or "").strip()
    if not project:
        raise TaskError("не задан project")
    if not (prompt or "").strip():
        raise TaskError("пустой промпт")
    registry = Path(path) if path else tasks_path()
    new_id = str(task_id) if task_id is not None else uuid.uuid4().hex[:12]

    with locked(registry):
        tasks = _load(registry)
        if any(t.task_id == new_id for t in tasks):
            raise TaskError(f"задача {new_id} уже есть в реестре")
        prompt_file = prompt_path_for(new_id, path=registry)
        prompt_file.parent.mkdir(parents=True, exist_ok=True)
        prompt_file.write_text(prompt, encoding="utf-8")
        task = Task(
            task_id=new_id,
            project=project,
            agent=agent or DEFAULT_AGENT,
            prompt_hash=hash_prompt(prompt),
            status=STATUS_QUEUED,
            log_path=str(log_path_for(new_id, path=registry)),
        )
        tasks.append(task)
        _save(registry, tasks)
    return task


def get(task_id: str, *, path: Optional[Path] = None) -> Optional[Task]:
    """Задача по id или ``None``."""
    registry = Path(path) if path else tasks_path()
    key = str(task_id)
    for task in _load(registry):
        if task.task_id == key:
            return task
    return None


def update(task_id: str, *, path: Optional[Path] = None, **changes: Any) -> Optional[Task]:
    """Обновить поля задачи; неизвестное поле — ``TaskError``."""
    unknown = set(changes) - _UPDATABLE
    if unknown:
        raise TaskError(f"неизвестные поля задачи: {sorted(unknown)}")
    status = changes.get("status")
    if status is not None and status not in STATUSES:
        raise TaskError(f"недопустимый статус: {status}")
    registry = Path(path) if path else tasks_path()
    key = str(task_id)
    with locked(registry):
        tasks = _load(registry)
        for task in tasks:
            if task.task_id != key:
                continue
            for name, value in changes.items():
                setattr(task, name, value)
            _save(registry, tasks)
            return task
    return None


def list(
    *,
    path: Optional[Path] = None,
    status: Optional[str] = None,
    project: Optional[str] = None,
    limit: Optional[int] = None,
) -> builtins.list[Task]:
    """Задачи реестра с фильтрами по статусу и проекту (в порядке добавления)."""
    registry = Path(path) if path else tasks_path()
    result = [
        task
        for task in _load(registry)
        if (status is None or task.status == status)
        and (project is None or task.project == project)
    ]
    if limit is not None:
        return result[: max(0, int(limit))]
    return result


def take_next(
    *,
    path: Optional[Path] = None,
    project: Optional[str] = None,
    pid: Optional[int] = None,
) -> Optional[Task]:
    """Атомарно взять первую ``queued``-задачу и пометить её ``running``.

    Один и тот же файл читают несколько воркеров: выбор и смена статуса
    идут под блокировкой, поэтому задачу не подхватят дважды.
    """
    registry = Path(path) if path else tasks_path()
    with locked(registry):
        tasks = _load(registry)
        for task in tasks:
            if task.status != STATUS_QUEUED:
                continue
            if project is not None and task.project != project:
                continue
            task.status = STATUS_RUNNING
            task.started_at = _now()
            if pid is not None:
                task.pid = int(pid)
            _save(registry, tasks)
            return task
    return None


def mark_running(
    task_id: str, *, pid: Optional[int] = None, path: Optional[Path] = None
) -> Optional[Task]:
    """Отметить задачу выполняющейся: статус, pid, время старта."""
    changes: dict[str, Any] = {"status": STATUS_RUNNING}
    task = get(task_id, path=path)
    if task is None:
        return None
    if not task.started_at:
        changes["started_at"] = _now()
    if pid is not None:
        changes["pid"] = int(pid)
    return update(task_id, path=path, **changes)


def mark_done(
    task_id: str,
    *,
    session_id: Optional[str] = None,
    cost: Optional[float] = None,
    tokens_input: Optional[int] = None,
    tokens_output: Optional[int] = None,
    path: Optional[Path] = None,
) -> Optional[Task]:
    """Завершить задачу успешно: статус ``done``, метрики сессии, время."""
    changes: dict[str, Any] = {"status": STATUS_DONE, "finished_at": _now()}
    if session_id is not None:
        changes["session_id"] = session_id
    if cost is not None:
        changes["cost"] = cost
    if tokens_input is not None:
        changes["tokens_input"] = tokens_input
    if tokens_output is not None:
        changes["tokens_output"] = tokens_output
    return update(task_id, path=path, **changes)


def mark_blocked(task_id: str, *, path: Optional[Path] = None) -> Optional[Task]:
    """Пометить задачу заблокированной (таймаут, ошибка, нет бинаря)."""
    return update(task_id, path=path, status=STATUS_BLOCKED, finished_at=_now())


__all__ = [
    "DEFAULT_AGENT",
    "FIELDS",
    "LOCK_FILENAME",
    "LOGS_DIRNAME",
    "PROMPTS_DIRNAME",
    "STATUSES",
    "STATUS_BLOCKED",
    "STATUS_DONE",
    "STATUS_FAILED",
    "STATUS_QUEUED",
    "STATUS_RUNNING",
    "TASKS_FILENAME",
    "Task",
    "TaskError",
    "create",
    "get",
    "hash_prompt",
    "list",
    "locked",
    "log_path_for",
    "mark_blocked",
    "mark_done",
    "mark_running",
    "prompt_path_for",
    "take_next",
    "tasks_dir",
    "tasks_path",
    "update",
]
