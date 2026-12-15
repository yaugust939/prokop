"""Тесты HTTP-провайдеров поиска (без сети: ``httpx.MockTransport``).

Проверяются: разбор выдач 5 провайдеров (ddg, mojeek, searxng, brave,
serpapi), фильтрация не-http(s) URL, лимит результатов, ключи из
окружения (brave — заголовок, serpapi — параметр), отсутствие ключа и
текста запроса в ошибках, понятные ошибки при таймауте, HTTP 4xx/5xx,
пустой выдаче и битом HTML/JSON. Резолвер DNS не вызывается.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from prokop.web.config import WebConfig
from prokop.web.providers import (
    parse_brave,
    parse_ddg,
    parse_mojeek,
    parse_searxng,
    parse_serpapi,
    search_http,
)
from prokop.web.safety import WebError

SECRET_KEY = "sk-super-secret-search-key-123456"


def run(coro):
    return asyncio.run(coro)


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


def const_response(response: httpx.Response):
    def handler(request):
        return response

    return handler


DDG_HTML = """<!DOCTYPE html>
<html><body>
<div class="result results_links">
  <h2 class="result__title">
    <a rel="nofollow" class="result__a"
       href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Fpage&amp;rut=abc">Example <b>Page</b></a>
  </h2>
  <a class="result__snippet" href="https://example.com/page">Snippet <b>one</b> text</a>
</div>
<div class="result results_links">
  <h2 class="result__title">
    <a class="result__a" href="https://example.org/direct">Direct &amp; result</a>
  </h2>
  <div class="result__snippet">Второй сниппет</div>
</div>
<a class="result__a" href="javascript:alert(1)">Bad JS</a>
<a class="result__a" href="ftp://example.net/file">Bad FTP</a>
</body></html>"""

MOJEEK_HTML = """<html><body>
<ul class="results-standard">
  <li>
    <h2><a class="ob" href="https://docs.python.org/3/">Python 3 <b>Docs</b></a></h2>
    <p class="s">Official documentation &amp; reference.</p>
  </li>
  <li>
    <h2><a class="title" href="https://example.com/mojeek">Example Mojeek</a></h2>
    <p class="s">Second snippet</p>
  </li>
  <li><h2><a class="ob" href="mailto:x@example.com">Mail link</a></h2></li>
</ul>
</body></html>"""

SEARXNG_JSON = {
    "results": [
        {
            "title": "SearX Result",
            "url": "https://searx.example/page",
            "content": "Snippet from searx",
            "publishedDate": "2026-01-02T03:04:05",
        },
        {"title": "Bad scheme", "url": "ftp://nope.example/x", "content": "x"},
        {
            "title": "Second",
            "url": "http://example.org/two",
            "content": "Second content",
            "pubdate": "2026-02-03",
        },
    ]
}

BRAVE_JSON = {
    "web": {
        "results": [
            {
                "title": "Brave One",
                "url": "https://brave.example/1",
                "description": "Brave snippet",
                "page_age": "2026-05-01",
            },
            {
                "title": "Brave Two",
                "url": "https://brave.example/2",
                "description": "Second brave",
                "age": "2 days ago",
            },
            {"title": "Bad", "url": "javascript:void(0)", "description": "no"},
        ]
    }
}

SERPAPI_JSON = {
    "organic_results": [
        {
            "title": "Serp One",
            "link": "https://serp.example/1",
            "snippet": "Serp snippet",
            "date": "Dec 1, 2026",
        },
        {"title": "Bad", "link": "data:text/html,hi", "snippet": "no"},
    ]
}


def test_parse_ddg_fixture():
    results = parse_ddg(DDG_HTML)
    assert results == [
        {
            "title": "Example Page",
            "url": "https://example.com/page",
            "snippet": "Snippet one text",
            "published_at": "",
        },
        {
            "title": "Direct & result",
            "url": "https://example.org/direct",
            "snippet": "Второй сниппет",
            "published_at": "",
        },
    ]


def test_parse_mojeek_fixture():
    results = parse_mojeek(MOJEEK_HTML)
    assert results == [
        {
            "title": "Python 3 Docs",
            "url": "https://docs.python.org/3/",
            "snippet": "Official documentation & reference.",
            "published_at": "",
        },
        {
            "title": "Example Mojeek",
            "url": "https://example.com/mojeek",
            "snippet": "Second snippet",
            "published_at": "",
        },
    ]


def test_parse_searxng_fixture():
    results = parse_searxng(json.dumps(SEARXNG_JSON).encode("utf-8"))
    assert results == [
        {
            "title": "SearX Result",
            "url": "https://searx.example/page",
            "snippet": "Snippet from searx",
            "published_at": "2026-01-02T03:04:05",
        },
        {
            "title": "Second",
            "url": "http://example.org/two",
            "snippet": "Second content",
            "published_at": "2026-02-03",
        },
    ]


def test_parse_brave_fixture():
    results = parse_brave(json.dumps(BRAVE_JSON))
    assert results == [
        {
            "title": "Brave One",
            "url": "https://brave.example/1",
            "snippet": "Brave snippet",
            "published_at": "2026-05-01",
        },
        {
            "title": "Brave Two",
            "url": "https://brave.example/2",
            "snippet": "Second brave",
            "published_at": "2 days ago",
        },
    ]


def test_parse_serpapi_fixture():
    results = parse_serpapi(json.dumps(SERPAPI_JSON))
    assert results == [
        {
            "title": "Serp One",
            "url": "https://serp.example/1",
            "snippet": "Serp snippet",
            "published_at": "Dec 1, 2026",
        }
    ]


def test_ddg_default_provider_request_and_result():
    client, recorder = make_client(
        const_response(httpx.Response(200, text=DDG_HTML))
    )
    results = run(search_http("prokop search", client=client))
    assert len(results) == 2
    assert results[0]["url"] == "https://example.com/page"
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.url.host == "html.duckduckgo.com"
    assert request.url.path == "/html/"
    assert request.url.params["q"] == "prokop search"


def test_mojeek_provider_request_and_result():
    client, recorder = make_client(
        const_response(httpx.Response(200, text=MOJEEK_HTML))
    )
    cfg = WebConfig(provider="mojeek")
    results = run(search_http("python docs", config=cfg, client=client))
    assert [item["url"] for item in results] == [
        "https://docs.python.org/3/",
        "https://example.com/mojeek",
    ]
    request = recorder.requests[0]
    assert request.url.host == "www.mojeek.com"
    assert request.url.path == "/search"
    assert request.url.params["q"] == "python docs"


def test_searxng_provider_uses_base_url_and_json():
    client, recorder = make_client(
        const_response(httpx.Response(200, json=SEARXNG_JSON))
    )
    cfg = WebConfig(provider="searxng", base_url="https://searx.example")
    results = run(search_http("запрос", config=cfg, client=client))
    assert len(results) == 2
    assert results[0]["snippet"] == "Snippet from searx"
    request = recorder.requests[0]
    assert str(request.url).startswith("https://searx.example/search?")
    assert request.url.params["q"] == "запрос"
    assert request.url.params["format"] == "json"


def test_searxng_without_base_url_fails_without_request():
    client, recorder = make_client(const_response(httpx.Response(200, json={})))
    cfg = WebConfig(provider="searxng", base_url=None)
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", config=cfg, client=client))
    assert "base_url" in str(excinfo.value)
    assert recorder.requests == []


def test_brave_key_from_env_in_header_not_url():
    client, recorder = make_client(
        const_response(httpx.Response(200, json=BRAVE_JSON))
    )
    cfg = WebConfig(provider="brave", api_key_env="BRAVE_API_KEY")
    results = run(
        search_http(
            "brave query",
            config=cfg,
            client=client,
            env={"BRAVE_API_KEY": SECRET_KEY},
        )
    )
    assert len(results) == 2
    request = recorder.requests[0]
    assert request.url.host == "api.search.brave.com"
    assert request.headers["x-subscription-token"] == SECRET_KEY
    assert SECRET_KEY not in str(request.url)
    assert request.url.params["q"] == "brave query"
    assert request.url.params["count"] == "5"


def test_serpapi_key_from_env_in_query_param():
    client, recorder = make_client(
        const_response(httpx.Response(200, json=SERPAPI_JSON))
    )
    cfg = WebConfig(provider="serpapi", api_key_env="SERPAPI_API_KEY")
    results = run(
        search_http(
            "serp query",
            config=cfg,
            client=client,
            env={"SERPAPI_API_KEY": SECRET_KEY},
        )
    )
    assert len(results) == 1
    assert results[0]["url"] == "https://serp.example/1"
    request = recorder.requests[0]
    assert request.url.host == "serpapi.com"
    assert request.url.path == "/search.json"
    assert request.url.params["api_key"] == SECRET_KEY
    assert request.url.params["engine"] == "google"
    assert request.url.params["q"] == "serp query"


def test_missing_env_variable_clear_error_without_request():
    for provider, env_name in (
        ("brave", "BRAVE_API_KEY"),
        ("serpapi", "SERPAPI_API_KEY"),
    ):
        client, recorder = make_client(const_response(httpx.Response(200, json={})))
        cfg = WebConfig(provider=provider, api_key_env=env_name)
        with pytest.raises(WebError) as excinfo:
            run(search_http("query", config=cfg, client=client, env={}))
        message = str(excinfo.value)
        assert env_name in message
        assert "не задана переменная окружения" in message
        assert recorder.requests == []


def test_empty_env_value_also_errors():
    client, recorder = make_client(const_response(httpx.Response(200, json={})))
    cfg = WebConfig(provider="brave", api_key_env="BRAVE_API_KEY")
    with pytest.raises(WebError) as excinfo:
        run(
            search_http(
                "query",
                config=cfg,
                client=client,
                env={"BRAVE_API_KEY": "   "},
            )
        )
    assert "BRAVE_API_KEY" in str(excinfo.value)
    assert recorder.requests == []


def test_limit_is_applied_and_capped():
    client, _ = make_client(const_response(httpx.Response(200, text=DDG_HTML)))
    results = run(search_http("q", client=client, limit=1))
    assert len(results) == 1
    cfg = WebConfig(max_results=1)
    results = run(search_http("q", config=cfg, client=client))
    assert len(results) == 1


@pytest.mark.parametrize("limit", [0, 11, -1, "5", True])
def test_invalid_limit_rejected_without_request(limit):
    client, recorder = make_client(const_response(httpx.Response(200, text=DDG_HTML)))
    with pytest.raises(WebError):
        run(search_http("q", client=client, limit=limit))
    assert recorder.requests == []


def test_empty_query_rejected():
    client, recorder = make_client(const_response(httpx.Response(200, text=DDG_HTML)))
    with pytest.raises(WebError) as excinfo:
        run(search_http("   ", client=client))
    assert "пустой запрос" in str(excinfo.value)
    assert recorder.requests == []


def test_timeout_gives_clear_error():
    def handler(request):
        raise httpx.ReadTimeout("timeout")

    client, _ = make_client(handler)
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", client=client))
    message = str(excinfo.value)
    assert "таймаут поиска" in message
    assert "(10с)" in message


@pytest.mark.parametrize("status", [500, 429, 403, 404])
def test_http_errors_give_clear_message_without_query(status):
    client, _ = make_client(const_response(httpx.Response(status, text="error body")))
    with pytest.raises(WebError) as excinfo:
        run(search_http("секретный-запрос-xyz", client=client))
    message = str(excinfo.value)
    assert message == f"HTTP {status} для html.duckduckgo.com"
    assert "секретный-запрос-xyz" not in message
    assert "error body" not in message


def test_key_not_leaked_in_brave_error(caplog):
    with caplog.at_level(logging.DEBUG):
        client, _ = make_client(const_response(httpx.Response(500, text="oops")))
        cfg = WebConfig(provider="brave", api_key_env="BRAVE_API_KEY")
        with pytest.raises(WebError) as excinfo:
            run(
                search_http(
                    "query",
                    config=cfg,
                    client=client,
                    env={"BRAVE_API_KEY": SECRET_KEY},
                )
            )
    message = str(excinfo.value)
    assert message == "HTTP 500 для api.search.brave.com"
    assert SECRET_KEY not in message
    assert SECRET_KEY not in caplog.text


def test_key_not_leaked_in_serpapi_network_error():
    def handler(request):
        raise httpx.ConnectError("boom")

    client, _ = make_client(handler)
    cfg = WebConfig(provider="serpapi", api_key_env="SERPAPI_API_KEY")
    with pytest.raises(WebError) as excinfo:
        run(
            search_http(
                "query",
                config=cfg,
                client=client,
                env={"SERPAPI_API_KEY": SECRET_KEY},
            )
        )
    message = str(excinfo.value)
    assert SECRET_KEY not in message
    assert "query" not in message
    assert "сетевая ошибка" in message


def test_empty_search_results_error():
    client, _ = make_client(
        const_response(httpx.Response(200, text="<html><body>no results</body></html>"))
    )
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", client=client))
    assert "пустой результат" in str(excinfo.value)


def test_broken_html_gives_clear_error_not_exception():
    broken = "<html><body><div class='result__a' href='https://x' <span>>>><<<"
    client, _ = make_client(const_response(httpx.Response(200, text=broken)))
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", client=client))
    assert "пустой результат" in str(excinfo.value)


def test_broken_json_for_searxng_gives_clear_error():
    client, _ = make_client(
        const_response(httpx.Response(200, text="{not json", headers={"content-type": "application/json"}))
    )
    cfg = WebConfig(provider="searxng", base_url="https://searx.example")
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", config=cfg, client=client))
    assert "некорректный JSON" in str(excinfo.value)


def test_broken_json_for_brave_gives_clear_error():
    client, _ = make_client(const_response(httpx.Response(200, text="not json")))
    cfg = WebConfig(provider="brave", api_key_env="BRAVE_API_KEY")
    with pytest.raises(WebError) as excinfo:
        run(
            search_http(
                "q", config=cfg, client=client, env={"BRAVE_API_KEY": SECRET_KEY}
            )
        )
    assert "некорректный JSON" in str(excinfo.value)
    assert SECRET_KEY not in str(excinfo.value)


def test_searxng_invalid_shape_errors():
    client, _ = make_client(
        const_response(httpx.Response(200, json={"results": "oops"}))
    )
    cfg = WebConfig(provider="searxng", base_url="https://searx.example")
    with pytest.raises(WebError) as excinfo:
        run(search_http("q", config=cfg, client=client))
    assert "некорректный ответ searxng" in str(excinfo.value)


def test_search_results_only_http_https():
    # В фикстурах всех провайдеров есть не-http ссылки — они отфильтрованы.
    assert all(item["url"].startswith("https://") for item in parse_ddg(DDG_HTML))
    assert all(item["url"].startswith("http") for item in parse_mojeek(MOJEEK_HTML))
    assert all(item["url"].startswith("http") for item in parse_searxng(json.dumps(SEARXNG_JSON)))
    assert all(item["url"].startswith("https://") for item in parse_brave(json.dumps(BRAVE_JSON)))
    assert all(item["url"].startswith("https://") for item in parse_serpapi(json.dumps(SERPAPI_JSON)))
