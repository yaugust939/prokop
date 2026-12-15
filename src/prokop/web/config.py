"""Конфигурация веб-контура (секция ``web``).

Веб выключен по умолчанию: сеть включается человеком явно
(``web.enabled: true``). Разбор строгий — неизвестный ключ (включая
``api_key``), неверный тип или значение вне диапазона дают
:class:`prokop.config.ConfigError` с префиксом ``web.<key>:``.

Схема секции::

    web:
      enabled: false
      provider: ddg                 # ddg | searxng | mojeek | brave | serpapi | browser
      base_url: null                # обязателен для searxng (http/https)
      api_key_env: null             # имя переменной окружения; обязателен для brave/serpapi
      timeout_s: 10.0               # 1..30
      max_results: 5                # 1..10
      max_fetch_chars: 4000         # 200..20000
      max_fetch_bytes: 2000000      # 1024..10000000
      max_calls_per_turn: 8         # 1..50
      cache_ttl_s: 300              # 0..3600
      cache_max_entries: 128        # 1..1000
      browser:                      # настройки провайдера browser (Playwright/Chromium)
        engine: bing                # bing
        search_url: null            # http/https шаблон с одним {query}; null → Bing
        headless: true
        timeout_s: 20.0             # 1..60
      fetch_render: off             # off | fallback | always

Ключи API в конфиге не хранятся: ``api_key_env`` — только имя переменной
окружения (шаблон ``[A-Z_][A-Z0-9_]*``). Ключ ``api_key`` отвергается как
неизвестный.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from prokop.config import ConfigError
from prokop.security.redact import mask_text

#: Допустимые провайдеры поиска.
PROVIDERS = ("ddg", "searxng", "mojeek", "brave", "serpapi", "browser")

#: Допустимые движки браузерного провайдера.
BROWSER_ENGINES = ("bing",)

#: Допустимые режимы JS-рендера ``web_fetch`` (``web.fetch_render``).
FETCH_RENDER_MODES = ("off", "fallback", "always")

#: Провайдер по умолчанию — DuckDuckGo HTML (без ключа).
DEFAULT_PROVIDER = "ddg"

#: Провайдеры, требующие ``base_url`` / ``api_key_env``.
PROVIDERS_REQUIRING_BASE_URL = frozenset({"searxng"})
PROVIDERS_REQUIRING_KEY = frozenset({"brave", "serpapi"})

#: Ключи секции ``web``.
WEB_KEYS = frozenset(
    {
        "enabled",
        "provider",
        "base_url",
        "api_key_env",
        "timeout_s",
        "max_results",
        "max_fetch_chars",
        "max_fetch_bytes",
        "max_calls_per_turn",
        "cache_ttl_s",
        "cache_max_entries",
        "browser",
        "fetch_render",
    }
)

#: Ключи вложенной секции ``web.browser``.
BROWSER_KEYS = frozenset({"engine", "search_url", "headless", "timeout_s"})

#: Имя переменной окружения для ключа API.
_API_KEY_ENV_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")


@dataclass(frozen=True)
class BrowserConfig:
    """Настройки браузерного провайдера (Playwright/Chromium)."""

    engine: str = "bing"
    search_url: Optional[str] = None
    headless: bool = True
    timeout_s: float = 20.0


@dataclass(frozen=True)
class WebConfig:
    """Разобранная секция ``web``."""

    enabled: bool = False
    provider: str = DEFAULT_PROVIDER
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None
    timeout_s: float = 10.0
    max_results: int = 5
    max_fetch_chars: int = 4000
    max_fetch_bytes: int = 2_000_000
    max_calls_per_turn: int = 8
    cache_ttl_s: int = 300
    cache_max_entries: int = 128
    browser: BrowserConfig = BrowserConfig()
    fetch_render: str = "off"


def _shown(value: Any) -> str:
    """Безопасное представление значения в тексте ошибки (секреты маскируются)."""
    return mask_text(repr(value))


def _as_bool(value: Any, *, name: str, default: bool = False, prefix: str = "web") -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ConfigError(
        f"{prefix}.{name}: ожидается логическое значение, получено {_shown(value)}"
    )


def _as_int(
    value: Any,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
    prefix: str = "web",
) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(
                f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}"
            )
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise ConfigError(f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}")
    if number < minimum or number > maximum:
        raise ConfigError(
            f"{prefix}.{name}: значение должно быть в диапазоне {minimum}..{maximum}, "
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
    prefix: str = "web",
) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{prefix}.{name}: ожидается число, получено {_shown(value)}")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(
            f"{prefix}.{name}: ожидается конечное число, получено {_shown(value)}"
        )
    if number < minimum or number > maximum:
        raise ConfigError(
            f"{prefix}.{name}: значение должно быть в диапазоне {minimum:g}..{maximum:g}, "
            f"получено {_shown(value)}"
        )
    return number


def _as_provider(value: Any) -> str:
    if value is None:
        return DEFAULT_PROVIDER
    if not isinstance(value, str):
        raise ConfigError(f"web.provider: ожидается строка, получено {_shown(value)}")
    provider = value.strip().lower()
    if provider not in PROVIDERS:
        raise ConfigError(
            f"web.provider: неизвестный провайдер {_shown(value)} "
            f"(доступны: {'|'.join(PROVIDERS)})"
        )
    return provider


def _as_base_url(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            f"web.base_url: ожидается http/https URL, получено {_shown(value)}"
        )
    text = value.strip()
    try:
        parsed = urlsplit(text)
    except ValueError:
        raise ConfigError(
            f"web.base_url: не удалось разобрать URL {_shown(value)}"
        )
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigError(
            f"web.base_url: разрешены только http/https, получено {_shown(value)}"
        )
    if not parsed.hostname:
        raise ConfigError(f"web.base_url: пустой хост в URL {_shown(value)}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ConfigError("web.base_url: учётные данные в адресе запрещены")
    try:
        port = parsed.port
    except ValueError:
        raise ConfigError(f"web.base_url: недопустимый порт в URL {_shown(value)}")
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(f"web.base_url: порт вне диапазона 1..65535, получено {port}")
    return text


def _as_api_key_env(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ConfigError(
            "web.api_key_env: ожидается имя переменной окружения (строка), получено "
            f"{type(value).__name__}"
        )
    name = value.strip()
    if not _API_KEY_ENV_RE.match(name):
        raise ConfigError(
            "web.api_key_env: имя переменной окружения должно соответствовать шаблону "
            "[A-Z_][A-Z0-9_]*"
        )
    return name


def _as_browser_engine(value: Any) -> str:
    if value is None:
        return "bing"
    if not isinstance(value, str):
        raise ConfigError(
            f"web.browser.engine: ожидается строка, получено {_shown(value)}"
        )
    engine = value.strip().lower()
    if engine not in BROWSER_ENGINES:
        raise ConfigError(
            f"web.browser.engine: неизвестный движок {_shown(value)} "
            f"(доступны: {'|'.join(BROWSER_ENGINES)})"
        )
    return engine


def _as_browser_search_url(value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(
            "web.browser.search_url: ожидается http/https URL-шаблон с {query}, "
            f"получено {_shown(value)}"
        )
    text = value.strip()
    if text.count("{query}") != 1:
        raise ConfigError(
            "web.browser.search_url: шаблон должен содержать ровно один {query}"
        )
    remainder = text.replace("{query}", "")
    if "{" in remainder or "}" in remainder:
        raise ConfigError("web.browser.search_url: лишние фигурные скобки в шаблоне")
    sample = text.replace("{query}", "test")
    try:
        parsed = urlsplit(sample)
    except ValueError:
        raise ConfigError(
            f"web.browser.search_url: не удалось разобрать URL {_shown(value)}"
        )
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ConfigError(
            f"web.browser.search_url: разрешены только http/https, получено {_shown(value)}"
        )
    if not parsed.hostname:
        raise ConfigError(
            f"web.browser.search_url: пустой хост в URL {_shown(value)}"
        )
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ConfigError("web.browser.search_url: учётные данные в адресе запрещены")
    try:
        port = parsed.port
    except ValueError:
        raise ConfigError(
            f"web.browser.search_url: недопустимый порт в URL {_shown(value)}"
        )
    if port is not None and not (1 <= port <= 65535):
        raise ConfigError(
            f"web.browser.search_url: порт вне диапазона 1..65535, получено {port}"
        )
    return text


def _as_browser(value: Any) -> BrowserConfig:
    if value is None:
        return BrowserConfig()
    if not isinstance(value, dict):
        raise ConfigError(
            "web.browser: ожидается словарь, получено "
            f"{type(value).__name__}: задайте web.browser: {{engine: bing}}"
        )
    unknown = sorted(str(key) for key in value if key not in BROWSER_KEYS)
    if unknown:
        raise ConfigError(f"web.browser.{unknown[0]}: неизвестный ключ")
    engine = _as_browser_engine(value.get("engine"))
    search_url = _as_browser_search_url(value.get("search_url"))
    headless = _as_bool(
        value.get("headless"), name="headless", default=True, prefix="web.browser"
    )
    timeout_s = _as_float(
        value.get("timeout_s"),
        name="timeout_s",
        default=20.0,
        minimum=1.0,
        maximum=60.0,
        prefix="web.browser",
    )
    return BrowserConfig(
        engine=engine,
        search_url=search_url,
        headless=headless,
        timeout_s=timeout_s,
    )


def _as_fetch_render(value: Any) -> str:
    if value is None:
        return "off"
    if not isinstance(value, str):
        raise ConfigError(f"web.fetch_render: ожидается строка, получено {_shown(value)}")
    mode = value.strip().lower()
    if mode not in FETCH_RENDER_MODES:
        raise ConfigError(
            f"web.fetch_render: неизвестный режим {_shown(value)} "
            f"(доступны: {'|'.join(FETCH_RENDER_MODES)})"
        )
    return mode


def web_config_from_dict(data: Any) -> WebConfig:
    """Строго разобрать секцию ``web``.

    ``None`` — значения по умолчанию (веб выключен). Любая другая форма,
    кроме словаря, неизвестный ключ, неверный тип или диапазон — ошибка
    конфигурации.
    """
    if data is None:
        return WebConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "web: ожидается словарь, получено "
            f"{type(data).__name__}: задайте web: {{enabled: true, provider: ddg}}"
        )
    unknown = sorted(str(key) for key in data if key not in WEB_KEYS)
    if unknown:
        first = unknown[0]
        if first == "api_key":
            raise ConfigError(
                "web.api_key: неизвестный ключ (ключ API в конфиге запрещён; "
                "задайте имя переменной окружения в web.api_key_env)"
            )
        raise ConfigError(f"web.{first}: неизвестный ключ")

    enabled = _as_bool(data.get("enabled"), name="enabled")
    provider = _as_provider(data.get("provider"))
    base_url = _as_base_url(data.get("base_url"))
    api_key_env = _as_api_key_env(data.get("api_key_env"))
    timeout_s = _as_float(
        data.get("timeout_s"), name="timeout_s", default=10.0, minimum=1.0, maximum=30.0
    )
    max_results = _as_int(
        data.get("max_results"), name="max_results", default=5, minimum=1, maximum=10
    )
    max_fetch_chars = _as_int(
        data.get("max_fetch_chars"),
        name="max_fetch_chars",
        default=4000,
        minimum=200,
        maximum=20000,
    )
    max_fetch_bytes = _as_int(
        data.get("max_fetch_bytes"),
        name="max_fetch_bytes",
        default=2_000_000,
        minimum=1024,
        maximum=10_000_000,
    )
    max_calls_per_turn = _as_int(
        data.get("max_calls_per_turn"),
        name="max_calls_per_turn",
        default=8,
        minimum=1,
        maximum=50,
    )
    cache_ttl_s = _as_int(
        data.get("cache_ttl_s"), name="cache_ttl_s", default=300, minimum=0, maximum=3600
    )
    cache_max_entries = _as_int(
        data.get("cache_max_entries"),
        name="cache_max_entries",
        default=128,
        minimum=1,
        maximum=1000,
    )
    browser = _as_browser(data.get("browser"))
    fetch_render = _as_fetch_render(data.get("fetch_render"))

    if provider in PROVIDERS_REQUIRING_BASE_URL and not base_url:
        raise ConfigError(f"web.base_url: обязателен для провайдера {provider}")
    if provider in PROVIDERS_REQUIRING_KEY and not api_key_env:
        raise ConfigError(f"web.api_key_env: обязателен для провайдера {provider}")

    return WebConfig(
        enabled=enabled,
        provider=provider,
        base_url=base_url,
        api_key_env=api_key_env,
        timeout_s=timeout_s,
        max_results=max_results,
        max_fetch_chars=max_fetch_chars,
        max_fetch_bytes=max_fetch_bytes,
        max_calls_per_turn=max_calls_per_turn,
        cache_ttl_s=cache_ttl_s,
        cache_max_entries=cache_max_entries,
        browser=browser,
        fetch_render=fetch_render,
    )
