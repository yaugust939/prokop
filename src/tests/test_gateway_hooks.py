"""Шов ограничений хода: вердикт, заметки, прерывание, keepalive, бюджеты.

Шов домен-нейтрален: тесты говорят только о поведении гейтвея, без квот и
планов. Отдельно проверяется, что без хуков и квот гейтвей просто отвечает.
"""

from __future__ import annotations

import asyncio

import pytest

from prokop.gateway.auth import SenderGate
from prokop.gateway.engine import TURN_DENIED_TEXT, Gateway, HandleOutcome
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.hooks import TurnContext, TurnVerdict
from prokop.loop.budgets import Budgets


def event(text: str = "привет", user: str = "u1") -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author(user, "Иван"),
        source=Source(platform="telegram", chat_type="dm", chat_id="100"),
    )


def gateway(run_turn, **kwargs) -> Gateway:
    """Гейтвей без квот: строгий режим не включаем, авторизация — allow-all."""
    return Gateway(run_turn, authorizer=SenderGate(allow_all=True), **kwargs)


def test_gateway_signature_has_only_neutral_seam():
    """В ядре не осталось квотных параметров: только ``hooks``/``budget_factory``."""
    import inspect

    params = inspect.signature(Gateway).parameters
    legacy = (
        "require_quota",
        "policy",
        "pricing",
        "plan_resolver",
        "quota_cost_estimate",
        "quota_heartbeat_seconds",
        "audit",
    )
    assert [name for name in legacy if name in params] == []
    assert "hooks" in params
    assert "budget_factory" in params


def test_gateway_without_hooks_and_quota_responds():
    """``hooks=None`` и квоты не подключены → ход исполняется, RESPONDED."""
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    result = asyncio.run(gateway(run_turn).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ"
    assert result.turn_note is None
    assert calls == ["привет"]


def test_before_turn_allow_too_notes_are_appended():
    class Hooks:
        def before_turn(self, ctx: TurnContext) -> TurnVerdict:
            return TurnVerdict(notes=("Осталось 2 из 12 на сегодня.",))

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    result = asyncio.run(gateway(run_turn, hooks=Hooks()).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ\n\nОсталось 2 из 12 на сегодня."


def test_before_turn_deny_stops_turn_with_limit():
    calls: list[str] = []

    class Hooks:
        def before_turn(self, ctx: TurnContext) -> TurnVerdict:
            return TurnVerdict(allowed=False, text="Лимит часа исчерпан.")

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    result = asyncio.run(gateway(run_turn, hooks=Hooks()).handle(event()))

    assert result.outcome is HandleOutcome.LIMIT
    assert result.text == "Лимит часа исчерпан."
    assert calls == []


def test_before_turn_deny_without_text_uses_default():
    class Hooks:
        def before_turn(self, ctx: TurnContext) -> TurnVerdict:
            return TurnVerdict(allowed=False)

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    result = asyncio.run(gateway(run_turn, hooks=Hooks()).handle(event()))

    assert result.outcome is HandleOutcome.LIMIT
    assert result.text == TURN_DENIED_TEXT


def test_after_turn_note_uses_tokens():
    class Facts:
        final_response = "ответ"
        tokens_in = 1000
        tokens_out = 1000
        failed = False
        error = None

    class Hooks:
        def __init__(self) -> None:
            self.seen: list[tuple[str, int, int]] = []

        def after_turn(
            self, ctx: TurnContext, tokens_in: int, tokens_out: int
        ) -> str:
            self.seen.append((ctx.turn_id, tokens_in, tokens_out))
            return "Учтено: 1.6 ₽"

    async def run_turn(session: str, text: str) -> Facts:
        return Facts()

    hooks = Hooks()
    result = asyncio.run(gateway(run_turn, hooks=hooks).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ\n\nУчтено: 1.6 ₽"
    assert [row[1:] for row in hooks.seen] == [(1000, 1000)]


def test_abort_turn_on_exception():
    class Hooks:
        def __init__(self) -> None:
            self.aborted: list[str] = []

        def abort_turn(self, ctx: TurnContext) -> None:
            self.aborted.append(ctx.text)

    async def broken(session: str, text: str) -> str:
        raise RuntimeError("модель недоступна")

    hooks = Hooks()
    with pytest.raises(RuntimeError):
        asyncio.run(gateway(broken, hooks=hooks).handle(event("сломай")))

    assert hooks.aborted == ["сломай"]


def test_keepalive_is_called_during_long_turn():
    class Hooks:
        keepalive_seconds = 0.01

        def __init__(self) -> None:
            self.pings = 0

        def keepalive(self, ctx: TurnContext) -> None:
            self.pings += 1

    async def slow(session: str, text: str) -> str:
        await asyncio.sleep(0.05)
        return "ответ"

    hooks = Hooks()
    result = asyncio.run(gateway(slow, hooks=hooks).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert hooks.pings >= 1


def test_keepalive_without_period_is_not_called():
    class Hooks:
        def __init__(self) -> None:
            self.pings = 0

        def keepalive(self, ctx: TurnContext) -> None:
            self.pings += 1

    async def slow(session: str, text: str) -> str:
        await asyncio.sleep(0.03)
        return "ответ"

    hooks = Hooks()
    result = asyncio.run(gateway(slow, hooks=hooks).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert hooks.pings == 0


def test_budget_factory_supplies_budgets():
    seen: list[tuple[str, float | None]] = []

    async def run_turn(session: str, text: str, *, budgets=None) -> str:
        seen.append((text, budgets.cost_budget if budgets is not None else None))
        return "ответ"

    gw = gateway(run_turn, budget_factory=lambda user_key: Budgets(cost_budget=3.0))
    asyncio.run(gw.handle(event("раз", user="a")))

    assert seen == [("раз", 3.0)]


def test_budget_factory_failure_does_not_break_turn():
    seen: list[float | None] = []

    def boom(user_key: str):
        raise RuntimeError("план недоступен")

    async def run_turn(session: str, text: str, *, budgets=None) -> str:
        seen.append(budgets.cost_budget if budgets is not None else None)
        return "ответ"

    result = asyncio.run(gateway(run_turn, budget_factory=boom).handle(event()))

    assert result.outcome is HandleOutcome.RESPONDED
    assert seen == [None]


def test_before_turn_receives_context():
    class Hooks:
        def __init__(self) -> None:
            self.ctx: TurnContext | None = None

        def before_turn(self, ctx: TurnContext) -> None:
            self.ctx = ctx

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    hooks = Hooks()
    ev = event("контекст", user="u1")
    asyncio.run(gateway(run_turn, hooks=hooks).handle(ev))

    expected = ev.session_key
    assert isinstance(hooks.ctx, TurnContext)
    assert hooks.ctx.session_key == expected
    assert hooks.ctx.user_key == "telegram:u1"
    assert hooks.ctx.text == "контекст"
    assert hooks.ctx.turn_id
