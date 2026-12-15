"""CLI Task Engine: подкоманды ``prokop tasks ...``.

Команды работают с очередью задач профиля (``<home профиля>/tasks/``):
``add``/``list``/``show`` — всегда и без сети; ``run``/``run_next``/``resume``
требуют ``tasks.enabled: true`` и выполняют один ход через штатный
``CliTaskRunner`` (существующие ``_turn_async`` / ``run_turn_resume``, без
нового LLM-клиента). Исполнитель подменяется швом
``Context.task_runner_factory`` (тесты).

Коды возврата: ``0`` — успех (в т.ч. ``run --next`` при пустой очереди/лимите
``{"ran": false, "reason": "empty|limit"}``); ``1`` — ошибка использования,
валидации или состояния (неизвестный id, дубль, зависимости, цикл, выключенный
движок, недопустимый переход); ``2`` — исполнение задачи завершилось ошибкой
(задача в ``failed``); ``3`` — задача ждёт человека (``waiting`` с ``gate_id``,
``review``) или занята живой арендой (``TaskBusyError``). Сырой текст цели
``goal`` в вывод ``list``/``show`` не попадает (только ``prompt_hash`` и путь).
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional
from uuid import uuid4

from prokop.cli import commands
from prokop.cli.commands import (
    EXIT_PAUSED,
    EXIT_RUNTIME,
    EXIT_USAGE,
    CliError,
    Context,
    Result,
)
from prokop.lockfile import LockError
from prokop.loop.budgets import Budgets
from prokop.paths import TASKS_DIR
from prokop.tasks.config import TasksConfig, tasks_config_from_dict
from prokop.tasks.engine import (
    RunResult,
    TaskBusyError,
    TaskEngine,
    TaskRunOutcome,
    TaskRunner,
)
from prokop.tasks.model import Task, TaskError, validate_task_id
from prokop.tasks.store import TaskStore


class _NoRunner:
    """Заглушка runner'а для локальных команд (ход не выполняется)."""

    def run(self, task: Task) -> TaskRunOutcome:  # pragma: no cover - защита
        raise TaskError("эта команда не исполняет задачу")

    def resume(
        self, task: Task, *, approved: bool = True, note: str = ""
    ) -> TaskRunOutcome:  # pragma: no cover - защита
        raise TaskError("эта команда не продолжает задачу")


def _as_int(value: Any) -> int:
    """Целое из числа/строки; ``None`` и мусор — ``0``."""
    if value is None or isinstance(value, bool):
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _outcome_from_result(result: Result, task: Task) -> TaskRunOutcome:
    """Перевести ``Result`` хода в исход задачи (``done|failed|paused``)."""
    data = result.data if isinstance(result.data, dict) else {}
    if result.code == EXIT_PAUSED:
        return TaskRunOutcome(
            status="paused",
            gate_id=data.get("gate_id"),
            turn_id=data.get("turn_id") or task.turn_id,
            session_id=data.get("session_id") or task.session_id,
            run_id=data.get("run_id") or task.run_id,
            api_calls=_as_int(data.get("api_calls")),
        )
    if result.code == 0:
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        cost = 0.0
        raw_cost = usage.get("cost")
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            cost = max(0.0, float(raw_cost))
        response = data.get("response")
        return TaskRunOutcome(
            status="done",
            response=str(response if response is not None else (result.text or "")),
            session_id=data.get("session_id") or task.session_id,
            turn_id=data.get("turn_id") or task.turn_id,
            run_id=data.get("run_id") or task.run_id,
            tokens_in=_as_int(usage.get("tokens_in", data.get("tokens_in"))),
            tokens_out=_as_int(usage.get("tokens_out", data.get("tokens_out"))),
            cost=cost,
            api_calls=_as_int(data.get("api_calls", usage.get("iterations"))),
        )
    return TaskRunOutcome(
        status="failed",
        error=str(result.text or f"ход завершился с кодом {result.code}"),
        session_id=data.get("session_id") or task.session_id,
        turn_id=data.get("turn_id") or task.turn_id,
        run_id=data.get("run_id") or task.run_id,
        api_calls=_as_int(data.get("api_calls")),
    )


class CliTaskRunner:
    """Штатный исполнитель задач: один существующий ход агента.

    ``run(task)`` читает текст цели из ``tasks/prompts/<task_id>.txt`` и
    вызывает ``commands._turn_async(..., budgets=Budgets(...), source="task")``;
    ``resume(task, approved=..., note=...)`` вызывает существующий
    ``commands.run_turn_resume(ctx, task.turn_id, ...)``. Бюджеты: настенные
    секунды — ``task.max_wall_s`` (иначе ``tasks.max_wall_s``), стоимость —
    ``task.budget``. Код 0 → ``done``, код 3 → ``paused``, ошибка → ``failed``.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        provider: Optional[str] = None,
        model: Optional[str] = None,
    ) -> None:
        self.ctx = ctx
        self.provider = provider
        self.model = model

    def _budgets(self, task: Task, tcfg: TasksConfig) -> Budgets:
        wall = task.max_wall_s if task.max_wall_s is not None else tcfg.max_wall_s
        return Budgets(run_budget_seconds=float(wall), cost_budget=task.budget)

    def _goal(self, task: Task) -> str:
        path = Path(self.ctx.home) / TASKS_DIR / "prompts" / f"{task.task_id}.txt"
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""

    def run(self, task: Task) -> TaskRunOutcome:
        return asyncio.run(self._run(task))

    async def _run(self, task: Task) -> TaskRunOutcome:
        config = self.ctx.config_loader(self.ctx.home)
        tcfg = tasks_config_from_dict(getattr(config, "tasks", None))
        goal = self._goal(task)
        if not goal.strip():
            return TaskRunOutcome(
                status="failed",
                error=f"файл цели задачи не найден или пуст: prompts/{task.task_id}.txt",
            )
        budgets = self._budgets(task, tcfg)
        try:
            result = await commands._turn_async(
                self.ctx,
                goal,
                provider=self.provider,
                model=self.model,
                budgets=budgets,
                source="task",
            )
        except commands.CliError as exc:
            return TaskRunOutcome(status="failed", error=str(exc))
        return _outcome_from_result(result, task)

    def resume(
        self, task: Task, *, approved: bool = True, note: str = ""
    ) -> TaskRunOutcome:
        return asyncio.run(self._resume(task, approved=approved, note=note))

    async def _resume(
        self, task: Task, *, approved: bool, note: str
    ) -> TaskRunOutcome:
        if not task.turn_id:
            return TaskRunOutcome(
                status="failed", error="у задачи нет turn_id для продолжения"
            )
        config = self.ctx.config_loader(self.ctx.home)
        tcfg = tasks_config_from_dict(getattr(config, "tasks", None))
        budgets = self._budgets(task, tcfg)
        try:
            result = await commands.run_turn_resume(
                self.ctx,
                task.turn_id,
                approved=approved,
                note=note,
                provider=self.provider,
                model=self.model,
                budgets=budgets,
                source="task",
            )
        except commands.CliError as exc:
            return TaskRunOutcome(status="failed", error=str(exc))
        return _outcome_from_result(result, task)


def build_runner(
    ctx: Context,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
) -> TaskRunner:
    """Собрать исполнителя: фабрика контекста (тесты) или штатный CLI-runner."""
    factory = getattr(ctx, "task_runner_factory", None)
    if factory is not None:
        runner = factory(ctx, provider=provider, model=model)
        return runner
    return CliTaskRunner(ctx, provider=provider, model=model)


def _engine(
    ctx: Context,
    *,
    runner: Optional[TaskRunner] = None,
    max_wall_s: Optional[int] = None,
) -> tuple[TaskEngine, TaskStore, TasksConfig]:
    """Собрать движок задач профиля из контекста CLI."""
    config = ctx.config_loader(ctx.home)
    tcfg = tasks_config_from_dict(getattr(config, "tasks", None))
    if max_wall_s is not None:
        if max_wall_s <= 0:
            raise CliError("--max-wall-s должен быть целым > 0", EXIT_USAGE)
        tcfg = replace(tcfg, max_wall_s=int(max_wall_s))
    store = TaskStore(root=Path(ctx.home) / TASKS_DIR, max_tasks=tcfg.max_tasks)
    engine = TaskEngine(store, tcfg, runner if runner is not None else _NoRunner())
    return engine, store, tcfg


def _parse_needs(raw: Optional[str]) -> list[str]:
    """Разобрать ``--needs a,b`` в список идентификаторов."""
    if not raw:
        return []
    return [part.strip() for part in str(raw).split(",") if part.strip()]


def _waiting_question(ctx: Context, task: Task) -> str:
    """Вопрос гейта для ``waiting``-задачи (без сети; при отсутствии — заглушка)."""
    if task.gate_id and task.session_id:
        try:
            store = ctx.session_store_factory(ctx.home)
            try:
                gate = ctx.gate_store_factory(store).get(task.gate_id)
            finally:
                store.close()
            if gate:
                return commands._gate_question(gate)
        except Exception:  # noqa: BLE001 — отсутствие state.db не ломает вывод
            pass
    return "требуется подтверждение"


def _busy_result(
    ctx: Context, task: Optional[Task], message: str, task_id: Optional[str]
) -> Result:
    """Ответ для занятой/ожидающей задачи: код 3 и поля продолжения."""
    data: dict[str, Any] = {
        "ran": False,
        "reason": "busy",
        "status": task.status if task is not None else None,
        "task": task.to_dict() if task is not None else None,
        "outcome": None,
        "error": message,
    }
    lines = [message]
    if task is not None and task.status == "waiting":
        question = _waiting_question(ctx, task)
        command = f"prokop tasks resume {task.task_id}"
        data.update(
            {
                "gate_id": task.gate_id,
                "turn_id": task.turn_id,
                "session_id": task.session_id,
                "run_id": task.run_id,
                "question": question,
                "command": command,
            }
        )
        lines = [question, f"Продолжить: {command}"]
    elif task is not None and task.status == "review":
        data["command"] = f"prokop tasks accept {task.task_id}"
        lines.append(
            f"Принять: prokop tasks accept {task.task_id} / "
            f"отклонить: prokop tasks reject {task.task_id}"
        )
    return Result(data=data, text="\n".join(lines), code=EXIT_PAUSED)


def _run_result(ctx: Context, result: RunResult, engine: TaskEngine) -> Result:
    """Преобразовать ``RunResult`` движка в ``Result`` CLI с кодом возврата."""
    data = result.to_dict()
    task = result.task
    outcome = result.outcome
    if result.reason in ("empty", "limit") and (
        task is None or result.reason == "limit"
    ):
        if result.reason == "empty":
            text = "Очередь задач пуста"
        else:
            text = (
                "Лимит параллельности исчерпан "
                f"(max_parallel={engine.config.max_parallel})"
            )
        return Result(data=data, text=text, code=0)
    if task is None:
        return Result(data=data, text="Задача не выполнена", code=0)
    if result.reason == "deadline_exceeded" or task.status == "failed":
        error = task.error or "задача завершилась ошибкой"
        data["error"] = error
        return Result(
            data=data,
            text=f"Задача {task.task_id} завершилась ошибкой: {error}",
            code=EXIT_RUNTIME,
        )
    if task.status == "waiting":
        question = _waiting_question(ctx, task)
        command = f"prokop tasks resume {task.task_id}"
        data.update(
            {
                "gate_id": task.gate_id,
                "turn_id": task.turn_id,
                "session_id": task.session_id,
                "run_id": task.run_id,
                "question": question,
                "command": command,
            }
        )
        return Result(
            data=data,
            text=f"{question}\nПродолжить: {command}",
            code=EXIT_PAUSED,
        )
    if task.status == "review":
        command = f"prokop tasks accept {task.task_id}"
        data["command"] = command
        text = (
            f"Задача {task.task_id} на проверке. Принять: {command} / "
            f"отклонить: prokop tasks reject {task.task_id}"
        )
        return Result(data=data, text=text, code=EXIT_PAUSED)
    response = outcome.response if outcome is not None and outcome.response else None
    text = response or f"Задача {task.task_id}: {task.status}"
    return Result(data=data, text=text, code=0)


def _task_result(task: Task) -> Result:
    return Result(
        data={"task": task.to_dict()},
        text=f"Задача {task.task_id}: {task.status}",
    )


def _raise_usage(exc: TaskError) -> CliError:
    return CliError(str(exc), EXIT_USAGE)


def _raise_lock(exc: LockError) -> CliError:
    return CliError("хранилище задач занято другим процессом", EXIT_RUNTIME)


# --- команды ---------------------------------------------------------------


def tasks_add(
    ctx: Context,
    goal: str,
    *,
    task_id: Optional[str] = None,
    title: Optional[str] = None,
    priority: int = 0,
    needs: Optional[str] = None,
    deadline: Optional[str] = None,
    max_attempts: Optional[int] = None,
    max_wall_s: Optional[int] = None,
    max_cost: Optional[float] = None,
    review: Optional[bool] = None,
    acceptance: Optional[str] = None,
) -> Result:
    """Добавить задачу в очередь (``prokop tasks add "<goal>"``)."""
    text_goal = goal if isinstance(goal, str) else str(goal)
    generated = task_id is None
    tid = task_id if task_id is not None else f"task-{uuid4().hex[:8]}"
    if title is None:
        # Сырой текст цели в заголовок по умолчанию не попадает: в реестре и
        # выводе list/show только безопасный заголовок (goal — в prompts/<id>.txt).
        title = f"Задача {tid}"
    try:
        validate_task_id(tid)
        engine, _, _ = _engine(ctx)
        task = engine.add(
            tid,
            title,
            text_goal,
            needs=_parse_needs(needs),
            priority=priority,
            max_attempts=max_attempts,
            max_wall_s=max_wall_s,
            review=review,
            deadline=deadline,
            budget=max_cost,
            acceptance=acceptance,
        )
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    data = {"task": task.to_dict(), "generated_id": generated}
    text = f"Задача {task.task_id}: {task.status} — {task.title}"
    return Result(data=data, text=text)


def tasks_list(
    ctx: Context,
    *,
    status: Optional[str] = None,
    limit: Optional[int] = None,
) -> Result:
    """Перечислить задачи (приоритет desc, затем порядок добавления)."""
    try:
        engine, _, _ = _engine(ctx)
        tasks = engine.list(status=status, limit=limit)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    data = {"count": len(tasks), "tasks": [task.to_dict() for task in tasks]}
    if not tasks:
        return Result(data=data, text="Задач нет")
    lines = [
        f"{task.task_id}  {task.status:<9}  p{task.priority}  {task.title}"
        for task in tasks
    ]
    return Result(data=data, text="\n".join(lines))


def tasks_show(ctx: Context, task_id: str) -> Result:
    """Показать задачу (без сырого текста цели — только хеш и путь)."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.show(task_id)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    data = {"task": task.to_dict()}
    lines = [
        f"Задача: {task.task_id}",
        f"Заголовок: {task.title}",
        f"Статус: {task.status}",
        f"Приоритет: {task.priority}",
        f"Зависимости: {', '.join(task.needs) or '—'}",
        f"Исполнитель: {task.executor}",
        f"Попытки: {task.attempts}/{task.max_attempts}",
        f"Проверка: {'да' if task.review else 'нет'}",
        f"Дедлайн: {task.deadline or '—'}",
        f"Бюджет: {task.budget if task.budget is not None else '—'}",
        f"Потолок хода: {task.max_wall_s if task.max_wall_s is not None else '—'}",
        f"Хеш цели: {task.prompt_hash or '—'}",
        f"Результат: {task.result_path or '—'}",
        f"Создана: {task.created_at or '—'}",
        f"Обновлена: {task.updated_at or '—'}",
    ]
    for label, value in (
        ("Начата", task.started_at),
        ("Завершена", task.finished_at),
        ("Сессия", task.session_id),
        ("Ход", task.turn_id),
        ("Прогон", task.run_id),
        ("Гейт", task.gate_id),
        ("Ошибка", task.error),
        ("Заметка", task.note),
        ("Приёмка", task.acceptance),
    ):
        if value:
            lines.append(f"{label}: {value}")
    return Result(data=data, text="\n".join(lines))


def tasks_run(
    ctx: Context,
    task_id: Optional[str] = None,
    *,
    next_task: bool = False,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    max_wall_s: Optional[int] = None,
) -> Result:
    """Запустить задачу ``<id>`` или следующую из очереди (``--next``)."""
    runner = build_runner(ctx, provider=provider, model=model)
    try:
        engine, store, _ = _engine(ctx, runner=runner, max_wall_s=max_wall_s)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    try:
        if next_task:
            result = engine.run_next()
        else:
            result = engine.run(task_id or "")
    except TaskBusyError as exc:
        task: Optional[Task] = None
        if task_id:
            try:
                task = store.get(task_id)
            except Exception:  # noqa: BLE001 — диагностика не должна падать
                task = None
        return _busy_result(ctx, task, str(exc), task_id)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _run_result(ctx, result, engine)


def tasks_resume(
    ctx: Context,
    task_id: str,
    *,
    approved: bool = True,
    note: str = "",
    provider: Optional[str] = None,
    model: Optional[str] = None,
    max_wall_s: Optional[int] = None,
) -> Result:
    """Продолжить ``waiting``-задачу после гейта (``--deny`` — отклонить)."""
    runner = build_runner(ctx, provider=provider, model=model)
    try:
        engine, store, _ = _engine(ctx, runner=runner, max_wall_s=max_wall_s)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    try:
        result = engine.resume(task_id, approved=approved, note=note)
    except TaskBusyError as exc:
        try:
            task: Optional[Task] = store.get(task_id)
        except Exception:  # noqa: BLE001
            task = None
        return _busy_result(ctx, task, str(exc), task_id)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _run_result(ctx, result, engine)


def tasks_accept(ctx: Context, task_id: str, *, note: Optional[str] = None) -> Result:
    """Принять ``review``-задачу (``review → completed``)."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.accept(task_id, note=note)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _task_result(task)


def tasks_reject(
    ctx: Context,
    task_id: str,
    *,
    reason: str = "",
    note: Optional[str] = None,
) -> Result:
    """Отклонить ``review``-задачу (``review → failed``)."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.reject(task_id, reason=reason, note=note)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _task_result(task)


def tasks_pause(ctx: Context, task_id: str) -> Result:
    """Поставить задачу на паузу (``created|planned → paused``)."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.pause(task_id)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _task_result(task)


def tasks_cancel(
    ctx: Context, task_id: str, *, note: Optional[str] = None
) -> Result:
    """Отменить задачу (``created|planned|paused|review → cancelled``)."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.cancel(task_id, note=note)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _task_result(task)


def tasks_retry(ctx: Context, task_id: str) -> Result:
    """Повторить ``failed``-задачу при остатке попыток и готовых ``needs``."""
    try:
        engine, _, _ = _engine(ctx)
        task = engine.retry(task_id)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    return _task_result(task)


def tasks_recover(ctx: Context) -> Result:
    """Восстановить зависшие ``running`` (истёкшая аренда) → ``failed``."""
    try:
        engine, _, _ = _engine(ctx)
        recovered = engine.recover()
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    data = {"recovered": recovered, "count": len(recovered)}
    if not recovered:
        return Result(data=data, text="Зависших задач нет")
    return Result(
        data=data,
        text=f"Восстановлено задач: {len(recovered)} ({', '.join(recovered)})",
    )


def tasks_prune(ctx: Context, *, days: Optional[int] = None) -> Result:
    """Удалить терминальные задачи старше ``days`` дней (по умолчанию из конфига)."""
    try:
        engine, _, _ = _engine(ctx)
        removed = engine.prune(days=days)
    except TaskError as exc:
        raise _raise_usage(exc) from exc
    except LockError as exc:
        raise _raise_lock(exc) from exc
    data = {"removed": removed, "count": len(removed)}
    if not removed:
        return Result(data=data, text="Нечего удалять")
    return Result(
        data=data,
        text=f"Удалено задач: {len(removed)} ({', '.join(removed)})",
    )


__all__ = [
    "CliTaskRunner",
    "build_runner",
    "tasks_accept",
    "tasks_add",
    "tasks_cancel",
    "tasks_list",
    "tasks_pause",
    "tasks_prune",
    "tasks_recover",
    "tasks_reject",
    "tasks_resume",
    "tasks_retry",
    "tasks_run",
    "tasks_show",
]
