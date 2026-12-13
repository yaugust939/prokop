"""Модели данных субагентов: статус, результат, запись реестра, описание ребёнка.

Здесь же общий бюджет дерева: один экземпляр разделяется всеми детьми от корня,
поэтому счётчики защищены замком — дети исполняются параллельно в одном
событийном цикле сессии.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Optional

from prokop.subagents.config import (
    MIN_MAX_DEPTH,
    RoleProfile,
    SubagentsConfig,
    clamp_max_depth,
    role_profile,
)
from prokop.subagents.roles import Role


class SubagentStatus(str, Enum):
    """Статус субагента/делегирования."""

    RUNNING = "running"
    DONE = "done"
    #: Бюджет итераций исчерпан, есть частичная сводка.
    TRUNCATED = "truncated"
    FAILED = "failed"
    STOPPED = "stopped"


@dataclass
class SubagentResult:
    """Самодостаточный результат делегирования.

    Не требует истории родителя для интерпретации: цель, контекст, статус,
    сводка, учёт вызовов модели, имя модели и ошибка.
    """

    goal: str
    context: str = ""
    role: str = Role.LEAF.value
    status: str = SubagentStatus.DONE.value
    summary: str = ""
    api_calls: int = 0
    model: str = ""
    error: Optional[str] = None
    subagent_id: Optional[str] = None
    #: Итог верификации сводки; ``None`` — проверка не выполнялась (``off``).
    verified: Optional[bool] = None
    #: Режим, которым получен вердикт (``self``/``reviewer``); пусто — не было.
    verify_mode: str = ""
    #: Замечания проверяющего (пустой список — замечаний нет).
    verify_issues: list[str] = field(default_factory=list)
    #: Исправленная сводка от проверяющего (пусто — не предлагалась).
    verify_correction: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = {
            "goal": self.goal,
            "context": self.context,
            "role": self.role,
            "status": self.status,
            "summary": self.summary,
            "api_calls": self.api_calls,
            "model": self.model,
            "error": self.error,
            "subagent_id": self.subagent_id,
        }
        # Поля верификации появляются только когда проверка была: при ``off``
        # словарь остаётся прежним (поведение 0.7.0 не меняется).
        if self.verified is not None:
            data["verified"] = self.verified
            data["verify_mode"] = self.verify_mode
            data["verify_issues"] = list(self.verify_issues)
            data["verify_correction"] = self.verify_correction
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SubagentResult":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass
class SubagentRecord:
    """Запись активного субагента в реестре."""

    id: str
    goal: str
    role: str = Role.LEAF.value
    owner: Optional[str] = None
    status: str = SubagentStatus.RUNNING.value
    progress: str = ""

    #: Потокобезопасное состояние управления (мутируется только под замком).
    steer_texts: list[str] = field(default_factory=list, init=False, repr=False)
    stop_requested: bool = field(default=False, init=False, repr=False)

    def snapshot(self) -> dict[str, Any]:
        """Публичное представление записи (без внутреннего состояния)."""
        return {
            "id": self.id,
            "goal": self.goal,
            "role": self.role,
            "owner": self.owner,
            "status": self.status,
            "progress": self.progress,
            "stop_requested": self.stop_requested,
        }


def new_subagent_id() -> str:
    """Короткое шестнадцатеричное имя субагента."""
    return secrets.token_hex(4)


@dataclass
class TreeBudget:
    """Общий бюджет дерева порождений: лимиты и потокобезопасные счётчики.

    Один экземпляр на всё дерево от корня: лимиты ``None`` означают «без
    ограничения», исчерпание любого из них прекращает новые порождения.
    Замок берётся только на короткие операции со счётчиками.
    """

    #: Потолок порождений всего дерева; ``None`` — без отдельного потолка.
    max_children: Optional[int] = None
    #: Потолок итераций всего дерева; ``None`` — без ограничения.
    iteration_budget: Optional[int] = None
    #: Потолок времени дерева в секундах; ``None`` — без ограничения.
    wall_seconds: Optional[float] = None
    #: Потолок стоимости дерева; ``None`` — без ограничения.
    cost_budget: Optional[float] = None
    iterations_used: int = 0
    children_spawned: int = 0
    cost_used: float = 0.0
    started_at: float = field(default_factory=time.monotonic)
    _lock: Any = field(
        default_factory=threading.Lock, init=False, repr=False, compare=False
    )

    @classmethod
    def from_config(cls, config: Optional[SubagentsConfig] = None) -> "TreeBudget":
        """Собрать бюджет дерева из секции ``subagents``."""
        cfg = config or SubagentsConfig()
        return cls(
            max_children=cfg.tree_max_children,
            iteration_budget=cfg.tree_iteration_budget,
            wall_seconds=cfg.tree_wall_seconds,
            cost_budget=cfg.tree_cost_budget,
        )

    # --- состояние ------------------------------------------------------------

    def elapsed_seconds(self) -> float:
        """Сколько секунд прошло с начала работы дерева."""
        return max(0.0, time.monotonic() - self.started_at)

    def _exhausted_locked(self) -> bool:
        if (
            self.iteration_budget is not None
            and self.iterations_used >= self.iteration_budget
        ):
            return True
        if self.wall_seconds is not None and self.elapsed_seconds() >= self.wall_seconds:
            return True
        if self.cost_budget is not None and self.cost_used >= self.cost_budget:
            return True
        return False

    @property
    def exhausted(self) -> bool:
        """Исчерпан ли бюджет дерева по итерациям, времени или стоимости."""
        with self._lock:
            return self._exhausted_locked()

    # --- порождения -----------------------------------------------------------

    def can_spawn(self) -> bool:
        """Можно ли породить ещё одного ребёнка."""
        with self._lock:
            if self._exhausted_locked():
                return False
            if (
                self.max_children is not None
                and self.children_spawned >= self.max_children
            ):
                return False
            return True

    def register_child(self) -> bool:
        """Атомарно учесть порождение; ``False`` — потолок исчерпан."""
        with self._lock:
            if self._exhausted_locked():
                return False
            if (
                self.max_children is not None
                and self.children_spawned >= self.max_children
            ):
                return False
            self.children_spawned += 1
            return True

    # --- расход ---------------------------------------------------------------

    def can_consume(self, iterations: int = 1, cost: float = 0.0) -> bool:
        """Хватает ли бюджета дерева на ещё один шаг ребёнка."""
        step = max(0, int(iterations))
        charge = max(0.0, float(cost))
        with self._lock:
            if self._exhausted_locked():
                return False
            if (
                self.iteration_budget is not None
                and self.iterations_used + step > self.iteration_budget
            ):
                return False
            if (
                self.cost_budget is not None
                and self.cost_used + charge > self.cost_budget
            ):
                return False
            return True

    def consume(self, iterations: int = 1, cost: float = 0.0) -> None:
        """Учесть расход дерева."""
        step = max(0, int(iterations))
        charge = max(0.0, float(cost))
        with self._lock:
            self.iterations_used += step
            self.cost_used += charge


@dataclass(frozen=True)
class ChildSpec:
    """Самодостаточное описание порождаемого ребёнка.

    Несёт цель, контекст, роль, глубину, снимок конфигурации, общий бюджет
    дерева и выбранную модель: транспорт не читает состояние родителя.
    Глубина приводится к границам 1..5 при создании описания.
    """

    goal: str
    context: str = ""
    role: str = Role.LEAF.value
    depth: int = MIN_MAX_DEPTH
    config: Optional[SubagentsConfig] = None
    tree: Optional[TreeBudget] = None
    model: Optional[str] = None
    #: Зарезервированный движком бюджет итераций (``TreeBoundBudget``): ход
    #: ребёнка тратит его и общий счётчик дерева, а не новый счётчик.
    iteration_budget: Optional[Any] = None
    #: Режим верификации этого ребёнка; ``None`` — наследовать из секции.
    verify: Optional[str] = None
    #: Назначение ребёнка: ``work`` (обычная работа) или ``verify`` (проверка).
    purpose: str = "work"
    #: Разрешены ли ребёнку инструменты (проверяющий работает без них).
    allow_tools: bool = True

    def __post_init__(self) -> None:
        object.__setattr__(self, "depth", clamp_max_depth(self.depth))
        if self.config is None:
            object.__setattr__(self, "config", SubagentsConfig())
        if not isinstance(self.context, str):
            object.__setattr__(self, "context", str(self.context))
        if self.verify is not None:
            # Локальный импорт: verify зависит от model, а model — от config.
            from prokop.subagents.verify import normalize_verify_mode

            object.__setattr__(self, "verify", normalize_verify_mode(self.verify))
        purpose = str(self.purpose or "work").strip().lower()
        object.__setattr__(self, "purpose", purpose or "work")
        allow = self.allow_tools
        if isinstance(allow, str):
            allow = allow.strip().lower() not in {"", "0", "false", "no", "off"}
        else:
            allow = bool(allow)
        object.__setattr__(self, "allow_tools", allow)

    @property
    def profile(self) -> RoleProfile:
        """Профиль роли ребёнка (неизвестная роль — ``leaf``)."""
        return role_profile(self.role)

    def effective_model(self) -> Optional[str]:
        """Модель ребёнка: явная, иначе ``child_model``; ``None`` — наследовать."""
        if self.model:
            return self.model
        config = self.config
        return config.child_model if config is not None else None

    def with_depth(self, depth: int) -> "ChildSpec":
        """Копия описания с другой глубиной (например, для внука)."""
        return replace(self, depth=depth)

