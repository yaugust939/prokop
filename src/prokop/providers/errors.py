"""Структурированные ошибки провайдера и их классификация.

Модуль переводит сбои вызова модели в :class:`ProviderError` с категорией из
фиксированного набора ``rate_limit | auth | transient | network | invalid |
context``. Классификация опирается на HTTP-статус и тип исключения ``httpx``,
а не на разбор произвольного текста сообщения (текст используется только как
дополнительный признак превышения контекста для 400/413).

Значения ключей никогда не попадают в сообщение ошибки: для диагностики
используется :func:`key_id_of` — первые 8 символов sha256 значения, а
подстановки секретов вырезает :func:`scrub_secret`.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

#: Допустимые категории ошибки провайдера.
CATEGORIES: tuple[str, ...] = (
    "rate_limit",
    "auth",
    "transient",
    "network",
    "invalid",
    "context",
)

#: Категории, для которых повтор вызова модели имеет смысл.
RETRYABLE_CATEGORIES: frozenset[str] = frozenset(
    {"rate_limit", "transient", "network"}
)

#: Категории, при которых ключ уходит на кулдаун/помечается нерабочим.
KEY_ROTATION_CATEGORIES: frozenset[str] = frozenset({"rate_limit", "auth"})

#: Категории по умолчанию, переключающие на запасного провайдера.
DEFAULT_FALLBACK_TRIGGERS: tuple[str, ...] = (
    "rate_limit",
    "transient",
    "network",
    "auth",
)

#: Признаки превышения контекста в теле ответа 400/413 (нижний регистр).
_CONTEXT_MARKERS: tuple[str, ...] = (
    "maximum context length",
    "context length",
    "context_length_exceeded",
    "context window",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
    "reduce the length",
    "exceeds the context",
    "превышен контекст",
    "слишком длинный контекст",
)

#: Шаблоны токенов, которые вырезаются даже без явного списка секретов.
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b")


def key_id_of(value: Any) -> Optional[str]:
    """Вернуть идентификатор ключа: первые 8 hex-символов sha256 значения.

    Само значение не хранится и не возвращается. ``None`` означает отсутствие
    ключа; для любого другого значения (включая пустую строку) результат —
    детерминированный 8-символьный хеш.
    """
    if value is None:
        return None
    if isinstance(value, bytes):
        data = value
    else:
        data = str(value).encode("utf-8")
    return hashlib.sha256(data).hexdigest()[:8]


def _flatten_secrets(items: Iterable[Any]) -> list[str]:
    """Развернуть аргументы секретов (строки, списки, кортежи) в плоский список."""
    flat: list[str] = []
    for item in items:
        if item is None:
            continue
        if isinstance(item, str):
            if item:
                flat.append(item)
            continue
        if isinstance(item, (bytes, bytearray)):
            try:
                text = item.decode("utf-8", errors="ignore")
            except Exception:  # noqa: BLE001 — не роняем редакцию
                continue
            if text:
                flat.append(text)
            continue
        if isinstance(item, Iterable):
            flat.extend(_flatten_secrets(item))
        else:
            text = str(item)
            if text:
                flat.append(text)
    # Длинные значения заменяем первыми, чтобы короткое не разрезало длинное.
    return sorted(set(flat), key=len, reverse=True)


def scrub_secret(text: Any, *secrets: Any) -> str:
    """Вырезать секреты из текста, заменяя их на ``***``.

    Принимает явные значения секретов (строкой, кортежем/списком или именованным
    аргументом) и дополнительно маскирует типовые шаблоны ``Bearer ...`` и
    ``sk-...``. Пустые значения игнорируются, чтобы не испортить текст.
    """
    result = "" if text is None else str(text)
    for secret in _flatten_secrets(secrets):
        result = result.replace(secret, "***")
    result = _BEARER_RE.sub(r"\1***", result)
    result = _SK_RE.sub("***", result)
    return result


def parse_retry_after(value: Any, *, now: Optional[datetime] = None) -> Optional[float]:
    """Разобрать ``Retry-After`` в секунды ожидания.

    Поддерживаются числовые секунды (число или строка) и HTTP-date по RFC 7231.
    Также принимается mapping с заголовками (ключ ``Retry-After`` сравнивается
    без учёта регистра). Прошедшая дата даёт ``0.0`` секунд, нераспознанное
    значение — ``None``. Отрицательное число считается некорректным — ``None``.
    """
    if isinstance(value, Mapping):
        header = None
        for key, item in value.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                header = item
                break
        if header is None:
            return None
        return parse_retry_after(header, now=now)
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number) or number < 0:
            return None
        return number
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        number = None
    if number is not None:
        if not math.isfinite(number) or number < 0:
            return None
        return number
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    delta = (parsed - current).total_seconds()
    return max(0.0, delta)


def _is_context_body(body: Any) -> bool:
    if body is None:
        return False
    text = str(body).lower()
    return any(marker in text for marker in _CONTEXT_MARKERS)


def classify_status(status: Any, body: Any = "") -> str:
    """Классифицировать HTTP-статус ответа провайдера в категорию ошибки.

    - 429 — ``rate_limit``;
    - 401/403 — ``auth``;
    - 408 и 5xx — ``transient``;
    - 400/413 с признаком превышения контекста — ``context``;
    - прочие 4xx и неизвестные коды — ``invalid``.
    """
    try:
        code = int(status)
    except (TypeError, ValueError):
        return "invalid"
    if code == 429:
        return "rate_limit"
    if code in (401, 403):
        return "auth"
    if code == 408 or 500 <= code <= 599:
        return "transient"
    if code in (400, 413) and _is_context_body(body):
        return "context"
    return "invalid"


def classify_exception(exc: BaseException) -> str:
    """Классифицировать исключение вызова модели в категорию ошибки.

    Порядок проверок важен: ``httpx.HTTPStatusError`` несёт статус ответа и
    разбирается :func:`classify_status`; таймауты считаются ``transient``;
    сетевые ошибки и обрывы протокола — ``network``; остальные ошибки —
    ``invalid`` (детерминированные, без повтора).
    """
    if isinstance(exc, ProviderError):
        return exc.category
    if isinstance(exc, httpx.HTTPStatusError):
        response = exc.response
        try:
            body = response.text
        except Exception:  # noqa: BLE001 — тело может быть недоступно
            body = ""
        return classify_status(response.status_code, body)
    if isinstance(exc, httpx.TimeoutException):
        return "transient"
    if isinstance(exc, (TimeoutError,)):
        return "transient"
    if isinstance(
        exc,
        (
            httpx.NetworkError,
            httpx.ProxyError,
            httpx.ProtocolError,
            httpx.RequestError,
        ),
    ):
        return "network"
    if isinstance(exc, httpx.InvalidURL):
        return "invalid"
    if isinstance(exc, ConnectionError):
        return "network"
    return "invalid"


class ProviderError(Exception):
    """Ошибка вызова модели с категорией и безопасной диагностикой.

    Поля: ``category``, ``status``, ``retry_after``, ``provider``, ``key_id``,
    ``message``. Значения секретов попадают только через ``message`` и
    вырезаются :func:`scrub_secret` (явные ``secret``/``secrets`` или шаблоны
    ``Bearer``/``sk-...``). ``str``/``repr`` не содержат значений ключей.
    """

    def __init__(
        self,
        category: str,
        status: Optional[int] = None,
        retry_after: Optional[float] = None,
        provider: Optional[str] = None,
        key_id: Optional[str] = None,
        message: str = "",
        *,
        secret: Optional[str] = None,
        secrets: Any = (),
    ) -> None:
        normalized = str(category).strip().lower()
        if normalized not in CATEGORIES:
            raise ValueError(
                f"неизвестная категория ошибки провайдера: {category!r}; "
                f"допустимы {', '.join(CATEGORIES)}"
            )
        self.category = normalized
        self.status = int(status) if status is not None else None
        self.retry_after = (
            float(retry_after) if retry_after is not None else None
        )
        self.provider = provider
        self.key_id = key_id
        extra: list[Any] = []
        if secret is not None:
            extra.append(secret)
        if secrets:
            extra.append(secrets)
        self.message = scrub_secret(message, *extra)
        super().__init__(self.message)

    @property
    def retryable(self) -> bool:
        """Можно ли повторить вызов при данной категории ошибки."""
        return self.category in RETRYABLE_CATEGORIES

    def _format(self) -> str:
        parts = [self.category]
        if self.status is not None:
            parts.append(str(self.status))
        location = []
        if self.provider:
            location.append(f"provider={self.provider}")
        if self.key_id:
            location.append(f"key_id={self.key_id}")
        if location:
            parts.append(" ".join(location))
        head = " ".join(parts)
        detail = scrub_secret(self.message)
        if self.retry_after is not None:
            head = f"{head} retry_after={self.retry_after:g}"
        return f"{head}: {detail}" if detail else head

    def __str__(self) -> str:
        return self._format()

    def __repr__(self) -> str:
        return (
            "ProviderError("
            f"category={self.category!r}, status={self.status!r}, "
            f"retry_after={self.retry_after!r}, provider={self.provider!r}, "
            f"key_id={self.key_id!r}, message={scrub_secret(self.message)!r})"
        )
