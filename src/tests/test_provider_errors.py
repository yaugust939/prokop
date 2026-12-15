"""Тесты классификации ошибок провайдера (``prokop.providers.errors``).

Сеть не используется: HTTP-ответы создаются локально через ``httpx.Response``
без отправки запроса.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from prokop.providers.errors import (
    CATEGORIES,
    DEFAULT_FALLBACK_TRIGGERS,
    RETRYABLE_CATEGORIES,
    ProviderError,
    classify_exception,
    classify_status,
    key_id_of,
    parse_retry_after,
    scrub_secret,
)


def _request() -> httpx.Request:
    return httpx.Request("POST", "https://api.example.invalid/chat/completions")


def _status_error(status: int, body: str = "", headers: dict[str, str] | None = None):
    response = httpx.Response(
        status,
        text=body,
        headers=headers or {},
        request=_request(),
    )
    return httpx.HTTPStatusError("ошибка провайдера", request=_request(), response=response)


# --- категории и ProviderError --------------------------------------------


def test_categories_cover_contract():
    assert set(CATEGORIES) == {
        "rate_limit",
        "auth",
        "transient",
        "network",
        "invalid",
        "context",
    }
    assert RETRYABLE_CATEGORIES == {"rate_limit", "transient", "network"}
    assert DEFAULT_FALLBACK_TRIGGERS == ("rate_limit", "transient", "network", "auth")


def test_provider_error_fields_and_positional_order():
    error = ProviderError(
        "rate_limit",
        429,
        7.0,
        "deepseek",
        "abcd1234",
        "лимит",
    )
    assert error.category == "rate_limit"
    assert error.status == 429
    assert error.retry_after == 7.0
    assert error.provider == "deepseek"
    assert error.key_id == "abcd1234"
    assert error.message == "лимит"
    assert error.retryable is True
    assert "rate_limit" in str(error)
    assert "deepseek" in str(error)


def test_provider_error_rejects_unknown_category():
    with pytest.raises(ValueError):
        ProviderError("mystery", message="x")


@pytest.mark.parametrize(
    ("category", "retryable"),
    [
        ("rate_limit", True),
        ("transient", True),
        ("network", True),
        ("auth", False),
        ("invalid", False),
        ("context", False),
    ],
)
def test_retryable_matches_category(category, retryable):
    error = ProviderError(category, message="x")
    assert error.retryable is retryable


# --- классификация по статусу ---------------------------------------------


def test_429_with_retry_after_header_is_rate_limit():
    exc = _status_error(429, "too many requests", headers={"Retry-After": "7"})
    assert classify_exception(exc) == "rate_limit"
    assert classify_status(429) == "rate_limit"
    retry_after = parse_retry_after(exc.response.headers.get("Retry-After"))
    assert retry_after == 7.0
    provider_error = ProviderError(
        classify_exception(exc),
        status=exc.response.status_code,
        retry_after=retry_after,
        provider="deepseek",
        key_id=key_id_of("sk-secret"),
        message=exc.response.text,
    )
    assert provider_error.category == "rate_limit"
    assert provider_error.retry_after == 7.0


def test_503_is_transient():
    assert classify_status(503) == "transient"
    assert classify_exception(_status_error(503, "overloaded")) == "transient"


@pytest.mark.parametrize("status", [500, 502, 503, 504, 599, 408])
def test_server_and_timeout_statuses_are_transient(status):
    assert classify_status(status) == "transient"


def test_connect_error_is_network():
    assert classify_exception(httpx.ConnectError("нет соединения")) == "network"
    assert classify_exception(httpx.ReadError("разрыв")) == "network"
    assert classify_exception(httpx.RemoteProtocolError("обрыв")) == "network"
    assert classify_exception(ConnectionError("сброс")) == "network"


def test_timeout_exception_is_transient():
    assert classify_exception(httpx.ReadTimeout("долго")) == "transient"
    assert classify_exception(TimeoutError("долго")) == "transient"


def test_400_without_context_is_invalid():
    assert classify_status(400, "bad request") == "invalid"
    assert classify_exception(_status_error(400, "bad request")) == "invalid"


@pytest.mark.parametrize(
    "body",
    [
        "This model's maximum context length is 8192 tokens",
        "maximum context length exceeded",
        "context_length_exceeded",
        "prompt is too long: reduce the length of the messages",
    ],
)
def test_400_context_overflow_is_context(body):
    assert classify_status(400, body) == "context"
    assert classify_exception(_status_error(400, body)) == "context"


def test_413_with_context_marker_is_context():
    assert classify_status(413, "maximum context length exceeded") == "context"
    assert classify_status(413, "payload too large") == "invalid"


@pytest.mark.parametrize("status", [401, 403])
def test_auth_statuses(status):
    assert classify_status(status) == "auth"
    assert classify_exception(_status_error(status, "forbidden")) == "auth"


@pytest.mark.parametrize("status", [404, 409, 418, 422, 451, 0, 999])
def test_other_statuses_are_invalid(status):
    assert classify_status(status) == "invalid"


def test_context_marker_on_other_status_is_not_context():
    assert classify_status(500, "maximum context length") == "transient"
    assert classify_status(429, "maximum context length") == "rate_limit"


def test_provider_error_passthrough_in_classify_exception():
    error = ProviderError("context", 400, message="maximum context length")
    assert classify_exception(error) == "context"


def test_unknown_exception_is_invalid():
    assert classify_exception(ValueError("мусор")) == "invalid"


# --- Retry-After -----------------------------------------------------------


def test_parse_retry_after_seconds():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(" 7 ") == 7.0
    assert parse_retry_after("1.5") == 1.5
    assert parse_retry_after(3) == 3.0
    assert parse_retry_after(0) == 0.0


def test_parse_retry_after_http_date():
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    future = now + timedelta(seconds=45)
    header = future.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(header, now=now) == 45.0


def test_parse_retry_after_past_date_is_zero():
    now = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    past = now - timedelta(seconds=30)
    header = past.strftime("%a, %d %b %Y %H:%M:%S GMT")
    assert parse_retry_after(header, now=now) == 0.0


@pytest.mark.parametrize(
    "value",
    [None, "", "   ", "abc", "10.5.3", -1, "-5", True, float("nan"), float("inf")],
)
def test_parse_retry_after_invalid_is_none(value):
    assert parse_retry_after(value) is None


def test_parse_retry_after_accepts_headers_mapping():
    headers = {"Retry-After": "12"}
    assert parse_retry_after(headers) == 12.0
    assert parse_retry_after({"Content-Type": "text/plain"}) is None


# --- key_id и редакция секретов -------------------------------------------


def test_key_id_is_stable_hash_prefix_and_hides_value():
    secret = "sk-test-secret-value"
    expected = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:8]
    assert key_id_of(secret) == expected
    assert key_id_of(secret) == key_id_of(secret)
    assert len(key_id_of(secret)) == 8
    assert secret not in key_id_of(secret)
    assert key_id_of("sk-test-secret-value-2") != key_id_of(secret)
    assert key_id_of(None) is None


def test_scrub_secret_replaces_value_and_patterns():
    secret = "sk-live-super-secret"
    text = f"Authorization: Bearer {secret}; key={secret}"
    scrubbed = scrub_secret(text, secret)
    assert secret not in scrubbed
    assert "***" in scrubbed
    assert scrub_secret("Bearer abcdef123456") == "Bearer ***"
    assert "sk-abcdef123456" not in scrub_secret("token sk-abcdef123456")
    assert scrub_secret("обычный текст", "", None) == "обычный текст"


def test_provider_error_str_and_repr_do_not_leak_secret():
    secret = "sk-live-super-secret"
    error = ProviderError(
        "auth",
        status=401,
        provider="deepseek",
        key_id=key_id_of(secret),
        message=f"invalid api key {secret}",
        secret=secret,
    )
    assert secret not in str(error)
    assert secret not in repr(error)
    assert "***" in str(error)
    assert error.key_id == key_id_of(secret)


def test_provider_error_message_scrubs_patterns_without_explicit_secret():
    error = ProviderError(
        "rate_limit",
        status=429,
        message="upstream rejected header Authorization: Bearer sk-abcdef123456789",
    )
    assert "sk-abcdef123456789" not in str(error)
    assert "Bearer ***" in str(error)
