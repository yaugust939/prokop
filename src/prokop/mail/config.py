"""Конфигурация почтового контура (секция ``mail``) и исключения.

Почта выключена по умолчанию (``mail.enabled: false``). Разбор секции
строгий: неизвестный ключ (включая ``login``/``password``/``token``),
неверный тип или значение вне диапазона дают
:class:`prokop.config.ConfigError` с префиксом ``mail.<key>:``. Секретов в
секции нет — пароли живут только в файле кредов ``mail.json``.

Здесь же определены исключения пакета:

- :class:`MailError` — базовое;
- :class:`MailUsageError` — ошибка использования/конфигурации (код CLI 1):
  выключенная почта, нет/битые креды, неизвестный аккаунт, read-only
  отказ, неверные аргументы/пути/лимиты, не найдено;
- :class:`MailRuntimeError` — сбой исполнения (код CLI 2): сеть, SSL,
  таймаут, IMAP/SMTP, ошибка входа.
"""

from __future__ import annotations

import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from prokop.config import ConfigError
from prokop.security.redact import mask_text

#: Имя переменной окружения с путём к mail.json.
ENV_MAIL_CREDS = "MAIL_CREDS"

#: Пределы числовых параметров.
TIMEOUT_MIN = 1.0
TIMEOUT_MAX = 120.0
MAX_LIST_MIN = 1
MAX_LIST_MAX = 100
MAX_CHARS_MIN = 500
MAX_CHARS_MAX = 100_000
MAX_SEARCH_RESULTS_MIN = 1
MAX_SEARCH_RESULTS_MAX = 200
MAX_ATTACHMENTS_MIN = 1
MAX_ATTACHMENTS_MAX = 50
MAX_ATTACHMENT_BYTES_MIN = 1024
MAX_ATTACHMENT_BYTES_MAX = 50 * 1024 * 1024
MAX_MESSAGE_BYTES_MIN = 64 * 1024
MAX_MESSAGE_BYTES_MAX = 50 * 1024 * 1024

#: Ключи секции ``mail``.
MAIL_KEYS = frozenset(
    {
        "enabled",
        "credentials_path",
        "allow_write",
        "timeout_s",
        "max_list",
        "max_chars",
        "max_search_results",
        "max_attachments",
        "max_attachment_bytes",
        "max_message_bytes",
    }
)


class MailError(Exception):
    """Базовая ошибка почтового контура."""


class MailUsageError(MailError):
    """Ошибка использования/конфигурации почты (код CLI 1)."""


class MailRuntimeError(MailError):
    """Сбой исполнения почтовой операции (код CLI 2)."""


@dataclass(frozen=True)
class MailConfig:
    """Разобранная секция ``mail``."""

    enabled: bool = False
    credentials_path: Optional[str] = None
    allow_write: bool = False
    timeout_s: float = 20.0
    max_list: int = 20
    max_chars: int = 20_000
    max_search_results: int = 50
    max_attachments: int = 10
    max_attachment_bytes: int = 10 * 1024 * 1024
    max_message_bytes: int = 5 * 1024 * 1024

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
        f"mail.{name}: ожидается логическое значение, получено {_shown(value)}"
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
        raise ConfigError(f"mail.{name}: ожидается целое число, получено {_shown(value)}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(
                f"mail.{name}: ожидается целое число, получено {_shown(value)}"
            )
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise ConfigError(f"mail.{name}: ожидается целое число, получено {_shown(value)}")
    if number < minimum or number > maximum:
        raise ConfigError(
            f"mail.{name}: значение должно быть в диапазоне {minimum}..{maximum}, "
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
        raise ConfigError(f"mail.{name}: ожидается число, получено {_shown(value)}")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(
            f"mail.{name}: ожидается конечное число, получено {_shown(value)}"
        )
    if number < minimum or number > maximum:
        raise ConfigError(
            f"mail.{name}: значение должно быть в диапазоне {minimum:g}..{maximum:g}, "
            f"получено {_shown(value)}"
        )
    return number


def _as_credentials_path(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(
            "mail.credentials_path: ожидается строка или null, получено "
            f"{type(value).__name__}"
        )
    if "\x00" in value:
        raise ConfigError("mail.credentials_path: NUL в пути недопустим")
    text = value.strip()
    if not text:
        raise ConfigError("mail.credentials_path: путь не должен быть пустым")
    return text


def mail_config_from_dict(data: Any) -> MailConfig:
    """Строго разобрать секцию ``mail``.

    ``None`` — значения по умолчанию (почта выключена). Любая другая форма,
    кроме словаря, неизвестный ключ, неверный тип или диапазон — ошибка
    конфигурации с префиксом ``mail.<key>:``.
    """
    if data is None:
        return MailConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "секция mail должна быть словарём, получено "
            f"{type(data).__name__}: задайте mail: {{enabled: false}}"
        )
    unknown = sorted(str(key) for key in data if key not in MAIL_KEYS)
    if unknown:
        raise ConfigError(f"mail.{unknown[0]}: неизвестный ключ")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=False)
    credentials_path = _as_credentials_path(data.get("credentials_path"))
    allow_write = _as_bool(data.get("allow_write"), name="allow_write", default=False)
    timeout_s = _as_float(
        data.get("timeout_s"),
        name="timeout_s",
        default=20.0,
        minimum=TIMEOUT_MIN,
        maximum=TIMEOUT_MAX,
    )
    max_list = _as_int(
        data.get("max_list"),
        name="max_list",
        default=20,
        minimum=MAX_LIST_MIN,
        maximum=MAX_LIST_MAX,
    )
    max_chars = _as_int(
        data.get("max_chars"),
        name="max_chars",
        default=20_000,
        minimum=MAX_CHARS_MIN,
        maximum=MAX_CHARS_MAX,
    )
    max_search_results = _as_int(
        data.get("max_search_results"),
        name="max_search_results",
        default=50,
        minimum=MAX_SEARCH_RESULTS_MIN,
        maximum=MAX_SEARCH_RESULTS_MAX,
    )
    max_attachments = _as_int(
        data.get("max_attachments"),
        name="max_attachments",
        default=10,
        minimum=MAX_ATTACHMENTS_MIN,
        maximum=MAX_ATTACHMENTS_MAX,
    )
    max_attachment_bytes = _as_int(
        data.get("max_attachment_bytes"),
        name="max_attachment_bytes",
        default=10 * 1024 * 1024,
        minimum=MAX_ATTACHMENT_BYTES_MIN,
        maximum=MAX_ATTACHMENT_BYTES_MAX,
    )
    max_message_bytes = _as_int(
        data.get("max_message_bytes"),
        name="max_message_bytes",
        default=5 * 1024 * 1024,
        minimum=MAX_MESSAGE_BYTES_MIN,
        maximum=MAX_MESSAGE_BYTES_MAX,
    )

    return MailConfig(
        enabled=enabled,
        credentials_path=credentials_path,
        allow_write=allow_write,
        timeout_s=timeout_s,
        max_list=max_list,
        max_chars=max_chars,
        max_search_results=max_search_results,
        max_attachments=max_attachments,
        max_attachment_bytes=max_attachment_bytes,
        max_message_bytes=max_message_bytes,
    )


def mail_creds_path(
    home: str | os.PathLike[str],
    cfg: Optional[MailConfig],
    env: Optional[Mapping[str, Any]] = None,
) -> Path:
    """Путь к ``mail.json``: секция → env ``MAIL_CREDS`` → профиль.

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
    raw = env_map.get(ENV_MAIL_CREDS)
    if isinstance(raw, str) and raw.strip():
        candidate = Path(raw.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = home_path / candidate
        return candidate
    return home_path / "secrets" / "mail.json"


__all__ = [
    "ENV_MAIL_CREDS",
    "MAIL_KEYS",
    "MailConfig",
    "MailError",
    "MailRuntimeError",
    "MailUsageError",
    "mail_config_from_dict",
    "mail_creds_path",
]
