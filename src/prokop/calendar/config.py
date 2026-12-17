"""Конфигурация календарного контура (секция ``calendar``) и исключения.

Календарь выключен по умолчанию (``calendar.enabled: false``). Разбор
секции строгий: неизвестный ключ (включая ``refresh_token``,
``client_secret``, ``token``), неверный тип или значение вне диапазона дают
:class:`prokop.config.ConfigError` с префиксом ``calendar.<key>:``.
Секретов в секции нет — токены живут только в файле кредов
``yandex_calendar.json``.

Исключения пакета:

- :class:`CalendarError` — базовое;
- :class:`CalendarUsageError` — ошибка использования/конфигурации (код CLI 1):
  календарь выключен, нет/битые креды, refresh_token отклонён OAuth,
  календарь/событие не найдено, неверные даты/аргументы, read-only отказ,
  нет подтверждения удаления;
- :class:`CalendarRuntimeError` — сбой исполнения (код CLI 2): сеть,
  таймаут, HTTP/DAV, некорректный XML, 412-конфликт.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from prokop.config import ConfigError
from prokop.security.redact import mask_text

#: Имя переменной окружения с путём к yandex_calendar.json.
ENV_CALENDAR_CREDS = "YANDEX_CALENDAR_CREDS"

#: Пределы числовых параметров.
TIMEOUT_MIN = 1.0
TIMEOUT_MAX = 120.0
DEFAULT_DAYS_MIN = 1
DEFAULT_DAYS_MAX = 60
MAX_EVENTS_MIN = 1
MAX_EVENTS_MAX = 500
MAX_DESCRIPTION_CHARS_MIN = 200
MAX_DESCRIPTION_CHARS_MAX = 20_000

#: Допустимые значения ``provider`` и их канонизация.
PROVIDERS = {"yandex": "yandex", "yandex_calendar": "yandex"}

DEFAULT_BASE_URL = "https://caldav.yandex.ru"
DEFAULT_TOKEN_URL = "https://oauth.yandex.ru/token"

#: Ключи секции ``calendar``.
CALENDAR_KEYS = frozenset(
    {
        "enabled",
        "provider",
        "credentials_path",
        "allow_write",
        "base_url",
        "token_url",
        "timeout_s",
        "default_days",
        "max_events",
        "max_description_chars",
    }
)


class CalendarError(Exception):
    """Базовая ошибка календарного контура."""


class CalendarUsageError(CalendarError):
    """Ошибка использования/конфигурации календаря (код CLI 1)."""


class CalendarRuntimeError(CalendarError):
    """Сбой исполнения календарной операции (код CLI 2)."""


@dataclass(frozen=True)
class CalendarConfig:
    """Разобранная секция ``calendar``."""

    enabled: bool = False
    provider: str = "yandex"
    credentials_path: Optional[str] = None
    allow_write: bool = False
    base_url: str = DEFAULT_BASE_URL
    token_url: str = DEFAULT_TOKEN_URL
    timeout_s: float = 20.0
    default_days: int = 7
    max_events: int = 100
    max_description_chars: int = 4000

    def to_dict(self) -> dict[str, Any]:
        """Представление секции словарём (для сохранения/сериализации)."""
        return asdict(self)


def _shown(value: Any) -> str:
    """Безопасное представление значения в тексте ошибки."""
    return mask_text(repr(value))


def _as_bool(value: Any, *, name: str, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ConfigError(
        f"calendar.{name}: ожидается логическое значение, получено {_shown(value)}"
    )


def _as_int(
    value: Any,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(
            f"calendar.{name}: ожидается целое число, получено {_shown(value)}"
        )
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(
                f"calendar.{name}: ожидается целое число, получено {_shown(value)}"
            )
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise ConfigError(
            f"calendar.{name}: ожидается целое число, получено {_shown(value)}"
        )
    if number < minimum or number > maximum:
        raise ConfigError(
            f"calendar.{name}: значение должно быть в диапазоне {minimum}..{maximum}, "
            f"получено {_shown(value)}"
        )
    return number


def _as_float(
    value: Any,
    *,
    name: str,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(
            f"calendar.{name}: ожидается число, получено {_shown(value)}"
        )
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(
            f"calendar.{name}: ожидается конечное число, получено {_shown(value)}"
        )
    if number < minimum or number > maximum:
        raise ConfigError(
            f"calendar.{name}: значение должно быть в диапазоне {minimum:g}..{maximum:g}, "
            f"получено {_shown(value)}"
        )
    return number


def _as_credentials_path(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(
            "calendar.credentials_path: ожидается строка или null, получено "
            f"{type(value).__name__}"
        )
    if "\x00" in value:
        raise ConfigError("calendar.credentials_path: NUL в пути недопустим")
    text = value.strip()
    if not text:
        raise ConfigError("calendar.credentials_path: путь не должен быть пустым")
    return text


def _as_url(
    value: Any,
    *,
    name: str,
    default: str,
    strip_trailing_slash: bool = False,
) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConfigError(
            f"calendar.{name}: ожидается URL-строка, получено {type(value).__name__}"
        )
    text = value.strip()
    if not text or any(ch in text for ch in ("\x00", "\r", "\n")):
        raise ConfigError(f"calendar.{name}: недопустимый URL")
    try:
        parts = urlsplit(text)
    except ValueError:
        raise ConfigError(f"calendar.{name}: недопустимый URL") from None
    if parts.scheme not in ("http", "https"):
        raise ConfigError(
            f"calendar.{name}: URL должен начинаться с http:// или https://"
        )
    if not parts.hostname:
        raise ConfigError(f"calendar.{name}: в URL не указан хост")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ConfigError(f"calendar.{name}: userinfo в URL недопустим")
    if strip_trailing_slash:
        text = text.rstrip("/")
    return text


def _as_provider(value: Any) -> str:
    if value is None:
        return "yandex"
    if not isinstance(value, str):
        raise ConfigError(
            f"calendar.provider: ожидается строка yandex|yandex_calendar, "
            f"получено {_shown(value)}"
        )
    key = value.strip()
    canonical = PROVIDERS.get(key)
    if canonical is None:
        raise ConfigError(
            f"calendar.provider: недопустимое значение {_shown(value)} "
            "(ожидается yandex или yandex_calendar)"
        )
    return canonical


def calendar_config_from_dict(data: Any) -> CalendarConfig:
    """Строго разобрать секцию ``calendar``.

    ``None`` — значения по умолчанию (календарь выключен). Любая другая
    форма, кроме словаря, неизвестный ключ, неверный тип или диапазон —
    ошибка конфигурации с префиксом ``calendar.<key>:``.
    """
    if data is None:
        return CalendarConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция calendar должна быть словарём, получено "
            f"{type(data).__name__}: задайте calendar: {{enabled: false}}"
        )
    unknown = sorted(str(key) for key in data if key not in CALENDAR_KEYS)
    if unknown:
        raise ConfigError(f"calendar.{unknown[0]}: неизвестный ключ")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=False)
    provider = _as_provider(data.get("provider"))
    credentials_path = _as_credentials_path(data.get("credentials_path"))
    allow_write = _as_bool(data.get("allow_write"), name="allow_write", default=False)
    base_url = _as_url(
        data.get("base_url"),
        name="base_url",
        default=DEFAULT_BASE_URL,
        strip_trailing_slash=True,
    )
    token_url = _as_url(
        data.get("token_url"),
        name="token_url",
        default=DEFAULT_TOKEN_URL,
    )
    timeout_s = _as_float(
        data.get("timeout_s"),
        name="timeout_s",
        default=20.0,
        minimum=TIMEOUT_MIN,
        maximum=TIMEOUT_MAX,
    )
    default_days = _as_int(
        data.get("default_days"),
        name="default_days",
        default=7,
        minimum=DEFAULT_DAYS_MIN,
        maximum=DEFAULT_DAYS_MAX,
    )
    max_events = _as_int(
        data.get("max_events"),
        name="max_events",
        default=100,
        minimum=MAX_EVENTS_MIN,
        maximum=MAX_EVENTS_MAX,
    )
    max_description_chars = _as_int(
        data.get("max_description_chars"),
        name="max_description_chars",
        default=4000,
        minimum=MAX_DESCRIPTION_CHARS_MIN,
        maximum=MAX_DESCRIPTION_CHARS_MAX,
    )

    return CalendarConfig(
        enabled=enabled,
        provider=provider,
        credentials_path=credentials_path,
        allow_write=allow_write,
        base_url=base_url,
        token_url=token_url,
        timeout_s=timeout_s,
        default_days=default_days,
        max_events=max_events,
        max_description_chars=max_description_chars,
    )


def calendar_creds_path(
    home: str | os.PathLike[str],
    cfg: Optional[CalendarConfig],
    env: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Путь к ``yandex_calendar.json``: секция → env → профиль.

    Относительный путь из секции или окружения считается от каталога
    профиля; ``~`` раскрывается.
    """
    home_path = Path(home)
    env_map = os.environ if env is None else env
    configured = getattr(cfg, "credentials_path", None) if cfg is not None else None
    if isinstance(configured, str) and configured.strip():
        candidate = Path(configured.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = home_path / candidate
        return candidate
    raw = env_map.get(ENV_CALENDAR_CREDS)
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = home_path / candidate
        return candidate
    return home_path / "secrets" / "yandex_calendar.json"


__all__ = [
    "CALENDAR_KEYS",
    "DEFAULT_BASE_URL",
    "DEFAULT_TOKEN_URL",
    "ENV_CALENDAR_CREDS",
    "PROVIDERS",
    "CalendarConfig",
    "CalendarError",
    "CalendarRuntimeError",
    "CalendarUsageError",
    "calendar_config_from_dict",
    "calendar_creds_path",
]
