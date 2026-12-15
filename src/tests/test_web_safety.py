"""Тесты SSRF-защиты: URL, публичность IP, резолв хоста.

Сеть не используется: резолвер инъектируется фейковой функцией.
Проверяются схемы, учётные данные, порты, блокировка приватных и служебных
диапазонов IPv4/IPv6, IPv4-mapped IPv6, DNS→приватный адрес и ошибки резолва.
"""

from __future__ import annotations

import pytest

from prokop.web.safety import (
    WebBlockedError,
    WebError,
    check_public_host,
    is_public_ip,
    validate_url,
)


def test_validate_url_accepts_http_https_and_normalizes():
    assert validate_url("  https://example.com/path?q=1#frag  ") == (
        "https://example.com/path?q=1#frag"
    )
    assert validate_url("http://example.com:8080/a") == "http://example.com:8080/a"
    assert validate_url("HTTP://Example.COM/") == "HTTP://Example.COM/"
    assert validate_url("https://[2606:4700:4700::1111]/") == "https://[2606:4700:4700::1111]/"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "gopher://example.com/",
        "//example.com/path",
        "example.com/path",
        "http:///path",
        "http://",
        "http://user:pass@example.com/",
        "http://user@example.com/",
        "http://example.com:0/",
        "http://example.com:70000/",
        "http://example.com:abc/",
        "http://exa mple.com/",
        "",
        "   ",
    ],
)
def test_validate_url_rejects_unsafe(url):
    with pytest.raises(WebBlockedError):
        validate_url(url)


def test_validate_url_rejects_non_string():
    with pytest.raises(WebBlockedError):
        validate_url(None)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "ip",
    [
        "8.8.8.8",
        "1.1.1.1",
        "93.184.216.34",
        "172.32.0.1",
        "2606:4700:4700::1111",
        "::ffff:8.8.8.8",
        "2001:4860:4860::8888",
    ],
)
def test_is_public_ip_allows_public(ip):
    assert is_public_ip(ip) is True


@pytest.mark.parametrize(
    "ip",
    [
        "0.0.0.0",
        "0.1.2.3",
        "10.0.0.1",
        "10.255.255.255",
        "100.64.0.1",
        "100.127.255.254",
        "127.0.0.1",
        "127.255.255.255",
        "169.254.169.254",
        "172.16.0.1",
        "172.31.255.255",
        "192.0.0.1",
        "192.0.2.1",
        "192.168.0.1",
        "192.168.255.255",
        "198.18.0.1",
        "198.19.255.255",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "239.255.255.255",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fc00::1",
        "fd12:3456::1",
        "fe80::1",
        "ff02::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_is_public_ip_blocks_private_and_special(ip):
    assert is_public_ip(ip) is False


def test_is_public_ip_invalid_returns_false():
    assert is_public_ip("not-an-ip") is False
    assert is_public_ip("") is False
    assert is_public_ip("999.999.999.999") is False


def test_check_public_host_allows_public_resolution():
    seen = []

    def resolver(host):
        seen.append(host)
        return ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"]

    url = "https://example.com/page"
    assert check_public_host(url, resolver=resolver) == url
    assert seen == ["example.com"]


def test_check_public_host_blocks_dns_to_private_ip():
    calls = []

    def resolver(host):
        calls.append(host)
        return ["10.0.0.5"]

    with pytest.raises(WebBlockedError) as excinfo:
        check_public_host("http://evil.example/", resolver=resolver)
    assert "evil.example" in str(excinfo.value)
    assert "10.0.0.5" in str(excinfo.value)
    assert calls == ["evil.example"]


def test_check_public_host_blocks_mixed_public_and_private():
    def resolver(host):
        return ["93.184.216.34", "192.168.1.10"]

    with pytest.raises(WebBlockedError):
        check_public_host("http://mixed.example/", resolver=resolver)


def test_check_public_host_resolver_failure_blocks():
    def resolver(host):
        raise OSError("dns down")

    with pytest.raises(WebBlockedError) as excinfo:
        check_public_host("http://fail.example/", resolver=resolver)
    assert "fail.example" in str(excinfo.value)


def test_check_public_host_empty_resolution_blocks():
    with pytest.raises(WebBlockedError):
        check_public_host("http://empty.example/", resolver=lambda host: [])


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://192.168.1.1/",
        "http://[::1]/",
        "http://169.254.169.254/latest/meta-data",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_check_public_host_blocks_private_ip_literal_without_resolver(url):
    def resolver(host):  # pragma: no cover - не должен вызываться
        raise AssertionError("резолвер не должен вызываться для IP-литерала")

    with pytest.raises(WebBlockedError):
        check_public_host(url, resolver=resolver)


def test_check_public_host_blocks_localhost_without_resolver():
    def resolver(host):  # pragma: no cover
        raise AssertionError("резолвер не должен вызываться для localhost")

    for url in ("http://localhost/", "http://sub.localhost/"):
        with pytest.raises(WebBlockedError):
            check_public_host(url, resolver=resolver)


def test_check_public_host_accepts_public_ip_literal_without_resolver():
    def resolver(host):  # pragma: no cover
        raise AssertionError("резолвер не должен вызываться")

    assert check_public_host("http://93.184.216.34/", resolver=resolver) == (
        "http://93.184.216.34/"
    )
    assert check_public_host("https://[2606:4700:4700::1111]/", resolver=resolver)


def test_web_blocked_error_is_web_error():
    assert issubclass(WebBlockedError, WebError)
