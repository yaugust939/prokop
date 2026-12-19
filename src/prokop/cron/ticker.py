"""Тикер планировщика: проверка наступивших заданий и их запуск.

Тик разделён на короткие критические секции под блокировкой магазина и
исполнение/доставку вне блокировки:

1. под блокировкой: чтение реестра, восстановление прерванных/истёкших
   запусков и сбор due-id; реестр сохраняется только при реальных изменениях;
2. вне блокировки: повтор недоставленного outbox;
3. перед каждым эффектом: атомарный claim ОДНОГО задания под блокировкой
   (``run_id``/``run_owner``/``lease_until``/``run_state="running"``, сдвиг
   расписания) и перепроверка владения, затем исполнение скрипта/постановка
   в оркестратор при живом фоне продления аренды;
4. под блокировкой: fencing-финализация (только при живом владении и
   активной аренде, с актуальным ``now_fn()``) и запись задания доставки
   в outbox ``cron/outbox/<job_id>/<run_id>.json``;
5. вне блокировки: доставка из outbox; при ошибке запись ``failed`` с
   persisted ``attempts``/``next_attempt_at`` (экспоненциальный backoff) и
   повтором; по TTL или лимиту попыток — терминальный ``dead`` с
   ``terminal_reason``; при потере отправителя после claim исход неизвестен,
   поэтому повтор at-least-once помечается ``duplicate_possible``.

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
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional

from prokop.cron import delivery
from prokop.cron.executor import execute_script
from prokop.cron.model import Job, OPENCODE_TARGET_PREFIX, is_opencode_target
from prokop.cron.schedule import ScheduleKind, next_run
from prokop.cron.store import JobStore, JobStoreError, LockError, _FileLock

logger = logging.getLogger(__name__)

#: Льготное окно для разовых заданий после пропуска, секунд.
GRACE_SECONDS = 120.0

#: Срок аренды запуска по умолчанию, секунд.
DEFAULT_LEASE_SECONDS = 60.0

#: Интервал продления аренды по умолчанию, секунд.
DEFAULT_LEASE_RENEW_INTERVAL = 20.0

#: Пометка задачи в реестре оркестратора, если воркер не удалось поднять.
NOTE_LAUNCH_FAILED = "launch_failed"

#: Каталог outbox относительно домашнего каталога профиля.
OUTBOX_DIRNAME = Path("cron") / "outbox"

#: Имя файла межпроцессной блокировки outbox (рядом с каталогами заданий).
OUTBOX_LOCK_FILENAME = ".outbox.lock"

#: Таймаут ожидания блокировки outbox, секунд.
OUTBOX_LOCK_TIMEOUT_SECONDS = 5.0

#: Политика повторов доставки по умолчанию (0.26).
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_BASE_BACKOFF_SECONDS = 30.0
OUTBOX_MAX_BACKOFF_SECONDS = 3600.0
OUTBOX_TTL_SECONDS = 24 * 60 * 60.0
OUTBOX_SENDING_LEASE_SECONDS = 300.0


@dataclass(frozen=True)
class OutboxPolicy:
    """Расписание повторов и терминальные лимиты outbox.

    Задержка после ``attempts``-й неудачной попытки:
    ``min(max_backoff, base_backoff * 2 ** (attempts - 1))`` без джиттера —
    поведение детерминировано при управляемом времени.
    """

    max_attempts: int = OUTBOX_MAX_ATTEMPTS
    base_backoff_seconds: float = OUTBOX_BASE_BACKOFF_SECONDS
    max_backoff_seconds: float = OUTBOX_MAX_BACKOFF_SECONDS
    ttl_seconds: float = OUTBOX_TTL_SECONDS
    sending_lease_seconds: float = OUTBOX_SENDING_LEASE_SECONDS

    def backoff_seconds(self, attempts: int) -> float:
        exponent = min(max(0, attempts - 1), 30)
        delay = self.base_backoff_seconds * (2 ** exponent)
        return min(self.max_backoff_seconds, delay)


def _parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _align_datetime(dt: datetime, reference: datetime) -> datetime:
    """Привести legacy timestamp к шкале reference (naive/aware).

    Старые записи могут содержать offset/``Z``, а ``now_fn`` — naive
    локальное время (или наоборот). Без приведения сравнение даёт TypeError.
    """
    if dt.tzinfo is None and reference.tzinfo is not None:
        return dt.replace(tzinfo=reference.tzinfo)
    if dt.tzinfo is not None and reference.tzinfo is None:
        return dt.astimezone().replace(tzinfo=None)
    return dt


def _as_attempts(value: Any) -> int:
    try:
        attempts = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, attempts)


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
    #: Задания, для которых повторы доставки прекращены (terminal state).
    delivery_exhausted: list[str] = field(default_factory=list)
    #: Задания, прерванные падением процесса (run_state был running).
    interrupted: list[str] = field(default_factory=list)
    #: Задания, завершённое состояние которых восстановлено из outbox.
    recovered: list[str] = field(default_factory=list)
    #: Предупреждения тика (например, legacy prompt-only задание).
    warnings: list[str] = field(default_factory=list)
    #: Задания с живой арендой (running, lease_until ещё не истёк).
    active: list[str] = field(default_factory=list)
    #: Устаревшие завершения, отклонённые fencing-проверкой владельца.
    stale_completions: list[str] = field(default_factory=list)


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
        lease_seconds: float = DEFAULT_LEASE_SECONDS,
        renew_interval: Optional[float] = None,
        outbox_policy: Optional[OutboxPolicy] = None,
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError("lease_seconds должен быть > 0")
        self.store = store
        self.home = Path(home)
        self.now_fn = now_fn or datetime.now
        self._orchestrate = orchestrate or self._orchestrate_default
        self._launch = launch or self._launch_default
        self._report = report or self._report_default
        self._warned_legacy: set[str] = set()
        self.lease_seconds = float(lease_seconds)
        if renew_interval is None:
            renew_interval = min(
                DEFAULT_LEASE_RENEW_INTERVAL, self.lease_seconds / 3.0
            )
        if renew_interval <= 0:
            raise ValueError("renew_interval должен быть > 0")
        self.renew_interval = float(renew_interval)
        self.outbox_policy = outbox_policy or OutboxPolicy(
            max_attempts=OUTBOX_MAX_ATTEMPTS,
            base_backoff_seconds=OUTBOX_BASE_BACKOFF_SECONDS,
            max_backoff_seconds=OUTBOX_MAX_BACKOFF_SECONDS,
            ttl_seconds=OUTBOX_TTL_SECONDS,
            sending_lease_seconds=OUTBOX_SENDING_LEASE_SECONDS,
        )

    # --- свойства путей ---------------------------------------------------

    @property
    def outbox_dir(self) -> Path:
        return self.home / OUTBOX_DIRNAME

    # --- аренда запуска ---------------------------------------------------

    @staticmethod
    def _new_owner() -> str:
        """Уникальный токен владельца запуска (pid + случайная часть)."""
        return f"{os.getpid()}:{secrets.token_hex(8)}"

    @staticmethod
    def _lease_is_active(job: Job, now: datetime) -> bool:
        """Аренда жива: срок задан, разбирается и ещё не наступил."""
        if not job.lease_until:
            return False
        try:
            lease_until = datetime.fromisoformat(job.lease_until)
            return lease_until > now
        except (TypeError, ValueError):
            return False

    @staticmethod
    def _owns_run(found: Job, claimed: Job) -> bool:
        """Fencing: запуск всё ещё принадлежит этому владельцу и активен."""
        return (
            found.run_state == "running"
            and found.run_id == claimed.run_id
            and found.run_owner is not None
            and found.run_owner == claimed.run_owner
        )

    def _renew_lease(self, job_id: str, run_id: str, owner: str) -> bool:
        """Продлить аренду своего живого запуска; ``False`` — владение потеряно."""
        try:
            with self.store.locked():
                now = self.now_fn()
                jobs = self.store.load()
                found = next((j for j in jobs if j.id == job_id), None)
                if (
                    found is None
                    or found.run_state != "running"
                    or found.run_id != run_id
                    or found.run_owner != owner
                ):
                    return False
                # Уже истёкшую аренду не продлеваем: пусть её восстановит тик.
                if not self._lease_is_active(found, now):
                    return False
                new_lease = (now + timedelta(seconds=self.lease_seconds)).isoformat()
                if found.lease_until != new_lease:
                    found.lease_until = new_lease
                    self.store.save(jobs)
                return True
        except (LockError, JobStoreError) as exc:
            logger.warning(
                "cron: lease renew failed for job %s: %s",
                job_id,
                exc.__class__.__name__,
            )
            return True

    def _defer_legacy(self, job: Job, result: TickResult) -> None:
        """Отложить legacy prompt-only задание, не трогая его расписание."""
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

    def _recover_expired_run(self, job: Job, result: TickResult) -> None:
        """Восстановить истёкший запуск по outbox либо пометить interrupted.

        Outbox пишется до сохранения завершения задания. Если процесс упал
        между ними, запись уже содержит итоговые ``run_state``/``run_error``:
        возвращаем их в реестр, чтобы задание не выглядело прерванным, а
        результат был доставлен без повторного исполнения эффекта.
        """
        entry: Optional[dict[str, Any]] = None
        if job.run_id:
            path = self._outbox_path(job.id, job.run_id)
            try:
                if path.exists():
                    entry = self._read_outbox(path)
            except OSError:
                entry = None
        state = (entry or {}).get("run_state")
        if state in ("done", "failed"):
            job.run_state = state
            job.run_error = (entry or {}).get("run_error")
            if state == "failed":
                job.error_count += 1
            job.run_owner = None
            job.lease_until = None
            _append_unique(result.recovered, job.id)
            logger.warning(
                "cron: job %s restored as %s from outbox run %s",
                job.id,
                state,
                job.run_id,
            )
            return
        job.run_state = "failed"
        job.run_error = "interrupted"
        job.run_owner = None
        job.lease_until = None
        _append_unique(result.interrupted, job.id)
        logger.warning("cron: job %s marked interrupted", job.id)

    def _recover_and_collect(self, result: TickResult) -> list[str]:
        """Под блокировкой восстановить истёкшие запуски и собрать due-id.

        Claim здесь НЕ делается: задания будут заclaimлены по одному
        непосредственно перед эффектом, чтобы их аренда не истекала в очереди.
        Сохранение выполняется только при реальном изменении реестра.
        """
        candidates: list[str] = []
        with self.store.locked():
            now = self.now_fn()
            try:
                jobs = self.store.load()
            except JobStoreError as exc:
                result.store_error = str(exc)
                logger.error("cron: load failed: %s", exc.__class__.__name__)
                return []
            dirty = False
            for job in jobs:
                if job.paused:
                    result.skipped_paused.append(job.id)
                    continue
                if job.run_state == "running":
                    if self._lease_is_active(job, now):
                        # Живой владелец ещё держит аренду: не перебиваем.
                        result.active.append(job.id)
                        continue
                    # Аренда истекла (или legacy-запуск без неё): эффект мог
                    # произойти, поэтому молча не перезапускаем.
                    self._recover_expired_run(job, result)
                    dirty = True
                    continue
                if not job.next_run or job.schedule is None:
                    continue
                try:
                    due = datetime.fromisoformat(job.next_run)
                except ValueError:
                    continue
                if due > now:
                    continue
                if self._is_legacy_prompt_only(job):
                    self._defer_legacy(job, result)
                    continue
                candidates.append(job.id)
            if dirty:
                try:
                    self.store.save(jobs)
                except JobStoreError as exc:
                    result.store_error = str(exc)
                    logger.error("cron: save failed: %s", exc.__class__.__name__)
                    return []
        return candidates

    def _claim_one(
        self, job_id: str, result: TickResult
    ) -> Optional[tuple[Job, datetime, datetime]]:
        """Атомарно заclaimить одно задание прямо перед эффектом.

        Состояние перечитывается под блокировкой: если задание уже занято
        другим тиком/выполнено/не наступило — claim не происходит.
        """
        with self.store.locked():
            now = self.now_fn()
            try:
                jobs = self.store.load()
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error("cron: load failed on claim: %s", exc.__class__.__name__)
                return None
            job = next((j for j in jobs if j.id == job_id), None)
            if job is None:
                return None
            if job.paused:
                _append_unique(result.skipped_paused, job.id)
                return None
            if job.run_state == "running":
                if self._lease_is_active(job, now):
                    _append_unique(result.active, job.id)
                    return None
                # Истёкший запуск, обнаруженный при перечитывании состояния.
                self._recover_expired_run(job, result)
                try:
                    self.store.save(jobs)
                except JobStoreError as exc:
                    result.store_error = result.store_error or str(exc)
                    logger.error(
                        "cron: save failed on recovery: %s", exc.__class__.__name__
                    )
                return None
            if not job.next_run or job.schedule is None:
                return None
            try:
                due = datetime.fromisoformat(job.next_run)
            except ValueError:
                return None
            if due > now:
                return None
            if self._is_legacy_prompt_only(job):
                self._defer_legacy(job, result)
                return None

            job.run_id = secrets.token_hex(8)
            job.run_owner = self._new_owner()
            job.lease_until = (
                now + timedelta(seconds=self.lease_seconds)
            ).isoformat()
            job.run_state = "running"
            job.run_started_at = now.isoformat()
            job.run_error = None
            self._advance(job, due, now)
            try:
                self.store.save(jobs)
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error("cron: save failed on claim: %s", exc.__class__.__name__)
                return None
            return job, due, now

    def _confirm_claim(self, job: Job, result: TickResult) -> bool:
        """Перепроверить владение/активность аренды прямо перед эффектом."""
        with self.store.locked():
            now = self.now_fn()
            try:
                jobs = self.store.load()
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error(
                    "cron: load failed on confirm: %s", exc.__class__.__name__
                )
                return False
            found = next((j for j in jobs if j.id == job.id), None)
            if found is None or not self._owns_run(found, job):
                return False
            if self._lease_is_active(found, now):
                return True
            # Аренда успела истечь до старта эффекта: фиксируем interrupted.
            found.run_state = "failed"
            found.run_error = "interrupted"
            found.run_owner = None
            found.lease_until = None
            _append_unique(result.interrupted, job.id)
            try:
                self.store.save(jobs)
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error(
                    "cron: save failed on confirm: %s", exc.__class__.__name__
                )
            return False

    def _finalize_run(
        self, job: Job, outcome: _Outcome, result: TickResult
    ) -> Optional[Path]:
        """Зафиксировать результат под блокировкой и вернуть путь outbox.

        Outbox создаётся после подтверждения владения с живой арендой и ДО
        сохранения итогового состояния реестра: падение между записями не
        теряет результат, следующий тик восстановит его из outbox. Если outbox
        не записался, реестр не меняется. Stale-завершение не сохраняет реестр
        и не создаёт outbox.
        """
        with self.store.locked():
            try:
                current = self.store.load()
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error(
                    "cron: load failed on finalize: %s", exc.__class__.__name__
                )
                return None
            final_now = self.now_fn()
            found = next((j for j in current if j.id == job.id), None)
            if found is None or not self._owns_run(found, job):
                _append_unique(result.stale_completions, job.id)
                logger.warning(
                    "cron: stale completion ignored for job %s run %s",
                    job.id,
                    job.run_id,
                )
                return None
            completion_accepted = True
            if not self._lease_is_active(found, final_now):
                # Аренда истекла до завершения: не успех, а recovery.
                found.run_state = "failed"
                found.run_error = "interrupted"
                found.run_owner = None
                found.lease_until = None
                _append_unique(result.interrupted, job.id)
                _append_unique(result.stale_completions, job.id)
                completion_accepted = False
                logger.warning(
                    "cron: expired lease on completion for job %s; marked interrupted",
                    job.id,
                )
            else:
                found.run_state = "failed" if outcome.error else "done"
                found.run_error = outcome.error_text
                if outcome.error:
                    found.error_count += 1
                found.run_owner = None
                found.lease_until = None
            # Outbox пишется ДО сохранения итогового состояния задания:
            # падение между записями не теряет результат — следующий тик
            # восстановит завершение по outbox и доставит его.
            outbox_path: Optional[Path] = None
            if completion_accepted and outcome.payload is not None:
                try:
                    outbox_path = self._write_outbox(
                        job,
                        outcome.payload,
                        final_now,
                        run_state=found.run_state,
                        run_error=found.run_error,
                    )
                except OSError as exc:
                    # Без надёжно сохранённого результата не помечаем задание
                    # завершённым: при истечении аренды оно станет interrupted.
                    _append_unique(result.delivery_errors, job.id)
                    _append_unique(result.delivery_pending, job.id)
                    logger.error(
                        "cron: outbox write failed for job %s: %s",
                        job.id,
                        exc.__class__.__name__,
                    )
                    return None
            try:
                self.store.save(current)
            except JobStoreError as exc:
                result.store_error = result.store_error or str(exc)
                logger.error(
                    "cron: save failed on finalize: %s", exc.__class__.__name__
                )
                return None
            return outbox_path

    # --- тик ------------------------------------------------------------

    def tick(self) -> TickResult:
        """Один проход: восстановление, outbox, поштучный claim, эффект."""
        result = TickResult()
        candidates = self._recover_and_collect(result)
        if result.store_error:
            return result

        # Фаза 2: повторить недоставленные результаты прошлых тиков (до claim).
        self._retry_outbox(result, self.now_fn())

        # Фаза 3: claim по одному прямо перед эффектом, затем финализация.
        for job_id in candidates:
            # Ошибка магазина на предыдущей итерации (например, при
            # финализации) останавливает тик: нельзя claim-ить следующее
            # задание, не имея права сохранить его состояние.
            if result.store_error:
                return result
            claimed = self._claim_one(job_id, result)
            if result.store_error:
                return result
            if claimed is None:
                continue
            job, due, claim_now = claimed
            heartbeat = _LeaseHeartbeat(self, job.id, job.run_id, job.run_owner)
            heartbeat.start()
            confirmed = False
            try:
                confirmed = self._confirm_claim(job, result)
                if confirmed:
                    outcome = self._run_claimed(job, due, claim_now, result)
            finally:
                heartbeat.stop()
            if not confirmed:
                if result.store_error:
                    return result
                continue
            outbox_path = self._finalize_run(job, outcome, result)
            if outbox_path is not None:
                self._attempt_outbox_delivery(outbox_path, result, self.now_fn())
            if result.store_error:
                return result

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

    @contextmanager
    def _outbox_locked(self):
        """Короткая межпроцессная блокировка state-переходов outbox."""
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        lock = _FileLock(
            self.outbox_dir / OUTBOX_LOCK_FILENAME,
            timeout=OUTBOX_LOCK_TIMEOUT_SECONDS,
        )
        if not lock.acquire():
            raise LockError(
                "ACQUIRE_FAILED: блокировка outbox не взята за "
                f"{OUTBOX_LOCK_TIMEOUT_SECONDS:g} с"
            )
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _read_outbox(path: Path) -> Optional[dict[str, Any]]:
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.error(
                "cron: outbox read failed (%s): %s",
                path.name,
                exc.__class__.__name__,
            )
            return None
        if not isinstance(entry, dict):
            logger.error("cron: outbox entry is not object (%s)", path.name)
            return None
        return entry

    def _write_outbox(
        self,
        job: Job,
        payload: str,
        now: Optional[datetime] = None,
        *,
        run_state: Optional[str] = None,
        run_error: Optional[str] = None,
    ) -> Path:
        # Время фиксируется в момент записи: тик мог стартовать задолго до неё.
        created = self.now_fn()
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
            "created_at": created.isoformat(),
            "updated_at": created.isoformat(),
            "delivered_path": None,
            "last_error": None,
            "next_attempt_at": created.isoformat(),
            "last_attempt_at": None,
            "terminal_reason": None,
            "terminal_at": None,
            "duplicate_possible": False,
            "claim_id": None,
            "claimed_at": None,
            "run_state": run_state,
            "run_error": run_error,
        }
        _write_json_atomic(path, entry)
        return path

    def _retry_outbox(self, result: TickResult, now: datetime) -> None:
        if not self.outbox_dir.is_dir():
            return
        for path in sorted(self.outbox_dir.glob("*/*.json")):
            self._process_outbox_entry(path, result)

    def _attempt_outbox_delivery(
        self, path: Path, result: TickResult, now: datetime
    ) -> None:
        self._process_outbox_entry(path, result)

    def _process_outbox_entry(
        self, path: Path, result: TickResult, now: Optional[datetime] = None
    ) -> None:
        fallback_job_id = path.parent.name
        # Быстрый путь без глобальной блокировки: done/dead/не-по-сроку записи
        # не требуют изменения состояния.
        peek = self._read_outbox(path)
        if peek is None:
            return
        job_id = str(peek.get("job_id") or fallback_job_id)
        status = str(peek.get("status") or "pending").strip().lower()
        if status == "done":
            return
        if status == "dead" or peek.get("terminal_reason") in (
            "max_attempts",
            "ttl_expired",
        ):
            self._record_terminal(peek, result, job_id, notify=False)
            return
        if status not in ("pending", "failed", "sending"):
            logger.warning(
                "cron: outbox %s: неизвестный статус %r, пропуск",
                path.name,
                status,
            )
            return

        check_now = self.now_fn()
        if status in ("pending", "failed"):
            peek_attempts = _as_attempts(peek.get("attempts"))
            peek_created = _parse_iso(peek.get("created_at"))
            peek_created = (
                _align_datetime(peek_created, check_now)
                if peek_created is not None
                else check_now
            )
            peek_ttl_deadline = peek_created + timedelta(
                seconds=self.outbox_policy.ttl_seconds
            )
            if (
                check_now < peek_ttl_deadline
                and peek_attempts < self.outbox_policy.max_attempts
            ):
                peek_next = _parse_iso(peek.get("next_attempt_at"))
                if peek_next is not None:
                    peek_next = _align_datetime(peek_next, check_now)
                    if peek_next > check_now:
                        _append_unique(result.delivery_pending, job_id)
                        return
        elif status == "sending":
            peek_claimed = _parse_iso(peek.get("claimed_at"))
            if peek_claimed is not None:
                peek_claimed = _align_datetime(peek_claimed, check_now)
                lease_deadline = peek_claimed + timedelta(
                    seconds=self.outbox_policy.sending_lease_seconds
                )
                if check_now < lease_deadline:
                    _append_unique(result.delivery_pending, job_id)
                    return

        try:
            with self._outbox_locked():
                claimed = self._claim_outbox_entry(path, result)
        except (LockError, OSError) as exc:
            logger.error(
                "cron: outbox claim failed for %s: %s",
                fallback_job_id,
                exc.__class__.__name__,
            )
            _append_unique(result.delivery_pending, fallback_job_id)
            return
        if claimed is None:
            return

        entry, claim_id = claimed
        job_id = str(entry.get("job_id") or fallback_job_id)
        run_id = entry.get("run_id")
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
            # Время ошибки — после возврата доставки, а не старт тика:
            # backoff после долгой доставки отсчитывается от этого момента.
            error_now = self.now_fn()
            self._finish_outbox_failure(
                path, job_id, claim_id, error_now, exc.__class__.__name__, result
            )
            return
        finish_now = self.now_fn()
        self._finish_outbox_success(
            path, job_id, claim_id, finish_now, delivered, result
        )

    def _record_terminal(
        self,
        entry: dict[str, Any],
        result: TickResult,
        job_id: str,
        *,
        notify: bool = True,
    ) -> None:
        _append_unique(result.delivery_exhausted, job_id)
        if not notify:
            return
        reason = str(entry.get("terminal_reason") or "unknown")
        attempts = _as_attempts(entry.get("attempts"))
        message = (
            f"задание {job_id}: повторы доставки прекращены "
            f"({reason}), попыток: {attempts}"
        )
        if message not in result.warnings:
            result.warnings.append(message)

    def _claim_outbox_entry(
        self, path: Path, result: TickResult, now: Optional[datetime] = None
    ) -> Optional[tuple[dict[str, Any], str]]:
        if now is None:
            now = self.now_fn()
        entry = self._read_outbox(path)
        if entry is None:
            return None
        job_id = str(entry.get("job_id") or path.parent.name)
        entry["job_id"] = job_id
        status = str(entry.get("status") or "pending").strip().lower()
        if status == "done":
            return None
        if status == "dead" or entry.get("terminal_reason") in (
            "max_attempts",
            "ttl_expired",
        ):
            self._record_terminal(entry, result, job_id, notify=False)
            return None
        if status not in ("pending", "failed", "sending"):
            logger.warning(
                "cron: outbox %s: неизвестный статус %r, пропуск",
                path.name,
                status,
            )
            return None

        attempts = _as_attempts(entry.get("attempts"))
        created_at = _parse_iso(entry.get("created_at"))
        created_at = (
            _align_datetime(created_at, now) if created_at is not None else now
        )
        ttl_deadline = created_at + timedelta(seconds=self.outbox_policy.ttl_seconds)
        entry["created_at"] = created_at.isoformat()
        entry["attempts"] = attempts
        entry.setdefault("duplicate_possible", False)

        if status == "sending":
            claimed_at = _parse_iso(entry.get("claimed_at"))
            if claimed_at is not None:
                claimed_at = _align_datetime(claimed_at, now)
            lease_deadline = (
                claimed_at or created_at
            ) + timedelta(seconds=self.outbox_policy.sending_lease_seconds)
            if claimed_at is not None and now < lease_deadline:
                # Другой отправитель ещё держит claim — не дублируем отправку.
                _append_unique(result.delivery_pending, job_id)
                return None
            # Отправитель исчез после claim (падение до/после отправки).
            # Исход неизвестен: честно фиксируем возможность дубля и планируем
            # повтор at-least-once либо терминальное состояние по лимитам.
            entry["duplicate_possible"] = True
            entry["claim_id"] = None
            entry["claimed_at"] = None
            entry["last_error"] = "sender_lost: outcome unknown, duplicate possible"
            entry["updated_at"] = now.isoformat()
            _append_unique(result.delivery_errors, job_id)
            warning = (
                f"задание {job_id}: отправитель пропал во время доставки "
                f"(попытка {attempts}); возможен дубль"
            )
            if warning not in result.warnings:
                result.warnings.append(warning)
            logger.warning(
                "cron: outbox %s sender lost; possible duplicate on retry",
                job_id,
            )
            terminal = self._schedule_after_failure(
                entry,
                attempts=attempts,
                now=now,
                ttl_deadline=ttl_deadline,
            )
            _write_json_atomic(path, entry)
            if terminal:
                self._record_terminal(entry, result, job_id)
            else:
                _append_unique(result.delivery_pending, job_id)
            return None

        if now >= ttl_deadline:
            entry["status"] = "dead"
            entry["terminal_reason"] = "ttl_expired"
            entry["terminal_at"] = now.isoformat()
            entry["next_attempt_at"] = None
            entry["updated_at"] = now.isoformat()
            entry["claim_id"] = None
            entry["claimed_at"] = None
            _write_json_atomic(path, entry)
            self._record_terminal(entry, result, job_id)
            return None
        if attempts >= self.outbox_policy.max_attempts:
            entry["status"] = "dead"
            entry["terminal_reason"] = "max_attempts"
            entry["terminal_at"] = now.isoformat()
            entry["next_attempt_at"] = None
            entry["updated_at"] = now.isoformat()
            entry["claim_id"] = None
            entry["claimed_at"] = None
            _write_json_atomic(path, entry)
            self._record_terminal(entry, result, job_id)
            return None

        next_at = _parse_iso(entry.get("next_attempt_at"))
        if next_at is not None:
            next_at = _align_datetime(next_at, now)
            if next_at > now:
                _append_unique(result.delivery_pending, job_id)
                return None

        attempts += 1
        claim_id = secrets.token_hex(8)
        entry["attempts"] = attempts
        entry["status"] = "sending"
        entry["last_attempt_at"] = now.isoformat()
        entry["next_attempt_at"] = None
        entry["updated_at"] = now.isoformat()
        entry["terminal_reason"] = None
        entry["terminal_at"] = None
        entry["claim_id"] = claim_id
        entry["claimed_at"] = now.isoformat()
        _write_json_atomic(path, entry)
        return entry, claim_id

    def _schedule_after_failure(
        self,
        entry: dict[str, Any],
        *,
        attempts: int,
        now: datetime,
        ttl_deadline: datetime,
    ) -> bool:
        """Перевести запись в failed/next_attempt_at или dead; True — terminal."""
        entry["updated_at"] = now.isoformat()
        entry["claim_id"] = None
        entry["claimed_at"] = None
        if attempts >= self.outbox_policy.max_attempts:
            entry["status"] = "dead"
            entry["terminal_reason"] = "max_attempts"
            entry["terminal_at"] = now.isoformat()
            entry["next_attempt_at"] = None
            return True
        delay = timedelta(
            seconds=self.outbox_policy.backoff_seconds(max(1, attempts))
        )
        next_at = now + delay
        if now >= ttl_deadline or next_at >= ttl_deadline:
            entry["status"] = "dead"
            entry["terminal_reason"] = "ttl_expired"
            entry["terminal_at"] = now.isoformat()
            entry["next_attempt_at"] = None
            return True
        entry["status"] = "failed"
        entry["terminal_reason"] = None
        entry["terminal_at"] = None
        entry["next_attempt_at"] = next_at.isoformat()
        return False

    def _finish_outbox_success(
        self,
        path: Path,
        job_id: str,
        claim_id: str,
        now: datetime,
        delivered: Optional[str],
        result: TickResult,
    ) -> None:
        try:
            with self._outbox_locked():
                current = self._read_outbox(path)
                if current is None:
                    _append_unique(result.delivery_pending, job_id)
                    return
                if current.get("claim_id") != claim_id:
                    logger.warning(
                        "cron: outbox %s claim changed during delivery; "
                        "result not recorded",
                        job_id,
                    )
                    return
                current["status"] = "done"
                current["delivered_path"] = delivered
                current["last_error"] = None
                current["updated_at"] = now.isoformat()
                current["next_attempt_at"] = None
                current["terminal_reason"] = None
                current["terminal_at"] = None
                current["claim_id"] = None
                current["claimed_at"] = None
                _write_json_atomic(path, current)
        except (LockError, OSError) as exc:
            logger.error(
                "cron: outbox status write failed: %s", exc.__class__.__name__
            )
            _append_unique(result.delivery_pending, job_id)
            warning = (
                f"задание {job_id}: доставка выполнена, но не зафиксирована "
                "в outbox; при повторе возможен дубль"
            )
            if warning not in result.warnings:
                result.warnings.append(warning)

    def _finish_outbox_failure(
        self,
        path: Path,
        job_id: str,
        claim_id: str,
        now: datetime,
        error_class: str,
        result: TickResult,
    ) -> None:
        logger.warning(
            "cron: delivery failed for job %s: %s", job_id, error_class
        )
        try:
            with self._outbox_locked():
                current = self._read_outbox(path)
                if current is None:
                    _append_unique(result.delivery_errors, job_id)
                    _append_unique(result.delivery_pending, job_id)
                    return
                if current.get("claim_id") != claim_id:
                    logger.warning(
                        "cron: outbox %s claim changed during failed delivery",
                        job_id,
                    )
                    _append_unique(result.delivery_errors, job_id)
                    return
                attempts = _as_attempts(current.get("attempts"))
                created_at = _parse_iso(current.get("created_at"))
                created_at = (
                    _align_datetime(created_at, now)
                    if created_at is not None
                    else now
                )
                ttl_deadline = created_at + timedelta(
                    seconds=self.outbox_policy.ttl_seconds
                )
                # Не сохраняем произвольный str(exc): там могут быть токены.
                current["last_error"] = error_class
                terminal = self._schedule_after_failure(
                    current,
                    attempts=attempts,
                    now=now,
                    ttl_deadline=ttl_deadline,
                )
                _write_json_atomic(path, current)
                _append_unique(result.delivery_errors, job_id)
                if terminal:
                    self._record_terminal(current, result, job_id)
                else:
                    _append_unique(result.delivery_pending, job_id)
        except (LockError, OSError) as exc:
            logger.error(
                "cron: outbox status write failed: %s", exc.__class__.__name__
            )
            _append_unique(result.delivery_errors, job_id)
            _append_unique(result.delivery_pending, job_id)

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


class _LeaseHeartbeat:
    """Фоновое продление аренды запуска, пока исполняется эффект."""

    def __init__(
        self,
        ticker: Ticker,
        job_id: str,
        run_id: Optional[str],
        owner: Optional[str],
    ) -> None:
        self._ticker = ticker
        self._job_id = job_id
        self._run_id = run_id or ""
        self._owner = owner or ""
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop,
            name=f"cron-lease-{self._job_id}",
            daemon=True,
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self._ticker.renew_interval):
            try:
                alive = self._ticker._renew_lease(
                    self._job_id, self._run_id, self._owner
                )
            except Exception as exc:  # noqa: BLE001 - фон не должен ронять тик
                logger.warning(
                    "cron: lease heartbeat error for job %s: %s",
                    self._job_id,
                    exc.__class__.__name__,
                )
                continue
            if not alive:
                break

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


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
