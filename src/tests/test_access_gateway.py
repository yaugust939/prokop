"""Связка доступа с ходом: гейтвей, кэш, наборы, бюджеты и команды."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from prokop.gateway.auth import SenderGate
from prokop.gateway.cache import ResponseCache
from prokop.gateway.engine import Gateway, HandleOutcome
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.guard import SessionGuard
from prokop.loop.budgets import Budgets
from prokop.promo.commands import AccessCommands
from prokop.promo.service import PromoService
from prokop.promo.store import PromoStore
from prokop.quota.check import QuotaGuard
from prokop.quota.policy import load_policy
from prokop.quota.store import QuotaStore
from prokop.tools.toolsets import allows_heavy, toolsets_for_plan

MSK = timezone(timedelta(hours=3))


def event(text: str, user: str = "u1") -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author(user, "Иван"),
        source=Source(platform="telegram", chat_type="dm", chat_id="100"),
    )


@pytest.fixture()
def access(tmp_path):
    policy = load_policy()
    quota_store = QuotaStore(tmp_path, tz_name=policy.timezone)
    promo_store = PromoStore(tmp_path)
    promo = PromoService(promo_store, quota_store=quota_store, policy=policy)
    quota = QuotaGuard(policy, quota_store, plan_resolver=lambda key: promo.plan_for(key).plan)
    yield policy, quota, promo
    quota_store.close()
    promo_store.close()


def test_gateway_stops_at_quota_without_calling_model(access):
    _, quota, _ = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
    )

    outcomes = [asyncio.run(gateway.handle(event("привет"))) for _ in range(5)]

    assert [item.outcome for item in outcomes[:4]] == [HandleOutcome.RESPONDED] * 4
    assert outcomes[4].outcome is HandleOutcome.LIMIT
    assert "Лимит часа" in outcomes[4].text
    assert len(calls) == 4


def test_gateway_releases_quota_on_failure(access):
    _, quota, _ = access

    async def broken(session: str, text: str) -> str:
        raise RuntimeError("модель недоступна")

    gateway = Gateway(
        broken,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
    )

    with pytest.raises(RuntimeError):
        asyncio.run(gateway.handle(event("привет")))

    assert quota.store.hour_usage("telegram:u1", "msg") == 0
    assert quota.store.list_events("telegram:u1")[0]["reversed"] == 1


def test_cache_hit_does_not_charge_message(access):
    _, quota, _ = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        response_cache=ResponseCache(),
    )

    first = asyncio.run(gateway.handle(event("повтори меня")))
    second = asyncio.run(gateway.handle(event("  повтори   меня ")))

    assert first.outcome is HandleOutcome.RESPONDED
    assert second.outcome is HandleOutcome.CACHED
    assert len(calls) == 1
    assert quota.store.hour_usage("telegram:u1", "msg") == 1


def test_gateway_routes_access_commands_before_model(access):
    _, quota, promo = access
    commands = AccessCommands(promo, quota)
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        command_handler=lambda text, platform, user_id: commands.handle(
            text, platform=platform, user_id=user_id
        ),
    )

    result = asyncio.run(gateway.handle(event("/plan")))

    assert result.outcome is HandleOutcome.COMMAND
    assert "План: free" in result.text
    assert calls == []
    assert quota.store.hour_usage("telegram:u1", "msg") == 0


def test_heavy_is_available_only_to_pro_class():
    assert not allows_heavy("free")
    assert allows_heavy("pro_beta")
    assert allows_heavy("pro")
    assert toolsets_for_plan("free") == ["core"]
    assert toolsets_for_plan("pro") == ["pro"]


def test_request_cost_budget_stops_model_calls():
    budgets = Budgets(iteration_budget=10, cost_budget=15.0)
    assert budgets.can_call_model()
    budgets.consume_cost(14.5)
    assert budgets.can_call_model()
    budgets.consume_cost(0.5)
    assert budgets.cost_exceeded()
    assert not budgets.can_call_model()
    assert budgets.cost_remaining() == 0


def test_soft_threshold_names_day_window(access):
    _, quota, _ = access
    for hour in range(0, 10):
        quota.store.record_event(
            "telegram:soft", "msg", 1,
            ts=datetime(2026, 12, 2, hour, 5, tzinfo=MSK),
        )

    warnings = quota.soft_warnings(
        "telegram:soft", now=datetime(2026, 12, 2, 23, 0, tzinfo=MSK)
    )

    assert warnings == ["Осталось 2 из 12 на сегодня."]


def test_owner_commands_grant_and_quota(access):
    policy, quota, promo = access
    policy = replace(policy, owners=frozenset({"telegram:owner"}))
    promo.policy = policy
    quota.policy = policy
    commands = AccessCommands(promo, quota)

    denied = commands.handle(
        "/grant telegram:u2 msg 20", platform="telegram", user_id="guest"
    )
    assert "только владельцу" in denied

    granted = commands.handle(
        "/grant telegram:u2 msg 20", platform="telegram", user_id="owner"
    )
    assert "Начислено" in granted
    assert quota.store.active_grants("telegram:u2", "msg") == 20

    state = commands.handle("/quota", platform="telegram", user_id="u2")
    assert "Сообщения" in state
    assert "220" in state  # 200 месячных + 20 бонусных


def test_counter_failure_releases_nothing_because_reserve_is_inside_try(access):
    """Сбой сборки агента до резерва не оставляет «висящего» резерва."""
    _, quota, _ = access

    def boom(session: str):
        raise RuntimeError("агент не собрался")

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        agent_factory=boom,
    )

    with pytest.raises(RuntimeError):
        asyncio.run(gateway.handle(event("привет")))

    assert quota.store.open_requests("telegram:u1") == []
    assert quota.store.hour_usage("telegram:u1", "msg") == 0
    assert quota.store.list_events("telegram:u1") == []


def test_turn_cost_is_written_to_journal(access):
    """Ход через Gateway пишет фактический ``cost`` и бюджет кампании видит его."""
    _, quota, _ = access

    class Facts:
        final_response = "ответ"
        tokens_in = 1000
        tokens_out = 1000
        failed = False
        error = None

    async def run_turn(session: str, text: str) -> Facts:
        return Facts()

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        policy=load_policy(),
    )

    result = asyncio.run(gateway.handle(event("сколько стоит ответ")))

    assert result.outcome is HandleOutcome.RESPONDED
    events = quota.store.list_events("telegram:u1")
    cost_rows = [row for row in events if row["resource"] == "cost"]
    assert len(cost_rows) == 1
    assert cost_rows[0]["amount"] == pytest.approx(1.6)
    assert cost_rows[0]["plan"] == "free"
    assert quota.store.campaign_spend() > 0
    assert quota.store.campaign_spend(plan="free") == pytest.approx(1.6)
    assert quota.store.campaign_spend(plan="pro_beta") == 0


def test_failed_turn_result_releases_quota(access):
    """Сбой хода нормальным возвратом (``result.failed``) возвращает резерв."""
    _, quota, _ = access

    class Failed:
        final_response = None
        failed = True
        error = "таймаут провайдера"
        retryable = True
        tokens_in = 0
        tokens_out = 0

    async def run_turn(session: str, text: str) -> Failed:
        return Failed()

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
    )

    result = asyncio.run(gateway.handle(event("привет")))

    assert result.outcome is HandleOutcome.FAILED
    assert "таймаут провайдера" in result.text
    assert quota.store.hour_usage("telegram:u1", "msg") == 0
    events = quota.store.list_events("telegram:u1")
    assert all(row["reversed"] == 1 for row in events)
    assert quota.store.open_requests("telegram:u1") == []
    assert quota.store.request_state(events[0]["request_id"]) == "released"


def test_response_cache_is_scoped_per_user(access):
    """Одинаковый текст разных пользователей не отдаёт чужой ответ."""
    _, quota, _ = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return f"ответ {len(calls)}"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        response_cache=ResponseCache(),
    )

    first = asyncio.run(gateway.handle(event("один вопрос", user="u1")))
    second = asyncio.run(gateway.handle(event("один вопрос", user="u2")))
    repeat = asyncio.run(gateway.handle(event("один вопрос", user="u1")))

    assert first.outcome is HandleOutcome.RESPONDED
    # Чужой текст не отдаётся из кэша: второй пользователь получает свой ход.
    assert second.outcome is HandleOutcome.RESPONDED
    assert second.text == "ответ 2"
    assert repeat.outcome is HandleOutcome.CACHED
    assert repeat.text == first.text
    assert len(calls) == 2
    assert quota.store.hour_usage("telegram:u1", "msg") == 1
    assert quota.store.hour_usage("telegram:u2", "msg") == 1


def test_gateway_uses_plan_from_promo_activation(access):
    """Активация кода расширяет лимиты гейтвея до pro_beta, истечение — free."""
    policy, quota, promo = access
    def resolver(key: str) -> str:
        return promo.plan_for(key).plan
    quota._plan_resolver = resolver
    # Время активации фиксировано: иначе «180 дней» уезжает вместе с календарём
    # и проверка истечения зависит от дня запуска тестов.
    issued = datetime(2026, 12, 2, 12, 0, tzinfo=MSK)
    code = promo.issue("ART", 1, batch="party-9-art", now=issued)[0]

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=resolver,
        policy=policy,
    )

    assert promo.activate(code, "telegram", "plan-user", now=issued).ok
    state = quota.state("telegram:plan-user", plan=promo.plan_for("telegram:plan-user").plan)
    assert state["plan"] == "pro_beta"
    assert state["resources"]["msg"]["hour"]["limit"] == 5
    assert state["resources"]["msg"]["day"]["limit"] == 10
    assert state["resources"]["msg"]["week"]["limit"] == 60
    assert state["resources"]["doc"]["month"]["limit"] == 20

    outcomes = [
        asyncio.run(gateway.handle(event("вопрос", user="plan-user")))
        for _ in range(6)
    ]
    assert [item.outcome for item in outcomes[:5]] == [HandleOutcome.RESPONDED] * 5
    assert outcomes[5].outcome is HandleOutcome.LIMIT

    expired = promo.plan_for(
        "telegram:plan-user", now=issued + timedelta(days=181)
    )
    assert expired.plan == "free"
    free_state = quota.state("telegram:plan-user", plan=expired.plan)
    assert free_state["resources"]["msg"]["hour"]["limit"] == 4
    assert free_state["resources"]["doc"]["month"]["limit"] == 10


def test_gateway_sets_cost_budget_from_plan(access):
    """Бюджет хода — ``cost_per_request`` плана: 5 ₽ у free, 15 ₽ у pro_beta."""
    policy, quota, promo = access
    def resolver(key: str) -> str:
        return promo.plan_for(key).plan
    quota._plan_resolver = resolver
    seen: list[float | None] = []

    async def run_turn(session: str, text: str, *, budgets=None) -> str:
        seen.append(budgets.cost_budget if budgets is not None else None)
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=resolver,
        policy=policy,
    )

    asyncio.run(gateway.handle(event("раз", user="budget-user")))
    code = promo.issue("ART", 1, batch="party-10-art")[0]
    assert promo.activate(code, "telegram", "budget-user").ok
    asyncio.run(gateway.handle(event("два", user="budget-user")))

    assert seen == [5.0, 15.0]


def test_grant_is_written_to_security_audit(access, tmp_path):
    """``/grant`` пишет действие в журнал безопасности (§6)."""
    from prokop.security.audit import AuditLog

    policy, quota, promo = access
    policy = replace(policy, owners=frozenset({"telegram:owner"}))
    promo.policy = policy
    quota.policy = policy
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    commands = AccessCommands(promo, quota, audit=audit)

    text = commands.handle(
        "/grant telegram:u2 msg 20", platform="telegram", user_id="owner"
    )

    assert "Начислено" in text
    lines = audit.path().read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert record["action"] == "quota.grant"
    assert record["actor"] == "telegram:owner"
    assert record["subject"] == "telegram:u2"
    assert record["details"]["resource"] == "msg"
    assert record["details"]["amount"] == 20.0


def test_promo_command_activates_and_plan_shows_it(access):
    _, quota, promo = access
    commands = AccessCommands(promo, quota)
    code = promo.issue("ART", 1, batch="party-2-art")[0]

    activated = commands.handle(
        f"/promo {code}", platform="telegram", user_id="u3"
    )
    plan = commands.handle("/plan", platform="telegram", user_id="u3")

    assert "Код активирован" in activated
    assert "pro_beta" in plan
    assert commands.handle("/weather", platform="telegram", user_id="u3") is None


# --- B2: квоты обязательны по умолчанию ---------------------------------


def test_gateway_refuses_to_start_without_quota(access):
    """``require_quota=True`` (строгий режим, явно): без квоты/резолвера — отказ."""
    from prokop.gateway.engine import QuotaRequiredError

    _, quota, _ = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    with pytest.raises(QuotaRequiredError) as no_quota:
        Gateway(
            run_turn,
            guard=SessionGuard(),
            plan_resolver=quota.plan_for,
            require_quota=True,
        )
    assert "guard.quota" in str(no_quota.value)

    with pytest.raises(QuotaRequiredError) as no_plan:
        Gateway(run_turn, guard=SessionGuard(quota=quota), require_quota=True)
    assert "plan_resolver" in str(no_plan.value)

    # Явный отказ от режима — только руками, с предупреждением в лог.
    gateway = Gateway(run_turn, guard=SessionGuard(), require_quota=False)
    assert gateway.guard.quota is None


def test_gateway_with_quota_and_plan_resolver_applies_limits(access):
    """В режиме беты гейтвей стартует и лимиты плана действительно работают."""
    _, quota, _ = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        require_quota=True,
    )

    outcomes = [asyncio.run(gateway.handle(event("привет"))) for _ in range(5)]

    assert [item.outcome for item in outcomes[:4]] == [HandleOutcome.RESPONDED] * 4
    assert outcomes[4].outcome is HandleOutcome.LIMIT
    assert len(calls) == 4


def test_commit_failure_marks_turn_as_quota_not_counted(access, tmp_path):
    """Неудачная фиксация квоты: лог, аудит и пометка хода, а не тишина."""
    from prokop.security.audit import AuditLog

    _, quota, _ = access
    audit = AuditLog(tmp_path / "audit-home", enabled=True)

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        audit=audit,
    )

    class Lost:
        ok = False
        state = "released"
        cost_recorded = 0.0
        note = "резерв потерян"

    quota.commit_detailed = lambda *args, **kwargs: Lost()  # type: ignore[assignment]

    result = asyncio.run(gateway.handle(event("привет")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert result.text == "ответ"
    assert result.turn_note is not None
    assert "Квота не учтена" in result.turn_note
    rows = [
        json.loads(line)
        for line in audit.path().read_text(encoding="utf-8").splitlines()
    ]
    assert rows[0]["action"] == "quota.commit_failed"
    assert rows[0]["subject"]


def test_long_turn_heartbeat_extends_reserve(access):
    """Пока ход идёт, резерв продлевается — реапер его не вернёт."""
    _, quota, _ = access
    touched: list[str] = []
    original = quota.touch

    def spy(request_id: str, *, now=None) -> bool:
        touched.append(request_id)
        return original(request_id, now=now)

    quota.touch = spy  # type: ignore[assignment]

    async def slow(session: str, text: str) -> str:
        await asyncio.sleep(0.05)
        return "ответ"

    gateway = Gateway(
        slow,
        authorizer=SenderGate(allow_all=True),
        guard=SessionGuard(quota=quota),
        plan_resolver=quota.plan_for,
        quota_heartbeat_seconds=0.01,
    )

    result = asyncio.run(gateway.handle(event("долгий разбор")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert touched
