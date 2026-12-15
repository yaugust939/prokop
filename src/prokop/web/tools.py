"""Инструменты набора ``web``: ``web_search`` и ``web_fetch``.

Контракт модели:

- ``web_search(query, limit=5)`` → JSON-массив
  ``[{title, url, snippet, published_at}]`` либо ``{"error": "..."}``;
- ``web_fetch(url, max_chars=4000)`` → JSON-объект
  ``{"title", "text", "url", "truncated"}`` либо ``{"error": "..."}``.

Исключения наружу не выходят: любая ошибка (выключенный веб, SSRF-блок,
таймаут, HTTP-ошибка, лимит K, кривой аргумент) превращается в JSON с полем
``error``. Эффективные лимиты — ``min(запрошенное, config.max_*)``.
Регистрация — на импорте и через идемпотентную :func:`register_tools`.
"""

from __future__ import annotations

import json
import time
from typing import Any, Optional
from urllib.parse import urlsplit

from prokop.logging_setup import get_logger
from prokop.security.redact import mask_text
from prokop.tools.registry import ToolRegistry, get_registry, register
from prokop.web.config import WebConfig, web_config_from_dict
from prokop.web.safety import WebError
from prokop.web.session import WebSession, clear_cache

log = get_logger("web.tools")

#: Имя набора инструментов.
TOOLSET = "web"

#: Имена инструментов.
SEARCH_TOOL = "web_search"
FETCH_TOOL = "web_fetch"

#: Лимиты аргументов (схема и валидация обработчика).
QUERY_MIN_LENGTH = 1
QUERY_MAX_LENGTH = 500
LIMIT_MIN = 1
LIMIT_MAX = 10
LIMIT_DEFAULT = 5
MAX_CHARS_MIN = 200
MAX_CHARS_MAX = 20000
MAX_CHARS_DEFAULT = 4000

SEARCH_SCHEMA: dict[str, Any] = {
    "description": (
        "Найти информацию в интернете: возвращает список результатов "
        "{title, url, snippet, published_at} с ссылками на источники. "
        "Требует web.enabled: true; запросы и ответы кэшируются в рамках "
        "сессии/хода, число вызовов на ход ограничено."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "minLength": QUERY_MIN_LENGTH,
                "maxLength": QUERY_MAX_LENGTH,
                "description": "Поисковый запрос (1..500 символов).",
            },
            "limit": {
                "type": "integer",
                "minimum": LIMIT_MIN,
                "maximum": LIMIT_MAX,
                "default": LIMIT_DEFAULT,
                "description": "Сколько результатов вернуть (1..10, по умолчанию 5).",
            },
        },
        "required": ["query"],
    },
}

FETCH_SCHEMA: dict[str, Any] = {
    "description": (
        "Прочитать веб-страницу по http/https URL и вернуть очищенный текст "
        "{title, text, url, truncated}. Приватные адреса и не-HTML/не-текст "
        "заблокированы. Требует web.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "minLength": 1,
                "description": "Абсолютный http/https URL страницы.",
            },
            "max_chars": {
                "type": "integer",
                "minimum": MAX_CHARS_MIN,
                "maximum": MAX_CHARS_MAX,
                "default": MAX_CHARS_DEFAULT,
                "description": (
                    "Максимум символов текста (200..20000, по умолчанию 4000)."
                ),
            },
        },
        "required": ["url"],
    },
}

#: Тестовые/интеграционные переопределения (конфиг, HTTP-клиент, резолвер,
#: браузерный драйвер).
_RUNTIME: dict[str, Any] = {
    "config": None,
    "client": None,
    "resolver": None,
    "search_func": None,
    "fetch_func": None,
    "browser_driver": None,
}


def configure_web_tools(
    *,
    config: Optional[WebConfig] = None,
    client: Optional[Any] = None,
    resolver: Optional[Any] = None,
    search_func: Optional[Any] = None,
    fetch_func: Optional[Any] = None,
    browser_driver: Optional[Any] = None,
) -> None:
    """Подменить зависимости веб-инструментов (для тестов и интеграции)."""
    _RUNTIME["config"] = config
    _RUNTIME["client"] = client
    _RUNTIME["resolver"] = resolver
    _RUNTIME["search_func"] = search_func
    _RUNTIME["fetch_func"] = fetch_func
    _RUNTIME["browser_driver"] = browser_driver


def reset_web_tools() -> None:
    """Сбросить переопределения и кэш веб-инструментов."""
    for key in _RUNTIME:
        _RUNTIME[key] = None
    clear_cache()


def load_web_config() -> WebConfig:
    """Прочитать секцию ``web`` из ``config.yaml`` активного профиля.

    Схема ``Config`` ядра пока не содержит типизированного поля ``web``,
    поэтому секция читается из YAML напрямую и разбирается строго через
    :func:`web_config_from_dict` (отсутствие секции → ``WebConfig()`` с
    ``enabled=false``).
    """
    override = _RUNTIME.get("config")
    if isinstance(override, WebConfig):
        return override
    try:
        import yaml

        from prokop.config import config_path
        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return WebConfig()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — конфигурация недоступна
        raise WebError(
            f"не удалось прочитать конфигурацию профиля: {mask_text(str(exc))}"
        )
    section = data.get("web") if isinstance(data, dict) else None
    try:
        return web_config_from_dict(section)
    except Exception as exc:  # noqa: BLE001 — ConfigError → ошибка инструмента
        raise WebError(mask_text(str(exc)))


def _make_session(config: WebConfig) -> WebSession:
    return WebSession(
        config,
        search_func=_RUNTIME.get("search_func"),
        fetch_func=_RUNTIME.get("fetch_func"),
        browser_driver=_RUNTIME.get("browser_driver"),
        client=_RUNTIME.get("client"),
        resolver=_RUNTIME.get("resolver") or None,
    )


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


async def handle_web_search(query: str = "", limit: int = LIMIT_DEFAULT, **_: Any) -> str:
    """Обработчик ``web_search``: JSON-массив результатов или ``{"error"}``."""
    started = time.monotonic()
    provider = ""
    try:
        config = load_web_config()
        provider = config.provider
        if not isinstance(query, str) or not query.strip():
            return _error(
                "web_search: query должен быть непустой строкой (1..500 символов)"
            )
        if len(query) > QUERY_MAX_LENGTH:
            return _error("web_search: query длиннее 500 символов")
        if limit is None:
            limit = LIMIT_DEFAULT
        if isinstance(limit, bool) or not isinstance(limit, int):
            return _error("web_search: limit должен быть целым числом 1..10")
        if limit < LIMIT_MIN or limit > LIMIT_MAX:
            return _error("web_search: limit должен быть в диапазоне 1..10")
        session = _make_session(config)
        outcome = await session.search(query, limit)
    except WebError as exc:
        message = mask_text(str(exc))
        log.warning("web_search provider=%s error=%s", provider, message)
        return _error(message)
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("web_search provider=%s error=%s", provider, type(exc).__name__)
        return _error(f"web_search: внутренняя ошибка ({type(exc).__name__})")
    results = outcome.data
    if not results:
        log.warning("web_search provider=%s error=empty", provider)
        return _error(f"поиск не дал результатов: {provider}")
    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "web_search provider=%s results=%d cached=%s ms=%d",
        provider,
        len(results),
        bool(outcome.cached),
        elapsed_ms,
    )
    return json.dumps(results, ensure_ascii=False)


async def handle_web_fetch(url: str = "", max_chars: int = MAX_CHARS_DEFAULT, **_: Any) -> str:
    """Обработчик ``web_fetch``: JSON-объект страницы или ``{"error"}``."""
    started = time.monotonic()
    host = ""
    try:
        config = load_web_config()
        if not isinstance(url, str) or not url.strip():
            return _error("web_fetch: url обязателен")
        url_text = url.strip()
        try:
            host = urlsplit(url_text).hostname or ""
        except ValueError:
            host = ""
        if max_chars is None:
            max_chars = MAX_CHARS_DEFAULT
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            return _error("web_fetch: max_chars должен быть целым числом 200..20000")
        if max_chars < MAX_CHARS_MIN or max_chars > MAX_CHARS_MAX:
            return _error("web_fetch: max_chars должен быть в диапазоне 200..20000")
        session = _make_session(config)
        outcome = await session.fetch(url_text, max_chars)
    except WebError as exc:
        message = mask_text(str(exc))
        log.warning("web_fetch host=%s error=%s", host, message)
        return _error(message)
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("web_fetch host=%s error=%s", host, type(exc).__name__)
        return _error(f"web_fetch: внутренняя ошибка ({type(exc).__name__})")
    payload = outcome.data
    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info(
        "web_fetch host=%s chars=%d truncated=%s cached=%s ms=%d",
        host,
        len(payload.get("text", "")),
        bool(payload.get("truncated", False)),
        bool(outcome.cached),
        elapsed_ms,
    )
    return json.dumps(payload, ensure_ascii=False)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать ``web_search``/``web_fetch`` (идемпотентно)."""
    reg = registry or get_registry()
    for name, schema, handler in (
        (SEARCH_TOOL, SEARCH_SCHEMA, handle_web_search),
        (FETCH_TOOL, FETCH_SCHEMA, handle_web_fetch),
    ):
        if reg.get(name) is None:
            register(name, TOOLSET, schema, handler, registry=reg)


register_tools()
