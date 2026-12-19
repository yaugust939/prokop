"""Журнал решений безопасности.

Формат — JSONL (одно решение на строку), только добавление. Запись
best-effort: сбой журнала не должен прерывать операцию, поэтому ошибка
попадает в лог ядра, а не наружу. Чтение — по хвосту с ограничением числа
записей.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from prokop.lockfile import FileLock, LockError
from prokop.logging_setup import get_logger
from prokop.paths import resolve_logs_path
from prokop.security.policy import (
    DEFAULT_AUDIT_BACKUP_COUNT,
    DEFAULT_AUDIT_MAX_BYTES,
    PolicyDecision,
    get_policy,
)
from prokop.security.redact import MASK, env_secret_values, is_secret_key, make_scrubber

log = get_logger("security.audit")

#: Имя файла журнала в каталоге логов профиля.
AUDIT_FILENAME = "security.jsonl"

#: Сколько последних записей читать по умолчанию.
DEFAULT_TAIL = 50
MAX_RECORD_BYTES = 1024 * 1024

#: Имя файла счётчика пропущенных записей (рядом с журналом).
DROPPED_FILENAME = "security.dropped.json"

#: Таймаут ожидания блокировки журнала при записи, секунды.
LOCK_TIMEOUT_SECONDS = 2.0


def _clean(value: Any, scrub: Callable[[str], str]) -> Any:
    if isinstance(value, dict):
        return {
            scrub(k) if isinstance(k, str) else k: MASK
            if is_secret_key(k)
            else _clean(v, scrub)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_clean(item, scrub) for item in value]
    return scrub(value) if isinstance(value, str) else value


def _reverse_lines(path: Path) -> Iterator[bytes]:
    """Разделяем по LF до декодирования, пропуская слишком длинные строки."""
    with path.open("rb") as handle:
        offset = handle.seek(0, os.SEEK_END)
        suffix = b""
        oversized = False
        while offset:
            size = min(offset, 65536)
            offset -= size
            handle.seek(offset)
            block = handle.read(size)
            if len(block) != size:
                return  # файл усечён во время чтения
            for index, part in enumerate(reversed(block.split(b"\n"))):
                if index:
                    if suffix and not oversized:
                        yield suffix
                    suffix, oversized = b"", False
                if len(part) + len(suffix) > MAX_RECORD_BYTES:
                    oversized = True
                if not oversized:
                    suffix = part + suffix
        if suffix and not oversized:
            yield suffix


class AuditLog:
    """Журнал решений политики."""

    def __init__(
        self,
        home: Optional[Path] = None,
        *,
        enabled: bool = True,
        filename: str = AUDIT_FILENAME,
        max_bytes: int = DEFAULT_AUDIT_MAX_BYTES,
        backup_count: int = DEFAULT_AUDIT_BACKUP_COUNT,
    ) -> None:
        self.home = Path(home) if home is not None else None
        self.enabled = bool(enabled)
        self.filename = filename
        self.max_bytes = max(0, int(max_bytes))
        self.backup_count = max(0, int(backup_count))
        #: Пропуски в этом экземпляре (страховка, если счётчик на диске недоступен).
        self._dropped = 0
        self._last_error: Optional[str] = None
        self._last_at: Optional[str] = None

    def path(self) -> Path:
        """Путь к файлу журнала."""
        if self.home is not None:
            return self.home / "logs" / self.filename
        return resolve_logs_path() / self.filename

    def backup_path(self, index: int) -> Path:
        """Путь архивной копии журнала (``security.jsonl.<index>``)."""
        target = self.path()
        return target.with_name(f"{target.name}.{index}")

    def lock_path(self) -> Path:
        """Путь lock-файла журнала (для ротации между процессами)."""
        target = self.path()
        return target.with_name(f"{target.name}.lock")

    def dropped_path(self) -> Path:
        """Путь файла со счётчиком пропущенных записей."""
        target = self.path()
        return target.with_name(DROPPED_FILENAME)

    def record(self, decision: PolicyDecision, *, source: str = "") -> None:
        """Записать решение (best-effort, без исключений наружу)."""
        if not self.enabled:
            return
        payload = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "source": source,
            **decision.to_dict(),
        }
        self._append(payload)

    def record_action(
        self,
        action: str,
        *,
        actor: str = "",
        subject: str = "",
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        """Записать действие (``/grant``, отзыв партии) — best-effort.

        Формат строки: ``action``/``actor``/``subject``/``details``. Ошибка
        журнала не прерывает операцию, как и у решений политики.
        """
        if not self.enabled:
            return
        payload = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "kind": "action",
            "action": action,
            "actor": actor,
            "subject": subject,
            "details": details or {},
        }
        self._append(payload)

    def _trim_archives(self, target: Path) -> None:
        """Удалить архивы сверх текущего ``backup_count`` (после смены лимита)."""
        prefix = target.name + "."
        try:
            candidates = list(target.parent.glob(prefix + "*"))
        except OSError:
            return
        for candidate in candidates:
            suffix = candidate.name[len(prefix) :]
            if not suffix.isdigit():
                continue
            if int(suffix) > self.backup_count:
                try:
                    candidate.unlink()
                except OSError:
                    pass

    def _rotate_if_needed(self, target: Path, incoming: int) -> None:
        """Сдвинуть архивные копии и освободить место под новую строку."""
        self._trim_archives(target)
        if self.max_bytes <= 0:
            return
        try:
            size = target.stat().st_size
        except FileNotFoundError:
            return
        if size <= 0 or size + incoming <= self.max_bytes:
            return
        if self.backup_count <= 0:
            target.unlink()
            return
        oldest = self.backup_path(self.backup_count)
        try:
            oldest.unlink()
        except FileNotFoundError:
            pass
        for index in range(self.backup_count - 1, 0, -1):
            source = self.backup_path(index)
            if source.exists():
                os.replace(source, self.backup_path(index + 1))
        os.replace(target, self.backup_path(1))

    def _append(self, payload: dict[str, Any]) -> None:
        try:
            target = self.path()
            target.parent.mkdir(parents=True, exist_ok=True)
            if len(json.dumps(payload, ensure_ascii=False)) > MAX_RECORD_BYTES:
                raise ValueError("oversized audit event")
            safe = _clean(payload, make_scrubber(env_secret_values()))
            line = json.dumps(safe, ensure_ascii=False, allow_nan=False).encode("utf-8")
            if len(line) > MAX_RECORD_BYTES:
                raise ValueError("oversized audit event")
            with FileLock(self.lock_path(), timeout=LOCK_TIMEOUT_SECONDS):
                # Каталог/спецфайл на месте журнала — ошибка записи, а не повод
                # «ротировать» его и подменить новым файлом. Проверка под
                # блокировкой, чтобы не было TOCTOU с ротацией.
                if target.exists() and not target.is_file():
                    raise OSError("audit journal path is not a regular file")
                self._rotate_if_needed(target, len(line) + 1)
                with open(
                    target, "ab", opener=lambda p, flags: os.open(p, flags, 0o600)
                ) as handle:
                    handle.write(line + b"\n")
        except (OSError, ValueError, TypeError, RecursionError, LockError) as exc:
            self._record_failure(exc)

    def _read_dropped_file(self) -> dict[str, Any]:
        try:
            data = json.loads(self.dropped_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _record_failure(self, exc: BaseException) -> None:
        """Учесть пропуск записи: счётчик на диске (best-effort) и в памяти."""
        self._dropped += 1
        error_name = type(exc).__name__
        now = datetime.now().isoformat(timespec="seconds")
        self._last_error = error_name
        self._last_at = now
        try:
            path = self.dropped_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with FileLock(path.with_name(path.name + ".lock"), timeout=1.0):
                data = self._read_dropped_file()
                try:
                    count = max(0, int(data.get("count", 0))) + 1
                except (TypeError, ValueError):
                    count = 1
                data = {"count": count, "last_error": error_name, "last_at": now}
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                with open(
                    path, "wb", opener=lambda p, flags: os.open(p, flags, 0o600)
                ) as handle:
                    handle.write(payload)
        except (OSError, LockError, ValueError, TypeError):
            pass
        log.warning(
            "Не удалось записать решение в журнал (пропусков: %d): %s",
            self._dropped,
            error_name,
        )

    def failure_stats(self) -> dict[str, Any]:
        """Счётчик пропущенных записей: ``count``, ``last_error``, ``last_at``."""
        data = self._read_dropped_file()
        try:
            persisted = max(0, int(data.get("count", 0)))
        except (TypeError, ValueError):
            persisted = 0
        persisted_count = persisted
        use_persisted = persisted_count > self._dropped
        return {
            "count": max(persisted_count, self._dropped),
            "last_error": data.get("last_error")
            if use_persisted
            else (self._last_error or data.get("last_error")),
            "last_at": data.get("last_at")
            if use_persisted
            else (self._last_at or data.get("last_at")),
        }

    def tail(self, limit: int = DEFAULT_TAIL) -> list[dict[str, Any]]:
        """Последние записи журнала (в обратном порядке), не более ``limit``.

        Чтение идёт от текущего ``security.jsonl`` к архивам
        ``.1``…``.N``: после ротации история не пропадает.
        """
        limit = max(0, int(limit))
        if limit == 0:
            return []
        paths = [self.path()]
        paths.extend(
            self.backup_path(index) for index in range(1, self.backup_count + 1)
        )
        records: list[dict[str, Any]] = []
        scrub = make_scrubber(env_secret_values())
        for target in paths:
            if len(records) >= limit:
                break
            try:
                for line in _reverse_lines(target):
                    try:
                        data = json.loads(line.decode("utf-8"))
                        if isinstance(data, dict):
                            records.append(_clean(data, scrub))
                            if len(records) >= limit:
                                break
                    except (ValueError, RecursionError):
                        continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                log.warning("Не удалось прочитать журнал: %s", type(exc).__name__)
        return records


_audit: Optional[AuditLog] = None


def get_audit() -> AuditLog:
    """Журнал активного профиля (кэшируется)."""
    global _audit
    if _audit is None:
        policy = get_policy()
        _audit = AuditLog(
            enabled=policy.audit_enabled,
            max_bytes=policy.audit_max_bytes,
            backup_count=policy.audit_backup_count,
        )
    return _audit


def reset_audit() -> None:
    """Сбросить кэш журнала (для тестов и смены конфигурации)."""
    global _audit
    _audit = None
