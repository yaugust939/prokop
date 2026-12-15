"""HTTP-провайдеры поиска и безопасное чтение страниц.

Провайдеры поиска (все — HTTP, без внешних библиотек):

- ``ddg`` — DuckDuckGo HTML (``https://html.duckduckgo.com/html/?q=...``);
- ``mojeek`` — HTML-выдача Mojeek;
- ``searxng`` — ``{base_url}/search?q=...&format=json``;
- ``brave`` — JSON API Brave Search (ключ в заголовке из ``api_key_env``);
- ``serpapi`` — JSON API SerpAPI (ключ в параметре из ``api_key_env``).

Чтение страницы (``fetch_http``):

- только ``http/https``, SSRF-проверка ``validate_url`` + ``check_public_host``
  на каждом хопе редиректа (``follow_redirects=False``, ``trust_env=False``,
  не более 3 редиректов);
- whitelist типов содержимого: ``text/html``, ``text/xhtml``,
  ``application/xhtml+xml``, ``text/plain``;
- потоковое чтение до ``max_fetch_bytes`` (обрыв + ``truncated``), затем
  очистка HTML и обрезка до ``max_fetch_chars``;
- ошибки — :class:`prokop.web.safety.WebError` с понятным сообщением без
  текста запроса, содержимого и секретов; сообщения маскируются
  ``mask_text``/``make_scrubber``.

Клиент ``httpx.AsyncClient`` и резолвер инъектируются — тесты работают без
сети через ``httpx.MockTransport`` и фейковый резолвер.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import time
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit

import httpx

from prokop.security.redact import make_scrubber, mask_text
from prokop.web.config import WebConfig
from prokop.web.html_text import (
    decode_bytes,
    extract_text,
    normalize_text,
)
from prokop.web.safety import (
    WebBlockedError,
    WebError,
    check_public_host,
    resolve_host,
    validate_url,
)

#: User-Agent для поиска и чтения страниц.
USER_AGENT = "Mozilla/5.0 (compatible; prokop/0.16; +https://prokop.local)"

#: Адреса провайдеров поиска.
DDG_URL = "https://html.duckduckgo.com/html/"
MOJEEK_URL = "https://www.mojeek.com/search"
BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"
SERPAPI_URL = "https://serpapi.com/search.json"

#: Максимум ручных редиректов при чтении страницы.
MAX_REDIRECTS = 3

#: Потолок размера ответа поиска (байты); дополнительно ограничен
#: ``web.max_fetch_bytes``.
MAX_SEARCH_RESPONSE_BYTES = 2_000_000

#: Статусы, считающиеся редиректом.
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

#: Разрешённые типы содержимого для чтения страницы.
ALLOWED_CONTENT_TYPES = frozenset(
    {"text/html", "text/xhtml", "application/xhtml+xml", "text/plain"}
)


def _safe(message: str, secrets: Iterable[str] = ()) -> str:
    """Замаскировать секреты и типовые токены в тексте ошибки."""
    masked = mask_text(message)
    secret_list = [secret for secret in secrets if secret]
    if secret_list:
        masked = make_scrubber(secret_list)(masked)
    return masked


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", str(value)).strip()


def _valid_result_url(raw: Any) -> str | None:
    """Принять только абсолютный http/https URL выдачи."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    try:
        validate_url(url)
    except WebBlockedError:
        return None
    return url


def _decode_ddg_href(href: str) -> str:
    """Раскрыть редирект DuckDuckGo ``/l/?uddg=<url>``."""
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
    if value.startswith("/l/") or (
        host.endswith("duckduckgo.com") and parsed.path.startswith("/l/")
    ):
        target = parse_qs(parsed.query).get("uddg", [""])[0]
        if target:
            return target
    return value


class _HtmlResultsParser(HTMLParser):
    """Парсер HTML-выдачи DDG/Mojeek в список результатов."""

    def __init__(self, mode: str) -> None:
        super().__init__(convert_charrefs=True)
        self.mode = mode
        self.results: list[dict[str, str]] = []
        self._capture: str | None = None
        self._depth = 0
        self._href = ""
        self._buf: list[str] = []
        self._attach_snippet = False

    def _begin(self, kind: str, href: str) -> None:
        self._capture = kind
        self._depth = 1
        self._href = href
        self._buf = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if self._capture is not None:
            self._depth += 1
            return
        name = tag.lower()
        attrs_map = {str(key).lower(): (value or "") for key, value in attrs}
        classes = set(attrs_map.get("class", "").split())
        if self.mode == "ddg":
            if name == "a" and "result__a" in classes:
                self._begin("title", attrs_map.get("href", ""))
            elif "result__snippet" in classes and self.results:
                self._begin("snippet", "")
        else:  # mojeek
            if name == "a" and ("ob" in classes or "title" in classes):
                self._begin("title", attrs_map.get("href", ""))
            elif name in ("p", "span", "div") and "s" in classes and self.results:
                self._begin("snippet", "")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if self._capture is not None:
            return
        name = tag.lower()
        if name in ("br", "hr"):
            return

    def handle_data(self, data: str) -> None:
        if self._capture is not None:
            self._buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if self._capture is None:
            return
        self._depth -= 1
        if self._depth > 0:
            return
        kind = self._capture
        self._capture = None
        text = _clean_text("".join(self._buf))
        if kind == "title":
            href = self._href
            if self.mode == "ddg":
                href = _decode_ddg_href(href)
            url = _valid_result_url(href)
            if url and text:
                self.results.append(
                    {"title": text, "url": url, "snippet": "", "published_at": ""}
                )
                self._attach_snippet = True
            else:
                self._attach_snippet = False
        elif kind == "snippet":
            if self._attach_snippet and self.results and not self.results[-1]["snippet"]:
                self.results[-1]["snippet"] = text


def _parse_html_results(html_text: str, mode: str) -> list[dict[str, str]]:
    parser = _HtmlResultsParser(mode)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        raise WebError("поиск: не удалось разобрать HTML-выдачу")
    return parser.results


def parse_ddg(html_text: str) -> list[dict[str, str]]:
    """Разобрать HTML-выдачу DuckDuckGo."""
    return _parse_html_results(html_text, "ddg")


def parse_mojeek(html_text: str) -> list[dict[str, str]]:
    """Разобрать HTML-выдачу Mojeek."""
    return _parse_html_results(html_text, "mojeek")


def _load_json(payload: Any, provider: str) -> Any:
    try:
        return json.loads(payload)
    except (ValueError, TypeError):
        raise WebError(f"поиск: некорректный JSON от провайдера {provider}")


def parse_searxng(payload: Any) -> list[dict[str, str]]:
    """Разобрать JSON-ответ SearXNG (``results``)."""
    data = _load_json(payload, "searxng")
    if not isinstance(data, dict):
        raise WebError("поиск: некорректный ответ searxng")
    raw = data.get("results")
    if not isinstance(raw, list):
        raise WebError("поиск: некорректный ответ searxng")
    results: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = _valid_result_url(item.get("url"))
        if not url:
            continue
        results.append(
            {
                "title": _clean_text(item.get("title")),
                "url": url,
                "snippet": _clean_text(item.get("content")),
                "published_at": _clean_text(
                    item.get("publishedDate") or item.get("pubdate")
                ),
            }
        )
    return results


def parse_brave(payload: Any) -> list[dict[str, str]]:
    """Разобрать JSON-ответ Brave Search (``web.results``)."""
    data = _load_json(payload, "brave")
    if not isinstance(data, dict):
        raise WebError("поиск: некорректный ответ brave")
    web = data.get("web")
    raw = web.get("results") if isinstance(web, dict) else None
    if not isinstance(raw, list):
        return []
    results: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = _valid_result_url(item.get("url"))
        if not url:
            continue
        results.append(
            {
                "title": _clean_text(item.get("title")),
                "url": url,
                "snippet": _clean_text(item.get("description")),
                "published_at": _clean_text(item.get("page_age") or item.get("age")),
            }
        )
    return results


def parse_serpapi(payload: Any) -> list[dict[str, str]]:
    """Разобрать JSON-ответ SerpAPI (``organic_results``)."""
    data = _load_json(payload, "serpapi")
    if not isinstance(data, dict):
        raise WebError("поиск: некорректный ответ serpapi")
    raw = data.get("organic_results")
    if not isinstance(raw, list):
        return []
    results: list[dict[str, str]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = _valid_result_url(item.get("link"))
        if not url:
            continue
        results.append(
            {
                "title": _clean_text(item.get("title")),
                "url": url,
                "snippet": _clean_text(item.get("snippet")),
                "published_at": _clean_text(item.get("date")),
            }
        )
    return results


def _api_key(provider: str, config: WebConfig, env: Mapping[str, str]) -> str:
    name = config.api_key_env
    if not name:
        raise WebError(f"поиск: для провайдера {provider} не задано web.api_key_env")
    value = env.get(name)
    if not isinstance(value, str) or not value.strip():
        raise WebError(
            f"поиск: не задана переменная окружения {name} для провайдера {provider}"
        )
    return value.strip()


def _effective_limit(limit: Any, config: WebConfig) -> int:
    maximum = int(config.max_results)
    if limit is None:
        return maximum
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise WebError("поиск: limit должен быть целым числом 1..10")
    if limit < 1 or limit > 10:
        raise WebError("поиск: limit должен быть в диапазоне 1..10")
    return min(limit, maximum)


async def search_http(
    query: str,
    *,
    config: WebConfig | None = None,
    client: httpx.AsyncClient | None = None,
    limit: int | None = None,
    env: Mapping[str, str] | None = None,
) -> list[dict[str, str]]:
    """Выполнить поиск через настроенного HTTP-провайдера.

    Возвращает список ``{title, url, snippet, published_at}`` (только
    http/https URL). Ошибки — :class:`WebError` без текста запроса и ключей.
    """
    cfg = config or WebConfig()
    if not isinstance(query, str) or not query.strip():
        raise WebError("поиск: пустой запрос")
    effective_limit = _effective_limit(limit, cfg)
    environment: Mapping[str, str] = os.environ if env is None else env
    provider = cfg.provider
    url: str
    params: dict[str, Any]
    headers: dict[str, str] = {"User-Agent": USER_AGENT}
    secrets: list[str] = []
    key: str | None = None

    if provider == "ddg":
        url = DDG_URL
        params = {"q": query}
        headers["Accept"] = "text/html,application/xhtml+xml"
    elif provider == "mojeek":
        url = MOJEEK_URL
        params = {"q": query}
        headers["Accept"] = "text/html,application/xhtml+xml"
    elif provider == "searxng":
        if not cfg.base_url:
            raise WebError("поиск: не задан web.base_url для провайдера searxng")
        url = validate_url(cfg.base_url.rstrip("/") + "/search")
        params = {"q": query, "format": "json"}
        headers["Accept"] = "application/json"
    elif provider == "brave":
        key = _api_key(provider, cfg, environment)
        secrets.append(key)
        url = BRAVE_URL
        params = {"q": query, "count": effective_limit}
        headers["Accept"] = "application/json"
        headers["X-Subscription-Token"] = key
    elif provider == "serpapi":
        key = _api_key(provider, cfg, environment)
        secrets.append(key)
        url = SERPAPI_URL
        params = {
            "q": query,
            "engine": "google",
            "api_key": key,
            "num": effective_limit,
        }
        headers["Accept"] = "application/json"
    else:  # pragma: no cover - отсекается конфигурацией
        raise WebError(f"поиск: неизвестный провайдер {provider}")

    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            timeout=cfg.timeout_s, follow_redirects=False, trust_env=False
        )
    assert client is not None
    max_bytes = min(int(cfg.max_fetch_bytes), MAX_SEARCH_RESPONSE_BYTES)
    try:
        content, content_type = await _search_get(
            client,
            url,
            params=params,
            headers=headers,
            timeout_s=cfg.timeout_s,
            max_bytes=max_bytes,
            secrets=secrets,
        )
    finally:
        if own_client:
            await client.aclose()

    try:
        if provider == "ddg":
            results = parse_ddg(decode_bytes(content, content_type))
        elif provider == "mojeek":
            results = parse_mojeek(decode_bytes(content, content_type))
        elif provider == "searxng":
            results = parse_searxng(content)
        elif provider == "brave":
            results = parse_brave(content)
        else:
            results = parse_serpapi(content)
    except WebError as exc:
        raise WebError(_safe(str(exc), secrets))
    except Exception:
        raise WebError(_safe("поиск: не удалось разобрать выдачу", secrets))

    if not results:
        raise WebError(_safe("поиск: пустой результат", secrets))
    return results[:effective_limit]


async def _search_get(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Mapping[str, Any],
    headers: Mapping[str, str],
    timeout_s: float,
    max_bytes: int,
    secrets: Iterable[str],
) -> tuple[bytes, str | None]:
    """GET поиска с потоковым лимитом ответа; ошибки без тела/ключа/запроса."""
    try:
        async with client.stream(
            "GET",
            url,
            params=dict(params),
            headers=dict(headers),
            timeout=timeout_s,
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if not (200 <= status < 300):
                host = urlsplit(url).hostname or ""
                raise WebError(_safe(f"HTTP {status} для {host}", secrets))
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                buffer.extend(chunk)
                if len(buffer) > max_bytes:
                    raise WebError(
                        _safe(
                            f"поиск: ответ провайдера превышает лимит {max_bytes} байт",
                            secrets,
                        )
                    )
            return bytes(buffer), response.headers.get("content-type")
    except httpx.TimeoutException:
        raise WebError(_safe(f"таймаут поиска ({timeout_s:g}с)", secrets))
    except (httpx.HTTPError, httpx.InvalidURL):
        raise WebError(_safe("поиск: сетевая ошибка", secrets))


def _media_type(content_type: str | None) -> str:
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def _fetch_headers() -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
    }


def _fetch_max_chars(max_chars: Any, config: WebConfig) -> int:
    if max_chars is None:
        return int(config.max_fetch_chars)
    if isinstance(max_chars, bool) or not isinstance(max_chars, int):
        raise WebError("fetch: max_chars должен быть целым положительным числом")
    if max_chars < 1:
        raise WebError("fetch: max_chars должен быть больше нуля")
    return min(max_chars, int(config.max_fetch_chars))


def _is_mock_transport(client: httpx.AsyncClient) -> bool:
    """Тестовый ``httpx.MockTransport`` (в т.ч. в монтированиях клиента)."""
    transport = getattr(client, "_transport", None)
    if isinstance(transport, httpx.MockTransport):
        return True
    mounts = getattr(client, "_mounts", None)
    if isinstance(mounts, dict):
        return any(isinstance(item, httpx.MockTransport) for item in mounts.values())
    return False


def _pin_fetch_target(
    url: str,
    resolver: Callable[[str], Iterable[str]],
) -> tuple[str, Any, str, str, str]:
    """Проверить URL (SSRF) и закрепить публичный IP — один DNS-резолв на хоп.

    Возвращает ``(checked_url, parsed, host, pinned_ip, host_header)``.
    Резолвер инкапсулируется в обёртку, поэтому ``check_public_host``
    вызывает его ровно один раз; все полученные адреса проверяются на
    публичность, а для подключения закрепляется первый из них.
    """
    captured: list[str] = []

    def capture(host: str) -> list[str]:
        addresses = list(resolver(host))
        captured.extend(str(address) for address in addresses)
        return addresses

    checked = check_public_host(url, resolver=capture)
    parsed = urlsplit(checked)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise WebBlockedError("URL: пустой хост")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        if not captured:
            raise WebBlockedError(f"URL: хост {host} не разрешился в IP-адрес")
        pinned = captured[0].split("%", 1)[0]
    else:
        pinned = host.split("%", 1)[0]
    host_display = f"[{host}]" if ":" in host else host
    if parsed.port is not None:
        host_header = f"{host_display}:{parsed.port}"
    else:
        host_header = host_display
    return checked, parsed, host, pinned, host_header


def _build_pinned_url(parsed: Any, pinned_ip: str) -> str:
    """URL для подключения к закреплённому IP (путь/query исходного URL)."""
    ip_display = f"[{pinned_ip}]" if ":" in pinned_ip else pinned_ip
    netloc = f"{ip_display}:{parsed.port}" if parsed.port is not None else ip_display
    path = parsed.path or "/"
    return urlunsplit((parsed.scheme, netloc, path, parsed.query, ""))


async def _fetch_hop(
    client: httpx.AsyncClient,
    request_url: str,
    *,
    headers: Mapping[str, str],
    extensions: dict[str, Any] | None,
    host: str,
    logical_url: str,
    timeout_s: float,
    max_bytes: int,
    char_limit: int,
) -> tuple[str, Any]:
    """Один хоп чтения: ``("redirect", location)`` или ``("ok", payload)``."""
    async with client.stream(
        "GET",
        request_url,
        headers=dict(headers),
        timeout=timeout_s,
        follow_redirects=False,
        extensions=extensions,
    ) as response:
        status = response.status_code
        if status in _REDIRECT_STATUSES:
            location = response.headers.get("location")
            if not location:
                raise WebError(_safe(f"редирект без заголовка Location для {host}"))
            return "redirect", location.strip()
        if status >= 300:
            raise WebError(_safe(f"HTTP {status} для {host}"))
        content_type = response.headers.get("content-type")
        media_type = _media_type(content_type)
        if media_type not in ALLOWED_CONTENT_TYPES:
            shown = media_type or "не указан"
            raise WebError(
                _safe(
                    "fetch: неподдерживаемый тип содержимого "
                    f"{shown} (разрешены HTML и текст)"
                )
            )
        buffer = bytearray()
        truncated_bytes = False
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            buffer.extend(chunk)
            if len(buffer) > max_bytes:
                del buffer[max_bytes:]
                truncated_bytes = True
                break
        raw = decode_bytes(bytes(buffer), content_type)
        if media_type == "text/plain":
            text = normalize_text(raw)
            title = ""
            truncated = truncated_bytes
            if len(text) > char_limit:
                text = text[:char_limit]
                truncated = True
        else:
            extracted = extract_text(raw, max_chars=char_limit)
            text = extracted.text
            title = extracted.title
            truncated = truncated_bytes or extracted.truncated
        return "ok", {
            "url": logical_url,
            "title": title,
            "text": text,
            "truncated": truncated,
        }


async def fetch_http(
    url: str,
    *,
    config: WebConfig | None = None,
    client: httpx.AsyncClient | None = None,
    resolver: Callable[[str], Iterable[str]] = resolve_host,
    max_chars: int | None = None,
) -> dict[str, Any]:
    """Безопасно прочитать страницу: SSRF-проверки, редиректы, очистка HTML.

    Общий дедлайн ``timeout_s`` действует на весь вызов (все хопы и чтение
    потока) через ``asyncio.wait_for``; таймаут — «таймаут чтения (Xs)».

    Возвращает ``{"url", "title", "text", "truncated"}``. Ошибки —
    :class:`WebError`/``WebBlockedError`` (без текста страницы и секретов).
    """
    cfg = config or WebConfig()
    char_limit = _fetch_max_chars(max_chars, cfg)
    current = validate_url(url)
    deadline = time.monotonic() + float(cfg.timeout_s)
    timeout_message = _safe(f"таймаут чтения ({cfg.timeout_s:g}с)")

    own_client = client is None
    if own_client:
        client = httpx.AsyncClient(
            timeout=cfg.timeout_s, follow_redirects=False, trust_env=False
        )
    assert client is not None

    try:
        redirects = 0
        mock_transport = _is_mock_transport(client)
        while True:
            checked_url, parsed, host, pinned_ip, host_header = _pin_fetch_target(
                current, resolver
            )
            current = checked_url
            headers = _fetch_headers()
            request_url = current
            extensions: dict[str, Any] | None = None
            if not mock_transport:
                # Pinned IP: соединение идёт на проверенный адрес, Host и SNI
                # остаются исходного хоста (защита от DNS rebinding / TOCTOU).
                request_url = _build_pinned_url(parsed, pinned_ip)
                headers["Host"] = host_header
                if parsed.scheme.lower() == "https":
                    extensions = {"sni_hostname": host}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WebError(timeout_message)
            try:
                kind, payload = await asyncio.wait_for(
                    _fetch_hop(
                        client,
                        request_url,
                        headers=headers,
                        extensions=extensions,
                        host=host,
                        logical_url=current,
                        timeout_s=cfg.timeout_s,
                        max_bytes=int(cfg.max_fetch_bytes),
                        char_limit=char_limit,
                    ),
                    timeout=remaining,
                )
            except (asyncio.TimeoutError, httpx.TimeoutException):
                raise WebError(timeout_message)
            except (httpx.HTTPError, httpx.InvalidURL):
                raise WebError(_safe("fetch: сетевая ошибка"))
            if kind == "redirect":
                redirects += 1
                if redirects > MAX_REDIRECTS:
                    raise WebError(
                        _safe(f"слишком много редиректов (>{MAX_REDIRECTS})")
                    )
                current = validate_url(urljoin(current, str(payload)))
                continue
            return payload
    finally:
        if own_client:
            await client.aclose()
