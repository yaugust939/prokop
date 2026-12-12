"""Планы доступа и права Pro-класса.

Ядро не знает планов: набор ``pro`` и таблица «план → наборы» живут здесь.
Функции работают с собственной таблицей (ядро + ``pro``), не мутируя ядро;
``install_pro_toolset()`` регистрирует набор в таблице наборов ядра, если
вызывающему нужен он именно там.
"""

from __future__ import annotations

from typing import Optional

from prokop.tools.toolsets import DEFAULT_TOOLSETS, Toolset

#: Набор Pro-класса: тяжёлые операции (`heavy`) и полный доступ.
PRO_TOOLSET = Toolset(
    name="pro",
    description="Набор Pro-класса: тяжёлые операции и полный доступ.",
    includes=["core"],
    capabilities=("heavy",),
)

#: Планы Pro-класса: им доступна возможность `heavy`.
PRO_CLASS_PLANS = ("pro_beta", "pro")

#: Наборы по плану: free — только ядро, Pro-класс — набор `pro`.
PLAN_TOOLSETS: dict[str, tuple[str, ...]] = {
    "free": ("core",),
    "pro_beta": ("pro",),
    "pro": ("pro",),
}


def toolsets_for_plan(plan: str) -> list[str]:
    """Наборы инструментов плана; неизвестный план — как ``free``."""
    return list(PLAN_TOOLSETS.get(plan, ("core",)))


def _active_table(table: Optional[dict[str, Toolset]] = None) -> dict[str, Toolset]:
    """Таблица наборов: переданная или ядро с добавленным ``pro``."""
    if table is not None:
        return table
    return {**DEFAULT_TOOLSETS, "pro": PRO_TOOLSET}


def plan_capabilities(
    plan: str, *, table: Optional[dict[str, Toolset]] = None
) -> set[str]:
    """Возможности, которые дают наборы плана (например, ``heavy``)."""
    active = _active_table(table)
    result: set[str] = set()
    for name in toolsets_for_plan(plan):
        toolset = active.get(name)
        if toolset is not None:
            result.update(toolset.capabilities)
    return result


def allows_heavy(plan: str, *, table: Optional[dict[str, Toolset]] = None) -> bool:
    """Разрешены ли плану тяжёлые операции."""
    return "heavy" in plan_capabilities(plan, table=table)


def install_pro_toolset(table: Optional[dict[str, Toolset]] = None) -> None:
    """Зарегистрировать набор ``pro`` в таблице наборов (по умолчанию — ядро)."""
    (table if table is not None else DEFAULT_TOOLSETS)["pro"] = PRO_TOOLSET
