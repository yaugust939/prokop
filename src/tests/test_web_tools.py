"""Тесты инструментов ``web_search``/``web_fetch`` (набор ``web``).

Сеть не используется: HTTP-клиент — ``httpx.MockTransport``, DNS —
фейковый резолвер, конфигурация — ``WebConfig`` или ``config.yaml`` во
временном профиле. Проверяются схемы, JSON-контракт, ошибки без исключений
наружу, кэш (одна сессия/ход, TTL=0, вытеснение), лимит K (включая
кэш-хиты, сброс на новом ходе), эффективные лимиты, ``web.enabled=false``,
отсутствие секретов/запроса/содержимого в логах.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
import yaml

from prokop.tools.dispatcher import handle_function_call
from prokop.tools.registry import ToolRegistry
from prokop.tools.scope import bind_turn_scope, current_turn_scope, reset_turn_scope
from prokop.web import session as session_mod
from prokop.web import tools as web_tools
from prokop.web.config import WebConfig

PUBLIC_IP = "93.184.216.34"

DDG_HTML = """<html><body>
<div class="result">
  <a class="result__a" href="https://example.com/one">Первый <b>результат</b></a>
  <a class="result__snippet">Описание первого</a>
</div>
<div class="result">
  <a class="result__a" href="https://example.org/two">Второй результат</a>
  <div class="result__snippet">Описание второго</div>
</div>
</body></html>"""

DDG_EMPTY = "<html><body><p>Ничего не найдено</p></body></html>"

FETCH_HTML = """<html><head><title>Заголовок страницы</title>
<script>var secret_script = 1;</script>
</head><body>
<nav>Меню</nav>
<main><h1>Заголовок</h1><p>Текст страницы &amp; детали.</p></main>
<footer>Подвал</footer>
</body></html>"""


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


def ddg_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, text=DDG_HTML, headers={"content-type": "text/html; charset=utf-8"}
    )


def fetch_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200, text=FETCH_HTML, headers={"content-type": "text/html; charset=utf-8"}
    )


def fake_resolver(host: str):
    return {"example.com": [PUBLIC_IP], "www.example.com": [PUBLIC_IP]}.get(host, [])


def setup_runtime(handler, *, config_kwargs=None, resolver=fake_resolver):
    params = {"enabled": True, "provider": "ddg"}
    params.update(config_kwargs or {})
    config = WebConfig(**params)
    client, recorder = make_client(handler)
    web_tools.configure_web_tools(config=config, client=client, resolver=resolver)
    return config, recorder


def run_search(query="запрос", **kwargs):
    return asyncio.run(web_tools.handle_web_search(query, **kwargs))


def run_fetch(url="https://example.com/page", **kwargs):
    return asyncio.run(web_tools.handle_web_fetch(url, **kwargs))


@pytest.fixture(autouse=True)
def _clean_web_tools():
    reset_turn_scope()
    web_tools.reset_web_tools()
    # Другие тесты могли перенастроить логгер ``prokop`` (level/propagate):
    # возвращаем захват записей в caplog на время тестов модуля.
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


# --- схемы и регистрация ---------------------------------------------------


def test_schemas_and_registration_idempotent():
    fresh = ToolRegistry()
    web_tools.register_tools(fresh)
    web_tools.register_tools(fresh)
    search = fresh.get("web_search")
    fetch = fresh.get("web_fetch")
    assert search is not None and fetch is not None
    assert search.toolset == "web" and fetch.toolset == "web"
    assert search.is_async is True and fetch.is_async is True
    assert fresh.names() == ["web_fetch", "web_search"]

    search_schema = search.openai_schema()["function"]
    assert search_schema["name"] == "web_search"
    params = search_schema["parameters"]
    assert params["required"] == ["query"]
    query = params["properties"]["query"]
    assert query["type"] == "string"
    assert query["minLength"] == 1 and query["maxLength"] == 500
    limit = params["properties"]["limit"]
    assert (limit["type"], limit["minimum"], limit["maximum"], limit["default"]) == (
        "integer",
        1,
        10,
        5,
    )

    fetch_schema = fetch.openai_schema()["function"]
    assert fetch_schema["name"] == "web_fetch"
    fetch_params = fetch_schema["parameters"]
    assert fetch_params["required"] == ["url"]
    assert fetch_params["properties"]["url"]["type"] == "string"
    max_chars = fetch_params["properties"]["max_chars"]
    assert (
        max_chars["type"],
        max_chars["minimum"],
        max_chars["maximum"],
        max_chars["default"],
    ) == ("integer", 200, 20000, 4000)

    # Глобальный реестр тоже содержит инструменты после явной регистрации
    # (реестр мог быть пересоздан другими тестами).
    from prokop.tools.registry import get_registry

    web_tools.register_tools()
    assert get_registry().get("web_search") is not None
    assert get_registry().get("web_fetch") is not None


def test_dispatcher_returns_json_string():
    _, recorder = setup_runtime(ddg_handler)
    fresh = ToolRegistry()
    web_tools.register_tools(fresh)
    raw = asyncio.run(
        handle_function_call("web_search", {"query": "hello"}, registry=fresh)
    )
    assert isinstance(raw, str)
    payload = json.loads(raw)
    assert isinstance(payload, list)
    assert len(payload) == 2
    assert len(recorder.requests) == 1


# --- web_search ------------------------------------------------------------


def test_search_success_json_contract_and_log(caplog):
    with caplog.at_level(logging.DEBUG):
        _, recorder = setup_runtime(ddg_handler)
        raw = run_search("prokop поиск")
    payload = json.loads(raw)
    assert isinstance(payload, list) and len(payload) == 2
    assert set(payload[0]) == {"title", "url", "snippet", "published_at"}
    assert payload[0] == {
        "title": "Первый результат",
        "url": "https://example.com/one",
        "snippet": "Описание первого",
        "published_at": "",
    }
    assert payload[1]["url"] == "https://example.org/two"
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.url.host == "html.duckduckgo.com"
    assert request.url.params["q"] == "prokop поиск"
    assert "web_search provider=ddg results=2 cached=False ms=" in caplog.text


def test_search_empty_results_error(caplog):
    with caplog.at_level(logging.DEBUG):
        setup_runtime(
            lambda request: httpx.Response(
                200, text=DDG_EMPTY, headers={"content-type": "text/html"}
            )
        )
        raw = run_search("пустой-запрос-xyz")
    assert json.loads(raw) == {"error": "поиск не дал результатов: ddg"}
    assert "пустой-запрос-xyz" not in caplog.text


@pytest.mark.parametrize(
    "kwargs",
    [
        {"query": ""},
        {"query": "   "},
        {"query": "x" * 501},
        {"query": "ok", "limit": 0},
        {"query": "ok", "limit": 11},
        {"query": "ok", "limit": "5"},
        {"query": "ok", "limit": True},
    ],
)
def test_search_argument_validation_errors(kwargs):
    _, recorder = setup_runtime(ddg_handler)
    raw = run_search(**kwargs)
    payload = json.loads(raw)
    assert set(payload) == {"error"}
    assert recorder.requests == []


def test_search_missing_api_key_env_error_and_no_network(monkeypatch):
    monkeypatch.delenv("PROKOP_TEST_BRAVE_KEY", raising=False)
    config, recorder = setup_runtime(
        lambda request: httpx.Response(200, json={}),
        config_kwargs={"provider": "brave", "api_key_env": "PROKOP_TEST_BRAVE_KEY"},
    )
    raw = run_search("query")
    assert json.loads(raw) == {
        "error": "не задана переменная окружения PROKOP_TEST_BRAVE_KEY для провайдера brave"
    }
    assert recorder.requests == []


def test_search_provider_error_does_not_leak_key_or_query(monkeypatch, caplog):
    key = "sk-super-secret-tool-key-987654"
    monkeypatch.setenv("PROKOP_TEST_BRAVE_KEY", key)
    setup_runtime(
        lambda request: httpx.Response(500, text="provider error body"),
        config_kwargs={"provider": "brave", "api_key_env": "PROKOP_TEST_BRAVE_KEY"},
    )
    with caplog.at_level(logging.DEBUG):
        raw = run_search("секретный-запрос-абв")
    payload = json.loads(raw)
    assert payload == {"error": "HTTP 500 для api.search.brave.com"}
    combined = raw + caplog.text
    for forbidden in (key, "секретный-запрос-абв", "provider error body"):
        assert forbidden not in combined


# --- web_fetch -------------------------------------------------------------


def test_fetch_success_json_contract_and_log(caplog):
    with caplog.at_level(logging.DEBUG):
        _, recorder = setup_runtime(fetch_handler)
        raw = run_fetch("https://example.com/page")
    payload = json.loads(raw)
    assert set(payload) == {"title", "text", "url", "truncated"}
    assert payload["title"] == "Заголовок страницы"
    assert "Текст страницы & детали." in payload["text"]
    assert "Меню" not in payload["text"]
    assert "secret_script" not in payload["text"]
    assert payload["url"] == "https://example.com/page"
    assert payload["truncated"] is False
    assert len(recorder.requests) == 1
    assert "web_fetch host=example.com chars=" in caplog.text
    assert "cached=False" in caplog.text


def test_fetch_ssrf_and_scheme_errors_json_without_network():
    _, recorder = setup_runtime(fetch_handler)
    for url in (
        "http://127.0.0.1/",
        "http://10.0.0.1/admin",
        "http://169.254.169.254/latest",
        "http://[::1]/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://user:pass@example.com/",
        "http://localhost/",
    ):
        payload = json.loads(run_fetch(url))
        assert set(payload) == {"error"}, url
    assert recorder.requests == []


def test_fetch_dns_private_error_json_without_network():
    _, recorder = setup_runtime(fetch_handler, resolver=lambda host: ["10.0.0.7"])
    payload = json.loads(run_fetch("https://evil.example/"))
    assert "непубличный" in payload["error"] or "не является публичным" in payload["error"]
    assert recorder.requests == []


def test_fetch_content_type_and_http_errors_json():
    setup_runtime(
        lambda request: httpx.Response(
            200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"}
        )
    )
    payload = json.loads(run_fetch("https://example.com/doc"))
    assert "application/pdf" in payload["error"]
    assert "неподдерживаемый тип" in payload["error"]

    setup_runtime(
        lambda request: httpx.Response(
            500, text="SECRET-BODY", headers={"content-type": "text/html"}
        )
    )
    payload = json.loads(run_fetch("https://example.com/page?token=secret-token"))
    assert payload == {"error": "HTTP 500 для example.com"}
    assert "SECRET-BODY" not in json.dumps(payload)


def test_fetch_argument_validation_errors():
    _, recorder = setup_runtime(fetch_handler)
    for kwargs in (
        {"url": ""},
        {"url": "   "},
        {"url": "https://example.com/", "max_chars": 199},
        {"url": "https://example.com/", "max_chars": 20001},
        {"url": "https://example.com/", "max_chars": "4000"},
        {"url": "https://example.com/", "max_chars": True},
    ):
        payload = json.loads(run_fetch(**kwargs))
        assert set(payload) == {"error"}
    assert recorder.requests == []


# --- enabled=false ---------------------------------------------------------


def test_enabled_false_returns_error_without_network(home):
    _, recorder = setup_runtime(ddg_handler, config_kwargs={"enabled": False})
    payload = json.loads(run_search("q"))
    assert "выключен" in payload["error"]
    assert "web.enabled" in payload["error"]
    payload = json.loads(run_fetch("https://example.com/"))
    assert "выключен" in payload["error"]
    assert recorder.requests == []


def test_yaml_config_web_enabled_false_by_default(home):
    # Профиль без config.yaml: секции web нет → enabled=false.
    client, recorder = make_client(fetch_handler)
    web_tools.configure_web_tools(client=client, resolver=fake_resolver)
    payload = json.loads(run_search("q"))
    assert "выключен" in payload["error"]
    assert recorder.requests == []


def test_yaml_config_loaded_and_invalid_rejected(home):
    from prokop.config import config_path
    from prokop.home import home_dir

    profile_dir = home_dir()
    profile_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_path(profile_dir)
    config_file.write_text(
        yaml.safe_dump(
            {"web": {"enabled": True, "provider": "ddg", "max_results": 1}},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    client, recorder = make_client(ddg_handler)
    web_tools.configure_web_tools(client=client, resolver=fake_resolver)
    payload = json.loads(run_search("q"))
    assert isinstance(payload, list) and len(payload) == 1
    assert len(recorder.requests) == 1

    config_file.write_text(
        yaml.safe_dump({"web": {"enabled": True, "api_key": "sk-bad"}}),
        encoding="utf-8",
    )
    payload = json.loads(run_search("q"))
    assert "web.api_key" in payload["error"]
    assert "sk-bad" not in payload["error"]


# --- кэш -------------------------------------------------------------------


def test_cache_two_identical_search_calls_one_http(caplog):
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(ddg_handler)
        with caplog.at_level(logging.DEBUG):
            first = json.loads(run_search("  Python  "))
            second = json.loads(run_search("python"))
        assert first == second
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 2
        assert len(recorder.requests) == 1
    log_lines = [r.getMessage() for r in caplog.records if "web_search provider=" in r.getMessage()]
    assert len(log_lines) == 2
    assert "cached=False" in log_lines[0]
    assert "cached=True" in log_lines[1]


def test_cache_two_identical_fetch_calls_one_http(caplog):
    with bind_turn_scope("turn-1", "session-1"):
        config, recorder = setup_runtime(fetch_handler)
        with caplog.at_level(logging.DEBUG):
            first = json.loads(run_fetch("https://example.com/page", max_chars=4000))
            second = json.loads(run_fetch("https://example.com/page", max_chars=4000))
        assert first == second
        assert len(recorder.requests) == 1
        third = json.loads(run_fetch("https://example.com/page", max_chars=200))
        assert "title" in third
        assert len(recorder.requests) == 2
        assert "cached=True" in caplog.text


def test_cache_disabled_when_ttl_zero():
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(ddg_handler, config_kwargs={"cache_ttl_s": 0})
        first = json.loads(run_search("q1"))
        second = json.loads(run_search("q1"))
        assert isinstance(first, list) and first == second
        assert len(recorder.requests) == 2


def test_cache_expires_after_ttl(monkeypatch):
    class Clock:
        def __init__(self):
            self.value = 1000.0

        def monotonic(self):
            return self.value

    clock = Clock()
    monkeypatch.setattr(session_mod, "time", clock)
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(
            ddg_handler, config_kwargs={"cache_ttl_s": 10}
        )
        run_search("ttl-query")
        clock.value += 5.0
        run_search("ttl-query")
        assert len(recorder.requests) == 1
        clock.value += 6.0
        run_search("ttl-query")
        assert len(recorder.requests) == 2


def test_cache_key_includes_limit():
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(ddg_handler)
        run_search("same-query", limit=5)
        run_search("same-query", limit=2)
        assert len(recorder.requests) == 2


def test_cache_evicts_oldest_over_max_entries():
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(
            ddg_handler, config_kwargs={"cache_max_entries": 2, "cache_ttl_s": 300}
        )
        run_search("q1")
        run_search("q2")
        run_search("q3")
        assert session_mod.cache_size() <= 2
        run_search("q1")  # вытеснена → новый HTTP-вызов
        assert len(recorder.requests) == 4


def test_cache_scope_session_persists_across_turns_without_session_only_turn():
    _, recorder = setup_runtime(
        ddg_handler, config_kwargs={"cache_ttl_s": 300, "max_calls_per_turn": 10}
    )
    # session_id стабилен → кэш переживает новый ход.
    with bind_turn_scope("turn-1", "session-A"):
        run_search("scope-query")
    with bind_turn_scope("turn-2", "session-A"):
        run_search("scope-query")
    assert len(recorder.requests) == 1
    # Без session_id кэш живёт только в пределах хода (owner = turn_id).
    with bind_turn_scope("turn-3"):
        run_search("no-session-query")
        run_search("no-session-query")
        assert len(recorder.requests) == 2
    with bind_turn_scope("turn-4"):
        run_search("no-session-query")
        assert len(recorder.requests) == 3


# --- лимит K ---------------------------------------------------------------


def test_k_limit_counts_cache_hits_and_blocks_network():
    with bind_turn_scope("turn-1", "session-1"):
        _, recorder = setup_runtime(
            ddg_handler, config_kwargs={"max_calls_per_turn": 2}
        )
        first = json.loads(run_search("cache-query"))
        second = json.loads(run_search("cache-query"))
        assert isinstance(first, list) and first == second
        assert len(recorder.requests) == 1
        third = json.loads(run_search("other-query"))
        assert third == {
            "error": "лимит вызовов веб-инструментов на ход исчерпан (K=2)"
        }
        assert len(recorder.requests) == 1
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 2


def test_new_turn_resets_k_counter_and_uses_session_cache():
    _, recorder = setup_runtime(
        ddg_handler,
        config_kwargs={"max_calls_per_turn": 1, "cache_ttl_s": 300},
    )
    with bind_turn_scope("turn-1", "session-1"):
        payload = json.loads(run_search("counter-query"))
        assert isinstance(payload, list)
        blocked = json.loads(run_search("counter-query"))
        assert "лимит вызовов" in blocked["error"]
        assert len(recorder.requests) == 1
    assert current_turn_scope() is None
    with bind_turn_scope("turn-2", "session-1"):
        payload = json.loads(run_search("counter-query"))
        assert isinstance(payload, list)  # из кэша сессии
        scope = current_turn_scope()
        assert scope is not None and scope.calls == 1
    assert len(recorder.requests) == 1


# --- эффективные лимиты и логи --------------------------------------------


def test_effective_limits_min_of_request_and_config():
    calls = {}

    async def fake_search(query, **kwargs):
        calls["search"] = kwargs.get("limit")
        return [
            {
                "title": "T",
                "url": "https://example.com/",
                "snippet": "s",
                "published_at": "",
            }
        ]

    async def fake_fetch(url, **kwargs):
        calls["fetch"] = kwargs.get("max_chars")
        return {"title": "T", "text": "body", "url": url, "truncated": False}

    config = WebConfig(
        enabled=True, max_results=3, max_fetch_chars=500, cache_ttl_s=300
    )
    web_tools.configure_web_tools(
        config=config, search_func=fake_search, fetch_func=fake_fetch
    )
    with bind_turn_scope("turn-1", "session-1"):
        payload = json.loads(run_search("q", limit=10))
        assert isinstance(payload, list)
        assert calls["search"] == 3
        payload = json.loads(run_fetch("https://example.com/", max_chars=4000))
        assert payload["title"] == "T"
        assert calls["fetch"] == 500


def test_logs_do_not_contain_query_content_or_key(caplog, monkeypatch):
    key = "sk-tool-secret-key-never-log"
    monkeypatch.setenv("PROKOP_TEST_BRAVE_KEY", key)
    page = (
        "<html><head><title>Секретный заголовок</title></head>"
        "<body><p>SECRET-PAGE-BODY-XYZ</p></body></html>"
    )

    def handler(request):
        if request.url.host == "html.duckduckgo.com":
            return httpx.Response(
                200,
                text=DDG_HTML.replace("Описание первого", "SECRET-SNIPPET-XYZ"),
                headers={"content-type": "text/html"},
            )
        return httpx.Response(
            200, text=page, headers={"content-type": "text/html; charset=utf-8"}
        )

    with bind_turn_scope("turn-1", "session-1"):
        setup_runtime(handler)
        with caplog.at_level(logging.DEBUG):
            run_search("секретный-запрос-XYZ")
            run_fetch("https://example.com/secret-page")
    text = caplog.text
    assert "web_search provider=ddg results=2 cached=" in text
    assert "web_fetch host=example.com chars=" in text
    for forbidden in (
        "секретный-запрос-XYZ",
        "SECRET-SNIPPET-XYZ",
        "SECRET-PAGE-BODY-XYZ",
        "Секретный заголовок",
        key,
    ):
        assert forbidden not in text
