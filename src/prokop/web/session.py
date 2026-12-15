"""Сессия веб-инструментов: кэш in-process, лимит K, гейт ``enabled``.

Кэш — только в памяти процесса (``OrderedDict``), на диск не пишется:

- ключ поиска: ``(owner, "search", provider, base_url, query.casefold().strip(), limit)``;
  для браузерного провайдера ``browser`` вместо ``base_url`` — источник
  ``browser.search_url or BING_SEARCH_URL``;
- ключ чтения: ``(owner, "fetch", url, max_chars)``;
- ``owner`` — ``session_id`` (стабилен в chat/gateway) или ``turn_id``;
  без ``session_id`` кэш живёт в пределах хода;
- TTL ``cache_ttl_s`` (0 — кэш выключен), размер ≤ ``cache_max_entries``,
  глобально ≤ 512 записей;
- счётчик вызовов K (``max_calls_per_turn``) живёт в области хода
  (:mod:`prokop.tools.scope`) и учитывает в том числе кэш-хиты; на новом ходе
  счётчик начинается с нуля;
- ``enabled=false`` — ошибка без сети.

Диспетчеризация по умолчанию (без явных ``search_func``/``fetch_func``):
поиск — :func:`prokop.web.browser.search_browser` для ``provider="browser"``,
иначе :func:`prokop.web.providers.search_http`; чтение — ``fetch_http`` при
``fetch_render="off"``, иначе :func:`prokop.web.browser.fetch_page`
(``off|fallback|always``; браузерный путь — через ``browser_driver``).
"""

from __future__ import annotations

import copy
import os
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Optional

from prokop.tools.scope import current_turn_scope
from prokop.web.browser import BING_SEARCH_URL, fetch_page, search_browser
from prokop.web.config import PROVIDERS_REQUIRING_KEY, WebConfig
from prokop.web.providers import fetch_http, search_http
from prokop.web.safety import WebError

#: Глобальный потолок кэша (записей) в процессе.
MAX_GLOBAL_CACHE_ENTRIES = 512

#: Владелец кэша для вызовов вне привязанного хода.
DIRECT_CACHE_OWNER = "__direct__"

_CACHE_LOCK = threading.Lock()
_GLOBAL_CACHE: "OrderedDict[tuple[Any, ...], tuple[float, Any]]" = OrderedDict()


@dataclass
class WebOutcome:
    """Результат веб-операции: данные и признак попадания в кэш."""

    data: Any
    cached: bool = False


def clear_cache() -> int:
    """Очистить глобальный кэш веба; вернуть число удалённых записей."""
    with _CACHE_LOCK:
        count = len(_GLOBAL_CACHE)
        _GLOBAL_CACHE.clear()
        return count


def cache_size() -> int:
    """Текущее число записей в глобальном кэше."""
    with _CACHE_LOCK:
        return len(_GLOBAL_CACHE)


class WebSession:
    """Сессия веб-инструментов поверх HTTP- и браузерного провайдеров."""

    def __init__(
        self,
        config: Optional[WebConfig] = None,
        *,
        search_func: Optional[Callable[..., Awaitable[Any]]] = None,
        fetch_func: Optional[Callable[..., Awaitable[Any]]] = None,
        browser_driver: Optional[Any] = None,
        client: Optional[Any] = None,
        resolver: Optional[Callable[[str], Any]] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.config = config or WebConfig()
        self._search_func = search_func
        self._fetch_func = fetch_func
        self._browser_driver = browser_driver
        self._client = client
        self._resolver = resolver
        self._env = env

    # --- служебное ------------------------------------------------------

    def _require_enabled(self) -> None:
        if not self.config.enabled:
            raise WebError("веб-инструменты выключены (web.enabled: false)")

    def _consume_call(self) -> None:
        scope = current_turn_scope()
        if scope is None:
            return
        limit = int(self.config.max_calls_per_turn)
        if scope.calls >= limit:
            raise WebError(
                f"лимит вызовов веб-инструментов на ход исчерпан (K={limit})"
            )
        scope.calls += 1

    def _owner(self) -> str:
        scope = current_turn_scope()
        if scope is None:
            return DIRECT_CACHE_OWNER
        return scope.session_id or scope.turn_id or DIRECT_CACHE_OWNER

    def _cache_get(self, key: tuple[Any, ...]) -> Any:
        ttl = float(self.config.cache_ttl_s)
        if ttl <= 0:
            return None
        now = time.monotonic()
        with _CACHE_LOCK:
            entry = _GLOBAL_CACHE.get(key)
            if entry is None:
                return None
            stored_at, payload = entry
            if now - stored_at >= ttl:
                _GLOBAL_CACHE.pop(key, None)
                return None
            _GLOBAL_CACHE.move_to_end(key)
            return copy.deepcopy(payload)

    def _cache_set(self, key: tuple[Any, ...], payload: Any) -> None:
        ttl = float(self.config.cache_ttl_s)
        if ttl <= 0:
            return
        now = time.monotonic()
        limit = min(
            max(int(self.config.cache_max_entries), 1), MAX_GLOBAL_CACHE_ENTRIES
        )
        with _CACHE_LOCK:
            _GLOBAL_CACHE[key] = (now, copy.deepcopy(payload))
            _GLOBAL_CACHE.move_to_end(key)
            for existing_key in list(_GLOBAL_CACHE):
                stored_at, _ = _GLOBAL_CACHE[existing_key]
                if now - stored_at >= ttl:
                    _GLOBAL_CACHE.pop(existing_key, None)
            while len(_GLOBAL_CACHE) > limit:
                _GLOBAL_CACHE.popitem(last=False)
            while len(_GLOBAL_CACHE) > MAX_GLOBAL_CACHE_ENTRIES:
                _GLOBAL_CACHE.popitem(last=False)

    async def _call_search(self, query: str, limit: int) -> list[dict[str, str]]:
        if self._search_func is not None:
            kwargs: dict[str, Any] = {
                "config": self.config,
                "limit": limit,
                "env": self._env,
            }
            if self._client is not None:
                kwargs["client"] = self._client
            return await self._search_func(query, **kwargs)
        if self.config.provider == "browser":
            browser_kwargs: dict[str, Any] = {
                "config": self.config,
                "limit": limit,
            }
            if self._browser_driver is not None:
                browser_kwargs["driver"] = self._browser_driver
            if self._resolver is not None:
                browser_kwargs["resolver"] = self._resolver
            return await search_browser(query, **browser_kwargs)
        kwargs = {
            "config": self.config,
            "limit": limit,
            "env": self._env,
        }
        if self._client is not None:
            kwargs["client"] = self._client
        return await search_http(query, **kwargs)

    async def _call_fetch(self, url: str, max_chars: int) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "config": self.config,
            "max_chars": max_chars,
        }
        if self._client is not None:
            kwargs["client"] = self._client
        if self._resolver is not None:
            kwargs["resolver"] = self._resolver
        if self._fetch_func is not None:
            return await self._fetch_func(url, **kwargs)
        if self.config.fetch_render == "off":
            return await fetch_http(url, **kwargs)
        if self._browser_driver is not None:
            kwargs["driver"] = self._browser_driver
        return await fetch_page(url, **kwargs)

    # --- публичные операции --------------------------------------------

    async def search(self, query: str, limit: Optional[int] = None) -> WebOutcome:
        """Поиск с учётом enabled, K, кэша и эффективного лимита."""
        self._require_enabled()
        self._consume_call()
        provider = self.config.provider
        maximum = int(self.config.max_results)
        effective = maximum if limit is None else min(int(limit), maximum)
        if provider in PROVIDERS_REQUIRING_KEY and self.config.api_key_env:
            environment: Mapping[str, str] = (
                os.environ if self._env is None else self._env
            )
            value = environment.get(self.config.api_key_env)
            if not isinstance(value, str) or not value.strip():
                raise WebError(
                    f"не задана переменная окружения {self.config.api_key_env} "
                    f"для провайдера {provider}"
                )
        if provider == "browser":
            source = self.config.browser.search_url or BING_SEARCH_URL
        else:
            source = self.config.base_url or ""
        key = (
            self._owner(),
            "search",
            provider,
            source,
            query.casefold().strip(),
            effective,
        )
        cached = self._cache_get(key)
        if cached is not None:
            return WebOutcome(data=cached, cached=True)
        try:
            results = await self._call_search(query, effective)
        except WebError as exc:
            if "пустой результат" in str(exc):
                raise WebError(f"поиск не дал результатов: {provider}") from exc
            raise
        if not results:
            raise WebError(f"поиск не дал результатов: {provider}")
        self._cache_set(key, results)
        return WebOutcome(data=results, cached=False)

    async def fetch(self, url: str, max_chars: Optional[int] = None) -> WebOutcome:
        """Чтение страницы с учётом enabled, K, кэша и эффективного лимита."""
        self._require_enabled()
        self._consume_call()
        maximum = int(self.config.max_fetch_chars)
        effective = maximum if max_chars is None else min(int(max_chars), maximum)
        normalized_url = url.strip()
        key = (self._owner(), "fetch", normalized_url, effective)
        cached = self._cache_get(key)
        if cached is not None:
            return WebOutcome(data=cached, cached=True)
        payload = await self._call_fetch(normalized_url, effective)
        if not isinstance(payload, dict):
            raise WebError("fetch: некорректный ответ")
        result = {
            "title": payload.get("title", ""),
            "text": payload.get("text", ""),
            "url": payload.get("url", normalized_url),
            "truncated": bool(payload.get("truncated", False)),
        }
        self._cache_set(key, result)
        return WebOutcome(data=result, cached=False)


def reset_web_state() -> None:
    """Сбросить кэш веб-инструментов (для тестов и смены окружения)."""
    clear_cache()
