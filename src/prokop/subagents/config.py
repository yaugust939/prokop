"""Конфигурация подсистемы субагентов.

Делегирование по умолчанию выключено: секция ``subagents`` не меняет поведение
агента, пока ``enabled`` не включён явно. Глубина вложенности ограничена
диапазоном 1..5 и проверяется дважды — при разборе конфигурации (приведение к
границам) и перед порождением ребёнка (жёсткий отказ в движке). Бюджеты задаются
раздельно для ребёнка (один субагент) и для дерева (общий лимит на все порождения
от корня); ``None`` означает «без ограничения».

Модель ребёнка по умолчанию наследуется от родителя (``child_model = None``),
память ребёнка по умолчанию собственная (``child_memory = "off"``). Верификация
сводки по умолчанию выключена (``verify = "off"``): поведение 0.7.0 не меняется.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional

#: Нижняя граница максимальной глубины вложенности.
MIN_MAX_DEPTH = 1
#: Верхняя граница максимальной глубины вложенности.
MAX_MAX_DEPTH = 5

#: Память ребёнка собственная: доступа к памяти родителя нет.
CHILD_MEMORY_OFF = "off"
#: Память ребёнка наследуется от родителя только на чтение.
CHILD_MEMORY_INHERIT = "inherit"
#: Допустимые режимы памяти ребёнка.
CHILD_MEMORY_MODES = (CHILD_MEMORY_OFF, CHILD_MEMORY_INHERIT)

#: Значения, которые считаются «истиной» при разборе строковых флагов.
_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "да", "вкл"})


def clamp_max_depth(value: Any) -> int:
    """Привести максимальную глубину к диапазону 1..5.

    Нечисловое значение трактуется как нижняя граница: конфигурация после
    разбора всегда валидна, верхняя граница не обходится через файл профиля.
    """
    try:
        depth = int(value)
    except (TypeError, ValueError):
        return MIN_MAX_DEPTH
    return max(MIN_MAX_DEPTH, min(MAX_MAX_DEPTH, depth))


def normalize_child_memory(value: Any) -> str:
    """Привести режим памяти ребёнка к ``off``/``inherit`` (мусор — ``off``)."""
    if isinstance(value, str):
        mode = value.strip().lower()
        if mode in CHILD_MEMORY_MODES:
            return mode
    return CHILD_MEMORY_OFF


def _as_bool(value: Any, default: bool = False) -> bool:
    """Разобрать флаг из bool/строки/числа."""
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in _TRUE_STRINGS
    return bool(value)


def _optional_positive_int(value: Any) -> Optional[int]:
    """Неположительное и нечисловое значение — «без ограничения»."""
    if value is None or value == "":
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _optional_positive_float(value: Any) -> Optional[float]:
    """Неположительное и нечисловое значение — «без ограничения»."""
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _int_floor(default: int, value: Any) -> int:
    """Целое не меньше 1: неположительное приводится к 1, мусор — к ``default``."""
    if value is None or value == "":
        return default
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


@dataclass(frozen=True)
class ChildBudget:
    """Срез бюджета одного ребёнка: итерации, время и стоимость."""

    iterations: Optional[int] = None
    wall_seconds: Optional[float] = None
    cost: Optional[float] = None


@dataclass(frozen=True)
class RoleProfile:
    """Профиль роли субагента: возможности и срез бюджета.

    ``delegation`` — роли доступен инструмент делегирования (фактически только
    при включённом оркестраторстве), ``children`` — роль может владеть детьми и
    расходовать общий бюджет дерева. Срез бюджета самой роли одинаков для
    обеих ролей: роль определяет право тратить бюджет на детей, а не его размер.
    """

    role: str
    delegation: bool = False
    children: bool = False
    description: str = ""

    def budget(self, config: "SubagentsConfig") -> ChildBudget:
        """Срез бюджета ребёнка по конфигурации секции ``subagents``."""
        return config.child_budget()


#: Профили ролей: лист исполняет сам, оркестратор может порождать детей.
ROLE_PROFILES: dict[str, RoleProfile] = {
    "leaf": RoleProfile(
        role="leaf",
        delegation=False,
        children=False,
        description="Исполнитель без права делегировать и порождать детей.",
    ),
    "orchestrator": RoleProfile(
        role="orchestrator",
        delegation=True,
        children=True,
        description=(
            "Получает инструмент делегирования обратно (при включённом "
            "оркестраторстве) и расходует общий бюджет дерева."
        ),
    ),
}


def role_profile(role: Any) -> RoleProfile:
    """Профиль роли по имени; неизвестная роль приводится к ``leaf``."""
    key = role.value if hasattr(role, "value") else role
    if isinstance(key, str):
        return ROLE_PROFILES.get(key.strip().lower(), ROLE_PROFILES["leaf"])
    return ROLE_PROFILES["leaf"]


@dataclass
class SubagentsConfig:
    """Конфигурация делегирования.

    Все значения по умолчанию сохраняют текущее поведение агента: делегирование
    выключено, глубина 1, бюджеты не ограничены, модель ребёнка наследуется.
    """

    #: Делегирование включено (по умолчанию выключено).
    enabled: bool = False
    #: Максимальная глубина вложенности (диапазон 1..5).
    max_depth: int = 1
    #: Разрешена ли роль «оркестратор» (повторное делегирование вниз).
    orchestration_enabled: bool = False
    #: Потолок одновременных активных детей у одного родителя.
    max_children: int = 4
    #: Модель ребёнка; ``None`` — наследовать модель родителя.
    child_model: Optional[str] = None
    #: Память ребёнка: ``off`` (собственная) или ``inherit`` (только чтение).
    child_memory: str = CHILD_MEMORY_OFF
    #: Бюджет итераций одного ребёнка; ``None`` — без ограничения.
    child_iteration_budget: Optional[int] = None
    #: Бюджет времени одного ребёнка в секундах; ``None`` — без ограничения.
    child_wall_seconds: Optional[float] = None
    #: Бюджет стоимости одного ребёнка; ``None`` — без ограничения.
    child_cost_budget: Optional[float] = None
    #: Бюджет итераций всего дерева; ``None`` — без ограничения.
    tree_iteration_budget: Optional[int] = None
    #: Бюджет времени всего дерева в секундах; ``None`` — без ограничения.
    tree_wall_seconds: Optional[float] = None
    #: Бюджет стоимости всего дерева; ``None`` — без ограничения.
    tree_cost_budget: Optional[float] = None
    #: Потолок порождений всего дерева; ``None`` — без отдельного потолка.
    tree_max_children: Optional[int] = None
    #: Предел ходов родителя на доставку одной сводки.
    delivery_max_turns: int = 3
    #: Верификация сводки: ``off`` (поведение 0.7.0), ``self`` или ``reviewer``.
    verify: str = "off"
    #: Модель проверяющего; ``None`` — модель проверяемого ребёнка/родителя.
    verify_model: Optional[str] = None

    def __post_init__(self) -> None:
        self.enabled = _as_bool(self.enabled)
        self.max_depth = clamp_max_depth(self.max_depth)
        self.orchestration_enabled = _as_bool(self.orchestration_enabled)
        self.max_children = _int_floor(4, self.max_children)
        model = self.child_model
        self.child_model = str(model) if model not in (None, "") else None
        self.child_memory = normalize_child_memory(self.child_memory)
        self.child_iteration_budget = _optional_positive_int(
            self.child_iteration_budget
        )
        self.child_wall_seconds = _optional_positive_float(self.child_wall_seconds)
        self.child_cost_budget = _optional_positive_float(self.child_cost_budget)
        self.tree_iteration_budget = _optional_positive_int(self.tree_iteration_budget)
        self.tree_wall_seconds = _optional_positive_float(self.tree_wall_seconds)
        self.tree_cost_budget = _optional_positive_float(self.tree_cost_budget)
        self.tree_max_children = _optional_positive_int(self.tree_max_children)
        self.delivery_max_turns = _int_floor(3, self.delivery_max_turns)
        # Локальный импорт: verify зависит от model, а model — от config.
        from prokop.subagents.verify import normalize_verify_mode

        self.verify = normalize_verify_mode(self.verify)
        verify_model = self.verify_model
        self.verify_model = (
            str(verify_model) if verify_model not in (None, "") else None
        )

    # --- бюджеты --------------------------------------------------------------

    def child_budget(self) -> ChildBudget:
        """Срез бюджета одного ребёнка из конфигурации."""
        return ChildBudget(
            iterations=self.child_iteration_budget,
            wall_seconds=self.child_wall_seconds,
            cost=self.child_cost_budget,
        )

    # --- сериализация ---------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Представление секции для записи в файл профиля."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Optional[dict[str, Any]]) -> "SubagentsConfig":
        """Разобрать секцию; отсутствие и мусор — значения по умолчанию.

        Неизвестные ключи игнорируются: секция новая, файл профиля может быть
        написан другой версией.
        """
        if not isinstance(data, dict):
            return cls()
        return cls(
            enabled=data.get("enabled", False),
            max_depth=data.get("max_depth", MIN_MAX_DEPTH),
            orchestration_enabled=data.get("orchestration_enabled", False),
            max_children=data.get("max_children", 4),
            child_model=data.get("child_model"),
            child_memory=data.get("child_memory", CHILD_MEMORY_OFF),
            child_iteration_budget=data.get("child_iteration_budget"),
            child_wall_seconds=data.get("child_wall_seconds"),
            child_cost_budget=data.get("child_cost_budget"),
            tree_iteration_budget=data.get("tree_iteration_budget"),
            tree_wall_seconds=data.get("tree_wall_seconds"),
            tree_cost_budget=data.get("tree_cost_budget"),
            tree_max_children=data.get("tree_max_children"),
            delivery_max_turns=data.get("delivery_max_turns", 3),
            verify=data.get("verify", "off"),
            verify_model=data.get("verify_model"),
        )
