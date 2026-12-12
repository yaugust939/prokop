"""Шов между гейтвеем и внешними правилами хода.

Ядро не знает, откуда берутся ограничения: лимиты плана, режим кампании,
техработы. Оно лишь вызывает опциональные методы объекта ``hooks`` и
переводит их решения в итог хода. Все методы опциональны и вызываются через
``getattr``: отсутствие любого из них означает «ограничение не задано».

Шов домен-нейтрален: здесь нет ни квот, ни планов, ни промокодов — только
контекст хода (``TurnContext``), вердикт до хода (``TurnVerdict``) и заметка
после хода.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Protocol


@dataclass(frozen=True)
class TurnContext:
    """Что шов знает о ходе."""

    #: Ключ сессии (диалога).
    session_key: str
    #: Ключ пользователя (``platform:user_id``).
    user_key: str
    #: Идентификатор хода.
    turn_id: str
    #: Входящий текст хода.
    text: str


@dataclass(frozen=True)
class TurnVerdict:
    """Решение ``before_turn``: пускать ли ход и что приклеить к ответу."""

    #: ``False`` — ход не выполняется, ``text`` уходит пользователю.
    allowed: bool = True
    #: Текст отказа (для ``allowed=False``) или пояснение к ходу.
    text: Optional[str] = None
    #: Заметки, которые добавляются к ответу при разрешённом ходе.
    notes: tuple[str, ...] = ()


class TurnHooks(Protocol):
    """Опциональный набор хуков хода; любой метод может отсутствовать.

    ``before_turn`` — до хода: вернуть ``TurnVerdict``, чтобы запретить ход
    или добавить заметки; ``None`` — ход разрешён без замечаний. Исключение
    из хука означает, что ход не выполняется: движок вызывает
    ``abort_turn`` и пробрасывает ошибку наружу. ``after_turn`` — после
    успешного хода: вернуть текст-заметку для ответа (или ``None``).
    ``abort_turn`` — ход прерван исключением или сбоем. ``keepalive`` —
    периодический сигнал, что ход ещё идёт; период задаёт
    ``keepalive_seconds`` (``0`` — не вызывать).
    """

    keepalive_seconds: float

    def before_turn(self, ctx: TurnContext) -> Optional[TurnVerdict]: ...

    def after_turn(
        self, ctx: TurnContext, tokens_in: int, tokens_out: int
    ) -> Optional[str]: ...

    def abort_turn(self, ctx: TurnContext) -> None: ...

    def keepalive(self, ctx: TurnContext) -> None: ...
