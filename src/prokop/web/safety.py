"""SSRF-защита веб-контура: проверка URL, резолв хоста и публичность IP.

Правила:

- разрешены только схемы ``http`` и ``https``;
- учётные данные в адресе (``user:pass@host``) запрещены;
- порт — 1..65535 (если указан), хост непустой;
- хост резолвится, и **все** полученные адреса должны быть публичными;
  любой приватный/служебный адрес — :class:`WebBlockedError`;
- IPv4-mapped IPv6 (``::ffff:127.0.0.1``) проверяется как IPv4.

Резолвер инъектируется (``resolver``), чтобы тесты не ходили в сеть.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Callable, Iterable
from urllib.parse import urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class WebError(RuntimeError):
    """Ошибка веб-операции с понятным сообщением (без секретов и тел)."""


class WebBlockedError(WebError):
    """URL или адрес заблокирован правилами безопасности (SSRF)."""


#: Явно заблокированные сети IPv4 (в дополнение к флагам ``ipaddress``).
_BLOCKED_V4: tuple[ipaddress.IPv4Network, ...] = tuple(
    ipaddress.ip_network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)

#: Явно заблокированные сети IPv6.
_BLOCKED_V6: tuple[ipaddress.IPv6Network, ...] = tuple(
    ipaddress.ip_network(net)
    for net in (
        "::/128",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
        "ff00::/8",
        "2001:db8::/32",
    )
)


def validate_url(url: str) -> str:
    """Проверить URL по правилам безопасности; вернуть очищенную строку."""
    if not isinstance(url, str) or not url.strip():
        raise WebBlockedError("URL: пустой адрес")
    text = url.strip()
    if any(ord(ch) < 32 or ch.isspace() for ch in text):
        raise WebBlockedError("URL: содержит пробелы или управляющие символы")
    try:
        parsed = urlsplit(text)
    except ValueError:
        raise WebBlockedError("URL: не удалось разобрать адрес")
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        shown = scheme or "отсутствует"
        raise WebBlockedError(
            f"URL: схема {shown} запрещена (разрешены только http/https)"
        )
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise WebBlockedError("URL: учётные данные (user:pass@) в адресе запрещены")
    host = parsed.hostname
    if not host:
        raise WebBlockedError("URL: пустой хост")
    try:
        port = parsed.port
    except ValueError:
        raise WebBlockedError("URL: недопустимый порт")
    if port is not None and not (1 <= port <= 65535):
        raise WebBlockedError(f"URL: порт {port} вне диапазона 1..65535")
    if any(ord(ch) < 33 or ch in '<>"\\' for ch in host):
        raise WebBlockedError("URL: недопустимые символы в хосте")
    return text


def _normalize_ip(ip: str | IPAddress) -> IPAddress | None:
    if isinstance(ip, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        address: IPAddress = ip
    else:
        if not isinstance(ip, str):
            return None
        text = ip.strip()
        if text.startswith("[") and text.endswith("]"):
            text = text[1:-1]
        if "%" in text:
            text = text.split("%", 1)[0]
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_public_ip(ip: str | IPAddress) -> bool:
    """Является ли адрес публичным (не приватный/служебный/зарезервированный)."""
    address = _normalize_ip(ip)
    if address is None:
        return False
    if (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    ):
        return False
    if address.version == 4:
        for network in _BLOCKED_V4:
            if address in network:
                return False
    else:
        for network in _BLOCKED_V6:
            if address in network:
                return False
    return True


def resolve_host(host: str) -> list[str]:
    """Разрешить хост в список IP-адресов (``socket.getaddrinfo``)."""
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    addresses: list[str] = []
    for info in infos:
        raw = str(info[4][0])
        if "%" in raw:
            raw = raw.split("%", 1)[0]
        if raw not in addresses:
            addresses.append(raw)
    return addresses


def check_public_host(
    url: str,
    resolver: Callable[[str], Iterable[str]] = resolve_host,
) -> str:
    """Проверить, что хост URL разрешается только в публичные адреса.

    Сначала :func:`validate_url`, затем проверка IP-литерала или резолв.
    Любой непубличный адрес — :class:`WebBlockedError`.
    """
    text = validate_url(url)
    parsed = urlsplit(text)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise WebBlockedError("URL: пустой хост")

    literal = _normalize_ip(host)
    if literal is not None:
        if not is_public_ip(literal):
            raise WebBlockedError(f"URL: адрес {host} не является публичным")
        return text

    if host == "localhost" or host.endswith(".localhost"):
        raise WebBlockedError(f"URL: локальный хост {host} запрещён")

    try:
        addresses = list(resolver(host))
    except Exception:
        raise WebBlockedError(f"URL: не удалось разрешить хост {host}")
    if not addresses:
        raise WebBlockedError(f"URL: хост {host} не разрешился в IP-адрес")
    for address in addresses:
        if not is_public_ip(address):
            raise WebBlockedError(
                f"URL: хост {host} разрешается в непубличный адрес {address}"
            )
    return text
