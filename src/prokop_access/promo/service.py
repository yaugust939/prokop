"""Выдача и активация промокодов, план пользователя и стоп-лист кампании.

Правила из ``03_ПРОМОКОДЫ.md``: код живёт 30 дней с выдачи, даёт
``pro_beta`` на 180 дней с активации, один код — один аккаунт, один аккаунт —
один код, партию можно отозвать. Глобальный предохранитель считает
``campaign_spend`` только по ``pro_beta`` (расходы ``free``/``pro`` бюджет
кампании не двигают): на 45 000 ₽ новые активации прекращаются, на 50 000 ₽
действующие ``pro_beta`` переводятся на ``free`` до конца периода.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from prokop.logging_setup import get_logger
from prokop_access.promo.codes import (
    CHANNELS,
    generate_code,
    is_valid_code,
    normalize_code,
)
from prokop_access.promo.store import PromoStore
from prokop_access.quota.policy import QuotaPolicy, load_policy
from prokop_access.quota.store import QuotaStore
from prokop.timeutil import utcnow

log = get_logger("promo.service")

#: План, который выдаёт промокод.
PROMO_PLAN = "pro_beta"

#: Срок действия активации, дней.
PROMO_DAYS = 180

#: Срок жизни самого кода до активации, дней.
ACTIVATION_DAYS = 30

#: Сколько данные дела доступны после окончания промо, дней.
DATA_GRACE_DAYS = 90

#: Уровни предохранителя кампании.
LEVEL_OK = "ok"
LEVEL_ALERT = "alert"
LEVEL_STOP = "stop"
LEVEL_FREEZE = "freeze"


@dataclass(frozen=True)
class CampaignStatus:
    """Состояние бюджета кампании."""

    spend: float
    budget: float
    stop_at: float
    freeze_at: float
    level: str
    alert: Optional[float] = None

    @property
    def activations_blocked(self) -> bool:
        return self.level in (LEVEL_STOP, LEVEL_FREEZE)

    @property
    def frozen(self) -> bool:
        return self.level == LEVEL_FREEZE

    def to_dict(self) -> dict[str, object]:
        return {
            "spend": self.spend,
            "budget": self.budget,
            "stop_at": self.stop_at,
            "freeze_at": self.freeze_at,
            "level": self.level,
            "alert": self.alert,
        }


@dataclass(frozen=True)
class ActivationResult:
    """Итог активации кода."""

    ok: bool
    code: str
    plan: str = "free"
    pro_until: Optional[datetime] = None
    source: Optional[str] = None
    reason: Optional[str] = None
    message: str = ""


@dataclass(frozen=True)
class PlanInfo:
    """Действующий план пользователя."""

    plan: str
    user_key: str
    source: Optional[str] = None
    pro_until: Optional[datetime] = None
    data_until: Optional[datetime] = None
    frozen: bool = False
    expired: bool = False
    days_left: int = 0

    def describe(self) -> str:
        """Короткий текст для ``/plan``."""
        if self.plan != "free":
            until = self.pro_until.strftime("%d.%m.%Y") if self.pro_until else "—"
            source = self.source or "—"
            return (
                f"План: {self.plan} до {until} "
                f"(осталось {self.days_left} дн., канал {source})."
            )
        if self.frozen and self.pro_until is not None:
            data = (
                self.data_until.strftime("%d.%m.%Y")
                if self.data_until
                else "—"
            )
            return (
                "План: free — кампания остановлена по бюджету. "
                f"Данные дела доступны до {data}."
            )
        if self.expired and self.pro_until is not None:
            data = (
                self.data_until.strftime("%d.%m.%Y")
                if self.data_until
                else "—"
            )
            return (
                f"План: free. Промокод истёк "
                f"{self.pro_until.strftime('%d.%m.%Y')}; "
                f"данные дела доступны до {data}."
            )
        return "План: free. Промокод не активирован."


class QuotaConfigError(RuntimeError):
    """Квоты не подключены там, где без них нельзя: конфигурация беты."""


class PromoService:
    """Выдача кодов, активация, план и предохранитель кампании."""

    def __init__(
        self,
        store: PromoStore,
        *,
        quota_store: Optional[QuotaStore] = None,
        policy: Optional[QuotaPolicy] = None,
        clock=None,
        audit: Optional[object] = None,
        strict: bool = True,
    ) -> None:
        self.store = store
        self.quota_store = quota_store
        self.policy = policy or load_policy()
        self._clock = clock or utcnow
        #: Журнал безопасности: ``/grant`` и отзыв партии пишутся в аудит.
        self._audit = audit
        #: Сериализация активаций: бюджет кампании живёт в другой БД
        #: (``quota.db``), поэтому потоки не должны проходить предохранитель
        #: одновременно (TOCTOU между чтением бюджета и записью активации).
        self._activation_lock = threading.RLock()
        if quota_store is None:
            message = (
                "PromoService без quota_store: бюджет кампании не считается, "
                "стоп-лист и заморозка pro_beta не работают (fail-open)."
            )
            if strict:
                raise QuotaConfigError(
                    message + " Режим беты — strict=True (по умолчанию)."
                )
            log.warning(message)

    def _audit_log(self):
        """Журнал аудита: переданный явно или активный профиль."""
        if self._audit is not None:
            return self._audit
        from prokop.security.audit import get_audit

        self._audit = get_audit()
        return self._audit

    # --- выдача ------------------------------------------------------------

    def issue(
        self,
        channel: str,
        count: int = 1,
        *,
        batch: Optional[str] = None,
        days: int = PROMO_DAYS,
        activation_days: int = ACTIVATION_DAYS,
        max_uses: int = 1,
        created_by: str = "owner",
        now: Optional[datetime] = None,
    ) -> list[str]:
        """Выдать партию кодов канала.

        Каждый код получает срок активации ``activation_days``; после
        активации действует ``days``. Имена партии по умолчанию включают дату
        и канал, чтобы отчёт не смешивал выдачи.
        """
        moment = now or self._clock()
        source = (channel or "OWN").strip().upper()
        if source not in CHANNELS:
            source = source or "OWN"
        batch_name = batch or f"party-{moment:%Y%m%d}-{source.lower()}"
        issued: list[str] = []
        with self.store.transaction():
            for _ in range(max(0, int(count))):
                for _attempt in range(20):
                    code = generate_code(source)
                    if self.store.add_code(
                        code,
                        batch=batch_name,
                        source=source.lower(),
                        plan=PROMO_PLAN,
                        days=int(days),
                        max_uses=int(max_uses),
                        activate_until=moment + timedelta(days=activation_days),
                        created_at=moment,
                        created_by=created_by,
                    ):
                        issued.append(code)
                        break
                else:  # pragma: no cover — исчерпание пространства кодов
                    raise RuntimeError("не удалось подобрать уникальный код")
        log.info("Выдано кодов: %d (партия %s, канал %s)", len(issued), batch_name, source)
        return issued

    def revoke_batch(
        self,
        batch: str,
        *,
        reason: str = "",
        now: Optional[datetime] = None,
    ) -> dict[str, int]:
        """Отозвать партию: коды перестают активироваться, активации гаснут."""
        result = self.store.revoke_batch(batch, reason=reason, at=now or self._clock())
        log.info(
            "Отозвана партия %s: кодов %d, активаций %d",
            batch,
            result.get("codes", 0),
            result.get("redemptions", 0),
        )
        self._audit_log().record_action(
            "promo.revoke_batch",
            actor="owner",
            subject=batch,
            details=dict(result, reason=reason),
        )
        return result

    # --- активация ---------------------------------------------------------

    def activate(
        self,
        raw_code: str,
        platform: str,
        user_id: str,
        *,
        now: Optional[datetime] = None,
    ) -> ActivationResult:
        """Активировать код для ``platform:user_id``.

        Активации сериализованы одним ``RLock``, а предохранитель кампании
        проверяется дважды: до записи и повторно внутри транзакции
        ``promo.db`` (``BEGIN IMMEDIATE``) непосредственно перед записью.
        Бюджет живёт в другой БД (``quota.db``), поэтому повторная проверка
        закрывает окно между «прочитали бюджет» и «записали активацию».
        """
        with self._activation_lock:
            return self._activate_locked(raw_code, platform, user_id, now=now)

    def _activate_locked(
        self,
        raw_code: str,
        platform: str,
        user_id: str,
        *,
        now: Optional[datetime] = None,
    ) -> ActivationResult:
        moment = now or self._clock()
        code = normalize_code(raw_code)
        if not is_valid_code(code):
            return ActivationResult(
                ok=False,
                code=code,
                reason="invalid_format",
                message="Код не распознан. Формат: PRK-ART-7K2Q.",
            )
        user_key = f"{platform}:{user_id}"

        # Быстрый отказ до транзакции: бюджет уже выше порога остановки.
        status = self.campaign_status(now=moment)
        if status.activations_blocked:
            return self._campaign_stopped(code, status)

        with self.store.transaction():
            row = self.store.get_code(code)
            if row is None:
                return ActivationResult(
                    ok=False, code=code, reason="not_found",
                    message="Код не найден. Проверьте написание.",
                )
            if int(row.get("revoked") or 0):
                return ActivationResult(
                    ok=False, code=code, reason="revoked",
                    message="Партия отозвана: код больше не действует.",
                )
            activate_until = _parse(row.get("activate_until"))
            if activate_until is not None and moment > activate_until:
                return ActivationResult(
                    ok=False, code=code, reason="activation_expired",
                    message="Срок активации кода истёк (30 дней с выдачи).",
                )
            if int(row.get("used") or 0) >= int(row.get("max_uses") or 1):
                return ActivationResult(
                    ok=False, code=code, reason="already_used",
                    message="Код уже активирован: один код — один аккаунт.",
                )
            # Отозванная активация тоже считается: правило «один аккаунт —
            # один код» защищает от повторной активации после отзыва партии
            # (зафиксировано в ``03_ПРОМОКОДЫ.md`` §4).
            if self.store.has_redemption(user_key):
                return ActivationResult(
                    ok=False, code=code, reason="account_used",
                    message="Этот аккаунт уже активировал код: срок не суммируется.",
                )
            # Повторная проверка внутри BEGIN IMMEDIATE непосредственно перед
            # записью: между первой проверкой и этим местом бюджет мог
            # пересечь порог остановки.
            status = self.campaign_status(now=moment)
            if status.activations_blocked:
                return self._campaign_stopped(code, status)
            if not self.store.mark_used(code):
                return ActivationResult(
                    ok=False, code=code, reason="already_used",
                    message="Код уже активирован.",
                )
            pro_until = moment + timedelta(days=int(row.get("days") or PROMO_DAYS))
            self.store.add_redemption(
                code,
                user_key,
                platform,
                redeemed_at=moment,
                pro_until=pro_until,
            )
        days_left = max(0, (pro_until - moment).days)
        return ActivationResult(
            ok=True,
            code=code,
            plan=str(row.get("plan") or PROMO_PLAN),
            pro_until=pro_until,
            source=str(row.get("source") or ""),
            message=(
                f"Код активирован: {row.get('plan') or PROMO_PLAN} до "
                f"{pro_until.strftime('%d.%m.%Y')} (осталось {days_left} дн., "
                f"канал {row.get('source') or '—'})."
            ),
        )

    @staticmethod
    def _campaign_stopped(code: str, status: CampaignStatus) -> ActivationResult:
        """Отказ по предохранителю кампании с текущими цифрами бюджета."""
        return ActivationResult(
            ok=False,
            code=code,
            reason="campaign_stopped",
            message=(
                "Новые активации приостановлены: бюджет кампании достиг "
                f"{_money(status.spend)} ₽ из {_money(status.budget)} ₽. "
                "Действующие коды продолжают работать."
            ),
        )

    # --- план ---------------------------------------------------------------

    def plan_for(self, user_key: str, *, now: Optional[datetime] = None) -> PlanInfo:
        """Действующий план: активный промокод, истечение или ``free``."""
        moment = now or self._clock()
        redemption = self.store.latest_redemption(user_key)
        if redemption is None:
            return PlanInfo(plan="free", user_key=user_key)
        pro_until = _parse(redemption.get("pro_until"))
        source = redemption.get("source")
        if pro_until is None:
            return PlanInfo(plan="free", user_key=user_key, source=source)
        data_until = pro_until + timedelta(days=DATA_GRACE_DAYS)
        status = self.campaign_status(now=moment)
        if status.frozen:
            return PlanInfo(
                plan="free",
                user_key=user_key,
                source=source,
                pro_until=pro_until,
                data_until=data_until,
                frozen=True,
            )
        if moment < pro_until:
            return PlanInfo(
                plan=str(redemption.get("code_plan") or PROMO_PLAN),
                user_key=user_key,
                source=source,
                pro_until=pro_until,
                data_until=data_until,
                days_left=max(0, (pro_until - moment).days),
            )
        return PlanInfo(
            plan="free",
            user_key=user_key,
            source=source,
            pro_until=pro_until,
            data_until=data_until,
            expired=True,
        )

    def expire_due(self, *, now: Optional[datetime] = None) -> list[str]:
        """Пользователи, у которых промо закончилось (для cron-напоминаний).

        Перевод на ``free`` уже выражен в :meth:`plan_for`; метод нужен,
        чтобы планировщик разослал уведомление. Реальная рассылка — заглушка
        на стороне ``cron/``.
        """
        moment = now or self._clock()
        return [row["user_key"] for row in self.store.due_for_expiry(moment)]

    def upcoming_expirations(
        self, *, now: Optional[datetime] = None, days: tuple[int, ...] = (30, 7)
    ) -> dict[int, list[str]]:
        """Кому напомнить об окончании промо (за 30 и 7 дней)."""
        moment = now or self._clock()
        result: dict[int, list[str]] = {day: [] for day in days}
        for row in self.store.redemptions(active_only=True):
            pro_until = _parse(row.get("pro_until"))
            if pro_until is None or pro_until <= moment:
                continue
            left = (pro_until - moment).days
            if left in result:
                result[left].append(row["user_key"])
        return result

    # --- кампания -----------------------------------------------------------

    def campaign_status(self, *, now: Optional[datetime] = None) -> CampaignStatus:
        """Текущий ``campaign_spend`` и уровень предохранителя.

        В бюджет кампании входят только расходы ``pro_beta``: траты на
        ``free``/``pro`` (и любые другие) его не сдвигают.
        """
        campaign = self.policy.campaign
        spend = (
            self.quota_store.campaign_spend(campaign.start, plan=PROMO_PLAN)
            if self.quota_store is not None
            else 0.0
        )
        if spend >= campaign.freeze:
            level = LEVEL_FREEZE
        elif spend >= campaign.stop_activations:
            level = LEVEL_STOP
        elif campaign.alert_for(spend) is not None:
            level = LEVEL_ALERT
        else:
            level = LEVEL_OK
        return CampaignStatus(
            spend=spend,
            budget=campaign.budget,
            stop_at=campaign.stop_activations,
            freeze_at=campaign.freeze,
            level=level,
            alert=campaign.alert_for(spend),
        )


def _parse(value) -> Optional[datetime]:
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _money(value: float) -> str:
    return f"{value:.0f}"
