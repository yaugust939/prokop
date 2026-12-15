"""Тесты браузерного провайдера поиска (``browser``, Bing) без сети.

Проверяются: разбор HTML-выдачи Bing (``parse_bing``: прямые ссылки,
редиректы ``bing.com/ck/a?...&u=a1...``, отброс не-http(s), пустая выдача),
``search_browser`` с фейковым драйвером (лимиты, ``search_url``, пустая
выдача, таймаут, SSRF-блокировки до драйвера и финального URL, схемы),
``PlaywrightDriver`` с фейковым модулем Playwright (настройки контекста,
закрытие в ``finally``, таймаут, маскирование ошибок, блокировка навигации
и субресурсов) и отсутствие playwright с точной подсказкой.
DNS — фейковый резолвер, сеть и браузер не используются.
"""

from __future__ import annotations

import asyncio

import pytest

from prokop.web import browser as browser_mod
from prokop.web.browser import (
    BING_SEARCH_URL,
    BING_WAIT_SELECTOR,
    BROWSER_LOCALE,
    BROWSER_VIEWPORT,
    BrowserGuard,
    PlaywrightDriver,
    RenderedPage,
    parse_bing,
    search_browser,
)
from prokop.web.config import BrowserConfig, WebConfig
from prokop.web.safety import WebBlockedError, WebError, resolve_host

PUBLIC_IP = "93.184.216.34"
DNS = {
    "www.bing.com": [PUBLIC_IP],
    "bing.com": [PUBLIC_IP],
    "search.example.org": [PUBLIC_IP],
    "example.com": [PUBLIC_IP],
    "example.org": [PUBLIC_IP],
    "evil.example": ["10.0.0.5"],
}

# ``u=a1`` + base64url("https://example.org/bing-target") без паддинга.
CK_URL = (
    "https://www.bing.com/ck/a?!&&p=abc&u="
    "a1aHR0cHM6Ly9leGFtcGxlLm9yZy9iaW5nLXRhcmdldA&ntb=1"
)

BING_HTML = f"""<!DOCTYPE html>
<html><body>
<ol id="b_results">
<li class="b_algo" data-id="">
  <h2><a href="https://example.com/page" h="ID=SERP">Example <strong>Page</strong></a></h2>
  <div class="b_caption"><p class="b_lineclamp2">Snippet   text &amp; more</p></div>
  <ul class="b_vlist"><li>вложенный пункт</li></ul>
</li>
<li class="b_algo b_algoBorder">
  <h2><a href="{CK_URL}">Bing <em>Redirect</em></a></h2>
  <p>Второй   сниппет</p>
</li>
<li class="b_algo">
  <h2><a href="javascript:alert(1)">Bad JS</a></h2>
  <p>bad</p>
</li>
<li class="b_algo">
  <h2><a href="ftp://example.net/file">Bad FTP</a></h2>
</li>
<li class="b_algo">
  <h2><a href="https://example.com/first">First</a><a href="https://example.com/second">Second</a></h2>
  <p>Первый p</p><p>Второй p</p>
</li>
<li class="b_ans"><h2><a href="https://example.com/not-algo">Not algo</a></h2></li>
<li class="b_algo">
  <h2><a href="//example.org/proto">Proto relative</a></h2>
</li>
</ol>
</body></html>"""

EXPECTED_RESULTS = [
    {
        "title": "Example Page",
        "url": "https://example.com/page",
        "snippet": "Snippet text & more",
        "published_at": "",
    },
    {
        "title": "Bing Redirect",
        "url": "https://example.org/bing-target",
        "snippet": "Второй сниппет",
        "published_at": "",
    },
    {
        "title": "First",
        "url": "https://example.com/first",
        "snippet": "Первый p",
        "published_at": "",
    },
    {
        "title": "Proto relative",
        "url": "https://example.org/proto",
        "snippet": "",
        "published_at": "",
    },
]

SEARCH_URL = "https://www.bing.com/search?q=test+query"
SEARCH_MSG = (
    "для браузерного провайдера нужен playwright: установите extra browser "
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


def make_config(**overrides):
    params = {"enabled": True, "provider": "browser"}
    params.update(overrides)
    return WebConfig(**params)


# --- parse_bing --------------------------------------------------------------


def test_parse_bing_direct_and_ck_redirect():
    assert parse_bing(BING_HTML) == EXPECTED_RESULTS


def test_parse_bing_empty_and_no_results():
    assert parse_bing("") == []
    assert parse_bing("<html><body>ничего нет</body></html>") == []
    assert parse_bing('<ol id="b_results"><li class="b_algo"></li></ol>') == []
    assert parse_bing(None) == []


def test_parse_bing_drops_invalid_ck_a_targets():
    html = (
        '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1">A</a></h2></li>'
        '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=">B</a></h2></li>'
        '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1!!!">C</a></h2></li>'
        '<li class="b_algo"><h2><a href="https://www.bing.com/ck/a?u=a1bm90LWEtdXJs">D</a></h2></li>'
    )
    # a1bm90LWEtdXJs = base64url("not-a-url") — невалидный URL, отбрасывается.
    assert parse_bing(html) == []


def test_parse_bing_requires_title_and_url():
    html = (
        '<li class="b_algo"><h2><a href="https://example.com/x"></a></h2></li>'
        '<li class="b_algo"><h2>без ссылки</h2><p>сниппет</p></li>'
        '<li class="foo b_algo bar"><h2><a href="https://example.com/ok">OK</a></h2></li>'
    )
    results = parse_bing(html)
    assert results == [
        {
            "title": "OK",
            "url": "https://example.com/ok",
            "snippet": "",
            "published_at": "",
        }
    ]


# --- search_browser ----------------------------------------------------------


def test_search_browser_returns_parsed_results_and_passes_params():
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    cfg = make_config()
    results = run(
        search_browser("test query", config=cfg, driver=driver, resolver=resolver)
    )
    assert results == EXPECTED_RESULTS
    assert len(driver.calls) == 1
    call = driver.calls[0]
    assert call["url"] == SEARCH_URL
    assert call["config"] == BrowserConfig()
    assert call["wait_selector"] == BING_WAIT_SELECTOR == "#b_results"
    assert call["resolver"] is resolver
    assert "www.bing.com" in resolver.calls


def test_search_browser_encodes_query_in_default_bing_url():
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    run(search_browser("поиск данных", config=make_config(), driver=driver, resolver=resolver))
    url = driver.calls[0]["url"]
    assert url.startswith("https://www.bing.com/search?q=")
    assert "%D0%BF%D0%BE%D0%B8%D1%81%D0%BA+%D0%B4%D0%B0%D0%BD%D0%BD%D1%8B%D1%85" in url
    assert BING_SEARCH_URL == "https://www.bing.com/search?q={query}"


def test_search_browser_uses_custom_search_url():
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    cfg = make_config(
        browser=BrowserConfig(search_url="https://search.example.org/find?q={query}")
    )
    results = run(
        search_browser("test query", config=cfg, driver=driver, resolver=resolver)
    )
    assert len(results) == 4
    assert driver.calls[0]["url"] == "https://search.example.org/find?q=test+query"


def test_search_browser_respects_limit_and_max_results():
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    cfg = make_config(max_results=3)
    assert len(run(search_browser("q", config=cfg, driver=driver, resolver=resolver))) == 3
    assert (
        len(run(search_browser("q", config=cfg, driver=driver, resolver=resolver, limit=2)))
        == 2
    )
    assert (
        len(run(search_browser("q", config=cfg, driver=driver, resolver=resolver, limit=10)))
        == 3
    )
    cfg10 = make_config(max_results=10)
    assert (
        len(run(search_browser("q", config=cfg10, driver=driver, resolver=resolver, limit=10)))
        == 4
    )


@pytest.mark.parametrize("query", ["", "   ", None, 123])
def test_search_browser_rejects_empty_query(query):
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    with pytest.raises(WebError) as excinfo:
        run(search_browser(query, config=make_config(), driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "поиск: пустой запрос"
    assert driver.calls == []


@pytest.mark.parametrize("limit", [0, 11, -1, "2", True, 2.5])
def test_search_browser_rejects_invalid_limit(limit):
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    with pytest.raises(WebError) as excinfo:
        run(
            search_browser(
                "q", config=make_config(), driver=driver, resolver=FakeResolver(), limit=limit
            )
        )
    assert "limit должен" in str(excinfo.value)
    assert driver.calls == []


def test_search_browser_empty_results_raises():
    driver = FakeBrowserDriver(
        page=RenderedPage(url=SEARCH_URL, html="<html><body>ничего</body></html>")
    )
    with pytest.raises(WebError) as excinfo:
        run(search_browser("q", config=make_config(), driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "поиск: пустой результат"
    assert len(driver.calls) == 1


def test_search_browser_timeout():
    driver = FakeBrowserDriver(
        page=RenderedPage(url=SEARCH_URL, html=BING_HTML), delay=5.0
    )
    cfg = make_config(browser=BrowserConfig(timeout_s=0.05))
    with pytest.raises(WebError) as excinfo:
        run(search_browser("q", config=cfg, driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "таймаут браузера (0.05с)"


def test_search_browser_driver_errors():
    driver = FakeBrowserDriver(error=WebError("браузер: ошибка рендера"))
    with pytest.raises(WebError) as excinfo:
        run(search_browser("q", config=make_config(), driver=driver, resolver=FakeResolver()))
    assert str(excinfo.value) == "браузер: ошибка рендера"

    blocked = FakeBrowserDriver(error=WebBlockedError("URL: адрес 10.0.0.1 не является публичным"))
    with pytest.raises(WebBlockedError):
        run(search_browser("q", config=make_config(), driver=blocked, resolver=FakeResolver()))

    masked = FakeBrowserDriver(error=RuntimeError("secret query text"))
    with pytest.raises(WebError) as excinfo:
        run(search_browser("q", config=make_config(), driver=masked, resolver=FakeResolver()))
    assert str(excinfo.value) == "поиск: ошибка браузера"
    assert "secret" not in str(excinfo.value)


def test_search_browser_blocks_private_dns_before_driver():
    resolver = FakeResolver({"www.bing.com": ["10.0.0.5"]})
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    with pytest.raises(WebBlockedError) as excinfo:
        run(search_browser("q", config=make_config(), driver=driver, resolver=resolver))
    assert "10.0.0.5" in str(excinfo.value)
    assert driver.calls == []


def test_search_browser_blocks_loopback_literal_before_driver():
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    cfg = make_config(browser=BrowserConfig(search_url="http://127.0.0.1/search?q={query}"))
    with pytest.raises(WebBlockedError) as excinfo:
        run(search_browser("q", config=cfg, driver=driver, resolver=resolver))
    assert "127.0.0.1" in str(excinfo.value)
    assert driver.calls == []
    assert resolver.calls == []


def test_search_browser_blocks_final_private_url():
    resolver = FakeResolver()
    for final_url in (
        "http://127.0.0.1/admin",
        "http://10.0.0.5/search",
        "https://evil.example/search",
    ):
        driver = FakeBrowserDriver(page=RenderedPage(url=final_url, html=BING_HTML))
        with pytest.raises(WebBlockedError):
            run(search_browser("q", config=make_config(), driver=driver, resolver=resolver))


@pytest.mark.parametrize(
    "template",
    [
        "file:///etc/passwd?q={query}",
        "javascript:alert('{query}')",
        "ftp://example.com/search?q={query}",
    ],
)
def test_search_browser_blocks_forbidden_schemes_before_driver(template):
    resolver = FakeResolver()
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))
    cfg = make_config(browser=BrowserConfig(search_url=template))
    with pytest.raises(WebBlockedError):
        run(search_browser("q", config=cfg, driver=driver, resolver=resolver))
    assert driver.calls == []


def test_search_browser_without_playwright_gives_exact_hint(monkeypatch):
    kinds: list[str] = []

    def fake_import(kind="search"):
        kinds.append(kind)
        raise ImportError("no playwright module")

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    resolver = FakeResolver()
    with pytest.raises(WebError) as excinfo:
        run(search_browser("test query", config=make_config(), resolver=resolver))
    message = str(excinfo.value)
    assert message == SEARCH_MSG
    assert "prokop[browser]" in message and "playwright install chromium" in message
    assert "test query" not in message
    assert kinds == ["search"]


def test_import_playwright_hint_for_search_and_fetch(monkeypatch):
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name.startswith("playwright"):
            raise ImportError("blocked playwright")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(WebError) as excinfo:
        browser_mod._import_playwright("search")
    assert str(excinfo.value) == SEARCH_MSG
    with pytest.raises(WebError) as excinfo:
        browser_mod._import_playwright("fetch")
    assert str(excinfo.value) == (
        "для JS-рендера нужен playwright: установите extra browser "
        "(pip install 'prokop[browser]') и playwright install chromium"
    )


# --- PlaywrightDriver с фейковым модулем Playwright --------------------------


class FakeRequest:
    def __init__(self, url, resource_type="document"):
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


class FakeContext:
    def __init__(self, page):
        self.page = page
        self.kwargs = None
        self.closed = False

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, page):
        self.page = page
        self.launch_kwargs = None
        self.context = None
        self.closed = False

    async def new_context(self, **kwargs):
        self.context = FakeContext(self.page)
        self.context.kwargs = kwargs
        return self.context

    async def close(self):
        self.closed = True


class FakePage:
    def __init__(
        self,
        html="<html><body>ok</body></html>",
        url="https://www.bing.com/search?q=test",
        goto_error=None,
        goto_delay: float = 0.0,
        goto_requests=None,
        selector_error=None,
        load_state_error=None,
        content_error=None,
    ):
        self.html = html
        self.url = url
        self.goto_error = goto_error
        self.goto_delay = goto_delay
        self.goto_requests = goto_requests or []
        self.selector_error = selector_error
        self.load_state_error = load_state_error
        self.content_error = content_error
        self.route_pattern = None
        self.route_handler = None
        self.routes: list[FakeRoute] = []
        self.goto_args = None
        self.wait_selector_args = None
        self.wait_load_state_args = None
        self.closed = False

    async def route(self, pattern, handler):
        self.route_pattern = pattern
        self.route_handler = handler

    async def goto(self, url, **kwargs):
        self.goto_args = {"url": url, **kwargs}
        if self.goto_delay:
            await asyncio.sleep(self.goto_delay)
        for request in self.goto_requests:
            route = FakeRoute(request)
            self.routes.append(route)
            await self.route_handler(route)
        if self.goto_error is not None:
            raise self.goto_error

    async def wait_for_selector(self, selector, **kwargs):
        self.wait_selector_args = {"selector": selector, **kwargs}
        if self.selector_error is not None:
            raise self.selector_error

    async def wait_for_load_state(self, state, **kwargs):
        self.wait_load_state_args = {"state": state, **kwargs}
        if self.load_state_error is not None:
            raise self.load_state_error

    async def content(self):
        if self.content_error is not None:
            raise self.content_error
        return self.html

    async def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, page, launch_error=None):
        self.page = page
        self.launch_error = launch_error
        self.browser = None

    async def launch(self, **kwargs):
        if self.launch_error is not None:
            raise self.launch_error
        self.browser = FakeBrowser(self.page)
        self.browser.launch_kwargs = kwargs
        return self.browser


class FakePlaywrightInstance:
    def __init__(self, page, launch_error=None):
        self.chromium = FakeChromium(page, launch_error=launch_error)
        self.stopped = False

    async def stop(self):
        self.stopped = True


class FakeAsyncPlaywright:
    def __init__(self, page, launch_error=None):
        self.page = page
        self.launch_error = launch_error
        self.instance = None

    def __call__(self):
        return self

    async def start(self):
        self.instance = FakePlaywrightInstance(self.page, launch_error=self.launch_error)
        return self.instance


def _patch_playwright(monkeypatch, fake):
    kinds: list[str] = []

    def fake_import(kind="search"):
        kinds.append(kind)
        return fake

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    return kinds


def test_playwright_driver_renders_and_closes_everything(monkeypatch):
    page = FakePage(
        html="<html><body>hi</body></html>",
        url="https://www.bing.com/search?q=test",
        goto_requests=[FakeRequest("https://www.bing.com/search?q=test", "document")],
    )
    fake = FakeAsyncPlaywright(page)
    kinds = _patch_playwright(monkeypatch, fake)
    driver = PlaywrightDriver()
    resolver = FakeResolver()
    result = run(
        driver.render_page(
            "https://www.bing.com/search?q=test",
            config=BrowserConfig(headless=False, timeout_s=15),
            wait_selector="#b_results",
            resolver=resolver,
        )
    )
    assert result == RenderedPage(
        url="https://www.bing.com/search?q=test",
        html="<html><body>hi</body></html>",
        truncated=False,
    )
    assert kinds == ["search"]
    assert page.route_pattern == "**/*"
    assert page.goto_args == {
        "url": "https://www.bing.com/search?q=test",
        "wait_until": "domcontentloaded",
        "timeout": 15000,
    }
    assert page.wait_selector_args == {"selector": "#b_results", "timeout": 5000}
    assert page.wait_load_state_args is None
    assert page.routes[0].continued == 1 and page.routes[0].aborted == 0
    browser = fake.instance.chromium.browser
    assert browser.launch_kwargs == {"headless": False}
    assert browser.context.kwargs == {
        "locale": BROWSER_LOCALE,
        "viewport": BROWSER_VIEWPORT,
    }
    assert BROWSER_LOCALE == "ru-RU"
    assert BROWSER_VIEWPORT == {"width": 1366, "height": 768}
    assert page.closed and browser.context.closed and browser.closed
    assert fake.instance.stopped is True


def test_playwright_driver_without_selector_waits_networkidle(monkeypatch):
    page = FakePage(html="<html><body>page</body></html>", url="https://example.com/")
    fake = FakeAsyncPlaywright(page)
    kinds = _patch_playwright(monkeypatch, fake)
    driver = PlaywrightDriver()
    result = run(
        driver.render_page(
            "https://example.com/",
            config=BrowserConfig(),
            resolver=FakeResolver(),
        )
    )
    assert result.url == "https://example.com/"
    assert kinds == ["fetch"]
    assert page.wait_selector_args is None
    assert page.wait_load_state_args == {"state": "networkidle", "timeout": 5000}
    assert page.goto_args["timeout"] == 20000
    assert fake.instance.chromium.browser.launch_kwargs == {"headless": True}


def test_playwright_driver_suppresses_wait_errors(monkeypatch):
    page = FakePage(selector_error=RuntimeError("selector timeout"))
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    result = run(
        PlaywrightDriver().render_page(
            "https://www.bing.com/search?q=test",
            config=BrowserConfig(),
            wait_selector="#b_results",
            resolver=FakeResolver(),
        )
    )
    assert result.url.startswith("https://www.bing.com/")
    assert page.closed

    page2 = FakePage(load_state_error=RuntimeError("networkidle timeout"))
    fake2 = FakeAsyncPlaywright(page2)
    _patch_playwright(monkeypatch, fake2)
    result2 = run(
        PlaywrightDriver().render_page(
            "https://example.com/",
            config=BrowserConfig(),
            resolver=FakeResolver(),
        )
    )
    assert result2.html == page2.html
    assert page2.closed


def test_playwright_driver_truncates_long_html(monkeypatch):
    monkeypatch.setattr(browser_mod, "MAX_BROWSER_HTML_CHARS", 10)
    page = FakePage(html="x" * 50, url="https://example.com/")
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    result = run(
        PlaywrightDriver().render_page(
            "https://example.com/",
            config=BrowserConfig(),
            resolver=FakeResolver(),
        )
    )
    assert result.html == "x" * 10
    assert result.truncated is True


def test_playwright_driver_timeout_closes_in_finally(monkeypatch):
    page = FakePage(goto_delay=5.0)
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://example.com/",
                config=BrowserConfig(timeout_s=0.05),
                resolver=FakeResolver(),
            )
        )
    assert str(excinfo.value) == "таймаут браузера (0.05с)"
    assert page.closed
    browser = fake.instance.chromium.browser
    assert browser is not None and browser.closed and browser.context.closed
    assert fake.instance.stopped is True


def test_playwright_driver_masks_goto_error(monkeypatch):
    page = FakePage(goto_error=RuntimeError("net::ERR secret query here"))
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://www.bing.com/search?q=secret+query",
                config=BrowserConfig(),
                wait_selector="#b_results",
                resolver=FakeResolver(),
            )
        )
    assert str(excinfo.value) == "браузер: не удалось открыть страницу"
    assert "secret" not in str(excinfo.value)
    assert page.closed and fake.instance.stopped is True


def test_playwright_driver_masks_launch_and_content_errors(monkeypatch):
    page = FakePage()
    fake = FakeAsyncPlaywright(page, launch_error=RuntimeError("boom secret"))
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://example.com/", config=BrowserConfig(), resolver=FakeResolver()
            )
        )
    assert str(excinfo.value) == "браузер: ошибка рендера"
    assert "secret" not in str(excinfo.value)
    assert fake.instance.stopped is True

    page2 = FakePage(content_error=RuntimeError("content secret"))
    fake2 = FakeAsyncPlaywright(page2)
    _patch_playwright(monkeypatch, fake2)
    with pytest.raises(WebError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://example.com/", config=BrowserConfig(), resolver=FakeResolver()
            )
        )
    assert str(excinfo.value) == "браузер: ошибка рендера"
    assert page2.closed and fake2.instance.stopped is True


def test_playwright_driver_blocks_private_navigation(monkeypatch):
    page = FakePage(
        goto_requests=[FakeRequest("http://10.0.0.1/admin", "document")],
        goto_error=RuntimeError("net::ERR_FAILED"),
    )
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebBlockedError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://example.com/", config=BrowserConfig(), resolver=FakeResolver()
            )
        )
    assert "10.0.0.1" in str(excinfo.value)
    assert page.routes[0].aborted == 1 and page.routes[0].continued == 0
    assert page.closed and fake.instance.stopped is True


def test_playwright_driver_blocks_private_subresource(monkeypatch):
    page = FakePage(
        goto_requests=[FakeRequest("http://10.0.0.1/tracker.js", "script")],
    )
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebBlockedError) as excinfo:
        run(
            PlaywrightDriver().render_page(
                "https://example.com/", config=BrowserConfig(), resolver=FakeResolver()
            )
        )
    assert "10.0.0.1" in str(excinfo.value)
    assert page.routes[0].aborted == 1
    assert page.closed and fake.instance.stopped is True


def test_playwright_driver_blocks_unresolvable_subresource(monkeypatch):
    resolver = FakeResolver({**DNS, "cdn.unknown.example": []})
    page = FakePage(
        goto_requests=[FakeRequest("https://cdn.unknown.example/a.js", "script")],
    )
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebBlockedError):
        run(
            PlaywrightDriver().render_page(
                "https://example.com/", config=BrowserConfig(), resolver=resolver
            )
        )


def test_playwright_driver_aborts_images_without_blocking(monkeypatch):
    page = FakePage(
        url="https://example.com/",
        goto_requests=[
            FakeRequest("https://example.com/logo.png", "image"),
            FakeRequest("https://example.com/app.js", "script"),
        ],
    )
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    result = run(
        PlaywrightDriver().render_page(
            "https://example.com/", config=BrowserConfig(), resolver=FakeResolver()
        )
    )
    assert result.url == "https://example.com/"
    assert page.routes[0].aborted == 1 and page.routes[0].continued == 0
    assert page.routes[1].continued == 1 and page.routes[1].aborted == 0


def test_playwright_driver_rejects_forbidden_start_scheme(monkeypatch):
    page = FakePage()
    fake = FakeAsyncPlaywright(page)
    _patch_playwright(monkeypatch, fake)
    with pytest.raises(WebBlockedError):
        run(
            PlaywrightDriver().render_page(
                "file:///etc/passwd", config=BrowserConfig(), resolver=FakeResolver()
            )
        )
    assert page.route_pattern is None
    assert fake.instance is None  # браузер не запускался


def test_browser_guard_check_and_allowed(monkeypatch):
    guard = BrowserGuard(FakeResolver())
    assert guard.check_url("https://example.com/page") == "https://example.com/page"
    assert guard.is_allowed("https://example.com/page") is True
    assert guard.is_allowed("http://127.0.0.1/") is False
    assert guard.is_allowed("https://evil.example/") is False
    assert guard.is_allowed("javascript:alert(1)") is False
    assert guard.is_allowed("file:///etc/passwd") is False
    assert guard.is_allowed("ftp://example.com/x") is False
    assert guard.is_allowed(None) is False
    assert guard.is_allowed("") is False
