"""Проводка браузерного провайдера и JS-рендера в веб-инструменты (без сети).

Проверяются: ``handle_web_search``/``handle_web_fetch`` с ``WebConfig``
``provider=browser`` и ``fetch_render`` через фейковый ``browser_driver``
(``configure_web_tools``): JSON-контракт ``[{title,url,snippet,published_at}]``
и ``{"title","text","url","truncated"}``, ошибки ``{"error": ...}`` без
исключений наружу; ``web.enabled: false`` → ошибка и драйвер не вызван;
кэш (один вызов драйвера при повторе, ключ поиска с ``search_url``/BING);
лимит K с кэш-хитами и сброс на новом ходе; эффективные лимиты
``min(limit, max_results)`` и ``min(max_chars, max_fetch_chars)``;
неизменность схем ``web_search``/``web_fetch`` (эталон 0.16.0); логи без
query/содержимого; отсутствие playwright (monkeypatch ``_import_playwright``)
→ ``{"error": ... playwright ... prokop[browser] ...}``; режимы
``fetch_render: always/fallback/off`` через инструменты. Сеть не используется.
"""

from __future__ import annotations

import asyncio
import json
import logging
from urllib.parse import quote_plus

import httpx
import pytest
import yaml

from prokop.tools.dispatcher import handle_function_call
from prokop.tools.registry import ToolRegistry
from prokop.tools.scope import bind_turn_scope, current_turn_scope, reset_turn_scope
from prokop.web import browser as browser_mod
from prokop.web import tools as web_tools
from prokop.web.browser import RenderedPage
from prokop.web.config import BrowserConfig, WebConfig
from prokop.web.safety import WebError, resolve_host

PUBLIC_IP = "93.184.216.34"
DNS = {
    "www.bing.com": [PUBLIC_IP],
    "bing.com": [PUBLIC_IP],
    "search.example.org": [PUBLIC_IP],
    "example.com": [PUBLIC_IP],
    "www.example.com": [PUBLIC_IP],
    "evil.example": ["10.0.0.5"],
}
SEARCH_URL = "https://www.bing.com/search?q=q"

BING_HTML = """<!DOCTYPE html>
<html><body>
<ol id="b_results">
<li class="b_algo">
  <h2><a href="https://example.com/one">Первый результат</a></h2>
  <div class="b_caption"><p class="b_lineclamp">Описание первого</p></div>
</li>
<li class="b_algo">
  <h2><a href="https://example.org/two">Второй результат</a></h2>
  <p>Описание второго</p>
</li>
<li class="b_algo">
  <h2><a href="https://example.com/three">Третий результат</a></h2>
  <p>Описание третьего</p>
</li>
<li class="b_algo">
  <h2><a href="https://example.com/four">Четвёртый результат</a></h2>
  <p>Описание четвёртого</p>
</li>
</ol>
</body></html>"""

BING_EMPTY = "<html><body><ol id='b_results'><li class='b_no'>Ничего</li></ol></body></html>"

RENDERED_HTML = """<html><head><title>Заголовок после JS</title></head>
<body><nav>Меню</nav><main><p>Браузерный текст страницы.</p></main></body></html>"""

SHORT_HTTP_HTML = (
    "<html><head><title>Загрузка</title></head>"
    "<body><p>Загрузка...</p></body></html>"
)
LONG_TEXT = "Длинный текст страницы для проверки порога фолбэка. " * 6
LONG_HTTP_HTML = (
    "<html><head><title>Длинная HTTP</title></head>"
    f"<body><p>{LONG_TEXT}</p></body></html>"
)

#: Эталон схем инструментов 0.16.0 (не должен меняться в 0.17.0).
EXPECTED_SEARCH_SCHEMA = {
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
                "minLength": 1,
                "maxLength": 500,
                "description": "Поисковый запрос (1..500 символов).",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "maximum": 10,
                "default": 5,
                "description": "Сколько результатов вернуть (1..10, по умолчанию 5).",
            },
        },
        "required": ["query"],
    },
}

EXPECTED_FETCH_SCHEMA = {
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
                "minimum": 200,
                "maximum": 20000,
                "default": 4000,
                "description": (
                    "Максимум символов текста (200..20000, по умолчанию 4000)."
                ),
            },
        },
        "required": ["url"],
    },
}


class FakeResolver:
    def __init__(self, table=None):
        self.table = DNS if table is None else table
        self.calls: list[str] = []

    def __call__(self, host: str):
        self.calls.append(host)
        return self.table.get(host, [])


class FakeBrowserDriver:
    def __init__(self, page=None, error=None):
        self.page = page
        self.error = error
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
        if self.error is not None:
            raise self.error
        if callable(self.page):
            return self.page(url)
        return self.page


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make_client(handler):
    recorder = Recorder(handler)
    return httpx.AsyncClient(transport=httpx.MockTransport(recorder)), recorder


def html_handler(html: str, status: int = 200):
    def handler(request):
        return httpx.Response(
            status, text=html, headers={"content-type": "text/html; charset=utf-8"}
        )

    return handler


def bing_driver() -> FakeBrowserDriver:
    return FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_HTML))


def render_driver(html: str = RENDERED_HTML, final_url: str = "https://example.com/final"):
    return FakeBrowserDriver(page=RenderedPage(url=final_url, html=html))


def browser_config(**overrides) -> WebConfig:
    params = {"enabled": True, "provider": "browser"}
    params.update(overrides)
    return WebConfig(**params)


def run_search(query="запрос", **kwargs):
    return asyncio.run(web_tools.handle_web_search(query, **kwargs))


def run_fetch(url="https://example.com/page", **kwargs):
    return asyncio.run(web_tools.handle_web_fetch(url, **kwargs))


@pytest.fixture(autouse=True)
def _clean_web_tools():
    reset_turn_scope()
    web_tools.reset_web_tools()
    prokop_logger = logging.getLogger("prokop")
    previous_level = prokop_logger.level
    previous_propagate = prokop_logger.propagate
    prokop_logger.setLevel(logging.DEBUG)
    prokop_logger.propagate = True
    yield
    prokop_logger.setLevel(previous_level)
    prokop_logger.propagate = previous_propagate
    web_tools.reset_web_tools()
    reset_turn_scope()


# --- схемы и регистрация -----------------------------------------------------


def test_schemas_and_names_unchanged_from_016():
    assert web_tools.SEARCH_SCHEMA == EXPECTED_SEARCH_SCHEMA
    assert web_tools.FETCH_SCHEMA == EXPECTED_FETCH_SCHEMA
    assert web_tools.TOOLSET == "web"
    assert web_tools.SEARCH_TOOL == "web_search"
    assert web_tools.FETCH_TOOL == "web_fetch"

    fresh = ToolRegistry()
    web_tools.register_tools(fresh)
    web_tools.register_tools(fresh)
    search = fresh.get("web_search")
    fetch = fresh.get("web_fetch")
    assert search.toolset == "web" and fetch.toolset == "web"
    assert search.openai_schema()["function"]["parameters"] == (
        EXPECTED_SEARCH_SCHEMA["parameters"]
    )
    assert fetch.openai_schema()["function"]["parameters"] == (
        EXPECTED_FETCH_SCHEMA["parameters"]
    )
    assert fresh.names() == ["web_fetch", "web_search"]


def test_dispatcher_runs_browser_search_as_json_string():
    driver = bing_driver()
    resolver = FakeResolver()
    web_tools.configure_web_tools(
        config=browser_config(), resolver=resolver, browser_driver=driver
    )
    fresh = ToolRegistry()
    web_tools.register_tools(fresh)
    raw = asyncio.run(
        handle_function_call("web_search", {"query": "hello"}, registry=fresh)
    )
    assert isinstance(raw, str)
    payload = json.loads(raw)
    assert isinstance(payload, list) and len(payload) == 4
    assert len(driver.calls) == 1
    assert driver.calls[0]["resolver"] is resolver


# --- web_search с провайдером browser ---------------------------------------


def test_search_browser_json_contract_driver_params_and_log(caplog):
    driver = bing_driver()
    resolver = FakeResolver()
    config = browser_config()
    web_tools.configure_web_tools(
        config=config, resolver=resolver, browser_driver=driver
    )
    with caplog.at_level(logging.DEBUG):
        raw = run_search("новости про prokop")
    payload = json.loads(raw)
    assert isinstance(payload, list) and len(payload) == 4
    assert set(payload[0]) == {"title", "url", "snippet", "published_at"}
    assert payload[0] == {
        "title": "Первый результат",
        "url": "https://example.com/one",
        "snippet": "Описание первого",
        "published_at": "",
    }
    assert [item["url"] for item in payload] == [
        "https://example.com/one",
        "https://example.org/two",
        "https://example.com/three",
        "https://example.com/four",
    ]
    assert len(driver.calls) == 1
    call = driver.calls[0]
    assert call["url"] == "https://www.bing.com/search?q=" + quote_plus(
        "новости про prokop"
    )
    assert call["config"] == config.browser
    assert call["wait_selector"] == "#b_results"
    assert call["resolver"] is resolver
    assert "web_search provider=browser results=4 cached=False ms=" in caplog.text
    assert "новости про prokop" not in caplog.text


def test_search_browser_custom_search_url_and_encoding(caplog):
    driver = bing_driver()
    resolver = FakeResolver()
    config = browser_config(
        browser=BrowserConfig(search_url="https://search.example.org/find?q={query}")
    )
    web_tools.configure_web_tools(
        config=config, resolver=resolver, browser_driver=driver
    )
    raw = run_search("test query")
    assert isinstance(json.loads(raw), list)
    assert driver.calls[0]["url"] == "https://search.example.org/find?q=test+query"
    assert "search.example.org" in resolver.calls


def test_search_browser_empty_results_error_without_query_in_log(caplog):
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=BING_EMPTY))
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=driver
    )
    with caplog.at_level(logging.DEBUG):
        raw = run_search("пустой-запрос-xyz")
    assert json.loads(raw) == {"error": "поиск не дал результатов: browser"}
    assert "пустой-запрос-xyz" not in caplog.text
    assert "пустой-запрос-xyz" not in raw


def test_search_browser_driver_error_json_and_masking(caplog):
    driver = FakeBrowserDriver(error=WebError("браузер: ошибка рендера"))
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=driver
    )
    with caplog.at_level(logging.DEBUG):
        payload = json.loads(run_search("секретный-запрос-абв"))
    assert payload == {"error": "браузер: ошибка рендера"}
    assert "секретный-запрос-абв" not in caplog.text

    blocked = FakeBrowserDriver(
        error=WebError("URL: хост www.bing.com разрешается в непубличный адрес 10.0.0.5")
    )
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=blocked
    )
    payload = json.loads(run_search("q"))
    assert "10.0.0.5" in payload["error"]

    masked = FakeBrowserDriver(error=RuntimeError("secret query text"))
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=masked
    )
    payload = json.loads(run_search("q"))
    assert payload == {"error": "поиск: ошибка браузера"}
    assert "secret" not in json.dumps(payload)


def test_search_browser_private_start_blocks_before_driver():
    driver = bing_driver()
    resolver = FakeResolver({"www.bing.com": ["10.0.0.5"]})
    web_tools.configure_web_tools(
        config=browser_config(), resolver=resolver, browser_driver=driver
    )
    payload = json.loads(run_search("q"))
    assert "10.0.0.5" in payload["error"]
    assert driver.calls == []


def test_search_browser_cache_hit_one_driver_call(caplog):
    driver = bing_driver()
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=driver
    )
    with bind_turn_scope("turn-1", "session-1"):
        with caplog.at_level(logging.DEBUG):
            first = json.loads(run_search("  Python  "))
            second = json.loads(run_search("python"))
        assert first == second
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 2
    assert len(driver.calls) == 1
    log_lines = [
        record.getMessage()
        for record in caplog.records
        if "web_search provider=browser" in record.getMessage()
    ]
    assert len(log_lines) == 2
    assert "cached=False" in log_lines[0]
    assert "cached=True" in log_lines[1]


def test_search_browser_cache_key_includes_search_url_source():
    driver = bing_driver()
    resolver = FakeResolver()
    cfg_custom = browser_config(
        browser=BrowserConfig(search_url="https://search.example.org/find?q={query}")
    )
    cfg_default = browser_config()
    with bind_turn_scope("turn-1", "session-1"):
        web_tools.configure_web_tools(
            config=cfg_custom, resolver=resolver, browser_driver=driver
        )
        json.loads(run_search("same"))
        web_tools.configure_web_tools(
            config=cfg_default, resolver=resolver, browser_driver=driver
        )
        json.loads(run_search("same"))
        # Тот же источник → кэш-хит.
        json.loads(run_search("same"))
    assert len(driver.calls) == 2
    assert driver.calls[0]["url"].startswith("https://search.example.org/")
    assert driver.calls[1]["url"].startswith("https://www.bing.com/")


def test_search_browser_cache_key_includes_limit():
    driver = bing_driver()
    with bind_turn_scope("turn-1", "session-1"):
        web_tools.configure_web_tools(
            config=browser_config(), resolver=FakeResolver(), browser_driver=driver
        )
        first = json.loads(run_search("same-query", limit=5))
        second = json.loads(run_search("same-query", limit=2))
    assert len(first) == 4 and len(second) == 2
    assert len(driver.calls) == 2


def test_search_browser_k_limit_counts_cache_hits_and_resets_on_new_turn():
    driver = bing_driver()
    config = browser_config(max_calls_per_turn=2, cache_ttl_s=300)
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    with bind_turn_scope("turn-1", "session-1"):
        first = json.loads(run_search("q1"))
        second = json.loads(run_search("q1"))
        assert isinstance(first, list) and first == second
        assert len(driver.calls) == 1
        third = json.loads(run_search("q2"))
        assert third == {
            "error": "лимит вызовов веб-инструментов на ход исчерпан (K=2)"
        }
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 2
        assert len(driver.calls) == 1
    assert current_turn_scope() is None
    with bind_turn_scope("turn-2", "session-1"):
        again = json.loads(run_search("q1"))  # из кэша сессии
        assert isinstance(again, list)
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 1
        fresh = json.loads(run_search("q2"))  # новый ход → драйвер вызывается
        assert isinstance(fresh, list)
    assert len(driver.calls) == 2


def test_search_browser_effective_limit_min_of_request_and_config():
    driver = bing_driver()
    config = browser_config(max_results=3)
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    with bind_turn_scope("turn-1", "session-1"):
        payload = json.loads(run_search("q", limit=10))
    assert isinstance(payload, list) and len(payload) == 3
    assert [item["url"] for item in payload] == [
        "https://example.com/one",
        "https://example.org/two",
        "https://example.com/three",
    ]


# --- web_fetch: fetch_render -------------------------------------------------


def test_fetch_render_always_json_contract_and_log(caplog):
    driver = render_driver()
    resolver = FakeResolver()
    config = WebConfig(enabled=True, provider="ddg", fetch_render="always")
    client, recorder = make_client(
        lambda request: (_ for _ in ()).throw(AssertionError("HTTP не должен вызываться"))
    )
    web_tools.configure_web_tools(
        config=config, client=client, resolver=resolver, browser_driver=driver
    )
    with caplog.at_level(logging.DEBUG):
        raw = run_fetch("https://example.com/page")
    payload = json.loads(raw)
    assert set(payload) == {"title", "text", "url", "truncated"}
    assert payload["title"] == "Заголовок после JS"
    assert payload["text"] == "Браузерный текст страницы."
    assert payload["url"] == "https://example.com/final"
    assert payload["truncated"] is False
    assert recorder.requests == []
    assert len(driver.calls) == 1
    assert driver.calls[0]["url"] == "https://example.com/page"
    assert driver.calls[0]["config"] == config.browser
    assert driver.calls[0]["wait_selector"] is None
    assert driver.calls[0]["resolver"] is resolver
    assert "web_fetch host=example.com chars=" in caplog.text
    assert "truncated=False cached=False" in caplog.text


def test_fetch_render_off_does_not_call_driver():
    driver = render_driver()
    client, recorder = make_client(html_handler(SHORT_HTTP_HTML))
    config = WebConfig(enabled=True, provider="ddg", fetch_render="off")
    web_tools.configure_web_tools(
        config=config, client=client, resolver=FakeResolver(), browser_driver=driver
    )
    payload = json.loads(run_fetch("https://example.com/page"))
    assert payload["title"] == "Загрузка"
    assert payload["text"] == "Загрузка..."
    assert len(recorder.requests) == 1
    assert driver.calls == []


def test_fetch_render_fallback_short_http_renders_with_driver():
    driver = render_driver()
    client, recorder = make_client(html_handler(SHORT_HTTP_HTML))
    config = WebConfig(enabled=True, provider="ddg", fetch_render="fallback")
    web_tools.configure_web_tools(
        config=config, client=client, resolver=FakeResolver(), browser_driver=driver
    )
    payload = json.loads(run_fetch("https://example.com/page"))
    assert payload["title"] == "Заголовок после JS"
    assert payload["url"] == "https://example.com/final"
    assert len(recorder.requests) == 1
    assert len(driver.calls) == 1


def test_fetch_render_fallback_long_http_no_driver():
    driver = render_driver()
    client, recorder = make_client(html_handler(LONG_HTTP_HTML))
    config = WebConfig(enabled=True, provider="ddg", fetch_render="fallback")
    web_tools.configure_web_tools(
        config=config, client=client, resolver=FakeResolver(), browser_driver=driver
    )
    payload = json.loads(run_fetch("https://example.com/page"))
    assert payload["title"] == "Длинная HTTP"
    assert len(payload["text"].strip()) >= 200
    assert len(recorder.requests) == 1
    assert driver.calls == []


def test_fetch_render_fallback_http_error_no_driver():
    driver = render_driver()
    client, recorder = make_client(html_handler("error", status=500))
    config = WebConfig(enabled=True, provider="ddg", fetch_render="fallback")
    web_tools.configure_web_tools(
        config=config, client=client, resolver=FakeResolver(), browser_driver=driver
    )
    payload = json.loads(run_fetch("https://example.com/page?token=secret-token"))
    assert payload == {"error": "HTTP 500 для example.com"}
    assert "secret-token" not in json.dumps(payload)
    assert len(recorder.requests) == 1
    assert driver.calls == []

    # SSRF-блокировка HTTP-пути: фолбэка нет, драйвер не вызван.
    client2, recorder2 = make_client(html_handler(SHORT_HTTP_HTML))
    web_tools.configure_web_tools(
        config=config, client=client2, resolver=FakeResolver(), browser_driver=driver
    )
    payload2 = json.loads(run_fetch("http://127.0.0.1/admin"))
    assert set(payload2) == {"error"}
    assert "127.0.0.1" in payload2["error"]
    assert recorder2.requests == []
    assert driver.calls == []


def test_fetch_render_always_blocks_private_start_without_driver():
    driver = render_driver()
    config = WebConfig(enabled=True, provider="ddg", fetch_render="always")
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    for url in (
        "http://127.0.0.1/",
        "https://evil.example/page",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ):
        payload = json.loads(run_fetch(url))
        assert set(payload) == {"error"}, url
    assert driver.calls == []


def test_fetch_browser_cache_hit_one_driver_call_and_max_chars_key(caplog):
    driver = render_driver()
    config = WebConfig(enabled=True, provider="browser", fetch_render="always")
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    with bind_turn_scope("turn-1", "session-1"):
        with caplog.at_level(logging.DEBUG):
            first = json.loads(run_fetch("https://example.com/page", max_chars=4000))
            second = json.loads(run_fetch("https://example.com/page", max_chars=4000))
        assert first == second
        assert len(driver.calls) == 1
        third = json.loads(run_fetch("https://example.com/page", max_chars=200))
        assert third["title"] == "Заголовок после JS"
        assert len(driver.calls) == 2
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 3
    assert "cached=True" in caplog.text


def test_fetch_browser_effective_max_chars_min_of_request_and_config():
    html = f"<html><body><p>{'x' * 1000}</p></body></html>"
    driver = render_driver(html=html)
    config = WebConfig(
        enabled=True, provider="browser", fetch_render="always", max_fetch_chars=500
    )
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    with bind_turn_scope("turn-1", "session-1"):
        payload = json.loads(run_fetch("https://example.com/page", max_chars=4000))
    assert len(payload["text"]) == 500
    assert payload["truncated"] is True

    driver2 = render_driver(html=html)
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver2
    )
    with bind_turn_scope("turn-2", "session-2"):
        payload2 = json.loads(run_fetch("https://example.com/page", max_chars=200))
    assert len(payload2["text"]) == 200
    assert payload2["truncated"] is True


def test_fetch_browser_driver_error_and_timeout_json():
    driver = FakeBrowserDriver(error=WebError("таймаут браузера (20с)"))
    config = WebConfig(enabled=True, provider="browser", fetch_render="always")
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=driver
    )
    payload = json.loads(run_fetch("https://example.com/page"))
    assert payload == {"error": "таймаут браузера (20с)"}

    masked = FakeBrowserDriver(error=RuntimeError("secret html body"))
    web_tools.configure_web_tools(
        config=config, resolver=FakeResolver(), browser_driver=masked
    )
    payload2 = json.loads(run_fetch("https://example.com/page"))
    assert payload2 == {"error": "fetch: ошибка браузера"}


# --- enabled=false -----------------------------------------------------------


def test_enabled_false_returns_error_and_never_calls_driver():
    driver = bing_driver()
    config = WebConfig(
        enabled=False, provider="browser", fetch_render="always"
    )
    client, recorder = make_client(html_handler(SHORT_HTTP_HTML))
    web_tools.configure_web_tools(
        config=config, client=client, resolver=FakeResolver(), browser_driver=driver
    )
    search_payload = json.loads(run_search("q"))
    assert "выключен" in search_payload["error"]
    assert "web.enabled" in search_payload["error"]
    fetch_payload = json.loads(run_fetch("https://example.com/page"))
    assert "выключен" in fetch_payload["error"]
    assert driver.calls == []
    assert recorder.requests == []


def test_yaml_config_browser_provider_and_fetch_render_loaded(home):
    from prokop.config import config_path
    from prokop.home import home_dir

    profile_dir = home_dir()
    profile_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_path(profile_dir)
    config_file.write_text(
        yaml.safe_dump(
            {
                "web": {
                    "enabled": True,
                    "provider": "browser",
                    "fetch_render": "always",
                    "browser": {"headless": False, "timeout_s": 15},
                }
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    driver = bing_driver()
    resolver = FakeResolver()
    web_tools.configure_web_tools(resolver=resolver, browser_driver=driver)
    search_payload = json.loads(run_search("yaml-query"))
    assert isinstance(search_payload, list) and len(search_payload) == 4
    fetch_payload = json.loads(run_fetch("https://example.com/page"))
    assert fetch_payload["url"] == SEARCH_URL
    assert "Первый результат" in fetch_payload["text"]
    assert len(driver.calls) == 2
    assert driver.calls[0]["config"] == BrowserConfig(headless=False, timeout_s=15.0)
    assert "yaml-query" not in json.dumps(search_payload)

    config_file.write_text(
        yaml.safe_dump({"web": {"enabled": True, "provider": "browser", "browser": {"engine": "google"}}}),
        encoding="utf-8",
    )
    payload = json.loads(run_search("q"))
    assert "web.browser.engine" in payload["error"]


# --- отсутствие playwright ---------------------------------------------------


def test_missing_playwright_search_and_fetch_give_error_json(monkeypatch, caplog):
    def fake_import(kind="search"):
        raise ImportError("no playwright module")

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    resolver = FakeResolver()
    web_tools.configure_web_tools(config=browser_config(), resolver=resolver)
    with caplog.at_level(logging.DEBUG):
        raw = run_search("запрос-XYZ")
    payload = json.loads(raw)
    assert set(payload) == {"error"}
    message = payload["error"]
    assert "для браузерного провайдера нужен playwright" in message
    assert "prokop[browser]" in message
    assert "playwright install chromium" in message
    assert "запрос-XYZ" not in raw and "запрос-XYZ" not in caplog.text
    assert "www.bing.com" in resolver.calls

    web_tools.configure_web_tools(
        config=WebConfig(enabled=True, provider="ddg", fetch_render="always"),
        resolver=resolver,
    )
    payload2 = json.loads(run_fetch("https://example.com/page"))
    assert set(payload2) == {"error"}
    assert "для JS-рендера нужен playwright" in payload2["error"]
    assert "prokop[browser]" in payload2["error"]
    assert "playwright install chromium" in payload2["error"]


def test_reset_web_tools_clears_browser_driver(monkeypatch):
    driver = bing_driver()
    web_tools.configure_web_tools(
        config=browser_config(), resolver=FakeResolver(), browser_driver=driver
    )
    assert web_tools._RUNTIME["browser_driver"] is driver
    web_tools.reset_web_tools()
    assert web_tools._RUNTIME["browser_driver"] is None

    def fake_import(kind="search"):
        raise ImportError("no playwright module")

    monkeypatch.setattr(browser_mod, "_import_playwright", fake_import)
    web_tools.configure_web_tools(config=browser_config(), resolver=FakeResolver())
    payload = json.loads(run_search("q"))
    assert "playwright" in payload["error"]
    assert driver.calls == []


# --- логи без утечек ---------------------------------------------------------


def test_logs_do_not_contain_query_snippet_content_or_title(caplog):
    secret_html = (
        BING_HTML.replace("Описание первого", "SECRET-SNIPPET-XYZ")
        .replace("Первый результат", "SECRET-TITLE-XYZ")
    )
    driver = FakeBrowserDriver(page=RenderedPage(url=SEARCH_URL, html=secret_html))
    page_html = (
        "<html><head><title>Секретный заголовок</title></head>"
        "<body><p>SECRET-PAGE-BODY-XYZ</p></body></html>"
    )
    resolver = FakeResolver()
    config = WebConfig(enabled=True, provider="browser", fetch_render="always")
    with bind_turn_scope("turn-1", "session-1"):
        web_tools.configure_web_tools(
            config=config, resolver=resolver, browser_driver=driver
        )
        with caplog.at_level(logging.DEBUG):
            search_raw = run_search("секретный-запрос-XYZ")
            # На fetch подменяем страницу драйвера на «секретную».
            fetch_driver = render_driver(html=page_html)
            web_tools.configure_web_tools(
                config=config, resolver=resolver, browser_driver=fetch_driver
            )
            fetch_raw = run_fetch("https://example.com/secret-page")
    assert isinstance(json.loads(search_raw), list)
    assert json.loads(fetch_raw)["title"] == "Секретный заголовок"
    text = caplog.text
    assert "web_search provider=browser results=4 cached=False ms=" in text
    assert "web_fetch host=example.com chars=" in text
    for forbidden in (
        "секретный-запрос-XYZ",
        "SECRET-SNIPPET-XYZ",
        "SECRET-TITLE-XYZ",
        "SECRET-PAGE-BODY-XYZ",
        "Секретный заголовок",
    ):
        assert forbidden not in text, forbidden
