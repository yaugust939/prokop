"""Браузерный провайдер поиска (Bing/Chromium) и JS-рендер страниц.

Провайдер ``browser`` выбирается явно (``web.provider: browser``) и
использует Playwright/Chromium через ленивый импорт: верхний уровень модуля
``playwright`` не импортирует, автоскачивания браузера нет. Без extra
``browser`` вызов даёт :class:`WebError` с подсказкой
``pip install 'prokop[browser]'`` и ``playwright install chromium``.

JS-рендер ``web_fetch`` включается режимом ``web.fetch_render``:

- ``off`` — поведение 0.16.0 (только ``fetch_http``);
- ``fallback`` — сначала ``fetch_http``; рендер браузером только если
  HTTP-ответ успешен и ``len(text.strip()) < RENDER_FALLBACK_MIN_CHARS``
  (ошибки HTTP-пути пробрасываются без фолбэка);
- ``always`` — сразу браузер.

Безопасность браузерного пути (без Playwright, тестируется отдельно):

- стартовый URL и финальный ``page.url`` проверяются :class:`BrowserGuard`
  (``validate_url`` + ``check_public_host`` с инъектируемым резолвером);
- каждый запрос страницы (навигация, редиректы, субресурсы) проходит
  route-хендлер: неразрешённые URL абортируются с фиксацией причины,
  ресурсы ``image/media/font`` абортируются без загрузки;
- блокировка навигации/субресурса на приватный адрес — ``WebBlockedError``;
- ошибки Playwright наружу не выходят: только маскированные сообщения без
  query/тела страницы.

Один браузер и один контекст на вызов; закрытие — в ``finally``. Пул
контекстов/фолбэк ``web.fallback: browser`` не делаются.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Protocol
from urllib.parse import parse_qs, quote_plus, urlsplit

import httpx

from prokop.web.config import (
    FETCH_RENDER_MODES,
    BrowserConfig,
    WebConfig,
)
from prokop.web.html_text import extract_text
from prokop.web.providers import (
    _clean_text,
    _effective_limit,
    _fetch_max_chars,
    _valid_result_url,
    fetch_http,
)
from prokop.web.safety import (
    WebBlockedError,
    WebError,
    check_public_host,
    resolve_host,
    validate_url,
)

#: Bing-совместимый шаблон поиска по умолчанию (``{query}`` → quote_plus).
BING_SEARCH_URL = "https://www.bing.com/search?q={query}"

#: Селектор контейнера результатов Bing, который ждём после навигации.
BING_WAIT_SELECTOR = "#b_results"

#: Локаль браузерного контекста.
BROWSER_LOCALE = "ru-RU"

#: Размер viewport браузерного контекста.
BROWSER_VIEWPORT = {"width": 1366, "height": 768}

#: Типы ресурсов, которые не загружаются (абортируются без причины).
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})

#: Минимум символов текста HTTP-ответа, при котором фолбэк рендера не нужен.
RENDER_FALLBACK_MIN_CHARS = 200

#: Потолок HTML, забираемого из браузера (символы).
MAX_BROWSER_HTML_CHARS = 2_000_000

#: Потолок ожидания селектора/networkidle (мс).
_MAX_WAIT_MS = 5000

#: Подсказка установки Playwright (без значений ключей и секретов).
_PLAYWRIGHT_HINT = (
    "установите extra browser (pip install 'prokop[browser]') "
    "и playwright install chromium"
)


@dataclass(frozen=True)
class RenderedPage:
    """Результат рендера страницы браузером."""

    url: str
    html: str
    truncated: bool = False


class BrowserDriver(Protocol):
    """Драйвер рендера страницы (Playwright в бою, фейк в тестах)."""

    async def render_page(
        self,
        url: str,
        *,
        config: BrowserConfig,
        wait_selector: str | None = None,
        resolver: Callable[[str], Iterable[str]] = resolve_host,
    ) -> RenderedPage: ...


def _playwright_missing_error(kind: str) -> WebError:
    if kind == "fetch":
        return WebError(f"для JS-рендера нужен playwright: {_PLAYWRIGHT_HINT}")
    return WebError(f"для браузерного провайдера нужен playwright: {_PLAYWRIGHT_HINT}")


def _import_playwright(kind: str = "search") -> Any:
    """Ленивый импорт ``playwright.async_api.async_playwright``.

    ``ImportError`` → :class:`WebError` с подсказкой (поиск или JS-рендер).
    ``kind``: ``"search"`` — браузерный провайдер поиска, ``"fetch"`` — JS-рендер.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        raise _playwright_missing_error(kind)
    return async_playwright


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, asyncio.TimeoutError):
        return True
    return type(exc).__name__ == "TimeoutError"


class BrowserGuard:
    """SSRF-проверки браузерного пути: навигация и субресурсы (без Playwright).

    ``check_url`` — ``validate_url`` + ``check_public_host`` (исключение
    ``WebBlockedError``). ``is_allowed`` — только http/https и публичный хост
    (иначе ``False`` без исключения). Route-хендлер абортирует неразрешённые
    запросы и фиксирует первую причину в ``blocked_reason``.
    """

    def __init__(self, resolver: Callable[[str], Iterable[str]] = resolve_host) -> None:
        self.resolver = resolver
        self.blocked_reason: str | None = None

    def check_url(self, url: str) -> str:
        """Полная SSRF-проверка URL; ошибка — ``WebBlockedError``."""
        validate_url(url)
        return check_public_host(url, resolver=self.resolver)

    def is_allowed(self, url: Any) -> bool:
        """Разрешён ли URL: только http/https и публичный хост, без исключений."""
        if not isinstance(url, str) or not url.strip():
            return False
        try:
            self.check_url(url)
        except WebBlockedError:
            return False
        except Exception:  # noqa: BLE001 — сбой резолвера считаем запретом
            return False
        return True

    async def handle_route(self, route: Any) -> None:
        """Route-хендлер Playwright: пускать только разрешённые запросы."""
        request = getattr(route, "request", None)
        url = str(getattr(request, "url", "") or "")
        resource_type = str(getattr(request, "resource_type", "") or "").lower()
        if resource_type in BLOCKED_RESOURCE_TYPES:
            await _maybe_await(route.abort())
            return
        try:
            self.check_url(url)
        except WebBlockedError as exc:
            if self.blocked_reason is None:
                self.blocked_reason = str(exc)
            await _maybe_await(route.abort())
            return
        await _maybe_await(route.continue_())


class PlaywrightDriver:
    """Драйвер рендера на Playwright/Chromium (один браузер и контекст на вызов)."""

    async def render_page(
        self,
        url: str,
        *,
        config: BrowserConfig,
        wait_selector: str | None = None,
        resolver: Callable[[str], Iterable[str]] = resolve_host,
    ) -> RenderedPage:
        kind = "search" if wait_selector else "fetch"
        timeout_s = float(config.timeout_s)
        timeout_message = f"таймаут браузера ({timeout_s:g}с)"
        try:
            async_playwright = _import_playwright(kind)
        except ImportError:
            raise _playwright_missing_error(kind)
        except WebError:
            raise
        guard = BrowserGuard(resolver)
        guard.check_url(url)
        try:
            return await asyncio.wait_for(
                self._render(
                    async_playwright,
                    url,
                    guard=guard,
                    config=config,
                    wait_selector=wait_selector,
                    timeout_message=timeout_message,
                ),
                timeout=timeout_s,
            )
        except asyncio.TimeoutError:
            raise WebError(timeout_message)

    async def _render(
        self,
        async_playwright: Any,
        url: str,
        *,
        guard: BrowserGuard,
        config: BrowserConfig,
        wait_selector: str | None,
        timeout_message: str,
    ) -> RenderedPage:
        timeout_ms = max(1, int(float(config.timeout_s) * 1000))
        wait_ms = min(timeout_ms, _MAX_WAIT_MS)
        playwright: Any = None
        browser: Any = None
        context: Any = None
        page: Any = None
        try:
            try:
                playwright = await _maybe_await(async_playwright().start())
                chromium = getattr(playwright, "chromium", None)
                browser = await _maybe_await(
                    chromium.launch(headless=bool(config.headless))
                )
                context = await _maybe_await(
                    browser.new_context(
                        locale=BROWSER_LOCALE, viewport=dict(BROWSER_VIEWPORT)
                    )
                )
                page = await _maybe_await(context.new_page())
                await _maybe_await(page.route("**/*", guard.handle_route))
                try:
                    await _maybe_await(
                        page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                    )
                except Exception as exc:
                    if guard.blocked_reason:
                        raise WebBlockedError(guard.blocked_reason)
                    if _is_timeout_error(exc):
                        raise WebError(timeout_message)
                    raise WebError("браузер: не удалось открыть страницу")
                if wait_selector:
                    try:
                        await _maybe_await(
                            page.wait_for_selector(wait_selector, timeout=wait_ms)
                        )
                    except Exception:
                        pass
                else:
                    try:
                        await _maybe_await(
                            page.wait_for_load_state("networkidle", timeout=wait_ms)
                        )
                    except Exception:
                        pass
                if guard.blocked_reason:
                    raise WebBlockedError(guard.blocked_reason)
                final_url = str(getattr(page, "url", "") or url)
                try:
                    html = await _maybe_await(page.content())
                except Exception as exc:
                    if _is_timeout_error(exc):
                        raise WebError(timeout_message)
                    raise WebError("браузер: ошибка рендера")
                if not isinstance(html, str):
                    html = str(html or "")
                truncated = False
                if len(html) > MAX_BROWSER_HTML_CHARS:
                    html = html[:MAX_BROWSER_HTML_CHARS]
                    truncated = True
                return RenderedPage(url=final_url or url, html=html, truncated=truncated)
            except (WebError, WebBlockedError):
                raise
            except Exception as exc:
                if guard.blocked_reason:
                    raise WebBlockedError(guard.blocked_reason)
                if _is_timeout_error(exc):
                    raise WebError(timeout_message)
                raise WebError("браузер: ошибка рендера")
        finally:
            for closer in (
                getattr(page, "close", None),
                getattr(context, "close", None),
                getattr(browser, "close", None),
            ):
                if callable(closer):
                    try:
                        await _maybe_await(closer())
                    except Exception:  # noqa: BLE001 — закрытие не маскирует ошибку
                        pass
            if playwright is not None:
                stop = getattr(playwright, "stop", None)
                if callable(stop):
                    try:
                        await _maybe_await(stop())
                    except Exception:  # noqa: BLE001
                        pass


# --- Разбор выдачи Bing ------------------------------------------------------

#: Пустые (void) HTML-теги: не увеличивают глубину захвата текста.
_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


def _decode_bing_u(value: str) -> str:
    """Раскрыть параметр ``u`` редиректа ``bing.com/ck/a`` (``a1<base64url>``)."""
    raw = (value or "").strip()
    if not raw.startswith("a1"):
        return ""
    payload = raw[2:]
    if not payload:
        return ""
    padded = payload + "=" * (-len(payload) % 4)
    try:
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
    except Exception:  # noqa: BLE001 — битый base64 → нет цели
        return ""
    try:
        return decoded.decode("utf-8")
    except UnicodeDecodeError:
        return ""


def _decode_bing_href(href: str) -> str:
    """Раскрыть редирект ``bing.com/ck/a?...&u=a1...`` в целевой URL."""
    value = (href or "").strip()
    if not value:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    host = (parsed.hostname or "").lower()
    if (host == "bing.com" or host.endswith(".bing.com")) and parsed.path.startswith(
        "/ck/a"
    ):
        # Редирект Bing: раскрываем только валидный target; битый u — нет цели.
        target = parse_qs(parsed.query).get("u", [""])[0]
        return _decode_bing_u(target) if target else ""
    return value


class _BingResultsParser(HTMLParser):
    """Парсер HTML-выдачи Bing: ``li.b_algo`` → ``h2 a`` + первый ``p``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._li_depth = 0
        self._current: dict[str, str] | None = None
        self._current_depth = 0
        self._title_done = False
        self._snippet_done = False
        self._h2_depth = 0
        self._capture: str | None = None
        self._capture_depth = 0
        self._capture_href = ""
        self._buf: list[str] = []

    def _begin_capture(self, kind: str, href: str = "") -> None:
        self._capture = kind
        self._capture_depth = 1
        self._capture_href = href
        self._buf = []

    def handle_starttag(self, tag: str, attrs) -> None:
        name = tag.lower()
        attrs_map = {str(key).lower(): (value or "") for key, value in attrs}
        if name == "li":
            self._li_depth += 1
            if self._current is None:
                classes = set(attrs_map.get("class", "").split())
                if "b_algo" in classes:
                    self._current = {
                        "title": "",
                        "url": "",
                        "snippet": "",
                        "published_at": "",
                    }
                    self._current_depth = self._li_depth
                    self._title_done = False
                    self._snippet_done = False
                    self._h2_depth = 0
        if self._capture is not None:
            if name not in _VOID_TAGS:
                self._capture_depth += 1
            return
        if self._current is None:
            return
        if name == "h2":
            self._h2_depth += 1
            return
        if name == "a" and self._h2_depth > 0 and not self._title_done:
            self._begin_capture("title", attrs_map.get("href", ""))
            return
        if name == "p" and not self._snippet_done:
            self._begin_capture("snippet")

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if self._capture is not None:
            if name in _VOID_TAGS:
                return
            self._capture_depth -= 1
            if self._capture_depth > 0:
                return
            kind = self._capture
            self._capture = None
            text = _clean_text("".join(self._buf))
            self._buf = []
            if self._current is None:
                return
            if kind == "title":
                self._title_done = True
                url = _valid_result_url(_decode_bing_href(self._capture_href))
                if url and text:
                    self._current["title"] = text
                    self._current["url"] = url
            elif kind == "snippet":
                self._snippet_done = True
                if text and not self._current["snippet"]:
                    self._current["snippet"] = text
            return
        if self._current is not None and name == "h2":
            if self._h2_depth > 0:
                self._h2_depth -= 1
            return
        if name == "li":
            if self._current is not None and self._li_depth == self._current_depth:
                self._finish_item()
            if self._li_depth > 0:
                self._li_depth -= 1

    def _finish_item(self) -> None:
        item = self._current
        self._current = None
        self._title_done = False
        self._snippet_done = False
        self._h2_depth = 0
        if not item:
            return
        if item["url"] and item["title"]:
            self.results.append(item)


def parse_bing(html: str) -> list[dict[str, str]]:
    """Разобрать HTML-выдачу Bing в список ``{title, url, snippet, published_at}``.

    Берутся только ``li`` с классом-токеном ``b_algo``; заголовок и URL —
    первый ``h2 a`` (редиректы ``bing.com/ck/a?...&u=a1...`` раскрываются),
    сниппет — первый ``p`` внутри ``li``. В результаты попадают только
    валидные ``http/https`` URL; пустая выдача → ``[]``.
    """
    parser = _BingResultsParser()
    try:
        parser.feed(html if isinstance(html, str) else str(html or ""))
        parser.close()
    except Exception:  # noqa: BLE001 — битый HTML не роняет поиск
        return parser.results
    return parser.results


# --- Поиск и рендер ----------------------------------------------------------


def _timeout_seconds(browser_config: BrowserConfig) -> float:
    return float(browser_config.timeout_s)


def _timeout_message(browser_config: BrowserConfig) -> str:
    return f"таймаут браузера ({_timeout_seconds(browser_config):g}с)"


async def search_browser(
    query: str,
    *,
    config: WebConfig | None = None,
    driver: BrowserDriver | None = None,
    resolver: Callable[[str], Iterable[str]] = resolve_host,
    limit: int | None = None,
) -> list[dict[str, str]]:
    """Поиск через браузерный провайдер (Bing/Chromium).

    Стартовый URL собирается подстановкой ``quote_plus(query)`` в
    ``web.browser.search_url`` (или :data:`BING_SEARCH_URL`), до запуска
    драйвера проверяется ``BrowserGuard``. Финальный ``page.url`` проверяется
    повторно. Пустая выдача → ``WebError("поиск: пустой результат")``.
    """
    cfg = config or WebConfig()
    if not isinstance(query, str) or not query.strip():
        raise WebError("поиск: пустой запрос")
    effective_limit = _effective_limit(limit, cfg)
    browser_cfg = cfg.browser
    template = browser_cfg.search_url or BING_SEARCH_URL
    start_url = template.replace("{query}", quote_plus(query))

    guard = BrowserGuard(resolver)
    guard.check_url(start_url)

    active_driver: BrowserDriver = driver if driver is not None else PlaywrightDriver()
    try:
        page = await asyncio.wait_for(
            active_driver.render_page(
                start_url,
                config=browser_cfg,
                wait_selector=BING_WAIT_SELECTOR,
                resolver=resolver,
            ),
            timeout=_timeout_seconds(browser_cfg),
        )
    except asyncio.TimeoutError:
        raise WebError(_timeout_message(browser_cfg))
    except (WebError, WebBlockedError):
        raise
    except Exception:  # noqa: BLE001 — ошибки драйвера маскируются
        raise WebError("поиск: ошибка браузера")

    final_url = str(getattr(page, "url", "") or start_url)
    guard.check_url(final_url)
    html = getattr(page, "html", "")
    if not isinstance(html, str):
        html = str(html or "")
    results = parse_bing(html)
    if not results:
        raise WebError("поиск: пустой результат")
    return results[:effective_limit]


async def render_browser(
    url: str,
    *,
    config: WebConfig | None = None,
    driver: BrowserDriver | None = None,
    resolver: Callable[[str], Iterable[str]] = resolve_host,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Отрисовать страницу браузером и вернуть ``{url, title, text, truncated}``.

    Стартовый и финальный URL проверяются ``BrowserGuard`` до/после рендера;
    HTML очищается :func:`prokop.web.html_text.extract_text` до ``max_chars``
    (потолок — ``web.max_fetch_chars``).
    """
    cfg = config or WebConfig()
    char_limit = _fetch_max_chars(max_chars, cfg)
    browser_cfg = cfg.browser
    guard = BrowserGuard(resolver)
    checked_url = guard.check_url(url)

    active_driver: BrowserDriver = driver if driver is not None else PlaywrightDriver()
    try:
        page = await asyncio.wait_for(
            active_driver.render_page(
                checked_url,
                config=browser_cfg,
                resolver=resolver,
            ),
            timeout=_timeout_seconds(browser_cfg),
        )
    except asyncio.TimeoutError:
        raise WebError(_timeout_message(browser_cfg))
    except (WebError, WebBlockedError):
        raise
    except Exception:  # noqa: BLE001 — ошибки драйвера маскируются
        raise WebError("fetch: ошибка браузера")

    final_url = str(getattr(page, "url", "") or checked_url)
    guard.check_url(final_url)
    html = getattr(page, "html", "")
    if not isinstance(html, str):
        html = str(html or "")
    extracted = extract_text(html, max_chars=char_limit)
    page_truncated = bool(getattr(page, "truncated", False))
    return {
        "url": final_url,
        "title": extracted.title,
        "text": extracted.text,
        "truncated": bool(extracted.truncated or page_truncated),
    }


async def fetch_page(
    url: str,
    *,
    config: WebConfig | None = None,
    client: httpx.AsyncClient | None = None,
    resolver: Callable[[str], Iterable[str]] = resolve_host,
    driver: BrowserDriver | None = None,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Прочитать страницу с учётом режима ``web.fetch_render``.

    - ``off`` — только :func:`prokop.web.providers.fetch_http` (путь 0.16.0);
    - ``fallback`` — сначала ``fetch_http``; если ответ успешен и очищенного
      текста меньше :data:`RENDER_FALLBACK_MIN_CHARS` — рендер браузером;
      ошибки HTTP-пути (``WebError``/``WebBlockedError``) пробрасываются без
      фолбэка;
    - ``always`` — сразу :func:`render_browser` (HTTP-вызов не делается).
    """
    cfg = config or WebConfig()
    mode = cfg.fetch_render
    if mode not in FETCH_RENDER_MODES:
        raise WebError("fetch: неизвестный режим fetch_render")
    if mode == "always":
        return await render_browser(
            url,
            config=cfg,
            driver=driver,
            resolver=resolver,
            max_chars=max_chars,
        )
    if mode == "fallback":
        result = await fetch_http(
            url,
            config=cfg,
            client=client,
            resolver=resolver,
            max_chars=max_chars,
        )
        text = result.get("text")
        if isinstance(text, str) and len(text.strip()) >= RENDER_FALLBACK_MIN_CHARS:
            return result
        return await render_browser(
            url,
            config=cfg,
            driver=driver,
            resolver=resolver,
            max_chars=max_chars,
        )
    return await fetch_http(
        url,
        config=cfg,
        client=client,
        resolver=resolver,
        max_chars=max_chars,
    )
