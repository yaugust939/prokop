"""Конфигурация трассы хода (секция ``trace``).

Трасса — opt-in: по умолчанию ``trace.enabled: false``, каталог ``traces/`` не
создаётся и побочных эффектов нет. При включении захват по умолчанию —
``redacted`` (значения усечены, секреты вырезаны); режимы ``metadata`` и
``full`` включаются явно.

Схема секции::

    trace:
      enabled: false
      capture: redacted        # metadata | redacted | full
      retention_days: 30
      max_mb: 500
      max_value_bytes: 2048

Разбор строгий: неизвестный ключ, неверный режим захвата или неположительное
число — :class:`prokop.config.ConfigError`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from prokop.config import ConfigError

#: Режимы захвата трассы.
CAPTURE_MODES = ("metadata", "redacted", "full")

#: Значения по умолчанию (безопасные и opt-in).
DEFAULT_ENABLED = False
DEFAULT_CAPTURE = "redacted"
DEFAULT_RETENTION_DAYS = 30
DEFAULT_MAX_MB = 500.0
DEFAULT_MAX_VALUE_BYTES = 2048

#: Ключи секции ``trace``.
TRACE_KEYS = frozenset(
    {"enabled", "capture", "retention_days", "max_mb", "max_value_bytes"}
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
        raise ConfigError(f"trace.{name}: ожидается логическое значение, получено {value!r}")
    if isinstance(value, (int, float)):
        return bool(value)
    raise ConfigError(f"trace.{name}: ожидается логическое значение, получено {value!r}")


def _as_positive_int(value: Any, *, name: str, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"trace.{name}: ожидается положительное целое, получено {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"trace.{name}: ожидается целое число, получено {value!r}")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"trace.{name}: ожидается положительное целое, получено {value!r}")
    if number <= 0:
        raise ConfigError(f"trace.{name}: значение должно быть > 0, получено {value!r}")
    return number


def _as_positive_number(value: Any, *, name: str, default: float) -> float:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"trace.{name}: ожидается положительное число, получено {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ConfigError(f"trace.{name}: ожидается положительное число, получено {value!r}")
    if not math.isfinite(number) or number <= 0:
        raise ConfigError(f"trace.{name}: значение должно быть > 0, получено {value!r}")
    return number


@dataclass(frozen=True)
class TraceConfig:
    """Настройки трассы хода профиля."""

    enabled: bool = DEFAULT_ENABLED
    capture: str = DEFAULT_CAPTURE
    retention_days: int = DEFAULT_RETENTION_DAYS
    max_mb: float = field(default=DEFAULT_MAX_MB)
    max_value_bytes: int = DEFAULT_MAX_VALUE_BYTES


def trace_config_from_dict(data: Any) -> TraceConfig:
    """Собрать :class:`TraceConfig` из секции ``trace`` профиля.

    ``None`` или ``{}`` дают выключенную трассу с ``capture: redacted``.
    Любая неверная форма или значение — :class:`prokop.config.ConfigError`.
    """
    if data is None:
        return TraceConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция trace должна быть словарём, получено "
            f"{type(data).__name__}: задайте trace: {{enabled: true, capture: redacted}}"
        )
    unknown = sorted(set(data) - TRACE_KEYS)
    if unknown:
        raise ConfigError(f"trace: неизвестные ключи {', '.join(unknown)}")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=DEFAULT_ENABLED)

    capture_raw = data.get("capture", DEFAULT_CAPTURE)
    if capture_raw is None:
        capture_raw = DEFAULT_CAPTURE
    if not isinstance(capture_raw, str):
        raise ConfigError(
            f"trace.capture: ожидается одно из {', '.join(CAPTURE_MODES)}, "
            f"получено {capture_raw!r}"
        )
    capture = capture_raw.strip().lower()
    if capture not in CAPTURE_MODES:
        raise ConfigError(
            f"trace.capture: ожидается одно из {', '.join(CAPTURE_MODES)}, "
            f"получено {capture_raw!r}"
        )

    return TraceConfig(
        enabled=enabled,
        capture=capture,
        retention_days=_as_positive_int(
            data.get("retention_days"),
            name="retention_days",
            default=DEFAULT_RETENTION_DAYS,
        ),
        max_mb=_as_positive_number(
            data.get("max_mb"), name="max_mb", default=DEFAULT_MAX_MB
        ),
        max_value_bytes=_as_positive_int(
            data.get("max_value_bytes"),
            name="max_value_bytes",
            default=DEFAULT_MAX_VALUE_BYTES,
        ),
    )
