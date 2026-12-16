"""Происхождение хода гейтвея (``TurnOrigin``) через ContextVar.

Рантайм гейтвея связывает :class:`TurnOrigin` вокруг обработки входящего
события, чтобы точка записи журнала (``TurnJournal``) видела платформу, чат,
тред и автора без изменения сигнатур хода. ``TurnOrigin`` duck-typed
совместим с полями метаданных журнала (``source``, ``channel``,
``chat_type``, ``chat_id``, ``thread_id``, ``author_id``, ``author_name``).

Для автопродолжения после дренажа (``resume_pending``) происхождение
восстанавливается из ключа сессии :func:`origin_from_session_key`.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Optional

from prokop.gateway.keys import DM


@dataclass(frozen=True)
class TurnOrigin:
    """Происхождение текущего хода гейтвея (платформа/чат/автор)."""

    platform: Optional[str] = None
    chat_type: Optional[str] = None
    chat_id: Optional[str] = None
    thread_id: Optional[str] = None
    user_id: Optional[str] = None
    name: Optional[str] = None
    username: Optional[str] = None
    source: str = "gateway"
    message_id: Optional[str] = None

    @property
    def channel(self) -> Optional[str]:
        """Канал журнала — платформа гейтвея."""
        return self.platform

    @property
    def author_id(self) -> Optional[str]:
        """Идентификатор автора для метаданных журнала."""
        return self.user_id

    @property
    def author_name(self) -> Optional[str]:
        """Отображаемое имя автора для метаданных журнала."""
        return self.name or self.username

    @property
    def source_key(self) -> Optional[str]:
        """Ключ источника ``<platform>:<chat_type>:<chat_id>`` или ``None``."""
        if self.platform and self.chat_type and self.chat_id:
            return f"{self.platform}:{self.chat_type}:{self.chat_id}"
        return None


_CURRENT: ContextVar[Optional[TurnOrigin]] = ContextVar(
    "prokop_turn_origin", default=None
)


def current_turn_origin() -> Optional[TurnOrigin]:
    """Текущее происхождение хода или ``None`` вне гейтвея."""
    return _CURRENT.get()


def bind_turn_origin(origin: Any) -> Token:
    """Связать происхождение с текущим контекстом; вернуть токен сброса."""
    if origin is not None and not isinstance(origin, TurnOrigin):
        origin = TurnOrigin(
            platform=getattr(origin, "platform", None),
            chat_type=getattr(origin, "chat_type", None),
            chat_id=getattr(origin, "chat_id", None),
            thread_id=getattr(origin, "thread_id", None),
            user_id=getattr(origin, "user_id", None),
            name=getattr(origin, "name", None),
            username=getattr(origin, "username", None),
            source=str(getattr(origin, "source", "gateway") or "gateway"),
            message_id=getattr(origin, "message_id", None),
        )
    return _CURRENT.set(origin)


def reset_turn_origin(token: Optional[Token]) -> None:
    """Сбросить происхождение к состоянию до :func:`bind_turn_origin`."""
    if token is None:
        _CURRENT.set(None)
        return
    try:
        _CURRENT.reset(token)
    except ValueError:
        # Токен из другого контекста — просто очищаем, не роняем ход.
        _CURRENT.set(None)


def origin_from_session_key(session_key: Any) -> Optional[TurnOrigin]:
    """Восстановить происхождение из ключа ``platform:chat_type:chat_id[:thread]``."""
    text = str(session_key or "")
    parts = text.split(":")
    if len(parts) < 3 or not parts[0] or not parts[1] or not parts[2]:
        return None
    thread_id = parts[3] if len(parts) > 3 and parts[3] and parts[1] != DM else None
    return TurnOrigin(
        platform=parts[0],
        chat_type=parts[1],
        chat_id=parts[2],
        thread_id=thread_id,
    )


def origin_from_event(event: Any) -> Optional[TurnOrigin]:
    """Построить происхождение по нормализованному событию гейтвея."""
    if event is None:
        return None
    source = getattr(event, "source", None)
    author = getattr(event, "author", None)
    platform = getattr(source, "platform", None)
    chat_type = getattr(source, "chat_type", None)
    chat_id = getattr(source, "chat_id", None)
    if not platform or chat_type is None or not chat_id:
        return None
    return TurnOrigin(
        platform=str(platform),
        chat_type=str(chat_type),
        chat_id=str(chat_id),
        thread_id=(
            str(getattr(source, "thread_id", None))
            if getattr(source, "thread_id", None) is not None
            else None
        ),
        user_id=(
            str(getattr(author, "user_id", None))
            if getattr(author, "user_id", None) is not None
            else None
        ),
        name=getattr(author, "name", None),
        username=getattr(author, "username", None),
        source="gateway",
        message_id=(
            str(getattr(event, "message_id", None))
            if getattr(event, "message_id", None) is not None
            else None
        ),
    )


__all__ = [
    "TurnOrigin",
    "bind_turn_origin",
    "current_turn_origin",
    "origin_from_event",
    "origin_from_session_key",
    "reset_turn_origin",
]
