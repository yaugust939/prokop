"""Конфигурация Task Engine (секция ``tasks``).

Task Engine — opt-in: по умолчанию ``tasks.enabled: false``, каталог
``tasks/`` не создаётся, ``add``/``list``/``show`` работают всегда (локальные
операции без сети и без модели), а исполнение (``run``/``resume``) требует
``tasks.enabled: true``.

Схема секции::

    tasks:
      enabled: false
      max_parallel: 1          # 1..3
      max_attempts: 1          # 1..10
      max_wall_s: 1800         # > 0
      review: false
      max_tasks: 1000          # > 0
      retention_days: 30       # > 0
      stale_after_s: 3600      # > 0

Разбор строгий: не-словарь, неизвестный ключ, неверный тип или значение вне
диапазона — :class:`prokop.config.ConfigError`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from prokop.config import ConfigError

#: Значения по умолчанию (безопасные и opt-in).
DEFAULT_ENABLED = False
DEFAULT_MAX_PARALLEL = 1
DEFAULT_MAX_ATTEMPTS = 1
DEFAULT_MAX_WALL_S = 1800
DEFAULT_REVIEW = False
DEFAULT_MAX_TASKS = 1000
DEFAULT_RETENTION_DAYS = 30
DEFAULT_STALE_AFTER_S = 3600

#: Диапазоны целочисленных настроек.
MAX_PARALLEL_RANGE = (1, 3)
MAX_ATTEMPTS_RANGE = (1, 10)

#: Ключи секции ``tasks``.
TASKS_KEYS = frozenset(
    {
        "enabled",
        "max_parallel",
        "max_attempts",
        "max_wall_s",
        "review",
        "max_tasks",
        "retention_days",
        "stale_after_s",
    }
)

_TRUE_STRINGS = frozenset({"1", "true", "yes", "on", "y", "да", "вкл"})
_FALSE_STRINGS = frozenset({"0", "false", "no", "off", "n", "нет", "выкл", ""})


def _as_bool(value: Any, *, name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE_STRINGS:
            return True
        if text in _FALSE_STRINGS:
            return False
        raise ConfigError(f"tasks.{name}: ожидается логическое значение, получено {value!r}")
    raise ConfigError(f"tasks.{name}: ожидается логическое значение, получено {value!r}")


def _as_int(
    value: Any,
    *,
    name: str,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"tasks.{name}: ожидается целое число, получено {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"tasks.{name}: ожидается целое число, получено {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"tasks.{name}: ожидается целое число, получено {value!r}")
    if minimum is not None and number < minimum:
        raise ConfigError(
            f"tasks.{name}: значение должно быть >= {minimum}, получено {value!r}"
        )
    if maximum is not None and number > maximum:
        raise ConfigError(
            f"tasks.{name}: значение должно быть <= {maximum}, получено {value!r}"
        )
    return number


@dataclass(frozen=True)
class TasksConfig:
    """Настройки Task Engine профиля."""

    enabled: bool = DEFAULT_ENABLED
    max_parallel: int = DEFAULT_MAX_PARALLEL
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    max_wall_s: int = DEFAULT_MAX_WALL_S
    review: bool = DEFAULT_REVIEW
    max_tasks: int = DEFAULT_MAX_TASKS
    retention_days: int = DEFAULT_RETENTION_DAYS
    stale_after_s: int = DEFAULT_STALE_AFTER_S

    def to_dict(self) -> dict[str, Any]:
        """Представление секции словарём (все ключи, включая умолчания)."""
        return asdict(self)


def tasks_config_from_dict(data: Any) -> TasksConfig:
    """Собрать :class:`TasksConfig` из секции ``tasks`` профиля.

    ``None`` или ``{}`` дают выключенный Task Engine с умолчаниями. Любая
    неверная форма, неизвестный ключ или значение вне диапазона —
    :class:`prokop.config.ConfigError`.
    """
    if data is None:
        return TasksConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция tasks должна быть словарём, получено "
            f"{type(data).__name__}: задайте tasks: {{enabled: false, max_parallel: 1}}"
        )
    unknown = sorted(set(data) - TASKS_KEYS)
    if unknown:
        raise ConfigError(f"tasks: неизвестные ключи {', '.join(unknown)}")

    min_parallel, max_parallel = MAX_PARALLEL_RANGE
    min_attempts, max_attempts = MAX_ATTEMPTS_RANGE

    return TasksConfig(
        enabled=_as_bool(data.get("enabled"), name="enabled", default=DEFAULT_ENABLED),
        max_parallel=_as_int(
            data.get("max_parallel"),
            name="max_parallel",
            default=DEFAULT_MAX_PARALLEL,
            minimum=min_parallel,
            maximum=max_parallel,
        ),
        max_attempts=_as_int(
            data.get("max_attempts"),
            name="max_attempts",
            default=DEFAULT_MAX_ATTEMPTS,
            minimum=min_attempts,
            maximum=max_attempts,
        ),
        max_wall_s=_as_int(
            data.get("max_wall_s"),
            name="max_wall_s",
            default=DEFAULT_MAX_WALL_S,
            minimum=1,
        ),
        review=_as_bool(data.get("review"), name="review", default=DEFAULT_REVIEW),
        max_tasks=_as_int(
            data.get("max_tasks"),
            name="max_tasks",
            default=DEFAULT_MAX_TASKS,
            minimum=1,
        ),
        retention_days=_as_int(
            data.get("retention_days"),
            name="retention_days",
            default=DEFAULT_RETENTION_DAYS,
            minimum=1,
        ),
        stale_after_s=_as_int(
            data.get("stale_after_s"),
            name="stale_after_s",
            default=DEFAULT_STALE_AFTER_S,
            minimum=1,
        ),
    )
