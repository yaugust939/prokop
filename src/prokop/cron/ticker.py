"""Тикер планировщика: проверка наступивших заданий и их запуск.

Тик разделён на короткие критические секции под блокировкой магазина и
исполнение/доставку вне блокировки:

1. под блокировкой: чтение реестра, восстановление прерванных запусков,
   claim наступивших заданий (``run_id``/``run_state="running"``, сдвиг
   расписания) и сохранение — до любых побочных эффектов;
2. вне блокировки: исполнение скрипта/постановка в оркестратор;
3. под блокировкой: фиксация результата запуска и запись задания доставки
   в outbox ``cron/outbox/<job_id>/<run_id>.json``;
4. вне блокировки: доставка из outbox; при ошибке запись остаётся
   ``failed`` и повторяется на следующих тиках (идемпотентно для local).

Если процесс упал между claim и фиксацией, следующий тик помечает запуск
как ``failed``/``interrupted`` и НЕ перезапускает эффект молча (осознанное
ограничение at-least-once).

Пропущенные во время простоя повторяющиеся задания догоняются одним
объединением (следующий запуск пересчитывается от текущего момента, а не
веером от прошлого). Разовые задания исполняются в пределах льготного
окна после пропуска.

Задания с целью доставки ``opencode…`` не откладываются агенту и не держат
headless-сессию внутри тика: они ставятся задачей в очередь оркестратора
(``orchestrator/tasks.json``), воркер поднимается отсоединённым процессом,
статус уходит в трекер, а квитанция — в ``cron/outputs/<id>/<stamp>.txt``.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.cron import delivery
from prokop.cron.executor import execute_script
from prokop.cron.model import Job, OPENCODE_TARGET_PREFIX, is_opencode_target
from prokop.cron.schedule import ScheduleKind, next_run
from prokop.cron.store import JobStore, JobStoreError

logger = logging.getLogger(__name__)

#: Льготное окно для разовых заданий после пропуска, секунд.
GRACE_SECONDS = 120.0

#: Пометка задачи в реестре оркестратора, если воркер не удалось поднять.
NOTE_LAUNCH_FAILED = "launch_failed"

#: Каталог outbox относительно домашнего каталога профиля.
OUTBOX_DIRNAME = Path("cron") / "outbox"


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
    #: Ошибка магазина заданий (файл повреждён/недоступен); тик не сохранял.
    store_error: Optional[str] = None
    #: Задания, доставка результата которых не удалась (лежат в outbox).
    delivery_errors: list[str] = field(default_factory=list)
    #: Задания с ещё не доставленным результатом в outbox.
    delivery_pending: list[str] = field(default_factory=list)
    #: Задания, прерванные падением процесса (run_state был running).
    interrupted: list[str] = field(default_factory=list)
    #: Предупреждения тика (например, legacy prompt-only задание).
    warnings: list[str] = field(default_factory=list)


@dataclass
class _Outcome:
    """Результат исполнения одного claim вне блокировки."""

    payload: Optional[str] = None
    executed: bool = False
    quiet: bool = False
    error: bool = False
    error_text: Optional[str] = None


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


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Атомарно записать JSON (временный файл рядом + ``os.replace``)."""
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _append_unique(target_list: list[str], value: str) -> None:
    if value not in target_list:
        target_list.append(value)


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
        self._warned_legacy: set[str] = set()

    # --- свойства путей ---------------------------------------------------

    @property
    def outbox_dir(self) -> Path:
        return self.home / OUTBOX_DIRNAME

    # --- тик ------------------------------------------------------------

    def tick(self) -> TickResult:
        """Один проход: claim, исполнение, доставка."""
        result = TickResult()
        now = self.now_fn()
        claimed: list[tuple[Job, datetime]] = []

        # Фаза 1: под блокировкой только чтение/claim/сохранение.
        with self.store.locked():
            try:
                jobs = self.store.load()
            except JobStoreError as exc:
                result.store_error = str(exc)
                logger.error("cron: load failed: %s", exc.__class__.__name__)
                return result

            updated: list[Job] = []
            for job in jobs:
                if job.paused:
                    result.skipped_paused.append(job.id)
                    updated.append(job)
                    continue
                if job.run_state == "running":
                    # Процесс упал во время исполнения: эффект мог произойти,
                    # поэтому молча не перезапускаем — фиксируем прерывание.
                    job.run_state = "failed"
                    job.run_error = "interrupted"
                    result.interrupted.append(job.id)
                    logger.warning("cron: job %s marked interrupted", job.id)
                    updated.append(job)
                    continue
                if not job.next_run or job.schedule is None:
                    updated.append(job)
                    continue
                try:
                    due = datetime.fromisoformat(job.next_run)
                except ValueError:
                    updated.append(job)
                    continue
                if due > now:
                    updated.append(job)
                    continue
                if self._is_legacy_prompt_only(job):
                    # Старое prompt-only задание без script/opencode нельзя
                    # исполнить — не теряем его: расписание не двигаем.
                    result.deferred_agent.append(job.id)
                    message = (
                        f"задание {job.id}: prompt без скрипта и цели opencode "
                        "отложено, расписание не продвинуто"
                    )
                    if message not in result.warnings:
                        result.warnings.append(message)
                    if job.id not in self._warned_legacy:
                        self._warned_legacy.add(job.id)
                        logger.warning(
                            "cron: legacy prompt-only job %s deferred; schedule kept",
                            job.id,
                        )
                    updated.append(job)
                    continue

                # Claim: фиксируем запуск и сдвигаем расписание ДО эффекта.
                job.run_id = secrets.token_hex(8)
                job.run_state = "running"
                job.run_started_at = now.isoformat()
                job.run_error = None
                self._advance(job, due, now)
                updated.append(job)
                claimed.append((job, due))

            try:
                self.store.save(updated)
            except JobStoreError as exc:
                result.store_error = str(exc)
                logger.error("cron: save failed: %s", exc.__class__.__name__)
                return result

        # Фаза 2: повторить недоставленные результаты прошлых тиков.
        self._retry_outbox(result)

        # Фаза 3: исполнить claim вне блокировки, зафиксировать и доставить.
        for job, due in claimed:
            outcome = self._run_claimed(job, due, now, result)
            outbox_path: Optional[Path] = None

            with self.store.locked():
                try:
                    current = self.store.load()
                except JobStoreError as exc:
                    result.store_error = result.store_error or str(exc)
                    logger.error("cron: load failed on finalize: %s", exc.__class__.__name__)
                    current = None
                if current is not None:
                    found = next((j for j in current if j.id == job.id), None)
                    if found is not None and found.run_id == job.run_id:
                        found.run_state = "failed" if outcome.error else "done"
                        found.run_error = outcome.error_text
                        if outcome.error:
                            found.error_count += 1
                    try:
                        self.store.save(current)
                    except JobStoreError as exc:
                        result.store_error = result.store_error or str(exc)
                        logger.error(
                            "cron: save failed on finalize: %s", exc.__class__.__name__
                        )
                if outcome.payload is not None:
                    try:
                        outbox_path = self._write_outbox(job, outcome.payload, now)
                    except OSError as exc:
                        _append_unique(result.delivery_errors, job.id)
                        _append_unique(result.delivery_pending, job.id)
                        logger.error(
                            "cron: outbox write failed for job %s: %s",
                            job.id,
                            exc.__class__.__name__,
                        )

            if outbox_path is not None:
                self._attempt_outbox_delivery(outbox_path, result)

        return result

    # --- исполнение ---------------------------------------------------------

    @staticmethod
    def _is_legacy_prompt_only(job: Job) -> bool:
        return bool(job.prompt) and not job.script and not is_opencode_target(
            job.delivery_target
        )

    def _run_claimed(
        self, job: Job, due: datetime, now: datetime, result: TickResult
    ) -> _Outcome:
        is_one_shot = job.schedule is not None and job.schedule.kind in (
            ScheduleKind.ONCE,
            ScheduleKind.AT,
        )
        if is_one_shot and (now - due).total_seconds() > GRACE_SECONDS:
            result.expired.append(job.id)
            return _Outcome()

        if is_opencode_target(job.delivery_target) and job.prompt:
            return self._run_opencode(job, result)

        if job.script:
            try:
                execution = execute_script(job.script)
            except Exception as exc:  # noqa: BLE001 - тик не должен падать
                result.errors.append(job.id)
                return _Outcome(
                    error=True,
                    error_text=f"execution: {exc.__class__.__name__}",
                    payload=(
                        f"⚠️ вотчдог: задание «{job.name}» завершилось ошибкой "
                        f"({exc.__class__.__name__})."
                    ),
                )
            if execution.silent:
                result.quiet.append(job.id)
                return _Outcome(quiet=True)
            if execution.ok:
                result.executed.append(job.id)
                return _Outcome(executed=True, payload=execution.stdout)
            result.errors.append(job.id)
            reason = "таймаут" if execution.timed_out else f"код {execution.exit_code}"
            return _Outcome(
                error=True,
                error_text=f"exit_code={execution.exit_code}"
                + (", timed_out" if execution.timed_out else ""),
                payload=(
                    f"⚠️ вотчдог: задание «{job.name}» завершилось ошибкой "
                    f"({reason})."
                ),
            )

        # Claimed задание без скрипта и не opencode быть не должно.
        result.deferred_agent.append(job.id)
        return _Outcome()

    def _run_opencode(self, job: Job, result: TickResult) -> _Outcome:
        """Поставить задание в очередь оркестратора и отчитаться.

        Ошибка постановки не роняет тик: задание уходит в вотчдог, а счётчик
        ошибок задания растёт — иначе одно сломанное задание останавливало бы
        весь планировщик.
        """
        try:
            receipt = self._orchestrate(job)
        except Exception as exc:  # noqa: BLE001 - тик не должен падать
            result.errors.append(job.id)
            return _Outcome(
                error=True,
                error_text=f"orchestrate: {exc.__class__.__name__}",
                payload=self._watchdog_text(job, exc),
            )

        self._report_status(job, receipt)
        if receipt.blocked:
            result.errors.append(job.id)
            return _Outcome(
                error=True,
                error_text=receipt.reason or "blocked",
                payload=self._watchdog_text(
                    job, receipt.reason or "задача не запущена"
                ),
            )

        result.queued_orchestrate.append(job.id)
        if receipt.task_id:
            result.orchestrated[job.id] = receipt.task_id
        return _Outcome(payload=self._receipt_text(job, receipt))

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

    # --- outbox и доставка --------------------------------------------------

    def _outbox_path(self, job_id: str, run_id: str) -> Path:
        return self.outbox_dir / job_id / f"{run_id}.json"

    def _write_outbox(self, job: Job, payload: str, now: datetime) -> Path:
        run_id = job.run_id or secrets.token_hex(8)
        path = self._outbox_path(job.id, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "job_id": job.id,
            "job_name": job.name,
            "run_id": run_id,
            "target": job.delivery_target,
            "payload": payload,
            "status": "pending",
            "attempts": 0,
            "created_at": now.isoformat(),
            "updated_at": now.isoformat(),
            "delivered_path": None,
            "last_error": None,
        }
        _write_json_atomic(path, entry)
        return path

    def _retry_outbox(self, result: TickResult) -> None:
        if not self.outbox_dir.is_dir():
            return
        for path in sorted(self.outbox_dir.glob("*/*.json")):
            try:
                entry = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.error(
                    "cron: outbox read failed (%s): %s",
                    path.name,
                    exc.__class__.__name__,
                )
                continue
            if not isinstance(entry, dict) or entry.get("status") == "done":
                continue
            if entry.get("status") not in ("pending", "failed"):
                continue
            self._attempt_outbox_delivery(path, result)

    def _attempt_outbox_delivery(self, path: Path, result: TickResult) -> None:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error("cron: outbox read failed: %s", exc.__class__.__name__)
            return
        if not isinstance(entry, dict) or entry.get("status") == "done":
            return

        job_id = str(entry.get("job_id") or "")
        run_id = entry.get("run_id")
        entry["attempts"] = int(entry.get("attempts") or 0) + 1
        entry["updated_at"] = datetime.now().isoformat()
        synthetic = Job(
            id=job_id,
            name=str(entry.get("job_name") or ""),
            delivery_target=str(entry.get("target") or ""),
            run_id=str(run_id) if run_id else None,
        )
        try:
            delivered = delivery.deliver_result(
                synthetic, str(entry.get("payload") or ""), home=self.home
            )
        except Exception as exc:  # noqa: BLE001 - ошибка доставки не роняет тик
            entry["status"] = "failed"
            entry["last_error"] = f"{exc.__class__.__name__}: {exc}"
            try:
                _write_json_atomic(path, entry)
            except OSError as write_exc:
                logger.error(
                    "cron: outbox status write failed: %s", write_exc.__class__.__name__
                )
            _append_unique(result.delivery_errors, job_id)
            _append_unique(result.delivery_pending, job_id)
            logger.warning(
                "cron: delivery failed for job %s: %s",
                job_id,
                exc.__class__.__name__,
            )
            return

        entry["status"] = "done"
        entry["last_error"] = None
        entry["delivered_path"] = delivered
        try:
            _write_json_atomic(path, entry)
        except OSError as exc:
            _append_unique(result.delivery_pending, job_id)
            logger.error(
                "cron: outbox status write failed: %s", exc.__class__.__name__
            )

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
