"""Дерево делегирования: общий бюджет и резервирование детей.

Один ``DelegationTree`` разделяется всеми движками дерева от корня: родитель и
дети-оркестраторы видят один счётчик итераций, стоимости и порождений, поэтому
потолок дерева нельзя обойти повторным делегированием вглубь. Бюджет ребёнка
(``TreeBoundBudget``) привязан к общему счётчику: каждый вызов модели ребёнка
тратит и его собственный лимит, и бюджет всего дерева.

Резервирование ребёнка занимает один слот итераций дерева; порождение разрешено,
только если после резерва остаётся хотя бы один свободный слот — ребёнку нужен
минимум один вызов модели. ``clock`` инжектируется для детерминированных тестов.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Optional

from prokop.subagents.budget import IterationBudget
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import TreeBudget
from prokop.subagents.roles import RoleError

#: Текст отказа при исчерпании бюджета дерева.
TREE_EXHAUSTED_MESSAGE = "бюджет дерева исчерпан"


class TreeExhaustedError(RoleError):
    """Бюджет дерева исчерпан: порождение отклонено."""

    def __init__(self, message: str = TREE_EXHAUSTED_MESSAGE) -> None:
        super().__init__(message)


@dataclass(frozen=True)
class TreeLimits:
    """Лимиты всего дерева порождений; ``None`` — без ограничения."""

    #: Потолок итераций (вызовов модели) всего дерева.
    iterations: Optional[int] = None
    #: Потолок настенных секунд работы дерева.
    wall_seconds: Optional[float] = None
    #: Потолок стоимости в единицах вызывающего.
    cost: Optional[float] = None
    #: Потолок одновременных/всего порождений дерева.
    max_children: Optional[int] = None

    @classmethod
    def from_config(cls, config: Optional[SubagentsConfig] = None) -> "TreeLimits":
        """Взять лимиты из секции ``subagents`` (``tree_*``)."""
        cfg = config or SubagentsConfig()
        return cls(
            iterations=cfg.tree_iteration_budget,
            wall_seconds=cfg.tree_wall_seconds,
            cost=cfg.tree_cost_budget,
            max_children=cfg.tree_max_children,
        )


class TreeBoundBudget(IterationBudget):
    """Бюджет ребёнка, привязанный к общему счётчику дерева.

    Собственный лимит ребёнка и бюджет дерева проверяются вместе: вызов
    разрешён, только если не исчерпан ни один из них; каждый учтённый вызов
    пополняет счётчик дерева.
    """

    def __init__(self, limit: Optional[int], tree: "DelegationTree") -> None:
        super().__init__(limit)
        self._tree = tree

    @property
    def tree(self) -> "DelegationTree":
        """Дерево, к счётчику которого привязан бюджет."""
        return self._tree

    def can_call_model(self) -> bool:
        """Вызов разрешён, если жив и собственный лимит, и бюджет дерева."""
        if self._tree.exhausted:
            return False
        return super().can_call_model()

    def consume_iteration(self) -> None:
        """Учесть вызов и в собственном лимите, и в общем счётчике дерева."""
        super().consume_iteration()
        self._tree.charge_iteration()


class DelegationTree(TreeBudget):
    """Бюджет дерева (``TreeBudget``) плюс резервирование детей.

    Наследует лимиты и потокобезопасные счётчики ``TreeBudget``, добавляет
    резервирование слотов под порождения, привязанные бюджеты детей, учёт
    стоимости (``charge``) и снимок состояния (``snapshot``).
    """

    def __init__(
        self,
        limits: Optional[Any] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        iterations: Optional[int] = None,
        wall_seconds: Optional[float] = None,
        cost: Optional[float] = None,
        max_children: Optional[int] = None,
        iteration_budget: Optional[int] = None,
        cost_budget: Optional[float] = None,
    ) -> None:
        resolved = self._resolve_limits(
            limits,
            iterations=iterations if iterations is not None else iteration_budget,
            wall_seconds=wall_seconds,
            cost=cost if cost is not None else cost_budget,
            max_children=max_children,
        )
        super().__init__(
            max_children=resolved.max_children,
            iteration_budget=resolved.iterations,
            wall_seconds=resolved.wall_seconds,
            cost_budget=resolved.cost,
            started_at=clock(),
        )
        self._limits = resolved
        self._clock = clock

    @staticmethod
    def _resolve_limits(limits: Any, **overrides: Any) -> TreeLimits:
        """Привести вход (None/TreeLimits/SubagentsConfig/dict) к лимитам."""
        if limits is None:
            base = TreeLimits()
        elif isinstance(limits, TreeLimits):
            base = limits
        elif isinstance(limits, SubagentsConfig):
            base = TreeLimits.from_config(limits)
        elif isinstance(limits, dict):
            known = {f for f in TreeLimits.__dataclass_fields__}
            base = TreeLimits(**{k: v for k, v in limits.items() if k in known})
        else:
            base = TreeLimits.from_config(limits)
        values = {
            "iterations": base.iterations,
            "wall_seconds": base.wall_seconds,
            "cost": base.cost,
            "max_children": base.max_children,
        }
        for key, value in overrides.items():
            if value is not None:
                values[key] = value
        return TreeLimits(**values)

    # --- совместимость с TreeBudget -------------------------------------------

    @classmethod
    def from_config(
        cls,
        config: Optional[SubagentsConfig] = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> "DelegationTree":
        """Дерево с лимитами из секции ``subagents`` (``tree_*``)."""
        return cls(TreeLimits.from_config(config), clock=clock)

    @property
    def limits(self) -> TreeLimits:
        """Лимиты дерева в виде неизменяемого среза."""
        return self._limits

    def elapsed_seconds(self) -> float:
        """Сколько секунд прошло с начала работы дерева (по инжектированным часам)."""
        return max(0.0, self._clock() - self.started_at)

    # --- резервирование детей -------------------------------------------------

    def _can_reserve_locked(self, count: int) -> bool:
        if self._exhausted_locked():
            return False
        if (
            self.max_children is not None
            and self.children_spawned + count > self.max_children
        ):
            return False
        if self.iteration_budget is not None:
            # Слот ребёнка + минимум один свободный вызов модели для него.
            if self.iterations_used + self.children_spawned + count >= self.iteration_budget:
                return False
        return True

    def reserve_child(self, child_limit: Optional[int] = None) -> Optional[TreeBoundBudget]:
        """Зарезервировать одного ребёнка под общим счётчиком дерева.

        Возвращает бюджет ребёнка, привязанный к дереву, либо ``None``, если
        бюджет дерева или потолок порождений исчерпан.
        """
        with self._lock:
            if not self._can_reserve_locked(1):
                return None
            self.children_spawned += 1
            limit = child_limit
            if limit is None and self.iteration_budget is not None:
                limit = max(
                    0,
                    self.iteration_budget
                    - self.iterations_used
                    - self.children_spawned,
                )
            return TreeBoundBudget(limit, self)

    def reserve_children(self, count: int) -> bool:
        """Атомарно зарезервировать ``count`` слотов; ``False`` — не хватает бюджета."""
        try:
            amount = max(0, int(count))
        except (TypeError, ValueError):
            return False
        with self._lock:
            if not self._can_reserve_locked(amount):
                return False
            self.children_spawned += amount
            return True

    # --- расход ---------------------------------------------------------------

    def charge(self, cost: float) -> None:
        """Учесть стоимость шага в бюджете дерева."""
        self.consume(0, cost=cost)

    def charge_iteration(self) -> None:
        """Учесть один вызов модели в общем счётчике дерева."""
        with self._lock:
            self.iterations_used += 1

    # --- состояние ------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """Снимок бюджета дерева для отчёта и диагностики."""
        with self._lock:
            return {
                "iterations_used": self.iterations_used,
                "iterations_limit": self.iteration_budget,
                "children_spawned": self.children_spawned,
                "max_children": self.max_children,
                "cost_used": self.cost_used,
                "cost_limit": self.cost_budget,
                "wall_seconds": self.wall_seconds,
                "elapsed_seconds": self.elapsed_seconds(),
                "exhausted": self._exhausted_locked(),
            }
