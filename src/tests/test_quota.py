"""Приёмка квот: 9 сценариев из ``04_КВОТЫ.md`` §8."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from prokop_access.promo.service import PromoService
from prokop_access.promo.store import PromoStore
from prokop_access.quota.check import QuotaGuard
from prokop_access.quota.policy import load_policy
from prokop_access.quota.store import QuotaStore

MSK = timezone(timedelta(hours=3))


def msk(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=MSK)


@pytest.fixture()
def policy():
    return load_policy()


@pytest.fixture()
def stores(tmp_path, policy):
    quota = QuotaStore(tmp_path, tz_name=policy.timezone)
    promo = PromoStore(tmp_path)
    yield quota, promo
    quota.close()
    promo.close()


@pytest.fixture()
def guard(policy, stores):
    quota, _ = stores
    return QuotaGuard(policy, quota)


def _commit(guard: QuotaGuard, decision, now: datetime) -> None:
    assert decision.allowed, decision.deny_text
    assert guard.commit(decision.request_id, now=now)


# 1. Free: 5-е сообщение за час → отказ с точным временем сброса.
def test_free_fifth_message_per_hour_is_refused(guard):
    now = msk(2026, 12, 2, 14, 3)
    for _ in range(4):
        _commit(guard, guard.reserve("telegram:1", now=now), now)

    denied = guard.reserve("telegram:1", now=now)

    assert not denied.allowed
    text = denied.deny_text
    assert "Лимит часа: 4 из 4" in text
    assert "Свободно с 15:03" in text
    assert "через 60 минут" in text
    assert "Осталось: 8 из 12 на сегодня" in text


# 2. Free: 13-е за сутки → отказ до 00:00 МСК.
def test_free_thirteenth_message_per_day_is_refused(guard):
    for hour in (0, 1, 2):
        now = msk(2026, 12, 2, hour, 5)
        for _ in range(4):
            _commit(guard, guard.reserve("telegram:2", now=now), now)

    denied = guard.reserve("telegram:2", now=msk(2026, 12, 2, 3, 5))

    assert not denied.allowed
    text = denied.deny_text
    assert "Лимит на сегодня: 12 из 12" in text
    assert "Свободно с 00:00 3 декабря" in text


# 3. Free: 56-е за неделю → отказ до понедельника.
def test_free_fifty_sixth_message_per_week_is_refused(guard, stores):
    quota, _ = stores
    user = "telegram:3"
    days = [msk(2026, 11, 30), msk(2026, 12, 1), msk(2026, 12, 2),
            msk(2026, 12, 3), msk(2026, 12, 4)]
    for day in days:
        for hour in range(9, 20):
            quota.record_event(user, "msg", 1, ts=day.replace(hour=hour))

    denied = guard.reserve(user, now=msk(2026, 12, 5, 10, 0))

    assert not denied.allowed
    text = denied.deny_text
    assert "Лимит на неделю: 55 из 55" in text
    assert "понедельника, 7 декабря" in text


# 4. Free: 201-е за месяц → отказ, предложение Pro.
def test_free_201st_message_per_month_is_refused(guard, stores):
    quota, _ = stores
    user = "telegram:4"
    for day in range(1, 21):
        for hour in range(9, 19):
            quota.record_event(user, "msg", 1, ts=msk(2026, 12, day, hour))

    denied = guard.reserve(user, now=msk(2026, 12, 21, 10, 0))

    assert not denied.allowed
    text = denied.deny_text
    assert "Лимит на месяц: 200 из 200" in text
    assert "в Pro" in text


# 5. Free: второй разбор договора в месяц → отказ с оффером (первый прошёл).
def test_free_second_heavy_operation_is_refused(guard):
    first_moment = msk(2026, 12, 1, 10, 0)   # понедельник, неделя 1
    second_moment = msk(2026, 12, 8, 10, 0)  # понедельник, неделя 2
    first = guard.reserve("telegram:5", heavy=True, now=first_moment)
    _commit(guard, first, first_moment)

    denied = guard.reserve("telegram:5", heavy=True, now=second_moment)

    assert not denied.allowed
    text = denied.deny_text
    assert "Лимит на месяц: 1 из 1" in text
    assert "тяжёлые операции" in text
    assert "разбор" in text and "Pro" in text


# 6. Падение модели/таймаут → msg и cost возвращены, в журнале reversed=1.
def test_release_returns_msg_and_cost(guard, stores):
    quota, _ = stores
    now = msk(2026, 12, 2, 12, 0)
    decision = guard.reserve("telegram:6", cost_estimate=10.0, now=now)
    assert decision.allowed

    assert guard.release(decision.request_id) is True

    events = quota.list_events("telegram:6")
    assert {event["resource"] for event in events} == {"msg", "cost"}
    assert all(event["reversed"] == 1 for event in events)
    assert quota.hour_usage("telegram:6", "msg", now=now) == 0
    assert quota.campaign_spend() == 0
    # Коммит после возврата ничего не списывает.
    assert guard.commit(decision.request_id, cost=10.0, now=now) is False


# 7. Два параллельных запроса на последнем сообщении часа.
def test_parallel_requests_last_message_of_hour(guard, stores):
    quota, _ = stores
    now = msk(2026, 12, 2, 13, 0)
    for _ in range(3):
        _commit(guard, guard.reserve("telegram:7", now=now), now)

    first = guard.reserve("telegram:7", now=now)   # последнее сообщение часа
    second = guard.reserve("telegram:7", now=now)  # видит резерв первого

    assert first.allowed
    assert not second.allowed
    assert quota.open_requests("telegram:7")[0]["request_id"] == first.request_id
    assert guard.commit(first.request_id, now=now) is True


# 8. Окончание промо → план free, данные дела доступны 90 дней.
def test_promo_expiry_downgrades_to_free(policy, stores):
    quota, promo_store = stores
    service = PromoService(promo_store, quota_store=quota, policy=policy)
    now = msk(2026, 12, 2, 12, 0)
    code = service.issue("ART", 1, batch="party-2-art", now=now)[0]
    assert service.activate(code, "telegram", "u8", now=now).ok

    active = service.plan_for("telegram:u8", now=now)
    assert active.plan == "pro_beta"

    expired = service.plan_for("telegram:u8", now=now + timedelta(days=181))
    assert expired.plan == "free"
    assert expired.expired is True
    assert expired.data_until == expired.pro_until + timedelta(days=90)


# 9. campaign_spend 45 000 ₽ → новые активации блокируются, действующие работают.
def test_campaign_stop_list_blocks_new_activations(policy, stores):
    quota, promo_store = stores
    service = PromoService(promo_store, quota_store=quota, policy=policy)
    now = msk(2026, 12, 2, 12, 0)
    first_code, second_code = service.issue(
        "OWN", 2, batch="party-1-own", now=now
    )
    assert service.activate(first_code, "telegram", "u9a", now=now).ok

    quota.record_event("telegram:seed", "cost", 45000.0, ts=now, plan="pro_beta")

    status = service.campaign_status(now=now)
    assert status.level == "stop"
    assert status.activations_blocked
    blocked = service.activate(second_code, "telegram", "u9b", now=now)
    assert not blocked.ok
    assert blocked.reason == "campaign_stopped"
    assert service.plan_for("telegram:u9a", now=now).plan == "pro_beta"

    # 50 000 ₽ → все pro_beta переводятся на free до конца периода.
    quota.record_event("telegram:seed", "cost", 5000.0, ts=now, plan="pro_beta")
    frozen = service.plan_for("telegram:u9a", now=now)
    assert frozen.plan == "free"
    assert frozen.frozen is True


def test_activation_rechecks_campaign_before_commit(
    policy, stores, monkeypatch
):
    """Бюджет пересёк порог между проверками → активация отклонена, код цел.

    ``campaign_status`` читается из ``quota.db``, активация пишется в
    ``promo.db``; повторная проверка внутри ``BEGIN IMMEDIATE`` закрывает
    окно TOCTOU между первой проверкой и записью.
    """
    quota, promo_store = stores
    service = PromoService(promo_store, quota_store=quota, policy=policy)
    now = msk(2026, 12, 2, 12, 0)
    code = service.issue("OWN", 1, batch="party-race", now=now)[0]

    calls = {"n": 0}
    real_spend = quota.campaign_spend

    def crossing(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            # До транзакции бюджет в норме.
            return real_spend(*args, **kwargs)
        # Перед записью порог остановки уже достигнут.
        return policy.campaign.stop_activations

    monkeypatch.setattr(quota, "campaign_spend", crossing)

    result = service.activate(code, "telegram", "u10", now=now)

    assert calls["n"] >= 2
    assert not result.ok
    assert result.reason == "campaign_stopped"
    assert int(promo_store.get_code(code)["used"] or 0) == 0
    assert promo_store.has_redemption("telegram:u10") is False


def test_concurrent_activations_are_serialized(policy, stores):
    """Две активации одновременно не пересекаются: предохранитель под RLock."""
    quota, promo_store = stores
    service = PromoService(promo_store, quota_store=quota, policy=policy)
    now = msk(2026, 12, 2, 12, 0)
    codes = service.issue("OWN", 2, batch="party-serial", now=now)

    active = {"now": 0, "max": 0}
    real_status = service.campaign_status

    def slow_status(*, now=None):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        time.sleep(0.02)
        try:
            return real_status(now=now)
        finally:
            active["now"] -= 1

    service.campaign_status = slow_status  # type: ignore[method-assign]

    results: list = []
    errors: list = []

    def worker(code: str, user_id: str) -> None:
        try:
            results.append(service.activate(code, "telegram", user_id, now=now))
        except BaseException as exc:  # noqa: BLE001 — падение потока видно в тесте
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(code, f"serial-{index}"))
        for index, code in enumerate(codes)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert active["max"] == 1  # активации шли строго по одной
    assert all(result.ok for result in results)


# --- документы: отдельный ресурс, а не сообщения -------------------------


def test_free_document_uploads_charge_doc_and_hit_month_limit(guard, stores):
    """11-я загрузка в месяце (Free) отказывается именно по ``doc``.

    Документ списывает ``doc`` (10/20/150 в месяц), а не ``msg``: 10 загрузок
    проходят, одиннадцатая получает отказ по месячному лимиту документов, и
    сообщения при этом не сожжены.
    """
    quota, _ = stores
    user = "telegram:doc"
    # Дни подобраны под недельный лимит 3 и дневной 1 у Free: 3+3+3+1 = 10.
    days = [(12, 1), (12, 2), (12, 3), (12, 7), (12, 8), (12, 9),
            (12, 14), (12, 15), (12, 16), (12, 21)]
    for month, day in days:
        moment = msk(2026, month, day, 10, 0)
        decision = guard.reserve(user, doc=True, now=moment)
        assert decision.allowed, decision.deny_text
        assert guard.commit(decision.request_id, now=moment) is True

    denied = guard.reserve(user, doc=True, now=msk(2026, 12, 22, 10, 0))

    assert not denied.allowed
    assert denied.refusal is not None
    assert denied.refusal.resource == "doc"
    assert denied.refusal.window == "month"
    assert "Лимит на месяц: 10 из 10" in denied.deny_text

    events = quota.list_events(user, limit=100)
    doc_events = [event for event in events if event["resource"] == "doc"]
    msg_events = [event for event in events if event["resource"] == "msg"]
    assert len(doc_events) == 10
    assert msg_events == []
    assert quota.window_usage(
        user, "msg", "month", msk(2026, 12, 1)
    ) == 0


def test_document_upload_respects_hour_window(guard):
    """Второй документ за час на Free — отказ по часовому окну ``doc``."""
    user = "telegram:doc-hour"
    moment = msk(2026, 12, 2, 10, 0)

    first = guard.reserve(user, doc=True, now=moment)
    assert first.allowed
    assert guard.commit(first.request_id, now=moment)

    denied = guard.reserve(user, doc=True, now=moment + timedelta(minutes=5))
    assert not denied.allowed
    assert denied.refusal.resource == "doc"
    assert denied.refusal.window == "hour"


# --- месячный потолок ``cost`` по планам --------------------------------


@pytest.mark.parametrize(
    "plan_name, ceiling",
    [("free", 100.0), ("pro_beta", 135.0), ("pro", 1500.0)],
)
def test_month_cost_ceiling_per_plan(guard, stores, plan_name, ceiling):
    quota, _ = stores
    user = f"telegram:cost-{plan_name}"
    moment = msk(2026, 12, 2, 10, 0)
    quota.record_event(user, "cost", ceiling - 1, ts=moment, plan=plan_name)

    allowed = guard.reserve(user, plan=plan_name, cost_estimate=1.0, now=moment)
    assert allowed.allowed, allowed.deny_text
    assert guard.commit(allowed.request_id, now=moment)

    denied = guard.reserve(user, plan=plan_name, cost_estimate=1.0, now=moment)

    assert not denied.allowed
    assert denied.refusal.resource == "cost"
    assert denied.refusal.window == "month"
    assert f"Лимит месяца: {ceiling:g} из {ceiling:g} ₽" in denied.deny_text


# --- граница часа -------------------------------------------------------


def test_hour_window_boundary_is_exactly_3600_seconds(guard, stores):
    """Событие ровно на границе часа уже не занимает окно."""
    quota, _ = stores
    user = "telegram:hour"
    start = msk(2026, 12, 2, 13, 0)
    for _ in range(4):
        quota.record_event(user, "msg", 1, ts=start)

    on_boundary = start + timedelta(seconds=3600)
    assert quota.hour_usage(user, "msg", now=on_boundary) == 0
    assert guard.reserve(user, now=on_boundary).allowed

    just_before = start + timedelta(seconds=3599)
    denied = guard.reserve(user, now=just_before)
    assert not denied.allowed
    assert denied.refusal.window == "hour"


# --- бюджет кампании считается только по ``pro_beta`` -------------------


def test_campaign_spend_counts_only_pro_beta(policy, stores):
    quota, promo_store = stores
    service = PromoService(promo_store, quota_store=quota, policy=policy)
    now = msk(2026, 12, 2, 12, 0)
    code = service.issue("ART", 1, batch="party-3-art", now=now)[0]
    quota.record_event("telegram:free-heavy", "cost", 40000.0, ts=now, plan="free")
    quota.record_event("telegram:beta", "cost", 1000.0, ts=now, plan="pro_beta")

    assert quota.campaign_spend() == 41000.0
    assert quota.campaign_spend(plan="pro_beta") == 1000.0

    status = service.campaign_status(now=now)
    assert status.spend == 1000.0
    assert status.level == "ok"
    assert not status.activations_blocked
    assert service.activate(code, "telegram", "u10", now=now).ok


# --- реапер зависших резервов -------------------------------------------


def test_stale_reserve_is_released_by_reaper(guard, stores):
    quota, _ = stores
    user = "telegram:stale"
    started = msk(2026, 12, 2, 10, 0)
    leaked = guard.reserve(user, now=started)
    assert leaked.allowed
    # Процесс упал между reserve и commit/release — резерв остался открытым.

    later = started + timedelta(minutes=16)
    fresh = guard.reserve(user, now=later)

    assert fresh.allowed
    assert quota.request_state(leaked.request_id) == "released"
    assert quota.hour_usage(user, "msg", now=later) == 1
    assert [item["request_id"] for item in quota.open_requests(user)] == [
        fresh.request_id
    ]
    events = {event["request_id"]: event["reversed"] for event in quota.list_events(user)}
    assert events[leaked.request_id] == 1


def test_live_reserve_is_not_reaped(guard, stores):
    quota, _ = stores
    user = "telegram:live"
    started = msk(2026, 12, 2, 10, 0)
    first = guard.reserve(user, now=started)

    second = guard.reserve(user, now=started + timedelta(minutes=14))

    assert second.allowed
    assert quota.request_state(first.request_id) == "open"


# --- настоящая параллельность -------------------------------------------


def test_parallel_threads_cannot_take_last_message(guard, stores):
    """Два потока резервируют последнее сообщение часа — проходит один."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    quota, _ = stores
    user = "telegram:threads"
    now = msk(2026, 12, 2, 13, 0)
    for _ in range(3):
        decision = guard.reserve(user, now=now)
        assert decision.allowed
        guard.commit(decision.request_id, now=now)

    barrier = threading.Barrier(2)

    def attempt() -> bool:
        barrier.wait()
        return guard.reserve(user, now=now).allowed

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))

    assert sorted(results) == [False, True]
    assert quota.hour_usage(user, "msg", now=now) == 4


# --- B1: долгий живой ход, чужой резерв и фиксация факта -----------------


def test_reaper_does_not_touch_foreign_reserve(guard, stores):
    """Реапер — только по своим: чужой долгий ход не теряет резерв."""
    quota, _ = stores
    long_user, other_user = "telegram:long", "telegram:other"
    started = msk(2026, 12, 2, 10, 0)
    live = guard.reserve(long_user, cost_estimate=12.0, now=started)
    assert live.allowed

    # Сосед начинает свой запрос через 20 минут — больше порога реапа.
    later = started + timedelta(minutes=20)
    assert guard.reserve(other_user, cost_estimate=0.0, now=later).allowed

    assert quota.request_state(live.request_id) == "open"
    # Долгий ход доработал и фиксирует факт: cost записан, msg — один раз.
    assert guard.commit(live.request_id, cost=12.0, now=later) is True
    assert quota.hour_usage(long_user, "msg", now=later) == 1
    msg_events = [
        event for event in quota.list_events(long_user) if event["resource"] == "msg"
    ]
    assert len(msg_events) == 1
    assert quota.campaign_spend() == pytest.approx(12.0)


def test_commit_after_reap_records_cost_without_second_message(guard, stores):
    """Возвращённый реапером резерв: cost пишется отдельно, msg не дважды."""
    quota, _ = stores
    user = "telegram:reaped"
    started = msk(2026, 12, 2, 10, 0)
    stale = guard.reserve(user, cost_estimate=12.0, now=started)

    later = started + timedelta(minutes=20)
    assert guard.reserve(user, cost_estimate=0.0, now=later).allowed
    assert quota.request_state(stale.request_id) == "released"

    result = guard.commit_detailed(stale.request_id, cost=12.0, now=later)

    assert result.ok is True
    assert result.state == "released"
    assert "реапер" in result.note
    cost_events = [
        event
        for event in quota.list_events(user)
        if event["resource"] == "cost" and event["reversed"] == 0
    ]
    assert sum(event["amount"] for event in cost_events) == pytest.approx(12.0)
    assert quota.campaign_spend() == pytest.approx(12.0)
    # Сообщение старого хода возвращено, нового — одно: двойного списания нет.
    assert quota.hour_usage(user, "msg", now=later) == 1


def test_explicit_release_is_not_committed(guard, stores):
    """Явный возврат после сбоя — ``commit`` не пишет ``cost`` и говорит об этом."""
    quota, _ = stores
    user = "telegram:released"
    started = msk(2026, 12, 2, 10, 0)
    decision = guard.reserve(user, cost_estimate=12.0, now=started)
    assert guard.release(decision.request_id) is True

    result = guard.commit_detailed(decision.request_id, cost=12.0, now=started)

    assert result.ok is False
    assert result.state == "released"
    assert quota.campaign_spend() == 0


def test_reserve_with_released_request_id_is_refused(guard, stores):
    """Fail-closed: по закрытому ``release`` резерву разрешение не выдаётся."""
    quota, _ = stores
    user = "telegram:dead-id"
    started = msk(2026, 12, 2, 10, 0)
    decision = guard.reserve(user, cost_estimate=5.0, now=started)
    assert decision.allowed
    assert guard.release(decision.request_id) is True

    again = guard.reserve(
        user, request_id=decision.request_id, cost_estimate=5.0, now=started
    )

    assert not again.allowed
    assert "уже закрыт" in again.deny_text
    assert quota.request_state(decision.request_id) == "released"
    assert quota.open_requests(user) == []
    # Списание по мёртвому резерву не проходит.
    assert guard.commit(decision.request_id, cost=5.0, now=started) is False


def test_reserve_with_reaped_request_id_is_refused(guard, stores):
    """Fail-closed: по возвращённому реапером резерву разрешение не выдаётся."""
    quota, _ = stores
    user = "telegram:reaped-id"
    started = msk(2026, 12, 2, 10, 0)
    stale = guard.reserve(user, cost_estimate=0.0, now=started)
    later = started + timedelta(minutes=20)
    assert guard.reserve(user, cost_estimate=0.0, now=later).allowed
    assert quota.request_state(stale.request_id) == "released"

    again = guard.reserve(
        user, request_id=stale.request_id, cost_estimate=0.0, now=later
    )

    assert not again.allowed
    assert "уже закрыт" in again.deny_text


def test_reserve_with_foreign_user_key_is_refused(guard, stores):
    """Чужой ``request_id`` не даёт разрешения на списание чужого резерва."""
    now = msk(2026, 12, 2, 10, 0)
    owner = guard.reserve("telegram:owner", cost_estimate=0.0, now=now)
    assert owner.allowed

    foreign = guard.reserve(
        "telegram:intruder", request_id=owner.request_id, cost_estimate=0.0, now=now
    )

    assert not foreign.allowed
    assert "другому пользователю" in foreign.deny_text
    # Резерв владельца не тронут и коммитится как обычно.
    assert guard.commit(owner.request_id, now=now) is True


def test_touch_extends_live_reserve(guard, stores):
    """Heartbeat продлевает резерв: возраст считается от ``touch``."""
    quota, _ = stores
    user = "telegram:touch"
    started = msk(2026, 12, 2, 10, 0)
    live = guard.reserve(user, cost_estimate=0.0, now=started)
    assert guard.touch(live.request_id, now=started + timedelta(minutes=10))

    # 16 минут от создания, но 6 — от heartbeat: резерв жив.
    guard.reserve(user, cost_estimate=0.0, now=started + timedelta(minutes=16))
    assert quota.request_state(live.request_id) == "open"

    # Через 15 минут после heartbeat обычный порог истёк — резерв возвращён.
    guard.reserve(user, cost_estimate=0.0, now=started + timedelta(minutes=26))
    assert quota.request_state(live.request_id) == "released"


def test_heavy_reserve_has_longer_stale_threshold(guard, stores):
    """У глубокого разбора порог реапа больше: 60 минут против 15."""
    quota, _ = stores
    user = "telegram:heavy-live"
    started = msk(2026, 12, 2, 10, 0)
    heavy = guard.reserve(user, heavy=True, cost_estimate=0.0, now=started)
    assert heavy.allowed

    guard.reserve(user, cost_estimate=0.0, now=started + timedelta(minutes=20))
    assert quota.request_state(heavy.request_id) == "open"

    guard.reserve(user, cost_estimate=0.0, now=started + timedelta(minutes=61))
    assert quota.request_state(heavy.request_id) == "released"


# --- B1/5: резерв месячного ``cost`` и время коммита --------------------


def test_default_cost_reserve_is_request_ceiling(guard, stores):
    """Без явной оценки резервируется ``cost.per_request`` плана."""
    quota, _ = stores
    now = msk(2026, 12, 2, 10, 0)
    fresh = guard.reserve("telegram:cost-default", now=now)
    assert fresh.allowed
    assert fresh.cost_reserved == pytest.approx(5.0)  # free: потолок запроса

    user = "telegram:cost-edge"
    quota.record_event(user, "cost", 96.0, ts=now, plan="free")
    denied = guard.reserve(user, now=now)
    assert not denied.allowed
    assert denied.refusal.resource == "cost"

    # Явный ноль — ход без денежного резерва (платим по факту).
    assert guard.reserve(user, cost_estimate=0.0, now=now).allowed


def test_commit_records_cost_at_given_moment(guard, stores):
    """``commit(now=...)`` задаёт время события: граница месяца детерминирована."""
    quota, _ = stores
    user = "telegram:cost-moment"
    december = msk(2026, 12, 31, 23, 55)
    january = msk(2027, 1, 1, 0, 5)
    decision = guard.reserve(user, cost_estimate=0.0, now=december)

    assert guard.commit(decision.request_id, cost=7.0, now=january) is True

    assert quota.window_usage(
        user, "cost", "month", msk(2027, 1, 1)
    ) == pytest.approx(7.0)
    assert quota.window_usage(
        user, "cost", "month", msk(2026, 12, 1)
    ) == 0
