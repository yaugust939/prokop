"""Хранилище Task Engine: реестр ``tasks/tasks.json`` и файлы задачи.

Состояние профиля лежит в ``<профиль>/tasks/`` (путь — :func:`prokop.paths.
resolve_tasks_path`, либо явный ``root``):

- ``tasks.json`` — реестр ``{"version": 1, "seq": N, "tasks": [...]}``;
  текст цели в нём не хранится (только ``prompt_hash``), результат — только
  ссылкой ``result_path``;
- ``prompts/<task_id>.txt`` — текст цели (пишется при ``add``, если задан);
- ``results/<task_id>.txt`` — текст результата хода;
- ``journal/<task_id>.jsonl`` — журнал событий (:mod:`prokop.tasks.journal`);
- ``tasks.lock`` — файловая блокировка :class:`prokop.lockfile.FileLock`.

Каждая изменяющая операция идёт через :meth:`TaskStore.transaction`:
чтение реестра под блокировкой, изменение, атомарная запись (``mkstemp`` +
``fsync`` + :func:`prokop.paths.replace_file`), затем best-effort запись
событий журнала. Битый реестр не затирается: файл перемещается в карантин
``tasks.json.broken-<ts>``; при ``strict=True`` (по умолчанию) операция
отклоняется :class:`TaskStoreError`, при ``strict=False`` работа продолжается
с пустым реестром (повреждённый файл остаётся в карантине).

Методы возвращают копии :class:`Task` — внутреннее состояние транзакции
наружу не отдаётся.
"""

from __future__ import annotations

import json
import logging
import math
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.lockfile import LOCK_TIMEOUT_SECONDS, FileLock
from prokop.paths import replace_file, resolve_tasks_path
from prokop.security.redact import mask_payload
from prokop.tasks.config import DEFAULT_MAX_TASKS
from prokop.tasks.journal import TaskJournal, journal_path
from prokop.tasks.model import (
    DEFAULT_EXECUTOR,
    DEFAULT_MAX_ATTEMPTS,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_CREATED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PLANNED,
    STATUS_REVIEW,
    STATUS_RUNNING,
    STATUS_WAITING,
    STATUSES,
    TERMINAL,
    Task,
    TaskError,
    dependencies_ready,
    hash_goal,
    initial_status,
    validate_dependencies,
    validate_task_id,
    validate_transition,
)
from prokop.timeutil import utcnow

logger = logging.getLogger(__name__)

#: Имя и версия файла реестра.
REGISTRY_FILENAME = "tasks.json"
REGISTRY_VERSION = 1

#: Имена подкаталогов и файла блокировки.
LOCK_FILENAME = "tasks.lock"
PROMPTS_DIRNAME = "prompts"
RESULTS_DIRNAME = "results"

#: Предел длины ``error``/``note`` (после маскирования секретов).
MAX_TEXT_LEN = 500


class TaskStoreError(TaskError):
    """Ошибка хранилища задач (повреждённый реестр, карантин)."""


def _ts(value: Any = None) -> str:
    """Нормализовать момент времени в ISO-строку (по умолчанию — сейчас UTC)."""
    if value is None:
        return utcnow().isoformat()
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    if isinstance(value, str) and value.strip():
        return value
    raise TaskError("время должно быть ISO-строкой или datetime")


def _optional_ts(value: Any) -> Optional[str]:
    """Нормализовать необязательный момент времени (``None`` остаётся ``None``)."""
    if value is None:
        return None
    return _ts(value)


def _parse_ts(value: Any) -> Optional[datetime]:
    """Разобрать ISO-строку (или ``datetime``) в aware-datetime UTC; иначе ``None``."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _mask_only(value: Any) -> str:
    """Строка с замаскированными секретами без усечения."""
    return str(mask_payload(str(value)))


def _clean_text(value: Any, *, limit: Optional[int] = MAX_TEXT_LEN) -> Optional[str]:
    """Замаскировать секреты и (опционально) усечь текст до ``limit`` знаков."""
    if value is None:
        return None
    text = _mask_only(value)
    if limit is not None and len(text) > limit:
        text = text[:limit]
    return text


def _check_count(name: str, value: Any) -> Optional[int]:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise TaskError(f"{name} должен быть целым >= 0, получено {value!r}")
    return value


def _check_cost(value: Any) -> Optional[float]:
    if value is None:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise TaskError(f"cost должен быть числом >= 0, получено {value!r}")
    return float(value)


def _check_optional_str(name: str, value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise TaskError(f"{name} должен быть строкой, получено {value!r}")
    return value


def _copy(task: Task) -> Task:
    """Копия задачи, отвязанная от внутреннего состояния хранилища."""
    return Task.from_dict(task.to_dict())


@dataclass
class RegistryState:
    """Состояние реестра внутри одной транзакции (read-modify-write)."""

    seq: int = 0
    tasks: list[Task] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    dirty: bool = False

    def find(self, task_id: str) -> Optional[Task]:
        """Найти задачу по id (``None`` — нет такой)."""
        for task in self.tasks:
            if task.task_id == task_id:
                return task
        return None

    def require(self, task_id: str) -> Task:
        """Найти задачу по id; отсутствие — :class:`TaskError`."""
        task = self.find(task_id)
        if task is None:
            raise TaskError(f"задача не найдена: {task_id!r}")
        return task

    def by_id(self) -> dict[str, Task]:
        """Словарь ``id → Task`` для проверки зависимостей и переходов."""
        return {task.task_id: task for task in self.tasks}

    def emit(
        self,
        task_id: str,
        type: str,
        *,
        ts: str,
        from_status: Optional[str] = None,
        to_status: Optional[str] = None,
        **fields: Any,
    ) -> int:
        """Записать событие в очередь журнала и увеличить ``seq`` реестра."""
        self.seq += 1
        self.dirty = True
        self.events.append(
            {
                "seq": self.seq,
                "ts": ts,
                "type": type,
                "task_id": task_id,
                "from_status": from_status,
                "to_status": to_status,
                **fields,
            }
        )
        return self.seq


class TaskStore:
    """Реестр задач профиля и операции жизненного цикла под блокировкой."""

    def __init__(
        self,
        root: Path | str | None = None,
        *,
        profile: Optional[str] = None,
        max_tasks: int = DEFAULT_MAX_TASKS,
        strict: bool = True,
        lock_timeout: float = LOCK_TIMEOUT_SECONDS,
    ) -> None:
        self.root = Path(root) if root is not None else resolve_tasks_path(profile)
        self.max_tasks = int(max_tasks)
        self.strict = bool(strict)
        self.lock_timeout = float(lock_timeout)
        self.journal = TaskJournal(self.root)

    # --- пути ---------------------------------------------------------------

    @property
    def registry_path(self) -> Path:
        return self.root / REGISTRY_FILENAME

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_FILENAME

    @property
    def prompts_dir(self) -> Path:
        return self.root / PROMPTS_DIRNAME

    @property
    def results_dir(self) -> Path:
        return self.root / RESULTS_DIRNAME

    def prompt_path(self, task_id: str) -> Path:
        """Путь файла цели задачи: ``prompts/<id>.txt``."""
        validate_task_id(task_id)
        return self.prompts_dir / f"{task_id}.txt"

    def result_path(self, task_id: str) -> Path:
        """Путь файла результата задачи: ``results/<id>.txt``."""
        validate_task_id(task_id)
        return self.results_dir / f"{task_id}.txt"

    def journal_path(self, task_id: str) -> Path:
        """Путь журнала задачи: ``journal/<id>.jsonl``."""
        return journal_path(self.root, task_id)

    def prompt_text(self, task_id: str) -> Optional[str]:
        """Текст цели задачи (``None`` — файла нет)."""
        try:
            return self.prompt_path(task_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def result_text(self, task_id: str) -> Optional[str]:
        """Текст результата задачи (``None`` — файла нет)."""
        try:
            return self.result_path(task_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def lock(self, *, timeout: Optional[float] = None) -> FileLock:
        """Файловая блокировка реестра (для внешней сериализации/тестов)."""
        return FileLock(
            self.lock_path,
            self.lock_timeout if timeout is None else float(timeout),
        )

    # --- чтение/запись реестра ---------------------------------------------

    def _quarantine_locked(self) -> Path:
        """Переместить повреждённый реестр в ``tasks.json.broken-<ts>``."""
        path = self.registry_path
        stamp = utcnow().strftime("%Y%m%d-%H%M%S")
        target = path.with_name(f"{path.name}.broken-{stamp}")
        counter = 1
        while target.exists():
            target = path.with_name(f"{path.name}.broken-{stamp}-{counter}")
            counter += 1
        os.replace(path, target)
        return target

    def _handle_broken_locked(self, exc: BaseException) -> RegistryState:
        broken = self._quarantine_locked()
        if self.strict:
            raise TaskStoreError(
                "реестр задач повреждён; файл перемещён в карантин "
                f"{broken.name} ({type(exc).__name__})"
            ) from exc
        logger.warning(
            "tasks: реестр задач повреждён (%s), файл перемещён в карантин %s",
            type(exc).__name__,
            broken.name,
        )
        return RegistryState()

    def _parse_registry(self, data: Any) -> RegistryState:
        if not isinstance(data, dict):
            raise TaskStoreError(
                f"реестр задач: корень должен быть словарём, получено {type(data).__name__}"
            )
        version = data.get("version")
        if version != REGISTRY_VERSION:
            raise TaskStoreError(
                f"реестр задач: неподдерживаемая версия {version!r} (ожидается {REGISTRY_VERSION})"
            )
        seq = data.get("seq", 0)
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            raise TaskStoreError(f"реестр задач: seq должен быть целым >= 0, получено {seq!r}")
        items = data.get("tasks")
        if not isinstance(items, list):
            raise TaskStoreError("реестр задач: tasks должен быть списком")
        tasks: list[Task] = []
        seen: set[str] = set()
        for item in items:
            task = Task.from_dict(item)
            if task.task_id in seen:
                raise TaskStoreError(f"реестр задач: повторяется id {task.task_id!r}")
            seen.add(task.task_id)
            tasks.append(task)
        validate_dependencies({task.task_id: task for task in tasks})
        return RegistryState(seq=seq, tasks=tasks)

    def _read_locked(self) -> RegistryState:
        path = self.registry_path
        if not path.exists():
            return RegistryState()
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            return self._parse_registry(data)
        except TaskError as exc:
            return self._handle_broken_locked(exc)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            return self._handle_broken_locked(exc)

    def _write_registry(self, state: RegistryState) -> None:
        payload = {
            "version": REGISTRY_VERSION,
            "seq": state.seq,
            "tasks": [task.to_dict() for task in state.tasks],
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        self.root.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(self.root), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(tmp_name, self.registry_path)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _flush_events(self, state: RegistryState) -> None:
        for event in state.events:
            payload = dict(event)
            task_id = payload.pop("task_id")
            type_ = payload.pop("type")
            seq = payload.pop("seq")
            ts = payload.pop("ts")
            self.journal.append(task_id, type_, seq=seq, ts=ts, **payload)

    @contextmanager
    def transaction(self) -> Iterator[RegistryState]:
        """Read-modify-write реестра под ``tasks.lock`` с атомарной записью.

        Тело под блокировкой получает :class:`RegistryState`; если оно
        завершилось без исключения и состояние изменено, реестр пишется целиком
        (``mkstemp`` + ``fsync`` + ``replace_file``), после чего события журнала
        дописываются best-effort. Исключение в теле отменяет запись.
        """
        with FileLock(self.lock_path, timeout=self.lock_timeout):
            state = self._read_locked()
            yield state
            if state.dirty or state.events:
                self._write_registry(state)
                self._flush_events(state)

    def _snapshot(self) -> RegistryState:
        """Снимок реестра для чтения (каталог без реестра не создаётся)."""
        if not self.registry_path.exists():
            return RegistryState()
        with FileLock(self.lock_path, timeout=self.lock_timeout):
            return self._read_locked()

    # --- чтение -------------------------------------------------------------

    def get(self, task_id: str) -> Optional[Task]:
        """Задача по id (копия) или ``None``."""
        validate_task_id(task_id)
        state = self._snapshot()
        task = state.find(task_id)
        return _copy(task) if task is not None else None

    def list(self, status: Optional[str] = None, limit: Optional[int] = None) -> list[Task]:
        """Список задач: приоритет по убыванию, затем порядок добавления."""
        if status is not None and status not in STATUSES:
            raise TaskError(
                f"неизвестный статус {status!r}: допустимы {', '.join(STATUSES)}"
            )
        state = self._snapshot()
        tasks = list(state.tasks)
        if status is not None:
            tasks = [task for task in tasks if task.status == status]
        tasks.sort(key=lambda task: -task.priority)
        if limit is not None:
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
                raise TaskError(f"limit должен быть целым >= 0, получено {limit!r}")
            tasks = tasks[:limit]
        return [_copy(task) for task in tasks]

    # --- общие помощники переходов -----------------------------------------

    def _emit_transition(
        self,
        state: RegistryState,
        task: Task,
        target: str,
        *,
        now: str,
        event_type: str,
        **fields: Any,
    ) -> None:
        from_status = task.status
        task.status = target
        task.updated_at = now
        state.emit(
            task.task_id,
            event_type,
            ts=now,
            from_status=from_status,
            to_status=target,
            **fields,
        )

    def _require_status(
        self, task: Task, expected: tuple[str, ...], action: str
    ) -> None:
        """Явная проверка исходного статуса для методов-действий.

        Таблица ``TRANSITIONS`` допускает, например, ``waiting → running`` и
        ``review → completed``; метод ``claim`` при этом относится только к
        ``planned``, а ``complete`` — только к ``running``. Без этой проверки
        действие прошло бы по чужой ветке таблицы.
        """
        if task.status not in expected:
            raise TaskError(
                f"{action}: задача {task.task_id!r} в статусе {task.status!r}, "
                f"требуется {' или '.join(expected)}"
            )

    def _promote_ready_locked(self, state: RegistryState, now: str) -> list[str]:
        by_id = state.by_id()
        promoted: list[str] = []
        for task in state.tasks:
            if task.status != STATUS_CREATED:
                continue
            if not dependencies_ready(task, by_id):
                continue
            validate_transition(task, STATUS_PLANNED, dependencies=by_id)
            self._emit_transition(
                state, task, STATUS_PLANNED, now=now, event_type="planned"
            )
            promoted.append(task.task_id)
        return promoted

    # --- добавление ---------------------------------------------------------

    def add(
        self,
        task_id: str,
        title: str,
        goal: str = "",
        *,
        needs: Any = (),
        priority: int = 0,
        executor: str = DEFAULT_EXECUTOR,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        review: bool = False,
        deadline: Optional[str] = None,
        budget: Optional[float] = None,
        max_wall_s: Optional[int] = None,
        acceptance: Optional[str] = None,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Добавить задачу: уникальный id, лимит, DAG-зависимости, prompt-файл.

        Без ``needs`` задача получает ``planned``, с ``needs`` — ``created``.
        Текст ``goal`` пишется в ``prompts/<id>.txt``; в реестре остаются только
        ``prompt_hash`` и заголовок. ``note`` маскируется и усекается.
        """
        validate_task_id(task_id)
        now_ts = _ts(now)
        if isinstance(needs, str) or needs is None:
            if needs is None:
                needs_list: list[str] = []
            else:
                raise TaskError("needs должен быть списком идентификаторов")
        else:
            needs_list = list(needs)
        if not isinstance(title, str):
            raise TaskError("title должен быть строкой")
        clean_title = _mask_only(title)
        if not isinstance(goal, str):
            raise TaskError("goal должен быть строкой")
        prompt_hash = hash_goal(goal) if goal else ""
        clean_note = _clean_text(note)
        clean_acceptance = _clean_text(acceptance, limit=None)

        with self.transaction() as state:
            if state.find(task_id) is not None:
                raise TaskError(f"задача уже существует: {task_id!r}")
            if len(state.tasks) >= self.max_tasks:
                raise TaskError(
                    f"достигнут предел числа задач max_tasks={self.max_tasks}"
                )
            task = Task(
                task_id=task_id,
                title=clean_title,
                prompt_hash=prompt_hash,
                status=initial_status(needs_list),
                priority=priority,
                needs=needs_list,
                executor=executor,
                max_attempts=max_attempts,
                review=review,
                deadline=deadline,
                budget=budget,
                max_wall_s=max_wall_s,
                acceptance=clean_acceptance,
                created_at=now_ts,
                updated_at=now_ts,
                note=clean_note,
            )
            validate_dependencies({**state.by_id(), task.task_id: task})
            if goal:
                path = self.prompt_path(task.task_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(goal, encoding="utf-8")
            state.tasks.append(task)
            state.emit(
                task.task_id,
                "task_added",
                ts=now_ts,
                to_status=task.status,
                priority=task.priority,
                needs=list(task.needs),
            )
            return _copy(task)

    # --- исполнение ---------------------------------------------------------

    def claim(
        self,
        task_id: str,
        *,
        now: Any = None,
        lease_until: Any = None,
        pid: Optional[int] = None,
    ) -> Task:
        """Атомарно занять задачу: ``planned → running``, ``attempts += 1``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        lease_ts = _optional_ts(lease_until)
        if pid is not None and (
            not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
        ):
            raise TaskError(f"pid должен быть целым > 0, получено {pid!r}")
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_PLANNED,), "claim")
            validate_transition(task, STATUS_RUNNING, dependencies=state.by_id())
            if task.attempts + 1 > task.max_attempts:
                raise TaskError(
                    f"задача {task_id!r}: попытки исчерпаны "
                    f"({task.attempts}/{task.max_attempts})"
                )
            task.attempts += 1
            task.pid = pid if pid is not None else os.getpid()
            task.lease_until = lease_ts
            task.started_at = now_ts
            task.error = None
            task.finished_at = None
            self._emit_transition(
                state,
                task,
                STATUS_RUNNING,
                now=now_ts,
                event_type="claimed",
                attempt=task.attempts,
                pid=task.pid,
                lease_until=lease_ts,
            )
            return _copy(task)

    def complete(
        self,
        task_id: str,
        *,
        result: Optional[str] = None,
        review: Optional[bool] = None,
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        run_id: Optional[str] = None,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        cost: Optional[float] = None,
        api_calls: Optional[int] = None,
        note: Optional[str] = None,
        error: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Завершить ход: ``running → review|completed`` и продвинуть зависимых.

        ``result`` пишется в ``results/<id>.txt`` (``result_path`` — абсолютный
        путь). ``review=None`` берёт флаг ``task.review``. После ``completed``
        зависимые ``created``-задачи, чьи ``needs`` выполнены, в той же
        транзакции переводятся в ``planned``.
        """
        validate_task_id(task_id)
        now_ts = _ts(now)
        tokens_in = _check_count("tokens_in", tokens_in)
        tokens_out = _check_count("tokens_out", tokens_out)
        api_calls = _check_count("api_calls", api_calls)
        cost = _check_cost(cost)
        for name, value in (
            ("session_id", session_id),
            ("turn_id", turn_id),
            ("run_id", run_id),
        ):
            _check_optional_str(name, value)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_RUNNING,), "complete")
            want_review = task.review if review is None else bool(review)
            target = STATUS_REVIEW if want_review else STATUS_COMPLETED
            validate_transition(task, target, dependencies=state.by_id())
            result_path: Optional[str] = None
            if result is not None:
                path = self.result_path(task_id)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(str(result), encoding="utf-8")
                result_path = str(path)
                task.result_path = result_path
            if session_id is not None:
                task.session_id = session_id
            if turn_id is not None:
                task.turn_id = turn_id
            if run_id is not None:
                task.run_id = run_id
            if tokens_in is not None:
                task.tokens_in = tokens_in
            if tokens_out is not None:
                task.tokens_out = tokens_out
            if cost is not None:
                task.cost = cost
            if api_calls is not None:
                task.api_calls = api_calls
            if note is not None:
                task.note = _clean_text(note)
            if error is not None:
                task.error = _clean_text(error)
            task.finished_at = now_ts
            task.pid = None
            task.lease_until = None
            event_fields = {
                key: value
                for key, value in (
                    ("session_id", session_id),
                    ("turn_id", turn_id),
                    ("run_id", run_id),
                    ("tokens_in", tokens_in),
                    ("tokens_out", tokens_out),
                    ("cost", cost),
                    ("api_calls", api_calls),
                    ("result_path", result_path),
                    ("note", task.note if note is not None else None),
                    ("error", task.error if error is not None else None),
                )
                if value is not None
            }
            self._emit_transition(
                state,
                task,
                target,
                now=now_ts,
                event_type="review" if target == STATUS_REVIEW else "completed",
                **event_fields,
            )
            if target == STATUS_COMPLETED:
                self._promote_ready_locked(state, now_ts)
            return _copy(task)

    def fail(
        self,
        task_id: str,
        *,
        error: Optional[str] = None,
        note: Optional[str] = None,
        session_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        run_id: Optional[str] = None,
        tokens_in: Optional[int] = None,
        tokens_out: Optional[int] = None,
        cost: Optional[float] = None,
        api_calls: Optional[int] = None,
        now: Any = None,
    ) -> Task:
        """Провалить выполняемую задачу: ``running → failed``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        tokens_in = _check_count("tokens_in", tokens_in)
        tokens_out = _check_count("tokens_out", tokens_out)
        api_calls = _check_count("api_calls", api_calls)
        cost = _check_cost(cost)
        for name, value in (
            ("session_id", session_id),
            ("turn_id", turn_id),
            ("run_id", run_id),
        ):
            _check_optional_str(name, value)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_RUNNING,), "fail")
            validate_transition(task, STATUS_FAILED, dependencies=state.by_id())
            if session_id is not None:
                task.session_id = session_id
            if turn_id is not None:
                task.turn_id = turn_id
            if run_id is not None:
                task.run_id = run_id
            if tokens_in is not None:
                task.tokens_in = tokens_in
            if tokens_out is not None:
                task.tokens_out = tokens_out
            if cost is not None:
                task.cost = cost
            if api_calls is not None:
                task.api_calls = api_calls
            if error is not None:
                task.error = _clean_text(error)
            if note is not None:
                task.note = _clean_text(note)
            task.finished_at = now_ts
            task.pid = None
            task.lease_until = None
            event_fields = {
                key: value
                for key, value in (
                    ("tokens_in", tokens_in),
                    ("tokens_out", tokens_out),
                    ("cost", cost),
                    ("api_calls", api_calls),
                    ("error", task.error if error is not None else None),
                    ("note", task.note if note is not None else None),
                )
                if value is not None
            }
            self._emit_transition(
                state, task, STATUS_FAILED, now=now_ts, event_type="failed", **event_fields
            )
            return _copy(task)

    def mark_waiting(
        self,
        task_id: str,
        *,
        gate_id: Optional[str] = None,
        turn_id: Optional[str] = None,
        session_id: Optional[str] = None,
        run_id: Optional[str] = None,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Приостановить выполняемую задачу на гейте: ``running → waiting``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        for name, value in (
            ("gate_id", gate_id),
            ("turn_id", turn_id),
            ("session_id", session_id),
            ("run_id", run_id),
        ):
            _check_optional_str(name, value)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_RUNNING,), "mark_waiting")
            validate_transition(task, STATUS_WAITING, dependencies=state.by_id())
            if gate_id is not None:
                task.gate_id = gate_id
            if turn_id is not None:
                task.turn_id = turn_id
            if session_id is not None:
                task.session_id = session_id
            if run_id is not None:
                task.run_id = run_id
            if note is not None:
                task.note = _clean_text(note)
            task.pid = None
            task.lease_until = None
            event_fields = {
                key: value
                for key, value in (
                    ("gate_id", gate_id),
                    ("turn_id", turn_id),
                    ("session_id", session_id),
                    ("run_id", run_id),
                )
                if value is not None
            }
            self._emit_transition(
                state,
                task,
                STATUS_WAITING,
                now=now_ts,
                event_type="waiting",
                **event_fields,
            )
            return _copy(task)

    def resume_to_running(
        self,
        task_id: str,
        *,
        pid: Optional[int] = None,
        lease_until: Any = None,
        now: Any = None,
    ) -> Task:
        """Продолжить ожидающую задачу: ``waiting → running`` (без роста attempts)."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        lease_ts = _optional_ts(lease_until)
        if pid is not None and (
            not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0
        ):
            raise TaskError(f"pid должен быть целым > 0, получено {pid!r}")
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_WAITING,), "resume_to_running")
            validate_transition(task, STATUS_RUNNING, dependencies=state.by_id())
            task.pid = pid if pid is not None else os.getpid()
            task.lease_until = lease_ts
            self._emit_transition(
                state,
                task,
                STATUS_RUNNING,
                now=now_ts,
                event_type="resumed",
                pid=task.pid,
                lease_until=lease_ts,
            )
            return _copy(task)

    # --- проверка человеком -------------------------------------------------

    def accept(
        self,
        task_id: str,
        *,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Принять задачу из ``review``: ``review → completed`` и продвинуть зависимых."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_REVIEW,), "accept")
            validate_transition(task, STATUS_COMPLETED, dependencies=state.by_id())
            if note is not None:
                task.note = _clean_text(note)
            task.finished_at = now_ts
            task.pid = None
            task.lease_until = None
            event_fields = {"note": task.note} if note is not None else {}
            self._emit_transition(
                state, task, STATUS_COMPLETED, now=now_ts, event_type="accepted", **event_fields
            )
            self._promote_ready_locked(state, now_ts)
            return _copy(task)

    def reject(
        self,
        task_id: str,
        *,
        error: Optional[str] = None,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Отклонить задачу из ``review``: ``review → failed``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_REVIEW,), "reject")
            validate_transition(task, STATUS_FAILED, dependencies=state.by_id())
            if error is not None:
                task.error = _clean_text(error)
            if note is not None:
                task.note = _clean_text(note)
            task.finished_at = now_ts
            task.pid = None
            task.lease_until = None
            event_fields = {
                key: value
                for key, value in (
                    ("error", task.error if error is not None else None),
                    ("note", task.note if note is not None else None),
                )
                if value is not None
            }
            self._emit_transition(
                state, task, STATUS_FAILED, now=now_ts, event_type="rejected", **event_fields
            )
            return _copy(task)

    # --- пауза/отмена/повтор ------------------------------------------------

    def pause(
        self,
        task_id: str,
        *,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Поставить на паузу: ``created|planned → paused``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_CREATED, STATUS_PLANNED), "pause")
            validate_transition(task, STATUS_PAUSED, dependencies=state.by_id())
            if note is not None:
                task.note = _clean_text(note)
            event_fields = {"note": task.note} if note is not None else {}
            self._emit_transition(
                state, task, STATUS_PAUSED, now=now_ts, event_type="paused", **event_fields
            )
            return _copy(task)

    def resume_paused(
        self,
        task_id: str,
        *,
        now: Any = None,
    ) -> Task:
        """Снять паузу: ``paused → planned`` (зависимости готовы) или ``created``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_PAUSED,), "resume_paused")
            by_id = state.by_id()
            target = (
                STATUS_PLANNED if dependencies_ready(task, by_id) else STATUS_CREATED
            )
            validate_transition(task, target, dependencies=by_id)
            self._emit_transition(
                state, task, target, now=now_ts, event_type="unpaused"
            )
            return _copy(task)

    def cancel(
        self,
        task_id: str,
        *,
        note: Optional[str] = None,
        now: Any = None,
    ) -> Task:
        """Отменить задачу: ``created|planned|paused|review → cancelled``."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            validate_transition(task, STATUS_CANCELLED, dependencies=state.by_id())
            if note is not None:
                task.note = _clean_text(note)
            task.finished_at = now_ts
            task.pid = None
            task.lease_until = None
            event_fields = {"note": task.note} if note is not None else {}
            self._emit_transition(
                state, task, STATUS_CANCELLED, now=now_ts, event_type="cancelled", **event_fields
            )
            return _copy(task)

    def retry(
        self,
        task_id: str,
        *,
        now: Any = None,
    ) -> Task:
        """Повторить проваленную задачу: ``failed → planned`` при остатке попыток."""
        validate_task_id(task_id)
        now_ts = _ts(now)
        with self.transaction() as state:
            task = state.require(task_id)
            self._require_status(task, (STATUS_FAILED,), "retry")
            validate_transition(task, STATUS_PLANNED, dependencies=state.by_id())
            task.error = None
            task.pid = None
            task.lease_until = None
            task.finished_at = None
            self._emit_transition(
                state,
                task,
                STATUS_PLANNED,
                now=now_ts,
                event_type="retried",
                attempt=task.attempts,
            )
            return _copy(task)

    # --- обслуживание -------------------------------------------------------

    def promote_ready(self, *, now: Any = None) -> list[str]:
        """Перевести ``created → planned`` все задачи с выполненными ``needs``."""
        now_ts = _ts(now)
        with self.transaction() as state:
            return self._promote_ready_locked(state, now_ts)

    def recover_stale(self, now: Any = None) -> list[str]:
        """Пометить зависшие ``running`` (``lease_until < now``) как ``failed``.

        Ошибка — ``interrupted``; автоповтора нет (повтор только явным ``retry``
        при остатке попыток). Свежие и ``waiting``-задачи не трогаются.
        """
        now_ts = _ts(now)
        now_dt = _parse_ts(now_ts)
        if now_dt is None:
            raise TaskError(f"не удалось разобрать время now={now!r}")
        recovered: list[str] = []
        with self.transaction() as state:
            for task in state.tasks:
                if task.status != STATUS_RUNNING:
                    continue
                lease_dt = _parse_ts(task.lease_until)
                if lease_dt is None or not lease_dt < now_dt:
                    continue
                validate_transition(task, STATUS_FAILED, dependencies=state.by_id())
                task.error = "interrupted"
                task.finished_at = now_ts
                task.pid = None
                task.lease_until = None
                self._emit_transition(
                    state,
                    task,
                    STATUS_FAILED,
                    now=now_ts,
                    event_type="recovered",
                    error="interrupted",
                )
                recovered.append(task.task_id)
            return recovered

    def prune(self, days: int, now: Any = None) -> list[str]:
        """Удалить терминальные задачи старше ``days`` дней (активные не трогаются)."""
        if not isinstance(days, int) or isinstance(days, bool) or days < 1:
            raise TaskError(f"days должен быть целым >= 1, получено {days!r}")
        now_ts = _ts(now)
        now_dt = _parse_ts(now_ts)
        if now_dt is None:
            raise TaskError(f"не удалось разобрать время now={now!r}")
        cutoff = now_dt - timedelta(days=days)
        removed: list[str] = []
        with self.transaction() as state:
            kept: list[Task] = []
            for task in state.tasks:
                stale = False
                if task.status in TERMINAL:
                    moment = None
                    for candidate in (task.finished_at, task.updated_at, task.created_at):
                        moment = _parse_ts(candidate)
                        if moment is not None:
                            break
                    stale = moment is not None and moment < cutoff
                if stale:
                    removed.append(task.task_id)
                else:
                    kept.append(task)
            if removed:
                state.tasks[:] = kept
                state.dirty = True
        return removed


__all__ = [
    "LOCK_FILENAME",
    "MAX_TEXT_LEN",
    "PROMPTS_DIRNAME",
    "REGISTRY_FILENAME",
    "REGISTRY_VERSION",
    "RESULTS_DIRNAME",
    "RegistryState",
    "TaskStore",
    "TaskStoreError",
]
