"""Тесты безопасного чтения страниц (``fetch_http``) без сети.

Транспорт — ``httpx.MockTransport``, DNS — фейковый резолвер.
Проверяются: очистка HTML и извлечение ``<title>``, кодировки (заголовок /
meta-sniff / utf-8), обрезка по символам и байтам, ``text/plain``,
SSRF-блокировки (литералы, DNS→приватный, редирект на приватный), ручные
редиректы и лимит хопов, whitelist content-type, HTTP-ошибки, таймаут,
отсутствие утечек тела/запроса/секретов.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from prokop.web.config import WebConfig
from prokop.web.providers import fetch_http
from prokop.web.safety import WebBlockedError, WebError

PUBLIC_IP = "93.184.216.34"

DNS = {
    "example.com": [PUBLIC_IP],
    "www.example.com": [PUBLIC_IP],
    "next.example": [PUBLIC_IP],
    "evil.example": ["10.0.0.5"],
    "mixed.example": [PUBLIC_IP, "192.168.1.2"],
    "empty.example": [],
}


class FakeResolver:
    def __init__(self, table=None):
        self.table = DNS if table is None else table
        self.calls: list[str] = []

    def __call__(self, host: str):
        self.calls.append(host)
        if host == "fail.example":
            raise OSError("dns failure")
        return self.table.get(host, [])


class Recorder:
    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make(handler):
    recorder = Recorder(handler)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return client, recorder


def const(response: httpx.Response):
    def handler(request):
        return response

    return handler


def run(coro):
    return asyncio.run(coro)


HTML_PAGE = """<!doctype html>
<html><head>
<title>  Тестовая   страница </title>
<script>alert('no-script')</script>
<style>.x { color: red; }</style>
</head>
<body>
<header>Шапка сайта</header>
<nav>Меню навигации</nav>
<main>
  <h1>Заголовок страницы</h1>
  <p>Первый &amp; важный&nbsp;абзац.</p>
  <form>Форма входа</form>
  <aside>Боковая панель</aside>
  <ul><li>Пункт 1</li><li>Пункт 2</li></ul>
  <svg><text>SVG-текст</text></svg>
  <iframe>IFRAME-текст</iframe>
  <template>TPL-текст</template>
  <noscript>NOSCRIPT-текст</noscript>
</main>
<footer>Подвал сайта</footer>
</body></html>"""


def test_fetch_html_extracts_title_and_clean_text():
    client, recorder = make(
        const(
            httpx.Response(
                200, headers={"content-type": "text/html; charset=utf-8"}, text=HTML_PAGE
            )
        )
    )
    resolver = FakeResolver()
    result = run(
        fetch_http("https://example.com/page", client=client, resolver=resolver)
    )
    assert result["url"] == "https://example.com/page"
    assert result["title"] == "Тестовая страница"
    assert result["truncated"] is False
    text = result["text"]
    for expected in ("Заголовок страницы", "Первый & важный абзац.", "Пункт 1", "Пункт 2"):
        assert expected in text
    for forbidden in (
        "no-script",
        "color: red",
        "Шапка сайта",
        "Меню навигации",
        "Форма входа",
        "Боковая панель",
        "SVG-текст",
        "IFRAME-текст",
        "TPL-текст",
        "NOSCRIPT-текст",
        "Подвал сайта",
    ):
        assert forbidden not in text
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "GET"
    assert request.url == httpx.URL("https://example.com/page")
    assert resolver.calls == ["example.com"]


def test_fetch_decodes_charset_from_header():
    page = "<html><head><title>Привет</title></head><body><p>Тест страницы</p></body></html>"
    data = page.encode("cp1251")
    client, _ = make(const(httpx.Response(200, content=data, headers={"content-type": "text/html; charset=windows-1251"})))
    result = run(
        fetch_http("https://example.com/", client=client, resolver=FakeResolver())
    )
    assert result["title"] == "Привет"
    assert "Тест страницы" in result["text"]


def test_fetch_decodes_charset_from_meta_sniff():
    page = (
        '<html><head><meta charset="windows-1251"><title>Привет</title></head>'
        "<body><p>Текст в кодировке</p></body></html>"
    )
    data = page.encode("cp1251")
    client, _ = make(const(httpx.Response(200, content=data, headers={"content-type": "text/html"})))
    result = run(
        fetch_http("https://example.com/", client=client, resolver=FakeResolver())
    )
    assert result["title"] == "Привет"
    assert "Текст в кодировке" in result["text"]


def test_fetch_invalid_header_charset_falls_back_to_utf8():
    page = "<html><body><p>Кириллица utf-8</p></body></html>"
    client, _ = make(
        const(
            httpx.Response(
                200,
                content=page.encode("utf-8"),
                headers={"content-type": "text/html; charset=does-not-exist"},
            )
        )
    )
    result = run(
        fetch_http("https://example.com/", client=client, resolver=FakeResolver())
    )
    assert "Кириллица utf-8" in result["text"]


def test_fetch_plain_text_response():
    client, _ = make(
        const(
            httpx.Response(
                200,
                content="  строка 1\n\nстрока   2  ".encode("utf-8"),
                headers={"content-type": "text/plain; charset=utf-8"},
            )
        )
    )
    result = run(
        fetch_http("https://example.com/plain.txt", client=client, resolver=FakeResolver())
    )
    assert result["title"] == ""
    assert result["text"] == "строка 1\nстрока 2"
    assert result["truncated"] is False


def test_fetch_truncates_by_chars_with_flag():
    page = "<html><body><p>" + ("a" * 200) + "</p></body></html>"
    client, _ = make(
        const(httpx.Response(200, text=page, headers={"content-type": "text/html"}))
    )
    result = run(
        fetch_http(
            "https://example.com/",
            client=client,
            resolver=FakeResolver(),
            max_chars=25,
        )
    )
    assert len(result["text"]) == 25
    assert result["truncated"] is True


def test_fetch_truncates_by_bytes_with_flag():
    page = "<html><body><p>" + ("b" * 5000) + "</p></body></html>"
    client, _ = make(
        const(httpx.Response(200, text=page, headers={"content-type": "text/html"}))
    )
    cfg = WebConfig(max_fetch_bytes=1024)
    result = run(
        fetch_http("https://example.com/", config=cfg, client=client, resolver=FakeResolver())
    )
    assert result["truncated"] is True
    assert len(result["text"]) < 1500
    assert "b" in result["text"]


def test_fetch_tolerates_broken_html():
    page = "<html><body><p>Текст <b>без закрытия</div>"
    client, _ = make(
        const(httpx.Response(200, text=page, headers={"content-type": "text/html"}))
    )
    result = run(
        fetch_http("https://example.com/", client=client, resolver=FakeResolver())
    )
    assert "Текст без закрытия" in result["text"]


def test_fetch_invalid_max_chars_rejected():
    client, recorder = make(
        const(httpx.Response(200, text="<p>x</p>", headers={"content-type": "text/html"}))
    )
    for value in (0, -5, "10", True):
        with pytest.raises(WebError):
            run(
                fetch_http(
                    "https://example.com/",
                    client=client,
                    resolver=FakeResolver(),
                    max_chars=value,
                )
            )
    assert recorder.requests == []


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.1/a",
        "http://192.168.0.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://localhost/",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "http://user:pass@example.com/",
    ],
)
def test_fetch_blocks_ssrf_urls_before_network(url):
    client, recorder = make(const(httpx.Response(200, text=HTML_PAGE, headers={"content-type": "text/html"})))
    resolver = FakeResolver()
    with pytest.raises(WebBlockedError):
        run(fetch_http(url, client=client, resolver=resolver))
    assert recorder.requests == []
    assert resolver.calls == []


def test_fetch_blocks_dns_resolving_to_private_ip():
    client, recorder = make(const(httpx.Response(200, text=HTML_PAGE, headers={"content-type": "text/html"})))
    resolver = FakeResolver()
    with pytest.raises(WebBlockedError) as excinfo:
        run(fetch_http("http://evil.example/", client=client, resolver=resolver))
    assert "evil.example" in str(excinfo.value)
    assert recorder.requests == []
    assert resolver.calls == ["evil.example"]


def test_fetch_blocks_mixed_dns_resolution():
    client, recorder = make(const(httpx.Response(200, text=HTML_PAGE, headers={"content-type": "text/html"})))
    with pytest.raises(WebBlockedError):
        run(fetch_http("http://mixed.example/", client=client, resolver=FakeResolver()))
    assert recorder.requests == []


def test_fetch_blocks_dns_failure_and_empty_resolution():
    client, recorder = make(const(httpx.Response(200, text=HTML_PAGE, headers={"content-type": "text/html"})))
    with pytest.raises(WebBlockedError):
        run(fetch_http("http://fail.example/", client=client, resolver=FakeResolver()))
    with pytest.raises(WebBlockedError):
        run(fetch_http("http://empty.example/", client=client, resolver=FakeResolver()))
    assert recorder.requests == []


def test_fetch_allows_public_ip_literal_without_resolver():
    client, recorder = make(
        const(httpx.Response(200, text="<p>ok</p>", headers={"content-type": "text/html"}))
    )
    resolver = FakeResolver()
    result = run(
        fetch_http(f"http://{PUBLIC_IP}/page", client=client, resolver=resolver)
    )
    assert "ok" in result["text"]
    assert resolver.calls == []
    assert len(recorder.requests) == 1


def test_fetch_redirect_to_private_is_blocked():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})
        raise AssertionError("запрос к приватному адресу не должен уйти")

    client, recorder = make(handler)
    resolver = FakeResolver()
    with pytest.raises(WebBlockedError):
        run(fetch_http("http://example.com/start", client=client, resolver=resolver))
    assert len(recorder.requests) == 1
    assert recorder.requests[0].url.host == "example.com"


def test_fetch_redirect_to_domain_resolving_private_is_blocked():
    def handler(request):
        if request.url.host == "example.com":
            return httpx.Response(301, headers={"location": "http://evil.example/x"})
        raise AssertionError("запрос к evil.example не должен уйти")

    client, recorder = make(handler)
    resolver = FakeResolver()
    with pytest.raises(WebBlockedError) as excinfo:
        run(fetch_http("http://example.com/", client=client, resolver=resolver))
    assert "evil.example" in str(excinfo.value)
    assert len(recorder.requests) == 1
    assert resolver.calls == ["example.com", "evil.example"]


def test_fetch_follows_public_redirects_with_relative_location():
    def handler(request):
        if request.url.host == "example.com" and request.url.path == "/start":
            return httpx.Response(302, headers={"location": "http://next.example/mid"})
        if request.url.host == "next.example" and request.url.path == "/mid":
            return httpx.Response(301, headers={"location": "/final"})
        if request.url.host == "next.example" and request.url.path == "/final":
            return httpx.Response(
                200,
                text="<html><head><title>Финал</title></head><body><p>Готово</p></body></html>",
                headers={"content-type": "text/html; charset=utf-8"},
            )
        raise AssertionError(f"неожиданный запрос: {request.url}")

    client, recorder = make(handler)
    result = run(
        fetch_http("http://example.com/start", client=client, resolver=FakeResolver())
    )
    assert result["url"] == "http://next.example/final"
    assert result["title"] == "Финал"
    assert "Готово" in result["text"]
    assert [(r.url.host, r.url.path) for r in recorder.requests] == [
        ("example.com", "/start"),
        ("next.example", "/mid"),
        ("next.example", "/final"),
    ]


def test_fetch_too_many_redirects_errors():
    def handler(request):
        step = int(request.url.path.strip("/") or "0")
        return httpx.Response(302, headers={"location": f"/{step + 1}"})

    client, recorder = make(handler)
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/0", client=client, resolver=FakeResolver()))
    assert "редиректов" in str(excinfo.value)
    # 3 разрешённых редиректа + запрос, который упёрся в лимит.
    assert len(recorder.requests) == 4


def test_fetch_redirect_without_location_errors():
    client, _ = make(const(httpx.Response(302)))
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/", client=client, resolver=FakeResolver()))
    assert "Location" in str(excinfo.value)


@pytest.mark.parametrize(
    "content_type",
    ["application/pdf", "application/octet-stream", "image/png", "application/json"],
)
def test_fetch_rejects_non_whitelisted_content_types(content_type):
    client, recorder = make(
        const(
            httpx.Response(
                200,
                content=b"%PDF-1.7 secret-pdf-body",
                headers={"content-type": content_type},
            )
        )
    )
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/file", client=client, resolver=FakeResolver()))
    message = str(excinfo.value)
    assert content_type in message
    assert "неподдерживаемый тип содержимого" in message
    assert "secret-pdf-body" not in message
    assert len(recorder.requests) == 1


def test_fetch_rejects_missing_content_type():
    client, _ = make(const(httpx.Response(200, content=b"<p>x</p>")))
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/", client=client, resolver=FakeResolver()))
    assert "неподдерживаемый тип содержимого" in str(excinfo.value)


def test_fetch_accepts_xhtml_content_type():
    client, _ = make(
        const(
            httpx.Response(
                200,
                text="<html><body><p>XHTML текст</p></body></html>",
                headers={"content-type": "application/xhtml+xml; charset=utf-8"},
            )
        )
    )
    result = run(fetch_http("http://example.com/", client=client, resolver=FakeResolver()))
    assert "XHTML текст" in result["text"]


@pytest.mark.parametrize("status", [500, 429, 404, 403])
def test_fetch_http_errors_clear_and_no_body_leak(status):
    client, _ = make(
        const(
            httpx.Response(
                status,
                text="SECRET-BODY-CONTENT",
                headers={"content-type": "text/html"},
            )
        )
    )
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("https://example.com/page?token=hidden", client=client, resolver=FakeResolver()))
    message = str(excinfo.value)
    assert message == f"HTTP {status} для example.com"
    assert "SECRET-BODY-CONTENT" not in message
    assert "hidden" not in message


def test_fetch_timeout_message():
    def handler(request):
        raise httpx.ReadTimeout("read timed out")

    client, _ = make(handler)
    cfg = WebConfig(timeout_s=2.5)
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/", config=cfg, client=client, resolver=FakeResolver()))
    assert str(excinfo.value) == "таймаут чтения (2.5с)"


def test_fetch_default_timeout_message_format():
    def handler(request):
        raise httpx.ConnectTimeout("connect timed out")

    client, _ = make(handler)
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/", client=client, resolver=FakeResolver()))
    assert str(excinfo.value) == "таймаут чтения (10с)"


def test_fetch_network_error_message():
    def handler(request):
        raise httpx.ConnectError("connection refused")

    client, _ = make(handler)
    with pytest.raises(WebError) as excinfo:
        run(fetch_http("http://example.com/", client=client, resolver=FakeResolver()))
    assert str(excinfo.value) == "fetch: сетевая ошибка"


def test_fetch_https_url_works():
    client, recorder = make(
        const(httpx.Response(200, text="<p>https ok</p>", headers={"content-type": "text/html"}))
    )
    result = run(
        fetch_http("https://example.com/secure", client=client, resolver=FakeResolver())
    )
    assert "https ok" in result["text"]
    assert recorder.requests[0].url.scheme == "https"


def test_fetch_forces_follow_redirects_false_even_if_client_enables_it():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "http://127.0.0.1/secret"})
        raise AssertionError("клиент не должен сам идти по редиректу")

    recorder = Recorder(handler)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(recorder), follow_redirects=True
    )
    with pytest.raises(WebBlockedError):
        run(fetch_http("http://example.com/start", client=client, resolver=FakeResolver()))
    assert len(recorder.requests) == 1


def test_fetch_does_not_auto_follow_redirects_with_injected_client():
    # Клиент теста создан с follow_redirects=False (по умолчанию). Проверяем,
    # что редирект обработан вручную: два отдельных запроса.
    def handler(request):
        if request.url.path == "/a":
            return httpx.Response(302, headers={"location": "http://example.com/b"})
        return httpx.Response(200, text="<p>b</p>", headers={"content-type": "text/html"})

    client, recorder = make(handler)
    assert client.follow_redirects is False
    result = run(fetch_http("http://example.com/a", client=client, resolver=FakeResolver()))
    assert result["url"] == "http://example.com/b"
    assert [r.url.path for r in recorder.requests] == ["/a", "/b"]
