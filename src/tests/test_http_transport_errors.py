"""Тесты HTTP-транспорта: одна попытка, ProviderError, Retry-After, usage_present.

Сеть не используется: запросы обслуживает ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from prokop.providers.errors import ProviderError
from prokop.providers.profile import ProviderProfile
from prokop.transport.base import ModelResponse, TransportConfig
from prokop.transport.http_transport import ChatCompletionsTransport

SECRET = "sk-canary-transport-secret-123456"


def _profile() -> ProviderProfile:
    return ProviderProfile(
        name="deepseek",
        api_mode="chat_completions",
        env_vars=["DEEPSEEK_API_KEY"],
        base_url="https://api.example.invalid/v1",
    )


def _config() -> TransportConfig:
    return TransportConfig(
        model="deepseek-chat",
        messages=[{"role": "user", "content": "привет"}],
    )


class RecordingTransport:
    """Считает запросы и возвращает заготовленный ответ по очереди."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _call(responder, *, api_key: str | None = SECRET):
    recorder = RecordingTransport([responder] if not isinstance(responder, list) else responder)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    transport = ChatCompletionsTransport(
        _profile(),
        api_key=api_key,
        client=client,
    )

    async def run():
        try:
            return await transport.call(_config())
        finally:
            await transport.close()

    return asyncio.run(run()), recorder


def _ok(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


# --- ошибки и ровно одна попытка ------------------------------------------


def test_503_is_one_request_and_transient_provider_error():
    with pytest.raises(ProviderError) as excinfo:
        _call(httpx.Response(503, text="overloaded"))
    error = excinfo.value
    assert error.category == "transient"
    assert error.status == 503
    assert error.provider == "deepseek"
    assert error.key_id is not None


def test_503_counted_exactly_one_request():
    responses = [httpx.Response(503, text="down")] * 5
    recorder = RecordingTransport(responses)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    transport = ChatCompletionsTransport(_profile(), api_key=SECRET, client=client)

    async def run():
        try:
            await transport.call(_config())
        finally:
            await transport.close()

    with pytest.raises(ProviderError):
        asyncio.run(run())
    assert len(recorder.requests) == 1


def test_429_with_retry_after_is_rate_limit():
    with pytest.raises(ProviderError) as excinfo:
        _call(
            httpx.Response(
                429,
                text="too many requests",
                headers={"Retry-After": "7"},
            )
        )
    error = excinfo.value
    assert error.category == "rate_limit"
    assert error.status == 429
    assert error.retry_after == 7.0
    assert error.retryable is True


def test_429_invalid_retry_after_is_none():
    with pytest.raises(ProviderError) as excinfo:
        _call(
            httpx.Response(
                429,
                text="too many requests",
                headers={"Retry-After": "bogus"},
            )
        )
    assert excinfo.value.category == "rate_limit"
    assert excinfo.value.retry_after is None


@pytest.mark.parametrize("status", [401, 403])
def test_auth_statuses(status):
    with pytest.raises(ProviderError) as excinfo:
        _call(httpx.Response(status, text="forbidden"))
    error = excinfo.value
    assert error.category == "auth"
    assert error.status == status
    assert error.retryable is False


def test_400_without_context_is_invalid():
    with pytest.raises(ProviderError) as excinfo:
        _call(httpx.Response(400, text="bad request"))
    assert excinfo.value.category == "invalid"
    assert excinfo.value.status == 400


def test_400_context_overflow_is_context():
    with pytest.raises(ProviderError) as excinfo:
        _call(
            httpx.Response(
                400,
                json={"error": {"message": "This model's maximum context length is 8192"}},
            )
        )
    assert excinfo.value.category == "context"


def test_network_exception_is_network_provider_error():
    request = httpx.Request("POST", "https://api.example.invalid/v1/chat/completions")
    err = httpx.ConnectError("нет соединения", request=request)
    with pytest.raises(ProviderError) as excinfo:
        _call(err)
    assert excinfo.value.category == "network"
    assert excinfo.value.status is None


def test_timeout_is_transient_provider_error():
    request = httpx.Request("POST", "https://api.example.invalid/v1/chat/completions")
    err = httpx.ReadTimeout("долго", request=request)
    with pytest.raises(ProviderError) as excinfo:
        _call(err)
    assert excinfo.value.category == "transient"


def test_secret_in_response_body_is_not_in_exception():
    body = f"invalid api key {SECRET} in Authorization: Bearer {SECRET}"
    with pytest.raises(ProviderError) as excinfo:
        _call(httpx.Response(401, text=body))
    error = excinfo.value
    assert SECRET not in str(error)
    assert SECRET not in repr(error)
    assert "***" in str(error)
    assert error.key_id is not None
    assert SECRET not in str(error.key_id)


# --- разбор успешного ответа и usage_present -------------------------------


def test_usage_present_true_when_usage_in_response():
    payload = {
        "choices": [{"message": {"content": "ответ"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 22},
    }
    response, recorder = _call(_ok(payload))
    assert isinstance(response, ModelResponse)
    assert len(recorder.requests) == 1
    assert response.usage_present is True
    assert response.content == "ответ"
    assert response.tokens_in == 11
    assert response.tokens_out == 22


def test_usage_present_false_without_usage():
    payload = {
        "choices": [{"message": {"content": "ответ"}, "finish_reason": "stop"}]
    }
    response, _ = _call(_ok(payload))
    assert response.usage_present is False
    assert response.tokens_in == 0
    assert response.tokens_out == 0


def test_usage_present_false_for_null_usage():
    payload = {
        "choices": [{"message": {"content": "ответ"}}],
        "usage": None,
    }
    response, _ = _call(_ok(payload))
    assert response.usage_present is False


def test_request_body_uses_chat_completions_and_one_call():
    payload = {"choices": [{"message": {"content": "ok"}}], "usage": {}}
    response, recorder = _call(_ok(payload))
    assert response.usage_present is True
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.url.path.endswith("/chat/completions")
    body = json.loads(request.content)
    assert body["model"] == "deepseek-chat"
    assert body["messages"] == [{"role": "user", "content": "привет"}]
