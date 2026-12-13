"""Тикер планировщика: проверка наступивших заданий и их запуск.

Тик сериализуется блокировкой «один тик на машину». Пропущенные во время
простоя повторяющиеся задания догоняются одним объединением (следующий
запуск пересчитывается от текущего момента, а не веером от прошлого).
Разовые задания исполняются в пределах льготного окна после пропуска.

Задания с целью доставки ``opencode…`` не откладываются агенту и не держат
headless-сессию внутри тика: они ставятся задачей в очередь оркестратора
(``orchestrator/tasks.json``), воркер поднимается отсоединённым процессом,
статус уходит в трекер, а квитанция — в ``cron/outputs/<id>/<stamp>.txt``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.cron import delivery
from prokop.cron.executor import execute_script
from prokop.cron.model import Job
from prokop.cron.schedule import ScheduleKind, next_run
from prokop.cron.store import JobStore

#: Льготное окно для разовых заданий после пропуска, секунд.
GRACE_SECONDS = 120.0

#: Префикс цели доставки, означающей «поставить задачу оркестратору».
OPENCODE_TARGET_PREFIX = "opencode"

#: Пометка задачи в реестре оркестратора, если воркер не удалось поднять.
NOTE_LAUNCH_FAILED = "launch_failed"


@dataclass
class OrchestrationReceipt:
    """Итог постановки крон-задания в оркестратор."""

    task_id: Optional[str] = None
    project: str = ""
    alias: Optional[str] = None
    agent: str = ""
    pid: Optional[int] = None
    launched: bool = False
    blocked: bool = False
    reason: Optional[str] = None


@dataclass
class TickResult:
    """Итог одного тика."""

    executed: list[str] = field(default_factory=list)
    quiet: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    expired: list[str] = field(default_factory=list)
    skipped_paused: list[str] = field(default_factory=list)
    deferred_agent: list[str] = field(default_factory=list)
    #: Задания, поставленные в очередь оркестратора (цель ``opencode…``).
    queued_orchestrate: list[str] = field(default_factory=list)
    #: Соответствие «задание крона → задача оркестратора».
    orchestrated: dict[str, str] = field(default_factory=dict)


def is_opencode_target(target: Optional[str]) -> bool:
    """Цель доставки означает постановку задачи в оркестратор."""
    return (target or "").strip().lower().startswith(OPENCODE_TARGET_PREFIX)


def _target_alias(target: Optional[str]) -> str:
    """Алиас проекта из цели доставки: ``opencode:kladez`` → ``kladez``."""
    raw = (target or "").strip()
    for separator in (":", "/"):
        if separator in raw:
            return raw.split(separator, 1)[1].strip()
    return ""


def _ensure_tag(prompt: str, alias: str) -> str:
    """Дописать ``#project:<alias>``, если тега в промпте ещё нет."""
    text = (prompt or "").strip()
    if not alias or "#project:" in text.lower():
        return text
    return f"{text} #project:{alias}".strip()


class Ticker:
    """Тикер планировщика над магазином заданий."""

    def __init__(
        self,
        store: JobStore,
        home: Path,
        *,
        now_fn: Optional[Callable[[], datetime]] = None,
        orchestrate: Optional[Callable[[Job], OrchestrationReceipt]] = None,
        launch: Optional[Callable[[str], Optional[int]]] = None,
        report: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.store = store
        self.home = Path(home)
        self.now_fn = now_fn or datetime.now
        self._orchestrate = orchestrate or self._orchestrate_default
        self._launch = launch or self._launch_default
        self._report = report or self._report_default

    # --- тик ------------------------------------------------------------

    def tick(self) -> TickResult:
        """Один проход: исполнить наступившие задания и пересчитать времена."""
        result = TickResult()
        with self.store.locked():
            jobs = self.store.load()
            now = self.now_fn()
            updated: list[Job] = []
            for job in jobs:
                if job.paused:
                    result.skipped_paused.append(job.id)
                    updated.append(job)
                    continue
                if not job.next_run or job.schedule is None:
                    updated.append(job)
                    continue
                due = datetime.fromisoformat(job.next_run)
                if due > now:
                    updated.append(job)
                    continue
                self._fire(job, due, now, result)
                self._advance(job, due, now)
                updated.append(job)
            self.store.save(updated)
        return result

    # --- исполнение ---------------------------------------------------------

    def _fire(self, job: Job, due: datetime, now: datetime, result: TickResult) -> None:
        is_one_shot = job.schedule.kind in (ScheduleKind.ONCE, ScheduleKind.AT)
        if is_one_shot and (now - due).total_seconds() > GRACE_SECONDS:
            result.expired.append(job.id)
            return

        if is_opencode_target(job.delivery_target) and job.prompt:
            self._fire_opencode(job, result)
            return

        if job.script:
            execution = execute_script(job.script)
            if execution.silent:
                result.quiet.append(job.id)
            elif execution.ok:
                self._deliver(job, execution.stdout)
                result.executed.append(job.id)
            else:
                self._deliver(job, f"⚠️ вотчдог: задание «{job.name}» завершилось ошибкой (код {execution.exit_code}).")
                job.error_count += 1
                result.errors.append(job.id)
            return

        # Задание с промптом, но без скрипта — агентный ход (Фаза 2).
        result.deferred_agent.append(job.id)

    def _fire_opencode(self, job: Job, result: TickResult) -> None:
        """Поставить задание в очередь оркестратора и отчитаться.

        Ошибка постановки не роняет тик: задание уходит в вотчдог, а счётчик
        ошибок задания растёт — иначе одно сломанное задание останавливало бы
        весь планировщик.
        """
        try:
            receipt = self._orchestrate(job)
        except Exception as exc:  # noqa: BLE001 - тик не должен падать
            self._deliver(job, self._watchdog_text(job, exc))
            job.error_count += 1
            result.errors.append(job.id)
            return

        self._report_status(job, receipt)
        if receipt.blocked:
            self._deliver(
                job,
                self._watchdog_text(job, receipt.reason or "задача не запущена"),
            )
            job.error_count += 1
            result.errors.append(job.id)
            return

        result.queued_orchestrate.append(job.id)
        if receipt.task_id:
            result.orchestrated[job.id] = receipt.task_id
        self._deliver(job, self._receipt_text(job, receipt))

    def _watchdog_text(self, job: Job, reason: Any) -> str:
        return (
            f"⚠️ вотчдог: задание «{job.name}» не поставлено в оркестратор: {reason}."
        )

    def _receipt_text(self, job: Job, receipt: OrchestrationReceipt) -> str:
        lines = [
            f"Задание «{job.name}» поставлено в оркестратор ({job.delivery_target}).",
            f"задача: {receipt.task_id}",
            f"проект: {receipt.project}",
            f"агент: {receipt.agent}",
        ]
        if receipt.alias:
            lines.append(f"алиас: {receipt.alias}")
        if receipt.pid:
            lines.append(f"pid воркера: {receipt.pid}")
        if receipt.task_id:
            log_path = self.home / "orchestrator" / "logs" / f"{receipt.task_id}.ndjson"
            lines.append(f"лог задачи: {log_path}")
        return "\n".join(lines) + "\n"

    def _deliver(self, job: Job, payload: str) -> None:
        try:
            delivery.deliver_result(job, payload, home=self.home)
        except delivery.DeliveryError:
            pass

    # --- оркестратор (ленивые импорты: cron не тянет оркестратор при импорте) ---

    def _orchestrate_default(self, job: Job) -> OrchestrationReceipt:
        """Поставить промпт задания в ``orchestrator/tasks.json`` и поднять воркер."""
        from prokop.orchestrator import queue, router, tasks
        from prokop.orchestrator.registry import GLOBAL_PROJECT

        alias = _target_alias(job.delivery_target)
        prompt = _ensure_tag(job.prompt or "", alias)
        route = router.route(prompt, None, tag=alias or None)
        if route is not None:
            project, agent, route_alias = route.project, route.agent, route.alias
        else:
            # Проект не определён: кросс-проектная задача идёт в global,
            # уточняющий вопрос агенту здесь невозможен (тик без человека).
            project, agent, route_alias = GLOBAL_PROJECT, tasks.DEFAULT_AGENT, None

        registry_path = self.home / "orchestrator" / "tasks.json"
        task = queue.enqueue(
            project=project,
            prompt=prompt,
            agent=agent,
            path=registry_path,
        )
        receipt = OrchestrationReceipt(
            task_id=task.task_id,
            project=project,
            alias=route_alias,
            agent=agent,
        )
        try:
            pid = self._launch(task.task_id)
        except OSError as exc:
            queue.complete(
                task.task_id,
                status=tasks.STATUS_BLOCKED,
                note=NOTE_LAUNCH_FAILED,
                path=registry_path,
            )
            receipt.blocked = True
            receipt.reason = f"воркер не запустился ({exc.__class__.__name__})"
            return receipt
        receipt.launched = pid is not None
        receipt.pid = pid
        return receipt

    @staticmethod
    def _launch_default(task_id: str) -> Optional[int]:
        """Поднять detached-воркер оркестратора (``python -m ...worker --task``)."""
        from prokop.orchestrator import worker

        return worker.launch(task_id)

    def _report_status(self, job: Job, receipt: OrchestrationReceipt) -> None:
        """Отметить задачу в трекере (ошибка отчёта тик не роняет).

        Передаётся локальный маркер (``" "`` — ждёт, ``"!"`` — блок): файловый
        трекер пишет его как есть, MCP-режим сам переводит в ``waiting``/
        ``blocked`` через ``to_tracker_status``.
        """
        description = f"[крон {job.id}] {job.name}"
        if receipt.task_id:
            description += f" → задача {receipt.task_id}"
        try:
            from prokop.orchestrator import reporter

            status = reporter.STATUS_BLOCKED if receipt.blocked else reporter.STATUS_WAITING
            self._report(
                description=description,
                project=receipt.project,
                status=status,
                executor=receipt.agent or "прокопий",
                allow_local_ids=True,
            )
        except Exception:  # noqa: BLE001 - трекер не должен ронять тик
            return

    @staticmethod
    def _report_default(**kwargs: Any) -> Any:
        from prokop.orchestrator import reporter

        return reporter.report_task(**kwargs)

    # --- пересчёт времени ---------------------------------------------------

    def _advance(self, job: Job, due: datetime, now: datetime) -> None:
        job.last_run_at = now.isoformat()
        if job.schedule.kind in (ScheduleKind.ONCE, ScheduleKind.AT):
            job.next_run = None  # разовое выполнено
            return
        if job.schedule.kind is ScheduleKind.INTERVAL:
            # Догон одним объединением: от текущего момента, не веером.
            job.next_run = (now + timedelta(minutes=job.schedule.minutes or 0)).isoformat()
            return
        if job.schedule.kind is ScheduleKind.CRON:
            nxt = next_run(job.schedule, now)
            job.next_run = nxt.isoformat() if nxt else None


def add_job(
    store: JobStore,
    job: Job,
    *,
    now: Optional[datetime] = None,
) -> Job:
    """Добавить задание с вычисленным следующим запуском."""
    now = now or datetime.now()
    job.created_at = job.created_at or now.isoformat()
    job.next_run = (next_run(job.schedule, now) or now).isoformat()
    store.upsert(job)
    return job
