"""Экспорт прогона: сводный журнал и карточка передачи.

Два независимых артефакта:

- ``journal/<run_id>.jsonl`` — перезапись собранных событий (одна строка —
  одно событие). JSON сортируется по ключам, поэтому повторный экспорт тех же
  событий даёт байт-в-байт тот же файл;
- ``handoff/<run_id>.json`` и ``.md`` — статус прогона, ожидающий гейт,
  последние события от курсора и команда продолжения.

Обе записи атомарны (временный файл + ``os.replace``) и маскируются на
экспорте: даже если строка попала в базу раньше, чем появилась маскировка,
в файл секрет не уйдёт.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional

from prokop.paths import HANDOFF_DIR, JOURNAL_DIR, replace_file
from prokop.security.redact import mask_payload, mask_text


def _dump(payload: Any) -> str:
    """Детерминированный JSON: сортировка ключей, без ASCII-экранирования."""
    return json.dumps(
        mask_payload(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _write_atomic(path: Path, text: str) -> Path:
    """Атомарно записать текст (по умолчанию UTF-8, переводы строк — ``\\n``)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        replace_file(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return path


def journal_path(home: Path | str, run_id: str) -> Path:
    """Путь сводного журнала прогона."""
    return Path(home) / JOURNAL_DIR / f"{run_id}.jsonl"


def to_journal(
    home: Path | str,
    run_id: str,
    events: Iterable[dict[str, Any]],
) -> Path:
    """Перезаписать сводный журнал прогона; повтор детерминирован."""
    lines: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        lines.append(_dump(event))
    text = "\n".join(lines)
    if text:
        text += "\n"
    return _write_atomic(journal_path(home, run_id), text)


def handoff_paths(home: Path | str, run_id: str) -> tuple[Path, Path]:
    """Пути карточки передачи: ``(.json, .md)``."""
    base = Path(home) / HANDOFF_DIR / run_id
    return base.with_suffix(".json"), base.with_suffix(".md")


def _tail(events: Optional[Iterable[dict[str, Any]]], limit: Optional[int]) -> list[dict[str, Any]]:
    """Последние ``limit`` событий (порядок сохраняется)."""
    items = [event for event in (events or []) if isinstance(event, dict)]
    if limit is not None and limit >= 0:
        return items[-int(limit):] if limit else []
    return items


def handoff_payload(
    run_id: str,
    *,
    run: Optional[dict[str, Any]] = None,
    state: Optional[dict[str, Any]] = None,
    gate: Optional[dict[str, Any]] = None,
    events: Optional[Iterable[dict[str, Any]]] = None,
    command: str = "",
    limit: Optional[int] = None,
) -> dict[str, Any]:
    """Тело карточки передачи (одинаково для JSON и Markdown)."""
    run = run or {}
    tail = _tail(events, limit)
    return {
        "run_id": run_id,
        "turn_id": run.get("turn_id"),
        "session_id": run.get("session_id"),
        "status": run.get("status"),
        "cursor": int(run.get("cursor") or 0),
        "events_total": int(run.get("events") or 0),
        "log_path": run.get("log_path"),
        "updated_at": run.get("updated_at"),
        "pending_gate": gate,
        "turn": {
            "id": state.get("id"),
            "status": state.get("status"),
            "gate_id": state.get("gate_id"),
            "end_reason": state.get("end_reason"),
        }
        if state
        else None,
        "events": tail,
        "command": command,
    }


def _markdown(payload: dict[str, Any]) -> str:
    """Карточка передачи в Markdown (секреты уже замаскированы в payload)."""
    lines: list[str] = [f"# Прогон {payload['run_id']}", ""]
    lines.append(f"- статус: {payload.get('status') or 'неизвестен'}")
    if payload.get("turn_id"):
        lines.append(f"- ход: {payload['turn_id']}")
    if payload.get("session_id"):
        lines.append(f"- сессия: {payload['session_id']}")
    lines.append(f"- курсор: {payload.get('cursor', 0)}")
    lines.append(f"- событий: {payload.get('events_total', 0)}")
    if payload.get("log_path"):
        lines.append(f"- журнал: {payload['log_path']}")

    gate = payload.get("pending_gate")
    lines.extend(["", "## Ожидает решения" if gate else "## Ожиданий нет", ""])
    if gate:
        lines.append(f"- гейт `{gate.get('id')}`: {gate.get('label') or gate.get('tool_name')}")
        if gate.get("trigger"):
            lines.append(f"- причина: {gate.get('reason') or '—'} (trigger: {gate['trigger']})")
        if gate.get("subject"):
            lines.append(f"- предмет: `{gate['subject']}`")

    events = payload.get("events") or []
    lines.extend(["", "## Последние события", ""])
    if events:
        for event in events:
            seq = event.get("seq")
            kind = event.get("type")
            ts = event.get("ts") or ""
            detail = _event_brief(event)
            prefix = f"{seq}. " if seq is not None else "- "
            lines.append(f"{prefix}`{kind}` {ts} {detail}".rstrip())
    else:
        lines.append("- нет")

    lines.extend(["", "## Продолжить", ""])
    command = payload.get("command") or ""
    lines.append(f"```\n{command}\n```" if command else "—")
    lines.append("")
    return "\n".join(lines)


def _event_brief(event: dict[str, Any]) -> str:
    """Короткая строка события: пара значимых полей."""
    parts: list[str] = []
    for key in ("tool_name", "gate_id", "status", "reason", "message"):
        value = event.get(key)
        if value not in (None, ""):
            parts.append(f"{key}={value}")
    return " ".join(parts)


def to_handoff(
    home: Path | str,
    run_id: str,
    *,
    run: Optional[dict[str, Any]] = None,
    state: Optional[dict[str, Any]] = None,
    gate: Optional[dict[str, Any]] = None,
    events: Optional[Iterable[dict[str, Any]]] = None,
    command: str = "",
    limit: Optional[int] = None,
) -> tuple[Path, Path]:
    """Записать карточку передачи ``.json`` и ``.md``; вернуть пути."""
    payload = mask_payload(
        handoff_payload(
            run_id,
            run=run,
            state=state,
            gate=gate,
            events=events,
            command=command,
            limit=limit,
        )
    )
    json_path, md_path = handoff_paths(home, run_id)
    _write_atomic(json_path, _dump(payload) + "\n")
    _write_atomic(md_path, mask_text(_markdown(payload)))
    return json_path, md_path


__all__ = [
    "HANDOFF_DIR",
    "JOURNAL_DIR",
    "handoff_paths",
    "handoff_payload",
    "journal_path",
    "to_handoff",
    "to_journal",
]
