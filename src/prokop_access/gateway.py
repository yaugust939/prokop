"""Сборка гейтвея с доменом доступа — fail-closed.

Ядро (``prokop.gateway``) поднимается и без квот: это его контракт, домен
подключается снаружи. Обвязка доступа, наоборот, без ``QuotaGuard`` и
``PromoService`` работать не умеет — лимиты и предохранитель кампании молча
стали бы fail-open. Поэтому ``build_gateway`` падает, если обвязка собрана
не полностью, и сам подключает шов, бюджеты и набор ``pro``.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

from prokop.gateway.engine import Gateway
from prokop_access.hooks import DEFAULT_KEEPALIVE_SECONDS, AccessHooks
from prokop_access.plans import install_pro_toolset
from prokop_access.promo.service import PromoService
from prokop_access.quota.check import QuotaGuard


class AccessConfigError(RuntimeError):
    """Обвязка доступа собрана без обязательных частей (квоты/кампания)."""


def build_gateway(
    run_turn: Callable[[str, str], Awaitable[str]],
    *,
    quota: Optional[QuotaGuard] = None,
    promo: Optional[PromoService] = None,
    audit: Optional[object] = None,
    cost_estimate: Optional[float] = None,
    keepalive_seconds: float = DEFAULT_KEEPALIVE_SECONDS,
    doc: bool = False,
    **gateway_kwargs: Any,
) -> Gateway:
    """Собрать гейтвей с квотами и кампанией; без них — отказ старта."""
    missing: list[str] = []
    if quota is None:
        missing.append("quota=QuotaGuard(...)")
    if promo is None:
        missing.append("promo=PromoService(...)")
    if missing:
        raise AccessConfigError(
            "Гейтвей без обвязки доступа: не переданы "
            + ", ".join(missing)
            + ". Домен не работает fail-open: передайте квоты и кампанию."
        )
    if "hooks" in gateway_kwargs or "budget_factory" in gateway_kwargs:
        raise AccessConfigError(
            "Шов и бюджеты задаёт обвязка доступа: hooks/budget_factory "
            "передавать нельзя."
        )

    install_pro_toolset()
    hooks = AccessHooks(
        quota,
        promo,
        audit=audit,
        cost_estimate=cost_estimate,
        keepalive_seconds=keepalive_seconds,
        doc=doc,
    )
    return Gateway(
        run_turn,
        hooks=hooks,
        budget_factory=hooks.budget_for,
        **gateway_kwargs,
    )
