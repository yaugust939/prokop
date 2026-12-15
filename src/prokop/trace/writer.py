"""Запись трассы хода в JSONL (append-only, редакция на записи).

Трасса включается только явно (``trace.enabled: true``); вызывающий код
создаёт :class:`TraceWriter` лишь при включённой трассе. Без записи каталог
``traces/`` не создаётся: каталог и файл открываются при первом событии.

Гарантии:

- одна строка JSONL на событие (``ensure_ascii=False``), перевод строки ``\\n``;
- ``seq`` строго возрастает (0, 1, 2, ...);
- сброс буфера после каждого события (без ``fsync``);
- редакция секретов применяется **на записи во всех режимах**, включая
  ``full``: известные значения ключей + ``mask_text``/``mask_payload``;
- в режиме ``redacted`` значения длиннее ``max_value_bytes`` заменяются
  объектом с ``truncated``, ``len``, ``bytes``, ``sha256`` и ``preview``;
- в режиме ``metadata`` поля с текстами/аргументами/результатами не пишутся;
- ошибка записи (диск, права, каталог-файл) никогда не прерывает ход:
  пишется warning, счётчик :attr:`trace_write_errors` увеличивается.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.security.redact import MASK, is_secret_key, make_scrubber
from prokop.trace.config import (
    CAPTURE_MODES,
    DEFAULT_CAPTURE,
    DEFAULT_MAX_VALUE_BYTES,
)
from prokop.trace.schema import (
    TRACE_VERSION,
    TraceValidationError,
    TraceVersionError,
    validate_event,
)

log = get_logger("trace.writer")

#: Поля, которые не пишутся в режиме ``metadata`` (аргументы, тексты, результаты).
METADATA_DROP_FIELDS = frozenset(
    {
        "arguments",
        "args",
        "content",
        "text",
        "messages",
        "message",
        "prompt",
        "response",
        "final_response",
        "result",
        "output",
        "answer",
        "body",
        "input",
        "reasoning",
        "tool_result",
        "raw",
    }
)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _safe_component(value: Any) -> str:
    """Безопасное имя файла из идентификатора сессии/хода (без обхода путей)."""
    text = str(value or "").strip()
    safe = _SAFE_NAME_RE.sub("_", text)
    while ".." in safe:
        safe = safe.replace("..", "_")
    if not safe or safe in {".", "_"}:
        safe = "session"
    return safe


def _env_secrets() -> list[str]:
    """Значения переменных окружения с именами-секретами (эвристика)."""
    values: list[str] = []
    for name, value in os.environ.items():
        upper = name.upper()
        if not isinstance(value, str) or len(value) < 6:
            continue
        if upper.endswith(("KEY", "TOKEN", "SECRET", "PASSWORD")):
            values.append(value)
    return values


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def truncate_value(value: str, max_bytes: int) -> Any:
    """Усечь строку длиннее ``max_bytes`` (UTF-8) с ``len``/``sha256`` полного."""
    data = value.encode("utf-8")
    if len(data) <= max_bytes:
        return value
    digest = hashlib.sha256(data).hexdigest()
    preview = data[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    return {
        "truncated": True,
        "len": len(value),
        "bytes": len(data),
        "sha256": digest,
        "preview": preview,
    }


class TraceWriter:
    """Append-only писатель трассы одного хода/сессии."""

    def __init__(
        self,
        traces_dir: Path | str,
        session_id: Optional[str] = None,
        config: Any = None,
        *,
        turn_id: Optional[str] = None,
        parent_turn_id: Optional[str] = None,
        depth: int = 0,
        capture: Optional[str] = None,
        max_value_bytes: Optional[int] = None,
        secrets: Iterable[str] | str = (),
        now_fn: Optional[Callable[[], Any]] = None,
    ) -> None:
        self.traces_dir = Path(traces_dir)
        self.session_id = session_id
        self.turn_id = turn_id
        self.parent_turn_id = parent_turn_id
        try:
            self.depth = max(0, int(depth))
        except (TypeError, ValueError):
            self.depth = 0
        if session_id:
            filename = f"{_safe_component(session_id)}.jsonl"
        elif turn_id:
            filename = f"turn-{_safe_component(turn_id)}.jsonl"
        else:
            raise ValueError("TraceWriter: нужен session_id или turn_id")
        self.filename = filename
        self.path = self.traces_dir / filename

        if config is not None:
            if capture is None:
                capture = getattr(config, "capture", None)
            if max_value_bytes is None:
                max_value_bytes = getattr(config, "max_value_bytes", None)
        self.capture = str(capture or DEFAULT_CAPTURE).strip().lower()
        if self.capture not in CAPTURE_MODES:
            raise ValueError(
                f"TraceWriter: неизвестный режим захвата {capture!r}; "
                f"допустимы {', '.join(CAPTURE_MODES)}"
            )
        try:
            self.max_value_bytes = max(
                1, int(max_value_bytes if max_value_bytes is not None else DEFAULT_MAX_VALUE_BYTES)
            )
        except (TypeError, ValueError):
            self.max_value_bytes = DEFAULT_MAX_VALUE_BYTES

        if isinstance(secrets, (str, bytes)):
            secret_list = [secrets if isinstance(secrets, str) else secrets.decode("utf-8", "ignore")]
        else:
            secret_list = list(secrets or ())
        secret_list.extend(_env_secrets())
        self._scrub = make_scrubber(secret_list)
        self._now_fn = now_fn or _utcnow_iso

        self._seq = 0
        self._fh: Any = None
        self._closed = False
        #: Число ошибок записи (ход при этом не прерывается).
        self.trace_write_errors = 0

    # --- служебные --------------------------------------------------------

    @property
    def write_errors(self) -> int:
        """Псевдоним счётчика :attr:`trace_write_errors`."""
        return self.trace_write_errors

    @property
    def file_path(self) -> Path:
        """Псевдоним пути файла трассы."""
        return self.path

    @property
    def seq(self) -> int:
        """Следующий номер события (сколько событий уже записано)."""
        return self._seq

    def _timestamp(self) -> str:
        try:
            value = self._now_fn()
        except Exception:  # noqa: BLE001 — время не должно ронять ход
            value = _utcnow_iso()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.isoformat()
        return str(value)

    def _ensure_open(self) -> Any:
        if self._fh is None:
            self.traces_dir.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a", encoding="utf-8", newline="\n")
        return self._fh

    def _clean(self, value: Any) -> Any:
        """Рекурсивная редакция: поля-секреты и подстроки известных секретов."""
        if isinstance(value, Mapping):
            result: dict[str, Any] = {}
            for key, item in value.items():
                name = str(key)
                if is_secret_key(name):
                    result[name] = MASK
                else:
                    result[name] = self._clean(item)
            return result
        if isinstance(value, (list, tuple)):
            return [self._clean(item) for item in value]
        if isinstance(value, str):
            return self._scrub(value)
        return value

    def _drop_content(self, value: Any) -> Any:
        """Убрать тексты/аргументы/результаты для режима ``metadata``."""
        if isinstance(value, Mapping):
            result: dict[str, Any] = {}
            for key, item in value.items():
                name = str(key)
                if name in METADATA_DROP_FIELDS:
                    continue
                result[name] = self._drop_content(item)
            return result
        if isinstance(value, (list, tuple)):
            return [self._drop_content(item) for item in value]
        return value

    def _truncate(self, value: Any) -> Any:
        """Рекурсивно усечь строки длиннее ``max_value_bytes``."""
        if isinstance(value, Mapping):
            return {str(key): self._truncate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self._truncate(item) for item in value]
        if isinstance(value, tuple):
            return [self._truncate(item) for item in value]
        if isinstance(value, str):
            return truncate_value(value, self.max_value_bytes)
        return value

    def _prepare(self, record: dict[str, Any]) -> dict[str, Any]:
        if self.capture == "metadata":
            prepared = self._drop_content(record)
            prepared = self._clean(prepared)
            return self._truncate(prepared) if self.max_value_bytes > 0 else prepared
        if self.capture == "full":
            # Секреты маскируются и в full; усечения нет.
            return self._clean(record)
        prepared = self._clean(record)
        if self.max_value_bytes > 0:
            prepared = self._truncate(prepared)
        return prepared

    # --- запись -----------------------------------------------------------

    def write(
        self,
        event: Optional[Mapping[str, Any] | str] = None,
        *,
        event_type: Optional[str] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """Записать событие; вернуть записанное (или ``None`` при ошибке записи).

        Принимает словарь события либо ``write("tool_call", tool=...)``.
        Отсутствующие общие поля дополняются из настроек писателя, ``seq``
        назначается автоматически. Ошибка валидации/версии поднимается,
        ошибка ввода-вывода — нет (увеличивается ``trace_write_errors``).
        """
        if isinstance(event, str):
            payload: dict[str, Any] = dict(fields)
            event_type = event_type or event
        elif isinstance(event, Mapping):
            payload = dict(event)
            payload.update(fields)
        elif event is None:
            payload = dict(fields)
        else:
            raise TraceValidationError(
                f"событие трассы должно быть словарём, получено {type(event).__name__}"
            )
        if event_type is not None:
            payload["type"] = event_type

        provided_version = payload.pop("v", TRACE_VERSION)
        if provided_version != TRACE_VERSION:
            raise TraceVersionError(provided_version)
        payload.pop("seq", None)  # seq назначает писатель

        record: dict[str, Any] = {
            "v": TRACE_VERSION,
            "ts": payload.pop("ts", None) or self._timestamp(),
            "session_id": payload.pop("session_id", self.session_id),
            "turn_id": payload.pop("turn_id", self.turn_id),
            "parent_turn_id": payload.pop("parent_turn_id", self.parent_turn_id),
            "depth": payload.pop("depth", self.depth),
            "seq": self._seq,
            "type": payload.pop("type", None),
        }
        record.update(payload)
        record = validate_event(record)
        prepared = self._prepare(record)

        try:
            line = json.dumps(prepared, ensure_ascii=False, default=str) + "\n"
            fh = self._ensure_open()
            fh.write(line)
            fh.flush()
        except Exception as exc:  # noqa: BLE001 — трасса не прерывает ход
            self.trace_write_errors += 1
            log.warning("trace: запись в %s не удалась: %s", self.path, exc)
            try:
                if self._fh is not None:
                    self._fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._fh = None
            return None
        self._seq += 1
        return prepared

    def emit(
        self,
        event_type: str,
        payload: Optional[Mapping[str, Any]] = None,
        **fields: Any,
    ) -> Optional[dict[str, Any]]:
        """Записать событие типа ``event_type`` с полезной нагрузкой."""
        data: dict[str, Any] = dict(payload or {})
        data.update(fields)
        return self.write(data, event_type=event_type)

    def write_event(self, event: Mapping[str, Any]) -> Optional[dict[str, Any]]:
        """Синоним :meth:`write` для словаря события."""
        return self.write(event)

    def flush(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
            except Exception:  # noqa: BLE001
                pass

    def close(self) -> None:
        """Закрыть файл трассы (идемпотентно)."""
        self._closed = True
        if self._fh is not None:
            try:
                self._fh.flush()
            except Exception:  # noqa: BLE001
                pass
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass
            self._fh = None

    def __enter__(self) -> "TraceWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


__all__ = [
    "METADATA_DROP_FIELDS",
    "TraceWriter",
    "truncate_value",
]
