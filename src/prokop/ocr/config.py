"""Конфигурация OCR-контура (секция ``ocr``).

OCR выключен по умолчанию: распознавание отправляет файл во внешний
DeepSeek OCR API и включается человеком явно (``ocr.enabled: true``). Разбор
строгий — неизвестный ключ (включая ``api_key``), неверный тип или значение
вне диапазона дают :class:`prokop.config.ConfigError` с префиксом ``ocr.<key>:``.

Схема секции::

    ocr:
      enabled: false
      provider: deepseek            # пока только deepseek
      api_key_env: DEEPSEEK_API_KEY # имя переменной окружения
      base_url: https://api.deepseek.com/v1
      timeout_s: 180.0              # 10..3600
      max_chars: 12000              # 200..200000
      purpose: text_recognition     # text_recognition | rich_layout_recognition
      fallback_vision: true         # при сбое/пустом OCR — auxiliary.vision
      min_text_chars: 20            # 0..100000
      max_file_bytes: 104857600     # 1 MiB..100 MiB

Ключ API в конфиге не хранится: ``api_key_env`` — только имя переменной
окружения. Ключ ``api_key`` отвергается как неизвестный.
"""

from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import urlsplit

from prokop.config import ConfigError
from prokop.security.redact import mask_text

#: Допустимые провайдеры OCR.
PROVIDERS = ("deepseek",)

#: Допустимые режимы распознавания (``purpose`` DeepSeek OCR API).
PURPOSES = ("text_recognition", "rich_layout_recognition")

#: Провайдер по умолчанию.
DEFAULT_PROVIDER = "deepseek"

#: Режим по умолчанию — текст по страницам.
DEFAULT_PURPOSE = "text_recognition"

#: Имя переменной окружения с ключом по умолчанию.
DEFAULT_API_KEY_ENV = "DEEPSEEK_API_KEY"

#: Базовый URL DeepSeek API по умолчанию.
DEFAULT_BASE_URL = "https://api.deepseek.com/v1"

#: Пределы числовых параметров.
TIMEOUT_MIN = 10.0
TIMEOUT_MAX = 3600.0
MAX_CHARS_MIN = 200
MAX_CHARS_MAX = 200_000
MIN_TEXT_CHARS_MIN = 0
MIN_TEXT_CHARS_MAX = 100_000
MAX_FILE_BYTES_MIN = 1024 * 1024
MAX_FILE_BYTES_MAX = 100 * 1024 * 1024

#: Ключи секции ``ocr``.
OCR_KEYS = frozenset(
    {
        "enabled",
        "provider",
        "api_key_env",
        "base_url",
        "timeout_s",
        "max_chars",
        "purpose",
        "fallback_vision",
        "min_text_chars",
        "max_file_bytes",
    }
)

#: Символы, недопустимые в имени переменной окружения.
_ENV_WHITESPACE_RE = re.compile(r"\s")


@dataclass(frozen=True)
class OcrConfig:
    """Разобранная секция ``ocr``."""

    enabled: bool = False
    provider: str = DEFAULT_PROVIDER
    api_key_env: str = DEFAULT_API_KEY_ENV
    base_url: str = DEFAULT_BASE_URL
    timeout_s: float = 180.0
    max_chars: int = 12_000
    purpose: str = DEFAULT_PURPOSE
    fallback_vision: bool = True
    min_text_chars: int = 20
    max_file_bytes: int = 100 * 1024 * 1024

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
        f"ocr.{name}: ожидается логическое значение, получено {_shown(value)}"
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
        raise ConfigError(f"ocr.{name}: ожидается целое число, получено {_shown(value)}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(
                f"ocr.{name}: ожидается целое число, получено {_shown(value)}"
            )
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise ConfigError(f"ocr.{name}: ожидается целое число, получено {_shown(value)}")
    if number < minimum or number > maximum:
        raise ConfigError(
            f"ocr.{name}: значение должно быть в диапазоне {minimum}..{maximum}, "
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
        raise ConfigError(f"ocr.{name}: ожидается число, получено {_shown(value)}")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(
            f"ocr.{name}: ожидается конечное число, получено {_shown(value)}"
        )
    if number < minimum or number > maximum:
        raise ConfigError(
            f"ocr.{name}: значение должно быть в диапазоне {minimum:g}..{maximum:g}, "
            f"получено {_shown(value)}"
        )
    return number


def _as_provider(value: Any) -> str:
    if value is None:
        return DEFAULT_PROVIDER
    if not isinstance(value, str):
        raise ConfigError(f"ocr.provider: ожидается строка, получено {_shown(value)}")
    provider = value.strip().lower()
    if provider not in PROVIDERS:
        raise ConfigError(
            f"ocr.provider: неизвестный провайдер {_shown(value)} "
            f"(доступны: {'|'.join(PROVIDERS)})"
        )
    return provider


def _as_purpose(value: Any) -> str:
    if value is None:
        return DEFAULT_PURPOSE
    if not isinstance(value, str):
        raise ConfigError(f"ocr.purpose: ожидается строка, получено {_shown(value)}")
    purpose = value.strip().lower()
    if purpose not in PURPOSES:
        raise ConfigError(
            f"ocr.purpose: неизвестный режим {_shown(value)} "
            f"(доступны: {'|'.join(PURPOSES)})"
        )
    return purpose


def _as_api_key_env(value: Any) -> str:
    if value is None:
        return DEFAULT_API_KEY_ENV
    if not isinstance(value, str):
        raise ConfigError(
            "ocr.api_key_env: ожидается имя переменной окружения (строка), получено "
            f"{type(value).__name__}"
        )
    name = value.strip()
    if not name or _ENV_WHITESPACE_RE.search(name):
        raise ConfigError(
            "ocr.api_key_env: имя переменной окружения должно быть непустой строкой "
            "без пробелов"
        )
    return name


def _as_base_url(value: Any) -> str:
    if value is None:
        return DEFAULT_BASE_URL
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"ocr.base_url: ожидается http/https URL, получено {_shown(value)}"
        )
    text = value.strip()
    try:
        parsed = urlsplit(text)
    except ValueError:
        raise ConfigError(f"ocr.base_url: не удалось разобрать URL {_shown(value)}")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigError(
            f"ocr.base_url: разрешены только http/https, получено {_shown(value)}"
        )
    if not parsed.hostname:
        raise ConfigError(f"ocr.base_url: пустой хост в URL {_shown(value)}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ConfigError("ocr.base_url: учётные данные в адресе запрещены")
    try:
        port = parsed.port
    except ValueError:
        raise ConfigError(f"ocr.base_url: недопустимый порт в URL {_shown(value)}")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"ocr.base_url: порт вне диапазона 1..65535, получено {port}")
    return text


def ocr_config_from_dict(data: Any) -> OcrConfig:
    """Строго разобрать секцию ``ocr``.

    ``None`` — значения по умолчанию (OCR выключен). Любая другая форма,
    кроме словаря, неизвестный ключ, неверный тип или диапазон — ошибка
    конфигурации.
    """
    if data is None:
        return OcrConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "ocr: ожидается словарь, получено "
            f"{type(data).__name__}: задайте ocr: {{enabled: false, provider: deepseek}}"
        )
    unknown = sorted(str(key) for key in data if key not in OCR_KEYS)
    if unknown:
        first = unknown[0]
        if first == "api_key":
            raise ConfigError(
                "ocr.api_key: неизвестный ключ (ключ API в конфиге запрещён; "
                "задайте имя переменной окружения в ocr.api_key_env)"
            )
        raise ConfigError(f"ocr.{first}: неизвестный ключ")

    enabled = _as_bool(data.get("enabled"), name="enabled", default=False)
    provider = _as_provider(data.get("provider"))
    api_key_env = _as_api_key_env(data.get("api_key_env"))
    base_url = _as_base_url(data.get("base_url"))
    timeout_s = _as_float(
        data.get("timeout_s"),
        name="timeout_s",
        default=180.0,
        minimum=TIMEOUT_MIN,
        maximum=TIMEOUT_MAX,
    )
    max_chars = _as_int(
        data.get("max_chars"),
        name="max_chars",
        default=12_000,
        minimum=MAX_CHARS_MIN,
        maximum=MAX_CHARS_MAX,
    )
    purpose = _as_purpose(data.get("purpose"))
    fallback_vision = _as_bool(
        data.get("fallback_vision"), name="fallback_vision", default=True
    )
    min_text_chars = _as_int(
        data.get("min_text_chars"),
        name="min_text_chars",
        default=20,
        minimum=MIN_TEXT_CHARS_MIN,
        maximum=MIN_TEXT_CHARS_MAX,
    )
    max_file_bytes = _as_int(
        data.get("max_file_bytes"),
        name="max_file_bytes",
        default=100 * 1024 * 1024,
        minimum=MAX_FILE_BYTES_MIN,
        maximum=MAX_FILE_BYTES_MAX,
    )

    return OcrConfig(
        enabled=enabled,
        provider=provider,
        api_key_env=api_key_env,
        base_url=base_url,
        timeout_s=timeout_s,
        max_chars=max_chars,
        purpose=purpose,
        fallback_vision=fallback_vision,
        min_text_chars=min_text_chars,
        max_file_bytes=max_file_bytes,
    )
