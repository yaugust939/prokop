"""Движок Task Engine: один ход на задачу, аренда, пауза и восстановление.

Движок связывает :class:`prokop.tasks.store.TaskStore` (переходы и журнал),
секцию конфигурации :class:`prokop.tasks.config.TasksConfig` и исполнителя
:class:`TaskRunner`. В 0.15.0 исполнитель один — ``executor: "turn"`` (один
существующий ход агента); сеть и транспорт движок не создаёт: вызов хода — за
``TaskRunner``.

Контракт runner'а:

- ``run(task) -> TaskRunOutcome`` — выполнить задачу;
- ``resume(task, *, approved: bool = True, note: str = "") -> TaskRunOutcome`` —
  продолжить ожидающую задачу после ответа на гейт подтверждения.

``task`` — копия записи задачи; кроме полей модели runner читает атрибуты,
которые движок выставляет на копии:

- ``budget`` — потолок стоимости из задачи (``None`` — без потолка),
  он же продублирован как ``max_cost``;
- ``max_wall_s`` — потолок настенных секунд на ход из секции ``tasks``;
- ``deadline`` — ISO-881 дедлайн задачи;
- ``prompt_path`` — путь к файлу цели ``prompts/<task_id>.txt``.

Исход runner'а — :class:`TaskRunOutcome` со статусом ``done``, ``failed`` или
``paused`` (пауза на гейте: ``gate_id``/``turn_id``/``session_id``/``run_id``).
Исключение внутри ``runner.run``/``runner.resume`` не вылетает наружу: задача
переводится в ``failed`` с ошибкой ``Класс: сообщение`` (секреты маскируются,
длина <= 500), а ``run_next`` может продолжить со следующей задачи.

Коды и исходы: ``enabled: false`` → :class:`TaskError` (у CLI код 1) для
``run``/``run_next``/``resume``; ``add``/``list``/``show`` работают всегда.
Лимит ``max_parallel`` и пустая очередь возвращают :class:`RunResult` с
``ran=False`` и ``reason="limit"``/``"empty"`` (код 0 у CLI). Занятая живая
аренда или ожидание человека (``running``/``waiting``/``review``) →
:class:`TaskBusyError` (подкласс :class:`TaskError`, у CLI код 3). Задача с
истёкшим ``deadline`` переводится в ``failed`` (``error="deadline_exceeded"``)
без вызова runner'а.
"""

from __future__ import annotations

import logging
import os
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional, Protocol, runtime_checkable

from prokop.security.redact import mask_payload
from prokop.tasks.config import TasksConfig, tasks_config_from_dict
from prokop.tasks.model import (
    DEFAULT_EXECUTOR,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_CREATED,
    STATUS_FAILED,
    STATUS_PAUSED,
    STATUS_PLANNED,
    STATUS_REVIEW,
    STATUS_RUNNING,
    STATUS_WAITING,
    Task,
    TaskError,
    dependencies_ready,
)
from prokop.tasks.store import MAX_TEXT_LEN, TaskStore
from prokop.timeutil import utcnow

logger = logging.getLogger(__name__)

#: Допустимые статусы исхода runner'а.
OUTCOME_STATUSES: tuple[str, ...] = ("done", "failed", "paused")


class TaskBusyError(TaskError):
    """Задача занята живой арендой или ожидает человека (код 3 у CLI)."""


@dataclass
class TaskRunOutcome:
    """Исход одного вызова runner'а."""

    status: str
    response: Optional[str] = None
    error: Optional[str] = None
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    run_id: Optional[str] = None
    gate_id: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    cost: float = 0.0
    api_calls: int = 0

    def __post_init__(self) -> None:
        if self.status not in OUTCOME_STATUSES:
            raise TaskError(
                f"недопустимый статус исхода {self.status!r}: "
                f"ожидается {', '.join(OUTCOME_STATUSES)}"
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class TaskRunner(Protocol):
    """Исполнитель задачи (в 0.15.0 — один существующий ход агента).

    ``run(task)`` выполняет задачу, ``resume(task, approved=..., note=...)``
    продолжает задачу после паузы на гейте. Бюджеты и путь к цели см. в
    docstring модуля.
    """

    def run(self, task: Task) -> TaskRunOutcome:  # pragma: no cover - протокол
        ...

    def resume(
        self, task: Task, *, approved: bool = True, note: str = ""
    ) -> TaskRunOutcome:  # pragma: no cover - протокол
        ...


@dataclass
class RunResult:
    """Результат ``run``/``run_next``/``resume`` для CLI и тестов."""

    ran: bool
    reason: Optional[str] = None
    task: Optional[Task] = None
    outcome: Optional[TaskRunOutcome] = None

    @property
    def status(self) -> Optional[str]:
        """Итоговый статус задачи (``None``, если задачи нет)."""
        return self.task.status if self.task is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ran": self.ran,
            "reason": self.reason,
            "status": self.status,
            "task": self.task.to_dict() if self.task is not None else None,
            "outcome": self.outcome.to_dict() if self.outcome is not None else None,
        }


def _parse_ts(value: Any) -> Optional[datetime]:
    """Разобрать ISO-строку/``datetime`` в aware-datetime UTC; иначе ``None``."""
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


def _clean_error(value: Any) -> str:
    """Маска секретов + усечение ошибки до ``MAX_TEXT_LEN`` (как в store)."""
    text = str(mask_payload(str(value)))
    return text[:MAX_TEXT_LEN]


class TaskEngine:
    """Движок очереди задач профиля.

    :param store: хранилище :class:`TaskStore` (реестр/журнал/файлы).
    :param config: :class:`TasksConfig` или сырой словарь секции ``tasks``
        (``None`` — умолчания, движок выключен).
    :param runner: исполнитель :class:`TaskRunner` (один ход на задачу).
    :param now_fn: функция текущего времени (``datetime`` или ISO-строка);
        по умолчанию UTC-сейчас. Нужна для детерминированных тестов и аренды.
    """

    def __init__(
        self,
        store: TaskStore,
        config: TasksConfig | dict[str, Any] | None,
        runner: TaskRunner,
        *,
        now_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.store = store
        if isinstance(config, TasksConfig):
            self.config = config
        elif config is None:
            self.config = TasksConfig()
        else:
            self.config = tasks_config_from_dict(config)
        self.runner = runner
        self.now_fn = now_fn

    # --- время и проверки ---------------------------------------------------

    def _now(self) -> datetime:
        raw = self.now_fn() if self.now_fn is not None else utcnow()
        moment = _parse_ts(raw)
        if moment is None:
            raise TaskError(f"now_fn вернул неразбираемое время: {raw!r}")
        return moment

    def _now_iso(self) -> str:
        return self._now().isoformat()

    def _require_enabled(self) -> None:
        if not self.config.enabled:
            raise TaskError(
                "Task Engine выключен: включите tasks.enabled: true в конфигурации профиля"
            )

    def _running_count(self) -> int:
        return len(self.store.list(status=STATUS_RUNNING))

    def _runner_task(self, task: Task) -> Task:
        """Копия задачи для runner'а с бюджетами и путём к цели."""
        run_task = Task.from_dict(task.to_dict())
        wall_limit = (
            task.max_wall_s if task.max_wall_s is not None else self.config.max_wall_s
        )
        setattr(run_task, "max_wall_s", wall_limit)
        setattr(run_task, "max_cost", task.budget)
        setattr(run_task, "prompt_path", str(self.store.prompt_path(task.task_id)))
        return run_task

    # --- постановка и чтение ------------------------------------------------

    def add(
        self,
        task_id: str,
        title: str,
        goal: str = "",
        *,
        needs: Any = (),
        priority: int = 0,
        executor: str = DEFAULT_EXECUTOR,
        max_attempts: Optional[int] = None,
        review: Optional[bool] = None,
        deadline: Optional[str] = None,
        budget: Optional[float] = None,
        max_wall_s: Optional[int] = None,
        acceptance: Optional[str] = None,
        note: Optional[str] = None,
    ) -> Task:
        """Добавить задачу (делегирует store); работает и при ``enabled: false``.

        ``max_attempts``/``review`` по умолчанию берутся из секции ``tasks``.
        """
        if len(self.store.list()) >= self.config.max_tasks:
            raise TaskError(
                f"достигнут предел числа задач max_tasks={self.config.max_tasks}"
            )
        return self.store.add(
            task_id,
            title,
            goal,
            needs=needs,
            priority=priority,
            executor=executor,
            max_attempts=(
                self.config.max_attempts if max_attempts is None else max_attempts
            ),
            review=self.config.review if review is None else review,
            deadline=deadline,
            budget=budget,
            max_wall_s=max_wall_s,
            acceptance=acceptance,
            note=note,
            now=self._now_iso(),
        )

    def list(
        self, status: Optional[str] = None, limit: Optional[int] = None
    ) -> list[Task]:
        """Список задач (делегирует store; сортировка store)."""
        return self.store.list(status=status, limit=limit)

    def show(self, task_id: str) -> Task:
        """Задача по id; отсутствие — :class:`TaskError`."""
        task = self.store.get(task_id)
        if task is None:
            raise TaskError(f"задача не найдена: {task_id!r}")
        return task

    def next_task(self) -> Optional[Task]:
        """Следующая ``planned``-задача: приоритет desc, затем порядок добавления.

        Чистый выбор без побочных эффектов: ``enabled`` и ``max_parallel`` здесь
        не проверяются (лимит — в :meth:`run`/:meth:`run_next`), задачи
        ``created`` продвигает :meth:`run_next` через ``store.promote_ready``.
        Задачи с невыполненными ``needs`` пропускаются.
        """
        planned = self.store.list(status=STATUS_PLANNED)
        if not planned:
            return None
        by_id = {task.task_id: task for task in self.store.list()}
        for task in planned:
            if dependencies_ready(task, by_id):
                return task
        return None

    # --- запуск -------------------------------------------------------------

    def run(self, task_id: str) -> RunResult:
        """Запустить конкретную задачу одним ходом.

        Требует ``tasks.enabled: true``. Перед запуском выполняется
        ``recover_stale``. ``running``/``waiting``/``review`` → занята/ждёт
        человека (:class:`TaskBusyError`); терминальные и прочие статусы —
        :class:`TaskError`. При исчерпании ``max_parallel`` возвращается
        ``RunResult(ran=False, reason="limit")`.
        """
        self._require_enabled()
        now_dt = self._now()
        now_iso = now_dt.isoformat()
        self.store.recover_stale(now=now_iso)
        task = self.store.get(task_id)
        if task is None:
            raise TaskError(f"задача не найдена: {task_id!r}")
        if task.status == STATUS_RUNNING:
            raise TaskBusyError(f"задача {task_id!r} уже выполняется (аренда активна)")
        if task.status in (STATUS_WAITING, STATUS_REVIEW):
            raise TaskBusyError(
                f"задача {task_id!r} в статусе {task.status!r}: ожидает человека"
            )
        if task.status != STATUS_PLANNED:
            raise TaskError(
                f"задачу {task_id!r} нельзя запустить из статуса {task.status!r}"
            )
        if self._running_count() >= self.config.max_parallel:
            return RunResult(ran=False, reason="limit", task=task)
        claimed, deadline_failed = self._claim(task, now_dt)
        if deadline_failed is not None:
            return RunResult(
                ran=False, reason="deadline_exceeded", task=deadline_failed
            )
        return self._execute_claimed(claimed, now_dt)

    def run_next(self) -> RunResult:
        """Взять и выполнить следующую ``planned``-задачу (или сообщить причину).

        Возвращает ``RunResult(ran=False, reason="empty")`` при пустой очереди и
        ``reason="limit"`` при исчерпании ``max_parallel``. Исключение runner'а
        не вылетает наружу: задача становится ``failed``, следующая может
        исполняться.
        """
        self._require_enabled()
        now_dt = self._now()
        now_iso = now_dt.isoformat()
        self.store.recover_stale(now=now_iso)
        for _ in range(10_000):
            if self._running_count() >= self.config.max_parallel:
                return RunResult(ran=False, reason="limit")
            self.store.promote_ready(now=now_iso)
            task = self.next_task()
            if task is None:
                return RunResult(ran=False, reason="empty")
            try:
                claimed, deadline_failed = self._claim(task, now_dt)
            except TaskBusyError:
                continue
            if deadline_failed is not None:
                return RunResult(
                    ran=False, reason="deadline_exceeded", task=deadline_failed
                )
            return self._execute_claimed(claimed, now_dt)
        return RunResult(ran=False, reason="empty")

    def _claim(self, task: Task, now_dt: datetime) -> tuple[Optional[Task], Optional[Task]]:
        """Занять задачу; при истёкшем дедлайне сразу провалить без runner'а.

        Возвращает ``(claimed, None)`` или ``(None, failed_deadline_task)``.
        Гонка со вторым исполнителем → :class:`TaskBusyError`.
        """
        now_iso = now_dt.isoformat()
        lease_until = (
            now_dt + timedelta(seconds=self.config.stale_after_s)
        ).isoformat()
        deadline = _parse_ts(task.deadline)
        expired = deadline is not None and deadline < now_dt
        try:
            claimed = self.store.claim(
                task.task_id,
                now=now_iso,
                lease_until=lease_until,
                pid=os.getpid(),
            )
        except TaskError as exc:
            current = self.store.get(task.task_id)
            if current is not None and current.status == STATUS_RUNNING:
                raise TaskBusyError(
                    f"задача {task.task_id!r} уже занята другим исполнителем"
                ) from exc
            raise
        if expired:
            failed = self.store.fail(
                task.task_id, error="deadline_exceeded", now=now_iso
            )
            return None, failed
        return claimed, None

    def _invoke(
        self, task_id: str, call: Callable[[], TaskRunOutcome]
    ) -> TaskRunOutcome:
        """Вызвать runner с изоляцией исключений (статус ``failed``)."""
        try:
            return call()
        except Exception as exc:  # изоляция: ход/агент не должен ронять очередь
            logger.warning(
                "tasks: runner упал на задаче %s (%s)",
                task_id,
                exc.__class__.__name__,
            )
            text = (
                f"{exc.__class__.__name__}: {exc}"
                if str(exc)
                else exc.__class__.__name__
            )
            return TaskRunOutcome(status=STATUS_FAILED, error=_clean_error(text))

    def _normalize_outcome(self, outcome: Any) -> TaskRunOutcome:
        """Проверить исход runner'а; мусор → ``failed``, ошибка — с маской."""
        if not isinstance(outcome, TaskRunOutcome):
            return TaskRunOutcome(
                status=STATUS_FAILED,
                error=f"runner вернул {type(outcome).__name__} вместо TaskRunOutcome",
            )
        if outcome.status not in OUTCOME_STATUSES:
            return TaskRunOutcome(
                status=STATUS_FAILED,
                error=f"недопустимый статус исхода {outcome.status!r}",
            )
        error = _clean_error(outcome.error) if outcome.error is not None else None
        return replace(outcome, error=error)

    def _apply_outcome(
        self, task_id: str, outcome: TaskRunOutcome, now_iso: str
    ) -> Task:
        """Перевести задачу по исходу runner'а через store (история/журнал)."""
        if outcome.status == "done":
            return self.store.complete(
                task_id,
                result=outcome.response,
                review=None,
                session_id=outcome.session_id,
                turn_id=outcome.turn_id,
                run_id=outcome.run_id,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                cost=outcome.cost,
                api_calls=outcome.api_calls,
                now=now_iso,
            )
        if outcome.status == "failed":
            return self.store.fail(
                task_id,
                error=outcome.error or "runner_failed",
                session_id=outcome.session_id,
                turn_id=outcome.turn_id,
                run_id=outcome.run_id,
                tokens_in=outcome.tokens_in,
                tokens_out=outcome.tokens_out,
                cost=outcome.cost,
                api_calls=outcome.api_calls,
                now=now_iso,
            )
        return self.store.mark_waiting(
            task_id,
            gate_id=outcome.gate_id,
            turn_id=outcome.turn_id,
            session_id=outcome.session_id,
            run_id=outcome.run_id,
            now=now_iso,
        )

    def _execute_claimed(self, task: Task, now_dt: datetime) -> RunResult:
        """Выполнить занятую задачу ходом runner'а и применить исход."""
        run_task = self._runner_task(task)
        outcome = self._invoke(task.task_id, lambda: self.runner.run(run_task))
        outcome = self._normalize_outcome(outcome)
        final = self._apply_outcome(task.task_id, outcome, now_dt.isoformat())
        return RunResult(ran=True, reason=None, task=final, outcome=outcome)

    # --- продолжение после паузы -------------------------------------------

    def resume(
        self, task_id: str, *, approved: bool = True, note: str = ""
    ) -> RunResult:
        """Продолжить ``waiting``-задачу: ``waiting → running`` и ``runner.resume``.

        Сигнатура runner'а: ``resume(task, *, approved=True, note="")``.
        Не ``waiting`` → :class:`TaskError`; при лимите ``max_parallel`` —
        ``RunResult(ran=False, reason="limit")``. Исходы как у :meth:`run`.
        """
        self._require_enabled()
        now_dt = self._now()
        now_iso = now_dt.isoformat()
        self.store.recover_stale(now=now_iso)
        task = self.store.get(task_id)
        if task is None:
            raise TaskError(f"задача не найдена: {task_id!r}")
        if task.status != STATUS_WAITING:
            raise TaskError(
                f"resume: задача {task_id!r} в статусе {task.status!r}, требуется waiting"
            )
        if self._running_count() >= self.config.max_parallel:
            return RunResult(ran=False, reason="limit", task=task)
        lease_until = (
            now_dt + timedelta(seconds=self.config.stale_after_s)
        ).isoformat()
        try:
            claimed = self.store.resume_to_running(
                task_id, pid=os.getpid(), lease_until=lease_until, now=now_iso
            )
        except TaskError as exc:
            current = self.store.get(task_id)
            if current is not None and current.status == STATUS_RUNNING:
                raise TaskBusyError(
                    f"задача {task_id!r} уже занята другим исполнителем"
                ) from exc
            raise
        run_task = self._runner_task(claimed)
        outcome = self._invoke(
            task_id,
            lambda: self.runner.resume(run_task, approved=approved, note=note),
        )
        outcome = self._normalize_outcome(outcome)
        final = self._apply_outcome(task_id, outcome, now_iso)
        return RunResult(ran=True, reason=None, task=final, outcome=outcome)

    # --- локальные действия (делегируют store, enabled не требуется) --------

    def pause(self, task_id: str) -> Task:
        """Поставить задачу на паузу (``created|planned → paused``)."""
        return self.store.pause(task_id, now=self._now_iso())

    def cancel(self, task_id: str, *, note: Optional[str] = None) -> Task:
        """Отменить задачу (``created|planned|paused|review → cancelled``)."""
        return self.store.cancel(task_id, note=note, now=self._now_iso())

    def retry(self, task_id: str) -> Task:
        """Повторить ``failed``-задачу при остатке попыток и готовых ``needs``."""
        return self.store.retry(task_id, now=self._now_iso())

    def accept(self, task_id: str, *, note: Optional[str] = None) -> Task:
        """Принять ``review``-задачу: ``review → completed`` + продвижение зависимых."""
        return self.store.accept(task_id, note=note, now=self._now_iso())

    def reject(self, task_id: str, reason: str = "", *, note: Optional[str] = None) -> Task:
        """Отклонить ``review``-задачу: ``review → failed`` (``reason`` → error)."""
        return self.store.reject(
            task_id,
            error=reason if reason else None,
            note=note,
            now=self._now_iso(),
        )

    def recover(self) -> list[str]:
        """Восстановить зависшие ``running`` (``lease_until < now``) → ``failed``."""
        return self.store.recover_stale(now=self._now_iso())

    def prune(self, days: Optional[int] = None, now: Any = None) -> list[str]:
        """Удалить терминальные задачи старше ``days`` дней (по умолчанию из конфига)."""
        if days is None:
            days = self.config.retention_days
        moment = now if now is not None else self._now_iso()
        return self.store.prune(days, now=moment)


__all__ = [
    "OUTCOME_STATUSES",
    "RunResult",
    "TaskBusyError",
    "TaskEngine",
    "TaskRunOutcome",
    "TaskRunner",
]
