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

from prokop.logging_setup import get_logger
from prokop.paths import resolve_logs_path
from prokop.security.policy import PolicyDecision, get_policy
from prokop.security.redact import MASK, env_secret_values, is_secret_key, make_scrubber

log = get_logger("security.audit")

#: Имя файла журнала в каталоге логов профиля.
AUDIT_FILENAME = "security.jsonl"

#: Сколько последних записей читать по умолчанию.
DEFAULT_TAIL = 50
MAX_RECORD_BYTES = 1024 * 1024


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
    ) -> None:
        self.home = Path(home) if home is not None else None
        self.enabled = bool(enabled)
        self.filename = filename

    def path(self) -> Path:
        """Путь к файлу журнала."""
        if self.home is not None:
            return self.home / "logs" / self.filename
        return resolve_logs_path() / self.filename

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
            with open(
                target, "ab", opener=lambda p, flags: os.open(p, flags, 0o600)
            ) as handle:
                handle.write(line + b"\n")
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            log.warning("Не удалось записать решение в журнал: %s", type(exc).__name__)

    def tail(self, limit: int = DEFAULT_TAIL) -> list[dict[str, Any]]:
        """Последние записи журнала (в обратном порядке), не более ``limit``."""
        limit = max(0, int(limit))
        target = self.path()
        if limit == 0:
            return []
        records: list[dict[str, Any]] = []
        scrub = make_scrubber(env_secret_values())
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
            return []
        except OSError as exc:
            log.warning("Не удалось прочитать журнал: %s", type(exc).__name__)
        return records


_audit: Optional[AuditLog] = None


def get_audit() -> AuditLog:
    """Журнал активного профиля (кэшируется)."""
    global _audit
    if _audit is None:
        _audit = AuditLog(enabled=get_policy().audit_enabled)
    return _audit


def reset_audit() -> None:
    """Сбросить кэш журнала (для тестов и смены конфигурации)."""
    global _audit
    _audit = None
