"""Шов доступа: доменные квоты и промокоды для нейтрального гейтвея.

Ядро знает только ``before_turn``/``after_turn``/``abort_turn``/``keepalive``
(``prokop.gateway.hooks``). Здесь эти вызовы переводятся в доменные операции:
резерв при входе в ход, фиксация факта и себестоимости после хода, возврат
резерва при сбое, heartbeat живого резерва.

Подключение снаружи::

    hooks = AccessHooks(quota, promo)
    Gateway(run_turn, hooks=hooks, budget_factory=hooks.budget_for)

``quota`` должен быть собран с резолвером плана (обычно ``promo.plan_for``);
``AccessHooks`` сам передаёт план в резерв, чтобы лимиты и бюджет хода
считались по одному источнику.
"""

from __future__ import annotations

from typing import Optional

from prokop.gateway.hooks import TurnContext, TurnVerdict
from prokop.logging_setup import get_logger
from prokop.loop.budgets import Budgets
from prokop_access.promo.service import PromoService
from prokop_access.quota.check import QuotaGuard

log = get_logger("access.hooks")

#: Как часто долгий ход продлевает свой резерв (секунды).
DEFAULT_KEEPALIVE_SECONDS = 5 * 60


class AccessHooks:
    """Ограничения хода из домена доступа (квоты, план, кампания)."""

    def __init__(
        self,
        quota: QuotaGuard,
        promo: Optional[PromoService] = None,
        *,
        cost_estimate: Optional[float] = None,
        keepalive_seconds: float = DEFAULT_KEEPALIVE_SECONDS,
        audit: Optional[object] = None,
        doc: bool = False,
    ) -> None:
        self.quota = quota
        #: Сервис кампании: источник плана; ``None`` — план берётся у квоты.
        self.promo = promo
        #: Оценка себестоимости для резерва: ``None`` — потолок запроса плана.
        self.cost_estimate = (
            None if cost_estimate is None else float(cost_estimate)
        )
        #: Период heartbeat живого резерва; 0 — не продлевать.
        self.keepalive_seconds = max(0.0, float(keepalive_seconds))
        #: Ход списывает ресурс ``doc`` вместо ``msg`` (загрузка документа).
        self.doc = bool(doc)
        self._audit = audit
        #: Ходы с открытым резервом: turn_id.
        self._reserved: set[str] = set()

    # --- план и бюджет -----------------------------------------------------

    def plan_for(self, user_key: str) -> str:
        """План пользователя: из кампании, иначе — из квоты."""
        if self.promo is not None:
            try:
                return str(self.promo.plan_for(user_key).plan)
            except Exception as exc:  # noqa: BLE001 — сбой плана не открывает Pro
                log.warning(
                    "План %s не определён кампанией: %s; решает квота",
                    user_key,
                    exc,
                )
        return self.quota.plan_for(user_key)

    def budget_for(self, user_key: str) -> Optional[Budgets]:
        """Бюджет хода: потолок себестоимости запроса из лимитов плана."""
        limits = self.quota.policy.plan(self.plan_for(user_key))
        if limits.cost_per_request <= 0:
            return None
        return Budgets(cost_budget=float(limits.cost_per_request))

    # --- шов хода ----------------------------------------------------------

    def before_turn(self, ctx: TurnContext) -> TurnVerdict:
        """Зарезервировать ресурсы хода; отказ — вердикт с текстом."""
        decision = self.quota.reserve(
            ctx.user_key,
            request_id=ctx.turn_id,
            plan=self.plan_for(ctx.user_key),
            doc=self.doc,
            cost_estimate=self.cost_estimate,
        )
        if not decision.allowed:
            return TurnVerdict(allowed=False, text=decision.deny_text)
        self._reserved.add(ctx.turn_id)
        return TurnVerdict(notes=tuple(decision.warnings or ()))

    def after_turn(
        self, ctx: TurnContext, tokens_in: int, tokens_out: int
    ) -> Optional[str]:
        """Зафиксировать резерв по факту; вернуть заметку, если факт не учтён."""
        if ctx.turn_id not in self._reserved:
            return None
        self._reserved.discard(ctx.turn_id)
        cost = self.quota.policy.pricing.cost(tokens_in, tokens_out)
        try:
            result = self.quota.commit_detailed(ctx.turn_id, cost=cost)
        except Exception as exc:  # noqa: BLE001 — факт не учтён, но ход состоялся
            return self._commit_failed(ctx, cost, f"сбой фиксации: {exc}")
        ok = bool(getattr(result, "ok", False))
        note = str(getattr(result, "note", "") or "")
        if ok:
            if note:
                log.warning("Ход %s: %s", ctx.turn_id, note)
            return None
        return self._commit_failed(
            ctx, cost, note or "фиксация резерва не удалась"
        )

    def abort_turn(self, ctx: TurnContext) -> None:
        """Вернуть резерв: ход прерван исключением или сбоем."""
        if ctx.turn_id not in self._reserved:
            return
        self._reserved.discard(ctx.turn_id)
        try:
            self.quota.release(ctx.turn_id)
        except Exception as exc:  # noqa: BLE001 — возврат не должен ронять исход
            log.warning("Резерв %s не возвращён: %s", ctx.turn_id, exc)

    def keepalive(self, ctx: TurnContext) -> None:
        """Продлить живой резерв, пока ход идёт."""
        if ctx.turn_id not in self._reserved:
            return
        try:
            self.quota.touch(ctx.turn_id)
        except Exception as exc:  # noqa: BLE001 — heartbeat не роняет ход
            log.warning("Резерв %s не продлён: %s", ctx.turn_id, exc)

    # --- журнал ------------------------------------------------------------

    def _commit_failed(self, ctx: TurnContext, cost: float, reason: str) -> str:
        """Заметка о потере учёта + запись в журнал безопасности."""
        message = "Квота не учтена: " + reason
        log.error("Ход %s (%s): %s", ctx.turn_id, ctx.user_key, message)
        self._record_loss(ctx, cost, message)
        return message

    def _record_loss(self, ctx: TurnContext, cost: float, message: str) -> None:
        """Отметить потерю учёта в журнале безопасности (метрика-счётчик)."""
        try:
            audit = self._audit
            if audit is None:
                from prokop.security.audit import get_audit

                audit = get_audit()
                self._audit = audit
            audit.record_action(
                "quota.commit_failed",
                actor=ctx.user_key,
                subject=ctx.turn_id,
                details={"cost": float(cost), "reason": message},
            )
        except Exception as exc:  # noqa: BLE001 — журнал не роняет ход
            log.warning("Потеря квоты не записана в аудит: %s", exc)
