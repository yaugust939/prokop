"""Состояние хода: таблица ``turns``, сообщения и условная смена статуса.

Ход можно продолжить после паузы, только если его состояние лежит в базе:
сообщения (включая незавершённые вызовы инструментов), ожидающий гейт и
причина остановки. Здесь же — переход статуса: ``claim`` меняет статус
условным ``UPDATE ... WHERE status = ?`` и сообщает, состоялся ли переход;
два процесса не переведут один ход дважды.

Сериализация сообщений — только объявленные поля
(``role/content/tool_calls/tool_name/tool_call_id/reasoning``): служебные
поля провайдеров в базу не попадают.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from prokop.loop.messages import Message
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow

#: Статусы хода (совпадают с CHECK таблицы ``turns``).
STATUSES = ("running", "paused", "resuming", "completed", "failed", "cancelled")

#: Терминальные статусы: ход закрыт.
TERMINAL = frozenset({"completed", "failed", "cancelled"})

#: Поля сообщения, которые сохраняются и восстанавливаются.
MESSAGE_FIELDS = ("role", "content", "tool_calls", "tool_name", "tool_call_id", "reasoning")

#: Поля хода, которые разрешено менять вместе со статусом в ``claim``.
CLAIM_FIELDS = frozenset({"gate_id", "run_id", "ended_at", "end_reason"})


def message_to_dict(message: Message) -> dict[str, Any]:
    """Сообщение в словарь для хранения."""
    return {
        "role": message.role,
        "content": message.content,
        "tool_calls": [dict(call) for call in message.tool_calls],
        "tool_name": message.tool_name,
        "tool_call_id": message.tool_call_id,
        "reasoning": message.reasoning,
    }


def message_from_dict(data: Any) -> Optional[Message]:
    """Сообщение из словаря; мусор (не словарь, без роли) — ``None``."""
    if not isinstance(data, dict):
        return None
    role = data.get("role")
    if not isinstance(role, str) or not role:
        return None
    calls = data.get("tool_calls")
    return Message(
        role=role,
        content=data.get("content"),
        tool_calls=[dict(call) for call in calls] if isinstance(calls, list) else [],
        tool_name=data.get("tool_name"),
        tool_call_id=data.get("tool_call_id"),
        reasoning=data.get("reasoning"),
    )


def dump_messages(messages: list[Message]) -> str:
    """Список сообщений в JSON-строку для колонки ``turns.messages``."""
    payload = [message_to_dict(message) for message in messages]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def load_messages(text: Optional[str]) -> list[Message]:
    """Список сообщений из JSON-строки; битые элементы пропускаются."""
    if not text:
        return []
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    result: list[Message] = []
    for item in data:
        message = message_from_dict(item)
        if message is not None:
            result.append(message)
    return result


@dataclass
class TurnState:
    """Состояние хода в ``turns``."""

    id: str
    session_id: Optional[str] = None
    run_id: Optional[str] = None
    status: str = "running"
    gate_id: Optional[str] = None
    messages: list[Message] = field(default_factory=list)
    #: Свободное состояние рантайма (счётчики, флаги продолжения).
    state: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    ended_at: Optional[str] = None
    end_reason: Optional[str] = None

    @classmethod
    def new(
        cls,
        turn_id: str,
        session_id: Optional[str] = None,
        run_id: Optional[str] = None,
        *,
        messages: Optional[list[Message]] = None,
    ) -> "TurnState":
        """Новый ход в статусе ``running``."""
        return cls(
            id=turn_id,
            session_id=session_id,
            run_id=run_id,
            messages=list(messages or []),
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["messages"] = [message_to_dict(message) for message in self.messages]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TurnState":
        return cls(
            id=str(data.get("id", "")),
            session_id=data.get("session_id"),
            run_id=data.get("run_id"),
            status=str(data.get("status") or "running"),
            gate_id=data.get("gate_id"),
            messages=_messages(data.get("messages")),
            state=_load_state(data.get("state")),
            created_at=str(data.get("created_at") or ""),
            updated_at=str(data.get("updated_at") or ""),
            ended_at=data.get("ended_at"),
            end_reason=data.get("end_reason"),
        )

    @classmethod
    def from_row(cls, row: sqlite3.Row | dict[str, Any]) -> "TurnState":
        return cls.from_dict(dict(row))


def _messages(value: Any) -> list[Message]:
    """Сообщения из строки JSON (колонка) или из списка (``to_dict``)."""
    if isinstance(value, str):
        return load_messages(value)
    if isinstance(value, list):
        return [m for m in (message_from_dict(item) for item in value) if m is not None]
    return []


def _load_state(value: Any) -> dict[str, Any]:
    """Разобрать колонку ``state`` (JSON-объект; мусор — пустой словарь)."""
    if isinstance(value, dict):
        return dict(value)
    if not value:
        return {}
    try:
        data = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(data) if isinstance(data, dict) else {}


def _dump_state(state: dict[str, Any]) -> str:
    return json.dumps(state or {}, ensure_ascii=False, sort_keys=True)


def save(store: SessionStore, state: TurnState) -> TurnState:
    """Сохранить ход (вставка или обновление); ``created_at`` не перезаписывается."""
    now = utcnow().isoformat()
    if not state.created_at:
        state.created_at = now
    state.updated_at = now
    return _write(store, state)


def _write(store: SessionStore, state: TurnState) -> TurnState:
    store.connection().execute(
        """INSERT INTO turns
           (id, session_id, run_id, status, gate_id, messages, state,
            created_at, updated_at, ended_at, end_reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             session_id = excluded.session_id,
             run_id = excluded.run_id,
             status = excluded.status,
             gate_id = excluded.gate_id,
             messages = excluded.messages,
             state = excluded.state,
             updated_at = excluded.updated_at,
             ended_at = COALESCE(excluded.ended_at, turns.ended_at),
             end_reason = COALESCE(excluded.end_reason, turns.end_reason)""",
        (
            state.id,
            state.session_id,
            state.run_id,
            state.status,
            state.gate_id,
            dump_messages(state.messages),
            _dump_state(state.state),
            state.created_at,
            state.updated_at,
            state.ended_at,
            state.end_reason,
        ),
    )
    return state


def load(store: SessionStore, turn_id: str) -> Optional[TurnState]:
    """Прочитать ход (``None`` — нет такого)."""
    row = store.connection().execute(
        "SELECT * FROM turns WHERE id = ?", (turn_id,)
    ).fetchone()
    return TurnState.from_row(row) if row else None


def list_turns(
    store: SessionStore,
    status: Optional[str] = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Последние ходы без истории сообщений (свежие сверху)."""
    query = (
        "SELECT id, session_id, run_id, status, gate_id, created_at, updated_at, "
        "ended_at, end_reason FROM turns"
    )
    params: list[Any] = []
    if status:
        query += " WHERE status = ?"
        params.append(status)
    query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
    params.append(max(0, int(limit)))
    return [dict(row) for row in store.connection().execute(query, params)]


def claim(
    store: SessionStore,
    turn_id: str,
    expect: str,
    new: str,
    **fields: Any,
) -> bool:
    """Условно сменить статус: ``UPDATE ... WHERE status = expect``.

    ``expect``/``new`` проверяются по перечню статусов; поля ``gate_id``,
    ``run_id``, ``ended_at``, ``end_reason`` можно задать вместе со статусом.
    Переход в терминальный статус сам проставляет ``ended_at``.
    Возвращает ``True``, если переход состоялся (``rowcount == 1``).
    """
    if expect not in STATUSES:
        raise ValueError(f"неизвестный статус хода: {expect}")
    if new not in STATUSES:
        raise ValueError(f"неизвестный статус хода: {new}")
    unknown = set(fields) - CLAIM_FIELDS
    if unknown:
        raise TypeError(f"нельзя менять вместе со статусом: {sorted(unknown)}")

    now = utcnow().isoformat()
    assignments = ["status = ?", "updated_at = ?"]
    params: list[Any] = [new, now]
    for name in sorted(fields):
        assignments.append(f"{name} = ?")
        params.append(fields[name])
    if new in TERMINAL and "ended_at" not in fields:
        assignments.append("ended_at = ?")
        params.append(now)
    params.extend([turn_id, expect])

    cur = store.connection().execute(
        f"UPDATE turns SET {', '.join(assignments)} WHERE id = ? AND status = ?",
        params,
    )
    return cur.rowcount == 1


__all__ = [
    "CLAIM_FIELDS",
    "MESSAGE_FIELDS",
    "STATUSES",
    "TERMINAL",
    "TurnState",
    "claim",
    "dump_messages",
    "list_turns",
    "load",
    "load_messages",
    "message_from_dict",
    "message_to_dict",
    "save",
]
