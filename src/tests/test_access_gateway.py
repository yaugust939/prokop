"""Связка доступа с ходом: гейтвей через шов hooks, кэш, наборы, бюджеты.

Ядро домена не знает: квоты и промокоды подключаются снаружи объектом
``AccessHooks`` и фабрикой бюджетов. Тесты проверяют именно такую сборку.
"""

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
from prokop.loop.budgets import Budgets
from prokop_access.gateway import AccessConfigError, build_gateway
from prokop_access.hooks import AccessHooks
from prokop_access.plans import allows_heavy, toolsets_for_plan
from prokop_access.promo.commands import AccessCommands
from prokop_access.promo.service import PromoService
from prokop_access.promo.store import PromoStore
from prokop_access.quota.check import QuotaGuard
from prokop_access.quota.policy import load_policy
from prokop_access.quota.store import QuotaStore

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


def gateway_for(run_turn, hooks: AccessHooks, **kwargs) -> Gateway:
    """Гейтвей с подключённым доменом: шов доступа и бюджеты плана."""
    return Gateway(
        run_turn,
        authorizer=SenderGate(allow_all=True),
        hooks=hooks,
        budget_factory=hooks.budget_for,
        **kwargs,
    )


def test_gateway_stops_at_quota_without_calling_model(access):
    _, quota, promo = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

    outcomes = [asyncio.run(gateway.handle(event("привет"))) for _ in range(5)]

    assert [item.outcome for item in outcomes[:4]] == [HandleOutcome.RESPONDED] * 4
    assert outcomes[4].outcome is HandleOutcome.LIMIT
    assert "Лимит часа" in outcomes[4].text
    assert len(calls) == 4


def test_gateway_releases_quota_on_failure(access):
    _, quota, promo = access

    async def broken(session: str, text: str) -> str:
        raise RuntimeError("модель недоступна")

    gateway = gateway_for(broken, AccessHooks(quota, promo))

    with pytest.raises(RuntimeError):
        asyncio.run(gateway.handle(event("привет")))

    assert quota.store.hour_usage("telegram:u1", "msg") == 0
    assert quota.store.list_events("telegram:u1")[0]["reversed"] == 1


def test_cache_hit_does_not_charge_message(access):
    _, quota, promo = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    gateway = gateway_for(
        run_turn, AccessHooks(quota, promo), response_cache=ResponseCache()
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

    gateway = gateway_for(
        run_turn,
        AccessHooks(quota, promo),
        command_handler=lambda text, platform, user_id: commands.handle(
            text, platform=platform, user_id=user_id
        ),
    )

    result = asyncio.run(gateway.handle(event("/plan")))

    assert result.outcome is HandleOutcome.COMMAND
    assert "План: free" in result.text
    assert calls == []
    assert quota.store.hour_usage("telegram:u1", "msg") == 0


def test_denied_turn_leaves_no_open_reserve(access):
    """Отказ по лимиту не оставляет открытого резерва: возвращать нечего."""
    _, quota, promo = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

    outcomes = [asyncio.run(gateway.handle(event("привет"))) for _ in range(5)]

    assert outcomes[4].outcome is HandleOutcome.LIMIT
    assert quota.store.open_requests("telegram:u1") == []


def test_doc_turn_charges_doc_resource(access):
    """``doc=True`` списывает ресурс ``doc``, а не сообщение."""
    _, quota, promo = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = gateway_for(run_turn, AccessHooks(quota, promo, doc=True))

    result = asyncio.run(gateway.handle(event("разбери документ")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert quota.store.hour_usage("telegram:u1", "doc") == 1
    assert quota.store.hour_usage("telegram:u1", "msg") == 0


def test_access_hooks_deny_hides_internal_state():
    """Внешний текст отказа не содержит request_id и состояния резерва."""
    from prokop.gateway.hooks import TurnContext as HookContext

    class Denied:
        allowed = False
        request_id = "req-secret-123"
        refusal = None
        deny_text = "Резерв req-secret-123 уже закрыт (released)."
        warnings: list[str] = []

    class FakeQuota:
        def plan_for(self, user_key: str) -> str:
            return "free"

        def reserve(self, *args, **kwargs):
            return Denied()

    hooks = AccessHooks(FakeQuota())
    verdict = hooks.before_turn(HookContext("s", "u", "t", "x"))

    assert verdict.allowed is False
    assert verdict.text == "Ход отклонён: доступ ограничен."
    assert "req-secret-123" not in (verdict.text or "")


def test_access_hooks_releases_reserve_when_pricing_fails(access):
    """Сбой ``pricing.cost`` возвращает резерв, а не теряет его."""
    from prokop.gateway.hooks import TurnContext as HookContext

    policy, quota, promo = access
    hooks = AccessHooks(quota, promo)
    ctx = HookContext("s", "telegram:u1", "turn-broken-price", "x")

    hooks.before_turn(ctx)
    assert quota.store.request_state(ctx.turn_id) == "open"

    class BrokenPricing:
        def cost(self, tokens_in: int, tokens_out: int) -> float:
            raise RuntimeError("тарифы недоступны")

    quota.policy = replace(policy, pricing=BrokenPricing())  # type: ignore[arg-type]
    note = hooks.after_turn(ctx, 10, 10)

    assert note is not None
    assert "Квота не учтена" in note
    assert quota.store.request_state(ctx.turn_id) == "released"


def test_build_gateway_fails_closed_without_domain(access):
    """Обвязка доступа не стартует без квот и кампании (fail-closed)."""
    _, quota, _ = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    with pytest.raises(AccessConfigError) as no_quota:
        build_gateway(run_turn)
    assert "quota" in str(no_quota.value)
    assert "promo" in str(no_quota.value)

    with pytest.raises(AccessConfigError) as no_promo:
        build_gateway(run_turn, quota=quota)
    assert "promo" in str(no_promo.value)


def test_build_gateway_installs_pro_toolset_and_responds(access):
    """Собранный обвязкой гейтвей отвечает и регистрирует набор ``pro``."""
    from prokop.tools.toolsets import DEFAULT_TOOLSETS

    _, quota, promo = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = build_gateway(
        run_turn, quota=quota, promo=promo, authorizer=SenderGate(allow_all=True)
    )
    assert "pro" in DEFAULT_TOOLSETS

    result = asyncio.run(gateway.handle(event("привет")))

    assert result.outcome is HandleOutcome.RESPONDED


def test_build_gateway_rejects_foreign_hooks(access):
    """Шов и бюджеты задаёт обвязка: подменить их снаружи нельзя."""
    _, quota, promo = access

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    with pytest.raises(AccessConfigError):
        build_gateway(run_turn, quota=quota, promo=promo, hooks=object())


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
    """Сбой сборки агента до входа в ход не оставляет «висящего» резерва."""
    _, quota, promo = access

    def boom(session: str):
        raise RuntimeError("агент не собрался")

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = gateway_for(
        run_turn, AccessHooks(quota, promo), agent_factory=boom
    )

    with pytest.raises(RuntimeError):
        asyncio.run(gateway.handle(event("привет")))

    assert quota.store.open_requests("telegram:u1") == []
    assert quota.store.hour_usage("telegram:u1", "msg") == 0
    assert quota.store.list_events("telegram:u1") == []


def test_turn_cost_is_written_to_journal(access):
    """Ход через шов пишет фактический ``cost``; бюджет кампании видит его."""
    _, quota, promo = access

    class Facts:
        final_response = "ответ"
        tokens_in = 1000
        tokens_out = 1000
        failed = False
        error = None

    async def run_turn(session: str, text: str) -> Facts:
        return Facts()

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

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
    _, quota, promo = access

    class Failed:
        final_response = None
        failed = True
        error = "таймаут провайдера"
        retryable = True
        tokens_in = 0
        tokens_out = 0

    async def run_turn(session: str, text: str) -> Failed:
        return Failed()

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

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
    _, quota, promo = access
    calls: list[str] = []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return f"ответ {len(calls)}"

    gateway = gateway_for(
        run_turn, AccessHooks(quota, promo), response_cache=ResponseCache()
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
    """Активация кода расширяет лимиты шва до pro_beta, истечение — free."""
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

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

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
    """Бюджет хода — ``cost_per_request`` плана: 5 у free, 15 у pro_beta."""
    policy, quota, promo = access
    def resolver(key: str) -> str:
        return promo.plan_for(key).plan
    quota._plan_resolver = resolver
    seen: list[float | None] = []

    async def run_turn(session: str, text: str, *, budgets=None) -> str:
        seen.append(budgets.cost_budget if budgets is not None else None)
        return "ответ"

    gateway = gateway_for(run_turn, AccessHooks(quota, promo))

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


def test_commit_failure_marks_turn_as_quota_not_counted(access, tmp_path):
    """Неудачная фиксация: лог, аудит и заметка к ходу, а не тишина."""
    from prokop.security.audit import AuditLog

    _, quota, promo = access
    audit = AuditLog(tmp_path / "audit-home", enabled=True)

    async def run_turn(session: str, text: str) -> str:
        return "ответ"

    gateway = gateway_for(run_turn, AccessHooks(quota, promo, audit=audit))

    class Lost:
        ok = False
        state = "released"
        cost_recorded = 0.0
        note = "резерв потерян"

    quota.commit_detailed = lambda *args, **kwargs: Lost()  # type: ignore[assignment]

    result = asyncio.run(gateway.handle(event("привет")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert "Квота не учтена" in result.text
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
    _, quota, promo = access
    touched: list[str] = []
    original = quota.touch

    def spy(request_id: str, *, now=None) -> bool:
        touched.append(request_id)
        return original(request_id, now=now)

    quota.touch = spy  # type: ignore[assignment]

    async def slow(session: str, text: str) -> str:
        await asyncio.sleep(0.05)
        return "ответ"

    gateway = gateway_for(
        slow, AccessHooks(quota, promo, keepalive_seconds=0.01)
    )

    result = asyncio.run(gateway.handle(event("долгий разбор")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert touched
