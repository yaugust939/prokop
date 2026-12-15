"""Чтение и экспорт JSONL-трассы хода."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from prokop.trace.schema import (
    TraceValidationError,
    TraceVersionError,
    validate_event,
)


def _normalize_types(event_type: Any) -> Optional[frozenset[str]]:
    if event_type is None:
        return None
    if isinstance(event_type, str):
        return frozenset({event_type})
    return frozenset(str(item) for item in event_type)


def iter_events(
    path: Path | str,
    event_type: Any = None,
    turn_id: Optional[str] = None,
    *,
    validate: bool = True,
) -> Iterator[dict[str, Any]]:
    """Итерировать события трассы с фильтрами по типу и ``turn_id``.

    Каждая строка проверяется на версию схемы: ``v != 1`` поднимает
    :class:`TraceVersionError` (события не интерпретируются молча). При
    ``validate=True`` событие проверяется :func:`validate_event`.
    """
    trace_path = Path(path)
    allowed = _normalize_types(event_type)
    with open(trace_path, "r", encoding="utf-8") as fh:
        for line_number, raw in enumerate(fh, start=1):
            line = raw.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TraceValidationError(
                    f"{trace_path}:{line_number}: некорректный JSON: {exc}"
                ) from exc
            if not isinstance(event, dict):
                raise TraceValidationError(
                    f"{trace_path}:{line_number}: событие должно быть словарём"
                )
            if event.get("v") != 1:
                raise TraceVersionError(event.get("v"))
            if validate:
                validate_event(event)
            if allowed is not None and event.get("type") not in allowed:
                continue
            if turn_id is not None and event.get("turn_id") != turn_id:
                continue
            yield event


def read_events(
    path: Path | str,
    event_type: Any = None,
    turn_id: Optional[str] = None,
    *,
    validate: bool = True,
    missing_ok: bool = False,
) -> list[dict[str, Any]]:
    """Прочитать события трассы списком (см. :func:`iter_events`)."""
    trace_path = Path(path)
    if missing_ok and not trace_path.exists():
        return []
    return list(
        iter_events(
            trace_path, event_type=event_type, turn_id=turn_id, validate=validate
        )
    )


def _format_markdown(events: Iterable[dict[str, Any]], title: str) -> str:
    events = list(events)
    lines = [f"# Трасса {title}", "", f"Событий: {len(events)}", ""]
    for event in events:
        seq = event.get("seq")
        event_type = event.get("type")
        ts = event.get("ts")
        lines.append(f"## {seq} · {event_type} · {ts}")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(event, ensure_ascii=False, indent=2, default=str))
        lines.append("```")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def export_trace(
    path: Path | str,
    fmt: str = "jsonl",
    *,
    format: Optional[str] = None,
    event_type: Any = None,
    turn_id: Optional[str] = None,
) -> str:
    """Выгрузить трассу в ``jsonl``, ``md`` (markdown) или ``text``.

    ``format`` — псевдоним ``fmt`` (имя параметра из CLI)."""
    chosen = (format or fmt or "jsonl").strip().lower()
    events = read_events(path, event_type=event_type, turn_id=turn_id)
    if chosen == "jsonl":
        if not events:
            return ""
        return "\n".join(json.dumps(item, ensure_ascii=False, default=str) for item in events) + "\n"
    if chosen in {"md", "markdown", "text"}:
        return _format_markdown(events, Path(path).stem)
    raise ValueError(
        f"неизвестный формат экспорта трассы {chosen!r}; допустимы jsonl, md"
    )


#: Краткие псевдонимы для внешнего кода.
export = export_trace
read_trace = read_events


__all__ = [
    "export",
    "export_trace",
    "iter_events",
    "read_events",
    "read_trace",
]
