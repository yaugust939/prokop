"""Контекст доставки файла в текущий чат события.

Значение живёт в ``ContextVar`` и привязывается на время обработки события
в рантайме гейтвея (:func:`bind_chat_delivery`) с обязательным сбросом в
``finally`` (:func:`reset_chat_delivery`). Вне чата (обычный ход, CLI)
:func:`current_chat_delivery` возвращает ``None`` — инструмент ``send_file``
отвечает ошибкой «доступен только в чате».
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class ChatDelivery:
    """Куда и через какой адаптер доставлять файл из текущего чата."""

    adapter: Any
    chat_id: str
    platform: str = ""


class ChatBinding:
    """Токен привязки контекста чата (поддерживает и ``with``, и ``reset``)."""

    def __init__(self, token: Token) -> None:
        self.token = token

    def __enter__(self) -> Optional[ChatDelivery]:
        return current_chat_delivery()

    def __exit__(self, exc_type, exc, tb) -> bool:
        reset_chat_delivery(self)
        return False


_CHAT: ContextVar[Optional[ChatDelivery]] = ContextVar(
    "prokop_chat_delivery", default=None
)


def bind_chat_delivery(
    adapter: Any,
    chat_id: str,
    *,
    platform: Optional[str] = None,
) -> ChatBinding:
    """Привязать адаптер и чат события к текущему контексту."""
    resolved_platform = str(
        platform if platform is not None else getattr(adapter, "platform", "") or ""
    )
    delivery = ChatDelivery(
        adapter=adapter,
        chat_id=str(chat_id),
        platform=resolved_platform,
    )
    return ChatBinding(_CHAT.set(delivery))


def reset_chat_delivery(token: Optional[object] = None) -> None:
    """Сбросить контекст чата к прежнему значению (или очистить его)."""
    if token is None:
        _CHAT.set(None)
        return
    raw_token = getattr(token, "token", token)
    try:
        _CHAT.reset(raw_token)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        _CHAT.set(None)


def current_chat_delivery() -> Optional[ChatDelivery]:
    """Текущий контекст доставки файла (``None`` вне чата)."""
    return _CHAT.get()
