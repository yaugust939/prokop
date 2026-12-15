"""Контекст текущего хода: идентификаторы и счётчик вызовов веб-инструментов.

Значения живут в ``ContextVar`` и привязываются на время хода
(:func:`bind_turn_scope`) с обязательным сбросом в ``finally``
(:func:`reset_turn_scope`). Вне хода :func:`current_turn_scope` возвращает
``None``; вложенные привязки восстанавливают предыдущую область.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Optional


@dataclass
class TurnScope:
    """Область одного хода: идентификаторы и счётчик вызовов (K)."""

    turn_id: str
    session_id: Optional[str] = None
    calls: int = 0

    def reset_calls(self) -> None:
        """Сбросить счётчик вызовов хода."""
        self.calls = 0


class ScopeBinding:
    """Токен привязки области хода (поддерживает и ``with``, и ``reset``)."""

    def __init__(self, token: Token) -> None:
        self.token = token

    def __enter__(self) -> Optional[TurnScope]:
        return current_turn_scope()

    def __exit__(self, exc_type, exc, tb) -> bool:
        reset_turn_scope(self)
        return False


_SCOPE: ContextVar[Optional[TurnScope]] = ContextVar("prokop_turn_scope", default=None)


def bind_turn_scope(
    turn_id: str,
    session_id: Optional[str] = None,
    *,
    calls: int = 0,
) -> ScopeBinding:
    """Привязать область хода к текущему контексту; вернуть токен привязки.

    Использование: ``binding = bind_turn_scope(turn_id, session_id)`` и
    ``reset_turn_scope(binding)`` в ``finally``; либо ``with bind_turn_scope(...)``.
    """
    session = None
    if session_id is not None:
        text = str(session_id)
        if text:
            session = text
    scope = TurnScope(
        turn_id=str(turn_id) if turn_id is not None else "",
        session_id=session,
        calls=max(0, int(calls)),
    )
    token = _SCOPE.set(scope)
    return ScopeBinding(token)


def reset_turn_scope(token: Optional[object] = None) -> None:
    """Сбросить область хода к прежнему значению (или очистить её).

    ``token`` — результат :func:`bind_turn_scope` (``ScopeBinding``) или
    ``contextvars.Token``. Без аргумента область очищается (``None``).
    """
    if token is None:
        _SCOPE.set(None)
        return
    raw_token = getattr(token, "token", token)
    try:
        _SCOPE.reset(raw_token)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        _SCOPE.set(None)


def current_turn_scope() -> Optional[TurnScope]:
    """Текущая область хода (``None`` вне хода)."""
    return _SCOPE.get()
