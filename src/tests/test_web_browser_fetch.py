"""Тесты JS-рендера ``web_fetch`` (``web.fetch_render``) и ``BrowserGuard`` без сети.

Проверяются: режимы ``off``/``fallback``/``always`` (порог
``RENDER_FALLBACK_MIN_CHARS=200``, отсутствие фолбэка при ошибках HTTP-пути),
``render_browser`` (очистка HTML, обрезка, финальный URL), таймаут браузера,
SSRF-блокировки старта/финала (``file://``, ``javascript:``, ``chrome://``,
приватные литералы и DNS), ``BrowserGuard`` (``check_url``/``is_allowed``/
route-хендлер) и точная подсказка при отсутствии playwright для JS-рендера.
Транспорт — ``httpx.MockTransport``, драйвер и DNS — фейковые.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from prokop.web import browser as browser_mod
from prokop.web.browser import (
    RENDER_FALLBACK_MIN_CHARS,
    BrowserGuard,
    RenderedPage,
    fetch_page,
    render_browser,
)
from prokop.web.config import BrowserConfig, WebConfig
from prokop.web.providers import fetch_http
from prokop.web.safety import WebBlockedError, WebError, resolve_host

PUBLIC_IP = "93.184.216.34"
DNS = {
    "example.com": [PUBLIC_IP],
    "www.example.com": [PUBLIC_IP],
    "evil.example": ["10.0.0.5"],
    "cdn.example": [PUBLIC_IP],
}
URL = "https://example.com/page"

LONG_TEXT = "Длинный текст страницы для проверки порога фолбэка. " * 6
LONG_HTML = (
    "<html><head><title>Длинная</title></head>"
    f"<body><p>{LONG_TEXT}</p></body></html>"
)
SHORT_HTML = "<html><head><title>Загрузка</title></head><body><p>Загрузка...</p></body></html>"
RENDERED_HTML = (
    "<html><head><title>Рендер</title></head>"
    "<body><main><p>Готовый текст после JS</p></main></body></html>"
)
JS_MSG = (
    "для JS-рендера нужен playwright: установите extra browser "
    "(pip install 'prokop[browser]') и playwright install chromium"
)


def run(coro):
    return asyncio.run(coro)


class FakeResolver:
    def __init__(self, table=None):
        self.table = DNS if table is None else table
        self.calls: list[str] = []

    def __call__(self, host: str):
        self.calls.append(host)
        return self.table.get(host, [])


class FakeBrowserDriver:
    def __init__(self, page=None, error=None, delay: float = 0.0):
        self.page = page
        self.error = error
        self.delay = delay
        self.calls: list[dict] = []

    async def render_page(
        self,
        url,
        *,
        config,
        wait_selector=None,
        resolver=resolve_host,
    ):
        self.calls.append(
            {
                "url": url,
                "config": config,
                "wait_selector": wait_selector,
                "resolver": resolver,
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if callable(self.page):
            return self.page(url, wait_selector)
        return self.page


def rendered(final_url=URL, html=RENDERED_HTML, truncated: bool = False) -> RenderedPage:
    return RenderedPage(url=final_url, html=html, truncated=truncated)


def call_with_client(handler, **kwargs):
    """Выполнить ``fetch_page`` с ``MockTransport``; вернуть (результат, запросы)."""

    async def scenario():
        requests: list[httpx.Request] = []

        def recorder(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return handler(request)

        client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
        try:
            result = await fetch_page(client=client, **kwargs)
            return result, requests
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def html_response(html: str, status: int = 200):
    def handler(request):
        return httpx.Response(
            status, html=html, headers={"content-type": "text/html; charset=utf-8"}
        )

    return handler


# --- fetch_page: режим off ---------------------------------------------------


def test_fetch_page_off_uses_http_only_even_for_short_page():
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="off")
    for html in (LONG_HTML, SHORT_HTML):
        result, requests = call_with_client(
            html_response(html),
            url=URL,
            config=cfg,
            resolver=FakeResolver(),
            driver=driver,
        )
        assert len(requests) == 1
        assert driver.calls == []
        if html is SHORT_HTML:
            assert result["title"] == "Загрузка"
            assert result["text"] == "Загрузка..."
            assert result["url"] == URL
            assert result["truncated"] is False
        else:
            assert result["title"] == "Длинная"


def test_fetch_page_off_matches_fetch_http_result():
    cfg = WebConfig(fetch_render="off")
    resolver = FakeResolver()

    async def scenario():
        client1 = httpx.AsyncClient(transport=httpx.MockTransport(html_response(LONG_HTML)))
        client2 = httpx.AsyncClient(transport=httpx.MockTransport(html_response(LONG_HTML)))
        try:
            via_page = await fetch_page(
                URL, config=cfg, client=client1, resolver=resolver, max_chars=300
            )
            via_http = await fetch_http(
                URL, config=cfg, client=client2, resolver=resolver, max_chars=300
            )
        finally:
            await client1.aclose()
            await client2.aclose()
        return via_page, via_http

    via_page, via_http = asyncio.run(scenario())
    assert via_page == via_http


# --- fetch_page: режим fallback ----------------------------------------------


def test_fetch_page_fallback_uses_http_when_text_is_long_enough():
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="fallback")
    result, requests = call_with_client(
        html_response(LONG_HTML),
        url=URL,
        config=cfg,
        resolver=FakeResolver(),
        driver=driver,
    )
    assert len(requests) == 1
    assert driver.calls == []
    assert result["title"] == "Длинная"
    assert len(result["text"].strip()) >= RENDER_FALLBACK_MIN_CHARS


def test_fetch_page_fallback_renders_when_text_is_short():
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="fallback")
    resolver = FakeResolver()
    result, requests = call_with_client(
        html_response(SHORT_HTML),
        url=URL,
        config=cfg,
        resolver=resolver,
        driver=driver,
    )
    assert len(requests) == 1
    assert len(driver.calls) == 1
    call = driver.calls[0]
    assert call["url"] == URL
    assert call["config"] == cfg.browser
    assert call["wait_selector"] is None
    assert call["resolver"] is resolver
    assert result == {
        "url": URL,
        "title": "Рендер",
        "text": "Готовый текст после JS",
        "truncated": False,
    }


def test_fetch_page_fallback_threshold_boundary():
    cfg = WebConfig(fetch_render="fallback")
    resolver = FakeResolver()

    def page_of(n: int) -> str:
        return f"<html><body><p>{'a' * n}</p></body></html>"

    # 199 символов (даже с окружающими пробелами) → рендер.
    driver199 = FakeBrowserDriver(page=rendered())
    result199, _ = call_with_client(
        html_response(f"<html><body><p>  {'a' * 199}  </p></body></html>"),
        url=URL,
        config=cfg,
        resolver=resolver,
        driver=driver199,
    )
    assert len(driver199.calls) == 1
    assert result199["title"] == "Рендер"

    # 200 символов → HTTP-результат, браузер не нужен.
    driver200 = FakeBrowserDriver(page=rendered())
    result200, _ = call_with_client(
        html_response(page_of(200)),
        url=URL,
        config=cfg,
        resolver=resolver,
        driver=driver200,
    )
    assert driver200.calls == []
    assert result200["text"] == "a" * 200


@pytest.mark.parametrize(
    "handler,exception,fragment",
    [
        (
            lambda request: httpx.Response(500, html="<html>err</html>"),
            WebError,
            "HTTP 500 для example.com",
        ),
        (
            lambda request: httpx.Response(
                200,
                content=b"%PDF-1.4",
                headers={"content-type": "application/pdf"},
            ),
            WebError,
            "неподдерживаемый тип содержимого application/pdf",
        ),
        (
            lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("timeout")),
            WebError,
            "таймаут чтения",
        ),
    ],
)
def test_fetch_page_fallback_does_not_fallback_on_http_errors(handler, exception, fragment):
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="fallback", timeout_s=2)
    with pytest.raises(exception) as excinfo:
        call_with_client(
            handler,
            url=URL,
            config=cfg,
            resolver=FakeResolver(),
            driver=driver,
        )
    assert fragment in str(excinfo.value)
    assert driver.calls == []


def test_fetch_page_fallback_does_not_fallback_on_blocked_http():
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="fallback")
    with pytest.raises(WebBlockedError):
        call_with_client(
            html_response(SHORT_HTML),
            url="http://127.0.0.1/admin",
            config=cfg,
            resolver=FakeResolver(),
            driver=driver,
        )
    assert driver.calls == []

    # DNS → приватный адрес: запрос не уходит, драйвер не вызывается.
    requests_seen: list[httpx.Request] = []

    def handler(request):
        requests_seen.append(request)
        return httpx.Response(200, html=SHORT_HTML)

    with pytest.raises(WebBlockedError) as excinfo:
        call_with_client(
            handler,
            url="https://evil.example/page",
            config=cfg,
            resolver=FakeResolver(),
            driver=driver,
        )
    assert "10.0.0.5" in str(excinfo.value)
    assert requests_seen == []
    assert driver.calls == []


# --- fetch_page: режим always ------------------------------------------------


def test_fetch_page_always_renders_without_http_call():
    def forbidden(request):  # pragma: no cover - не должен вызываться
        raise AssertionError("HTTP-запрос не должен выполняться в режиме always")

    driver = FakeBrowserDriver(page=rendered(final_url="https://example.com/final"))
    cfg = WebConfig(fetch_render="always")
    resolver = FakeResolver()
    result, requests = call_with_client(
        forbidden,
        url=URL,
        config=cfg,
        resolver=resolver,
        driver=driver,
    )
    assert requests == []
    assert len(driver.calls) == 1
    assert driver.calls[0]["wait_selector"] is None
    assert result == {
        "url": "https://example.com/final",
        "title": "Рендер",
        "text": "Готовый текст после JS",
        "truncated": False,
    }
    assert "example.com" in resolver.calls


def test_fetch_page_unknown_mode_rejected():
    cfg = WebConfig(fetch_render="bogus")
    with pytest.raises(WebError) as excinfo:
        run(fetch_page(URL, config=cfg, resolver=FakeResolver()))
    assert str(excinfo.value) == "fetch: неизвестный режим fetch_render"


# --- render_browser ----------------------------------------------------------


def test_render_browser_extracts_title_text_and_flags():
    cfg = WebConfig()
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=rendered())
    result = run(
        render_browser(URL, config=cfg, driver=driver, resolver=resolver)
    )
    assert result == {
        "url": URL,
        "title": "Рендер",
        "text": "Готовый текст после JS",
        "truncated": False,
    }
    assert driver.calls[0]["url"] == URL
    assert driver.calls[0]["config"] == cfg.browser
    assert driver.calls[0]["wait_selector"] is None


def test_render_browser_truncates_by_max_chars():
    html = f"<html><body><p>{'b' * 100}</p></body></html>"
    driver = FakeBrowserDriver(page=RenderedPage(url=URL, html=html))
    result = run(
        render_browser(
            URL,
            config=WebConfig(max_fetch_chars=50),
            driver=driver,
            resolver=FakeResolver(),
            max_chars=20,
        )
    )
    assert result["text"] == "b" * 20
    assert result["truncated"] is True

    # max_chars ограничивается web.max_fetch_chars.
    driver2 = FakeBrowserDriver(page=RenderedPage(url=URL, html=html))
    result2 = run(
        render_browser(
            URL,
            config=WebConfig(max_fetch_chars=50),
            driver=driver2,
            resolver=FakeResolver(),
            max_chars=100,
        )
    )
    assert result2["text"] == "b" * 50
    assert result2["truncated"] is True

    # Флаг truncated от драйвера (обрезка HTML браузером) сохраняется.
    driver3 = FakeBrowserDriver(
        page=RenderedPage(url=URL, html="<html><body><p>коротко</p></body></html>", truncated=True)
    )
    result3 = run(
        render_browser(URL, config=WebConfig(), driver=driver3, resolver=FakeResolver())
    )
    assert result3["text"] == "коротко"
    assert result3["truncated"] is True


@pytest.mark.parametrize("value", [0, -5, "20", True, 2.5])
def test_render_browser_invalid_max_chars(value):
    driver = FakeBrowserDriver(page=rendered())
    with pytest.raises(WebError) as excinfo:
        run(
            render_browser(
                URL, config=WebConfig(), driver=driver, resolver=FakeResolver(), max_chars=value
            )
        )
    assert "fetch: max_chars" in str(excinfo.value)
    assert driver.calls == []


def test_render_browser_timeout():
    driver = FakeBrowserDriver(page=rendered(), delay=5.0)
    cfg = WebConfig(browser=BrowserConfig(timeout_s=0.05))
    with pytest.raises(WebError) as excinfo:
        run(render_browser(URL, config=cfg, driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "таймаут браузера (0.05с)"


def test_render_browser_blocks_private_final_url():
    for final_url in ("http://127.0.0.1/", "http://10.0.0.5/x", "https://evil.example/"):
        driver = FakeBrowserDriver(page=rendered(final_url=final_url))
        with pytest.raises(WebBlockedError):
            run(render_browser(URL, config=WebConfig(), driver=driver, resolver=FakeResolver()))


def test_render_browser_masks_unexpected_driver_error():
    driver = FakeBrowserDriver(error=RuntimeError("secret html body"))
    with pytest.raises(WebError) as excinfo:
        run(render_browser(URL, config=WebConfig(), driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "fetch: ошибка браузера"
    assert "secret" not in str(excinfo.value)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "ftp://example.com/file",
        "http://127.0.0.1/",
        "https://evil.example/page",
    ],
)
def test_fetch_page_always_blocks_forbidden_start_before_driver(url):
    driver = FakeBrowserDriver(page=rendered())
    cfg = WebConfig(fetch_render="always")
    with pytest.raises(WebBlockedError):
        run(
            fetch_page(
                url,
                config=cfg,
                driver=driver,
                resolver=FakeResolver(),
                client=httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        lambda request: (_ for _ in ()).throw(
                            AssertionError("HTTP не должен вызываться")
                        )
                    )
                ),
            )
        )
    assert driver.calls == []


def test_fetch_page_without_playwright_gives_exact_js_hint(monkeypatch):
    kinds: list[str] = []

    def fake_import(kind="search"):
        kinds.append(kind)
        raise ImportError("no playwright module")

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    resolver = FakeResolver()
    with pytest.raises(WebError) as excinfo:
        run(fetch_page(URL, config=WebConfig(fetch_render="always"), resolver=resolver))
    message = str(excinfo.value)
    assert message == JS_MSG
    assert "prokop[browser]" in message and "playwright install chromium" in message
    assert kinds == ["fetch"]


def test_fetch_page_fallback_without_playwright_after_short_http(monkeypatch):
    def fake_import(kind="search"):
        raise ImportError("no playwright module")

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    with pytest.raises(WebError) as excinfo:
        call_with_client(
            html_response(SHORT_HTML),
            url=URL,
            config=WebConfig(fetch_render="fallback"),
            resolver=FakeResolver(),
        )
    assert str(excinfo.value) == JS_MSG

    # Длинный HTTP-ответ в fallback не требует playwright вовсе.
    result, _ = call_with_client(
        html_response(LONG_HTML),
        url=URL,
        config=WebConfig(fetch_render="fallback"),
        resolver=FakeResolver(),
    )
    assert result["title"] == "Длинная"


# --- BrowserGuard ------------------------------------------------------------


class FakeRequest:
    def __init__(self, url, resource_type="script"):
        self.url = url
        self.resource_type = resource_type


class FakeRoute:
    def __init__(self, request):
        self.request = request
        self.continued = 0
        self.aborted = 0

    async def continue_(self):
        self.continued += 1

    async def abort(self):
        self.aborted += 1


def test_browser_guard_check_url_blocks_private_and_schemes():
    guard = BrowserGuard(FakeResolver())
    for url in (
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "https://evil.example/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "ftp://example.com/",
        "http://user:pass@example.com/",
    ):
        with pytest.raises(WebBlockedError):
            guard.check_url(url)


def test_browser_guard_check_url_allows_public_http_https():
    guard = BrowserGuard(FakeResolver())
    assert guard.check_url("https://example.com/page") == "https://example.com/page"
    assert guard.check_url("http://cdn.example/a.js") == "http://cdn.example/a.js"


def test_browser_guard_is_allowed_never_raises():
    guard = BrowserGuard(FakeResolver({**DNS, "fail.example": []}))
    assert guard.is_allowed("https://example.com/") is True
    for url in (
        "http://127.0.0.1/",
        "https://evil.example/",
        "https://fail.example/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "ftp://example.com/",
        "",
        None,
        123,
    ):
        assert guard.is_allowed(url) is False


def test_browser_guard_route_handler_blocks_private_subresource():
    guard = BrowserGuard(FakeResolver())
    route = FakeRoute(FakeRequest("http://10.0.0.1/tracker.js", "script"))
    run(guard.handle_route(route))
    assert route.aborted == 1 and route.continued == 0
    assert guard.blocked_reason is not None
    assert "10.0.0.1" in guard.blocked_reason

    # Приватный субресурс по DNS → тоже блок с причиной.
    guard2 = BrowserGuard(FakeResolver())
    route2 = FakeRoute(FakeRequest("https://evil.example/xhr", "fetch"))
    run(guard2.handle_route(route2))
    assert route2.aborted == 1 and route2.continued == 0
    assert guard2.blocked_reason is not None and "evil.example" in guard2.blocked_reason


def test_browser_guard_route_handler_continues_public_requests():
    guard = BrowserGuard(FakeResolver())
    for resource_type, url in (
        ("document", "https://example.com/page"),
        ("script", "https://cdn.example/app.js"),
        ("xhr", "https://example.com/api"),
        ("stylesheet", "https://cdn.example/site.css"),
    ):
        route = FakeRoute(FakeRequest(url, resource_type))
        run(guard.handle_route(route))
        assert route.continued == 1 and route.aborted == 0, resource_type
    assert guard.blocked_reason is None


def test_browser_guard_route_handler_aborts_images_media_fonts_silently():
    guard = BrowserGuard(FakeResolver())
    for resource_type, url in (
        ("image", "https://cdn.example/logo.png"),
        ("media", "https://cdn.example/video.mp4"),
        ("font", "https://cdn.example/font.woff2"),
        ("image", "http://127.0.0.1/tracker.png"),
    ):
        route = FakeRoute(FakeRequest(url, resource_type))
        run(guard.handle_route(route))
        assert route.aborted == 1 and route.continued == 0, resource_type
    assert guard.blocked_reason is None


def test_browser_guard_route_handler_blocks_non_http_schemes():
    guard = BrowserGuard(FakeResolver())
    for url, resource_type in (
        ("data:text/javascript,alert(1)", "script"),
        ("file:///etc/passwd", "document"),
        ("chrome://settings", "document"),
    ):
        route = FakeRoute(FakeRequest(url, resource_type))
        run(guard.handle_route(route))
        assert route.aborted == 1 and route.continued == 0
        assert guard.blocked_reason is not None
