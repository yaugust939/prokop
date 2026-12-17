"""Тесты движка DeepSeek OCR: контракт запроса, ответы, ретраи, лимиты, логи.

Сеть не используется: ``httpx.MockTransport`` и фейковый клиент.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Optional

import httpx
import pytest

from prokop.ocr import DeepSeekOcrEngine, OcrResult, strip_layout_tokens

KEY = "deepseek-ocr-key-SECRET"
SECRET_BYTES = b"SUPER-SECRET-IMAGE-BYTES-\xff\xd8"
SECRET_PAGE_TEXT = "СЕКРЕТНЫЙ-ТЕКСТ-СТРАНИЦЫ"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class Recorder:
    def __init__(self, responder) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


def ok_body(pages: list[str], *, page_count: Optional[int] = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": "ocr-1",
        "object": "ocr.result",
        "created": 123,
        "purpose": "text_recognition",
        "pages": [
            {"index": i, "text": text, "finish_reason": "stop"}
            for i, text in enumerate(pages)
        ],
    }
    if page_count is not None:
        body["page_count"] = page_count
    else:
        body["page_count"] = len(pages)
    return body


def make_engine(
    responder,
    *,
    api_key: Optional[str] = KEY,
    purpose: str = "text_recognition",
    max_chars: int = 12000,
    max_file_bytes: int = 104857600,
    retries: int = 2,
    sleep=None,
    client: Optional[httpx.AsyncClient] = None,
    api_key_env: str = "DEEPSEEK_OCR_TEST_KEY",
) -> tuple[DeepSeekOcrEngine, Recorder]:
    recorder = Recorder(responder)
    if client is None:
        client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    engine = DeepSeekOcrEngine(
        "https://api.deepseek.com/v1",
        api_key=api_key,
        api_key_env=api_key_env,
        timeout=5.0,
        purpose=purpose,
        max_chars=max_chars,
        max_file_bytes=max_file_bytes,
        client=client,
        retries=retries,
        sleep=sleep,
    )
    return engine, recorder


class SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


# --- strip_layout_tokens ----------------------------------------------------


def test_strip_layout_tokens_removes_ref_box_and_tags():
    raw = (
        "<|ref|>Заголовок<|/ref|><|box|>[[52, 40, 948, 96]]<|/box|>\n"
        "Обычный текст\n"
        "<|ref|>Ячейка<|/ref|><|box|>[[1, 2, 3, 4]]<|/box|>"
    )
    out = strip_layout_tokens(raw)
    assert out == "Заголовок\nОбычный текст\nЯчейка"
    for token in ("<|ref|>", "<|/ref|>", "<|box|>", "<|/box|>"):
        assert token not in out


def test_strip_layout_tokens_keeps_normal_angle_text_and_table_rows():
    raw = "a < b и c > d\n| A | B |\n|---|---|\n| 1 | 2 |\n\n\n\n<|other|>"
    out = strip_layout_tokens(raw)
    assert "a < b и c > d" in out
    assert "| A | B |" in out
    assert "|---|---|" in out
    assert "| 1 | 2 |" in out
    assert "<|other|>" not in out
    assert "\n\n\n" not in out


def test_strip_layout_tokens_empty_and_whitespace():
    assert strip_layout_tokens("") == ""
    assert strip_layout_tokens("   \n\n  ") == ""
    assert strip_layout_tokens(None) == ""  # type: ignore[arg-type]


# --- запрос и разбор ответа -------------------------------------------------


def test_recognize_sends_multipart_request_and_parses_pages():
    engine, recorder = make_engine(
        lambda request: httpx.Response(
            200, text="\n\n" + json.dumps(ok_body(["Первая", "Вторая"]), ensure_ascii=False)
        )
    )
    result = run(
        engine.recognize(
            SECRET_BYTES,
            filename="photo.webp",
            content_type="image/webp",
        )
    )

    assert isinstance(result, OcrResult)
    assert result.text == "Первая\n\nВторая"
    assert result.pages == ("Первая", "Вторая")
    assert result.page_count == 2
    assert result.purpose == "text_recognition"
    assert result.truncated is False
    assert result.id == "ocr-1"

    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.deepseek.com/v1/tools/ocr"
    assert request.headers.get("authorization") == f"Bearer {KEY}"
    assert request.headers.get("content-type", "").startswith("multipart/form-data")

    body = request.content
    assert b'name="file"' in body
    assert b'filename="photo.webp"' in body
    assert b"image/webp" in body
    assert b'name="purpose"' in body
    assert b"text_recognition" in body
    assert SECRET_BYTES in body


def test_recognize_infers_content_type_and_sanitizes_filename():
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["текст"]))
    )
    result = run(
        engine.recognize(
            b"data",
            filename='bad"\r\nname.webp',
        )
    )
    assert result is not None
    body = recorder.requests[0].content
    assert b'filename="badname.webp"' in body
    assert b'filename="bad\n' not in body
    assert b'filename="bad\r' not in body
    assert b"\nname.webp" not in body
    assert b"image/webp" in body


def test_recognize_falls_back_to_octet_stream_for_unknown_extension():
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["текст"]))
    )
    assert run(engine.recognize(b"data", filename="file.zzz")) is not None
    assert b"application/octet-stream" in recorder.requests[0].content


def test_recognize_rich_layout_strips_tokens_per_page():
    pages = [
        "<|ref|>Заголовок<|/ref|><|box|>[[52, 40, 948, 96]]<|/box|>",
        "<|ref|>Строка<|/ref|><|box|>[[1, 2, 3, 4]]<|/box|>",
    ]
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(pages)),
        purpose="rich_layout_recognition",
    )
    result = run(engine.recognize(b"data", filename="photo.png", content_type="image/png"))

    assert result is not None
    assert result.purpose == "rich_layout_recognition"
    assert result.text == "Заголовок\n\nСтрока"
    assert result.pages == ("Заголовок", "Строка")
    for token in ("<|ref|>", "<|/ref|>", "<|box|>", "<|/box|>", "[[52, 40, 948, 96]]"):
        assert token not in result.text
    assert b"rich_layout_recognition" in recorder.requests[0].content


def test_recognize_purpose_argument_overrides_engine_default():
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["текст"]))
    )
    result = run(
        engine.recognize(
            b"data",
            filename="photo.png",
            content_type="image/png",
            purpose="rich_layout_recognition",
        )
    )
    assert result is not None
    assert result.purpose == "rich_layout_recognition"
    assert b"rich_layout_recognition" in recorder.requests[0].content


def test_recognize_page_count_falls_back_to_len_pages():
    body = ok_body(["a", "b"])
    body.pop("page_count")
    body.pop("id")
    engine, _ = make_engine(lambda request: httpx.Response(200, json=body))
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert result.page_count == 2
    assert result.id == ""


def test_recognize_empty_or_non_json_response_returns_none():
    for response in (
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=["not", "dict"]),
        httpx.Response(200, json=ok_body([])),
        httpx.Response(200, json={"pages": [{"text": "   "}]}),
    ):
        engine, recorder = make_engine(lambda request, r=response: r)
        assert run(engine.recognize(b"data")) is None
        assert len(recorder.requests) == 1


# --- error-in-200 -----------------------------------------------------------


def test_error_in_200_non_transient_no_retry(caplog):
    sleeps = SleepRecorder()
    payload = {
        "error": {
            "message": f"invalid file format (key {KEY})",
            "type": "invalid_request_error",
            "code": "invalid_format",
        }
    }
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=payload), sleep=sleeps
    )
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(SECRET_BYTES)) is None
    assert len(recorder.requests) == 1
    assert sleeps.delays == []
    assert KEY not in caplog.text
    assert "***" in caplog.text
    assert "SUPER-SECRET" not in caplog.text
    assert "invalid_format" in caplog.text


def test_error_in_200_transient_retried_until_success(caplog):
    sleeps = SleepRecorder()
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "error": {
                        "message": "The OCR service is temporarily unavailable. Please try again later.",
                        "type": "server_error",
                        "code": "temporarily_unavailable",
                    }
                },
            )
        return httpx.Response(200, json=ok_body(["после ретрая"]))

    engine, recorder = make_engine(responder, sleep=sleeps)
    with caplog.at_level(logging.WARNING):
        result = run(engine.recognize(b"data"))
    assert result is not None
    assert result.text == "после ретрая"
    assert len(recorder.requests) == 2
    assert sleeps.delays == [1.0]


def test_error_in_200_internal_server_error_transient():
    sleeps = SleepRecorder()
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "error": {
                        "message": "Internal Server Error",
                        "type": "server_error",
                        "code": "internal_error",
                    }
                },
            )
        return httpx.Response(200, json=ok_body(["ок"]))

    engine, recorder = make_engine(responder, sleep=sleeps)
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert len(recorder.requests) == 2
    assert sleeps.delays == [1.0]


def test_error_in_200_did_not_finish_is_not_retried():
    sleeps = SleepRecorder()
    payload = {
        "error": {
            "message": "OCR did not finish within 180 seconds",
            "type": "server_error",
            "code": "timeout",
        }
    }
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=payload), sleep=sleeps
    )
    assert run(engine.recognize(b"data")) is None
    assert len(recorder.requests) == 1
    assert sleeps.delays == []


# --- HTTP-статусы и ретраи --------------------------------------------------


def test_http_503_retried_then_success():
    sleeps = SleepRecorder()
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"error": "secret body"})
        return httpx.Response(200, json=ok_body(["готово"]))

    engine, recorder = make_engine(responder, sleep=sleeps)
    result = run(engine.recognize(b"data"))
    assert result is not None and result.text == "готово"
    assert len(recorder.requests) == 2
    assert sleeps.delays == [1.0]


def test_http_429_retried_with_backoff_then_success():
    sleeps = SleepRecorder()
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(429, json={"error": "too many"})
        return httpx.Response(200, json=ok_body(["ок"]))

    engine, recorder = make_engine(responder, sleep=sleeps)
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert len(recorder.requests) == 3
    assert sleeps.delays == [1.0, 3.0]


@pytest.mark.parametrize("status", [429, 500, 503, 504])
def test_transient_http_exhausts_retries(status, caplog):
    sleeps = SleepRecorder()
    engine, recorder = make_engine(
        lambda request: httpx.Response(status, json={"error": "secret body"}),
        sleep=sleeps,
    )
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(b"data")) is None
    assert len(recorder.requests) == 3
    assert sleeps.delays == [1.0, 3.0]
    assert str(status) in caplog.text
    assert "secret body" not in caplog.text


@pytest.mark.parametrize("status", [400, 401, 402, 408, 413, 404])
def test_non_transient_http_no_retry(status, caplog):
    sleeps = SleepRecorder()
    engine, recorder = make_engine(
        lambda request: httpx.Response(status, json={"error": "secret body"}),
        sleep=sleeps,
    )
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(b"data")) is None
    assert len(recorder.requests) == 1
    assert sleeps.delays == []
    assert str(status) in caplog.text
    assert "secret body" not in caplog.text


def test_network_error_and_timeout_retried_then_none(caplog):
    sleeps = SleepRecorder()

    def connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down", request=request)

    engine, recorder = make_engine(connect_error, sleep=sleeps)
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(SECRET_BYTES)) is None
    assert len(recorder.requests) == 3
    assert sleeps.delays == [1.0, 3.0]
    assert "ConnectError" in caplog.text
    assert KEY not in caplog.text
    assert "network down" not in caplog.text
    assert "SUPER-SECRET" not in caplog.text

    sleeps_timeout = SleepRecorder()

    def timeout_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=request)

    engine2, recorder2 = make_engine(timeout_error, sleep=sleeps_timeout)
    with caplog.at_level(logging.WARNING):
        assert run(engine2.recognize(b"data")) is None
    assert len(recorder2.requests) == 3
    assert sleeps_timeout.delays == [1.0, 3.0]
    assert "ReadTimeout" in caplog.text


def test_network_error_then_success():
    sleeps = SleepRecorder()
    calls = {"n": 0}

    def responder(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("flap", request=request)
        return httpx.Response(200, json=ok_body(["ок"]))

    engine, _ = make_engine(responder, sleep=sleeps)
    result = run(engine.recognize(b"data"))
    assert result is not None and result.text == "ок"
    assert sleeps.delays == [1.0]


# --- лимиты и ключ ----------------------------------------------------------


def test_empty_data_and_too_large_file_return_none_without_http(caplog):
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["ок"])),
        max_file_bytes=10,
    )
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(b"")) is None
        assert run(engine.recognize(b"x" * 11)) is None
    assert recorder.requests == []
    assert "10" in caplog.text
    assert "x" * 11 not in caplog.text


def test_missing_api_key_returns_none_without_http(monkeypatch, caplog):
    monkeypatch.delenv("DEEPSEEK_OCR_TEST_KEY", raising=False)
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["ок"])),
        api_key=None,
    )
    with caplog.at_level(logging.WARNING):
        assert run(engine.recognize(b"data")) is None
    assert recorder.requests == []
    assert "DEEPSEEK_OCR_TEST_KEY" in caplog.text
    assert KEY not in caplog.text


def test_api_key_resolved_from_env(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_OCR_TEST_KEY", "env-key-value")
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["ок"])),
        api_key=None,
    )
    assert run(engine.recognize(b"data")) is not None
    assert recorder.requests[0].headers.get("authorization") == "Bearer env-key-value"


def test_unknown_purpose_returns_none_without_http():
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["ок"]))
    )
    assert run(engine.recognize(b"data", purpose="bad")) is None
    assert recorder.requests == []


def test_max_chars_truncates_with_ellipsis():
    long_text = "а" * 500
    engine, _ = make_engine(
        lambda request: httpx.Response(200, json=ok_body([long_text, long_text])),
        max_chars=200,
    )
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert result.truncated is True
    assert len(result.text) <= 200
    assert result.text.endswith("…")
    # pages тоже усекаются: их склейка укладывается в лимит.
    joined = "\n\n".join(result.pages)
    assert len(joined) <= 200
    assert joined.endswith("…")
    assert len(result.pages) == 1


def test_max_chars_truncates_pages_across_pages():
    pages = ["а" * 80, "б" * 80, "в" * 80]
    engine, _ = make_engine(
        lambda request: httpx.Response(200, json=ok_body(pages)),
        max_chars=200,
    )
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert result.truncated is True
    assert len(result.text) <= 200
    assert len(result.pages) == 3
    assert result.pages[0] == pages[0]
    assert result.pages[1] == pages[1]
    assert result.pages[2].endswith("…")
    joined = "\n\n".join(result.pages)
    assert len(joined) <= 200
    assert sum(len(page) for page in result.pages) <= 200


def test_max_chars_not_truncated_when_fits():
    engine, _ = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["коротко"])),
        max_chars=200,
    )
    result = run(engine.recognize(b"data"))
    assert result is not None
    assert result.truncated is False
    assert result.text == "коротко"


# --- отмена и закрытие клиента ---------------------------------------------


def test_cancelled_error_propagates_without_retry():
    calls = {"n": 0}

    class CancelledClient:
        async def post(self, *args: Any, **kwargs: Any) -> Any:
            calls["n"] += 1
            raise asyncio.CancelledError()

        async def aclose(self) -> None:
            return None

    engine = DeepSeekOcrEngine(
        "https://api.deepseek.com/v1",
        api_key=KEY,
        client=CancelledClient(),  # type: ignore[arg-type]
        sleep=SleepRecorder(),
    )
    with pytest.raises(asyncio.CancelledError):
        run(engine.recognize(b"data"))
    assert calls["n"] == 1


def test_aclose_closes_only_own_client():
    engine, recorder = make_engine(
        lambda request: httpx.Response(200, json=ok_body(["ок"]))
    )
    injected = engine._client
    run(engine.aclose())
    assert injected is not None and not injected.is_closed
    run(injected.aclose())

    own = DeepSeekOcrEngine("https://api.deepseek.com/v1", api_key=KEY, timeout=1.0)
    client = own._http()
    assert not client.is_closed
    run(own.aclose())
    assert client.is_closed
    assert own._client is None
    run(own.aclose())  # повторно безопасно
