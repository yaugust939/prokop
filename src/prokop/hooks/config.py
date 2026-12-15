"""Конфигурация наблюдателей жизненного цикла (секция ``hooks``).

Секция задаёт только параметры доставки: размер ограниченной очереди и
таймауты. Наблюдатели регистрируются доверенным кодом ядра или явно
подключаемыми модулями Python (см. ``specs/lifecycle-hooks``).

Ключи ``command``, ``exec`` и ``plugins`` НЕ исполняются и не загружаются:
парсер только запоминает их имена в :attr:`HooksConfig.unsupported`, чтобы
``prokop doctor`` вывел предупреждение «такой тип hook не поддерживается».
Значение этих ключей не интерпретируется и нигде не исполняется, но
проверяется форма: словарь запрещён (:class:`ConfigError`), поскольку словарь
выглядит как вложенная конфигурация движка и мог бы маскировать опечатку;
скаляр, строка, список или ``null`` принимаются и игнорируются. Значения
не сохраняются, чтобы не тащить потенциальные секреты в отчёт.

Схема секции::

    hooks:
      queue_size: 1000
      timeout_s: 30
      drain_timeout_s: 10

Любой другой неизвестный ключ — :class:`prokop.config.ConfigError`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from prokop.config import ConfigError

#: Умолчания доставки hooks.
DEFAULT_QUEUE_SIZE = 1000
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_DRAIN_TIMEOUT_S = 10.0

#: Ключи, которые принимаются, но не исполняются (напоминаются в doctor).
UNSUPPORTED_HOOK_KEYS = ("command", "exec", "plugins")

#: Ключи секции ``hooks``.
HOOKS_KEYS = frozenset(
    {"queue_size", "timeout_s", "drain_timeout_s", *UNSUPPORTED_HOOK_KEYS}
)


def _as_positive_int(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"hooks.{name}: ожидается положительное целое, получено {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"hooks.{name}: ожидается целое число, получено {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"hooks.{name}: ожидается положительное целое, получено {value!r}")
    if number <= 0:
        raise ConfigError(f"hooks.{name}: значение должно быть > 0, получено {value!r}")
    return number


def _as_positive_seconds(value: Any, *, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"hooks.{name}: ожидается положительное число секунд, получено {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"hooks.{name}: ожидается число секунд, получено {value!r}")
    if not math.isfinite(number) or number <= 0:
        raise ConfigError(f"hooks.{name}: значение должно быть > 0, получено {value!r}")
    return number


@dataclass(frozen=True)
class HooksConfig:
    """Настройки доставки событий жизненного цикла."""

    queue_size: int = DEFAULT_QUEUE_SIZE
    timeout_s: float = field(default=DEFAULT_TIMEOUT_S)
    drain_timeout_s: float = field(default=DEFAULT_DRAIN_TIMEOUT_S)
    #: Имена неподдерживаемых ключей из конфига (``command``/``exec``/``plugins``).
    unsupported: tuple[str, ...] = ()


def hooks_config_from_dict(data: Any) -> HooksConfig:
    """Собрать :class:`HooksConfig` из секции ``hooks`` профиля.

    ``None`` или ``{}`` дают умолчания (очередь 1000, таймаут 30 с, слив 10 с).
    Неизвестный ключ, словарь в неподдерживаемом ключе или неположительное
    число — :class:`prokop.config.ConfigError`.
    """
    if data is None:
        return HooksConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция hooks должна быть словарём, получено "
            f"{type(data).__name__}: задайте hooks: {{queue_size: 1000, timeout_s: 30}}"
        )
    unknown = sorted(set(data) - HOOKS_KEYS)
    if unknown:
        raise ConfigError(f"hooks: неизвестные ключи {', '.join(unknown)}")

    unsupported: list[str] = []
    for key in UNSUPPORTED_HOOK_KEYS:
        if key in data:
            value = data[key]
            if isinstance(value, dict):
                raise ConfigError(
                    f"hooks.{key}: тип hook не поддерживается, а словарь "
                    "как значение запрещён — удалите секцию или задайте "
                    "поддерживаемые ключи queue_size/timeout_s/drain_timeout_s"
                )
            unsupported.append(key)

    return HooksConfig(
        queue_size=_as_positive_int(
            data.get("queue_size"), name="queue_size", default=DEFAULT_QUEUE_SIZE
        ),
        timeout_s=_as_positive_seconds(
            data.get("timeout_s"), name="timeout_s", default=DEFAULT_TIMEOUT_S
        ),
        drain_timeout_s=_as_positive_seconds(
            data.get("drain_timeout_s"),
            name="drain_timeout_s",
            default=DEFAULT_DRAIN_TIMEOUT_S,
        ),
        unsupported=tuple(unsupported),
    )
