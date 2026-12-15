"""Тесты pinned IP для ``fetch_http`` (защита от DNS rebinding / TOCTOU).

Сеть не используется: транспорт — собственный ``httpx.AsyncBaseTransport``
(не ``MockTransport``, поэтому включается pinned-режим), DNS — считающий
фейковый резолвер. Проверяются: подключение к закреплённому IP, заголовок
``Host`` исходного хоста, SNI для HTTPS, один резолв на хоп, сохранение
пути/query/порта, IPv6, редиректы, блокировка до сетевого запроса.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from prokop.web.providers import fetch_http
from prokop.web.safety import WebBlockedError

PUBLIC_IP = "93.184.216.34"
PUBLIC_IPV6 = "2606:4700:4700::1111"

HTML = "<html><head><title>Pinned</title></head><body><p>Текст</p></body></html>"


class CountingResolver:
    def __init__(self, table):
        self.table = table
        self.calls: list[str] = []

    def __call__(self, host: str):
        self.calls.append(host)
        return self.table.get(host, [])


class RecordingTransport(httpx.AsyncBaseTransport):
    """Транспорт без ``MockTransport``: видит реальный request и extension."""

    def __init__(self, handler):
        self.handler = handler
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


def make_client(handler):
    transport = RecordingTransport(handler)
    return httpx.AsyncClient(transport=transport), transport


def page_response(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        text=HTML,
        headers={"content-type": "text/html; charset=utf-8"},
    )


def test_https_connects_to_pinned_ip_with_host_and_sni():
    resolver = CountingResolver({"example.com": [PUBLIC_IP]})
    client, transport = make_client(page_response)
    result = asyncio.run(
        fetch_http(
            "https://example.com/page?q=1",
            client=client,
            resolver=resolver,
        )
    )
    assert resolver.calls == ["example.com"]  # один резолв на хоп
    assert len(transport.requests) == 1
    request = transport.requests[0]
    assert request.url.scheme == "https"
    assert request.url.host == PUBLIC_IP
    assert request.url.path == "/page"
    assert request.url.params["q"] == "1"
    assert request.headers["host"] == "example.com"
    assert request.extensions.get("sni_hostname") == "example.com"
    assert result["url"] == "https://example.com/page?q=1"
    assert result["title"] == "Pinned"


def test_http_connects_to_pinned_ip_with_host_header():
    resolver = CountingResolver({"example.com": [PUBLIC_IP]})
    client, transport = make_client(page_response)
    result = asyncio.run(
        fetch_http("http://example.com/plain", client=client, resolver=resolver)
    )
    request = transport.requests[0]
    assert request.url.host == PUBLIC_IP
    assert request.headers["host"] == "example.com"
    assert request.extensions.get("sni_hostname") is None
    assert result["url"] == "http://example.com/plain"
    assert resolver.calls == ["example.com"]


def test_pinned_url_keeps_port_and_ipv6_target():
    resolver = CountingResolver({"example.com": [PUBLIC_IP], "v6.example": [PUBLIC_IPV6]})
    client, transport = make_client(page_response)
    asyncio.run(
        fetch_http(
            "https://example.com:8443/path",
            client=client,
            resolver=resolver,
        )
    )
    request = transport.requests[0]
    assert request.url.host == PUBLIC_IP
    assert request.url.port == 8443
    assert request.headers["host"] == "example.com:8443"
    assert request.extensions.get("sni_hostname") == "example.com"

    asyncio.run(
        fetch_http("https://v6.example/v6", client=client, resolver=resolver)
    )
    request = transport.requests[1]
    assert request.url.host == PUBLIC_IPV6
    assert request.headers["host"] == "v6.example"
    assert request.extensions.get("sni_hostname") == "v6.example"
    assert resolver.calls == ["example.com", "v6.example"]


def test_redirects_resolve_once_per_hop_and_pin_each_hop():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == PUBLIC_IP and request.headers["host"] == "example.com":
            return httpx.Response(302, headers={"location": "https://next.example/final"})
        if request.url.host == PUBLIC_IP and request.headers["host"] == "next.example":
            return page_response(request)
        raise AssertionError(f"неожиданный запрос: {request.url} host={request.headers.get('host')}")

    resolver = CountingResolver(
        {"example.com": [PUBLIC_IP], "next.example": [PUBLIC_IP]}
    )
    client, transport = make_client(handler)
    result = asyncio.run(
        fetch_http("https://example.com/start", client=client, resolver=resolver)
    )
    assert resolver.calls == ["example.com", "next.example"]
    assert len(transport.requests) == 2
    first, second = transport.requests
    assert first.url.host == PUBLIC_IP
    assert first.url.path == "/start"
    assert first.headers["host"] == "example.com"
    assert first.extensions.get("sni_hostname") == "example.com"
    assert second.url.host == PUBLIC_IP
    assert second.url.path == "/final"
    assert second.headers["host"] == "next.example"
    assert second.extensions.get("sni_hostname") == "next.example"
    assert result["url"] == "https://next.example/final"


def test_private_dns_blocks_before_transport_with_single_resolve():
    resolver = CountingResolver({"evil.example": ["10.0.0.5"]})
    client, transport = make_client(page_response)
    with pytest.raises(WebBlockedError):
        asyncio.run(
            fetch_http("https://evil.example/", client=client, resolver=resolver)
        )
    assert resolver.calls == ["evil.example"]
    assert transport.requests == []


def test_redirect_to_private_blocks_second_hop_before_transport():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://evil.example/x"})

    resolver = CountingResolver(
        {"example.com": [PUBLIC_IP], "evil.example": ["192.168.1.5"]}
    )
    client, transport = make_client(handler)
    with pytest.raises(WebBlockedError):
        asyncio.run(
            fetch_http("https://example.com/start", client=client, resolver=resolver)
        )
    assert resolver.calls == ["example.com", "evil.example"]
    assert len(transport.requests) == 1
    assert transport.requests[0].headers["host"] == "example.com"


def test_mock_transport_keeps_hostname_url_for_test_compatibility():
    resolver = CountingResolver({"example.com": [PUBLIC_IP]})
    recorder = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorder.append(request)
        return page_response(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    result = asyncio.run(
        fetch_http("https://example.com/page", client=client, resolver=resolver)
    )
    assert resolver.calls == ["example.com"]
    assert recorder[0].url.host == "example.com"
    assert result["url"] == "https://example.com/page"
