"""Пакет доступа (форк домена): квоты, промокоды, планы.

Код живёт рядом с ядром, но не входит в него: ядро ``prokop`` не импортирует
``prokop_access``. Точка подключения — шов ``AccessHooks`` и ``budget_factory``
гейтвея; перенос в отдельный репозиторий — позже, без изменения кода.

Состав:
- ``prokop_access.quota`` — лимиты по планам, окна, резерв/коммит/возврат;
- ``prokop_access.promo`` — коды кампании, активация, план, команды доступа;
- ``prokop_access.plans`` — таблица «план → наборы инструментов» и набор ``pro``;
- ``prokop_access.hooks`` — перевод доменных операций в нейтральный шов хода.
"""

from __future__ import annotations

from prokop_access.gateway import AccessConfigError, build_gateway
from prokop_access.hooks import AccessHooks

__all__ = ["AccessConfigError", "AccessHooks", "build_gateway"]
