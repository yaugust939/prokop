"""События жизненного цикла хода и сессии для hooks.

События — неизменяемые (``frozen=True``) датаклассы: попытка изменить поле
поднимает ошибку (:class:`dataclasses.FrozenInstanceError`, подкласс
``AttributeError``). Нагрузка содержит только имена, идентификаторы, статусы и
счётчики — без значений секретов и без изменяемых структур.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Optional

#: Имена событий.
ON_TOOL_RESULT = "on_tool_result"
ON_TURN_END = "on_turn_end"
ON_SESSION_END = "on_session_end"
EVENT_NAMES = (ON_TOOL_RESULT, ON_TURN_END, ON_SESSION_END)


@dataclass(frozen=True)
class ToolResultEvent:
    """Событие ``on_tool_result``: инструмент завершён (в т.ч. отказан)."""

    EVENT_TYPE: ClassVar[str] = ON_TOOL_RESULT

    session_id: str = ""
    turn_id: str = ""
    tool: str = ""
    outcome: str = "ok"
    duration_ms: float = 0.0
    message_id: Any = None
    parent_turn_id: Optional[str] = None
    depth: int = 0
    source: str = "cli"
    tool_call_id: Optional[str] = None
    decision: Optional[str] = None


@dataclass(frozen=True)
class TurnEndEvent:
    """Событие ``on_turn_end``: ход финализирован."""

    EVENT_TYPE: ClassVar[str] = ON_TURN_END

    session_id: str = ""
    turn_id: str = ""
    status: str = "ok"
    iterations: int = 0
    tool_calls: int = 0
    tokens_in: Optional[int] = None
    tokens_out: Optional[int] = None
    retries: int = 0
    provider_switches: int = 0
    wall_s: float = 0.0
    trace_path: Optional[str] = None
    parent_turn_id: Optional[str] = None
    depth: int = 0
    source: str = "cli"
    response: Optional[str] = None
    final_response: Optional[str] = None
    profile: Optional[str] = None


@dataclass(frozen=True)
class SessionEndEvent:
    """Событие ``on_session_end``: сессия закрыта."""

    EVENT_TYPE: ClassVar[str] = ON_SESSION_END

    session_id: str = ""
    reason: str = ""
    turns: int = 0
    parent_turn_id: Optional[str] = None
    depth: int = 0
    source: str = "cli"


#: Псевдонимы имён классов (удобно для внешнего кода).
OnToolResult = ToolResultEvent
OnTurnEnd = TurnEndEvent
OnSessionEnd = SessionEndEvent

#: Псевдонимы-функции/классы в стиле имён событий.
on_tool_result = ToolResultEvent
on_turn_end = TurnEndEvent
on_session_end = SessionEndEvent


def event_type_of(event: Any) -> Optional[str]:
    """Определить имя события по объекту/классу/словарю."""
    if event is None:
        return None
    if isinstance(event, str):
        return event
    if isinstance(event, dict):
        name = event.get("event_type") or event.get("type") or event.get("event")
        return str(name) if name else None
    name = getattr(event, "EVENT_TYPE", None)
    if isinstance(name, str) and name:
        return name
    if isinstance(event, type):
        cls = event
    else:
        cls = type(event)
    mapping = {
        "ToolResultEvent": ON_TOOL_RESULT,
        "OnToolResult": ON_TOOL_RESULT,
        "TurnEndEvent": ON_TURN_END,
        "OnTurnEnd": ON_TURN_END,
        "SessionEndEvent": ON_SESSION_END,
        "OnSessionEnd": ON_SESSION_END,
    }
    if cls.__name__ in mapping:
        return mapping[cls.__name__]
    name = getattr(event, "event_type", None) or getattr(event, "type", None)
    return str(name) if isinstance(name, str) and name else None


__all__ = [
    "EVENT_NAMES",
    "ON_SESSION_END",
    "ON_TOOL_RESULT",
    "ON_TURN_END",
    "OnSessionEnd",
    "OnToolResult",
    "OnTurnEnd",
    "SessionEndEvent",
    "ToolResultEvent",
    "TurnEndEvent",
    "event_type_of",
    "on_session_end",
    "on_tool_result",
    "on_turn_end",
]
