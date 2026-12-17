"""Тесты зрения гейтвея: ``OpenAIVisionDescriber``, ``MediaIngest`` и проводка.

Сети нет: ``httpx.MockTransport`` для MAX и OpenAI-совместимого зрения,
фейковые описатель/адаптер для юнит-тестов шва. Проверяются факты: фото в
личном диалоге MAX превращается в непустой текст с описанием, vision-запрос
уходит с data URL, ответ доставляется в ``chat_id``; фото в группе без
упоминания игнорируется, с упоминанием в подписи — обрабатывается; при
сбое или ненастроенном зрении текст — заглушка, ход не падает; ключ API,
base64 и содержимое изображения не попадают в логи.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.config import AuxiliaryModelConfig, Config, ConfigError
from prokop.gateway.adapters import FetchedAttachment
from prokop.gateway.auth import SenderGate
from prokop.gateway.commands import handle_builtin_command
from prokop.gateway.events import Author, InboundEvent, MessageType, Source
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import PHOTO_FALLBACK_TEXT, GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.gateway.vision import (
    DOCUMENT_FAILED_TEXT,
    DOCUMENT_FALLBACK_TEXT,
    DOCUMENT_FETCH_FAILED_TEXT,
    DOCUMENT_UNCONFIGURED_TEXT,
    DOCUMENT_UNSUPPORTED_TEXT,
    IMAGE_FAILED_TEXT,
    IMAGE_UNCONFIGURED_TEXT,
    OCR_FILE_TEXT_PREFIX,
    OCR_TEXT_PREFIX,
    MediaIngest,
    OpenAIVisionDescriber,
    VisionDescriber,
)
from prokop.ocr import DeepSeekOcrEngine, OcrConfig, OcrResult

TOKEN = "max-vision-token-SECRET"
VISION_KEY = "vision-api-key-SECRET"
BOT = {"user_id": 999, "username": "prokop_bot", "name": "Prokop Bot"}
PHOTO_URL = "https://platform-api2.max.ru/files/photo.jpg"
IMAGE_BYTES = b"\xff\xd8\xff-fake-jpeg-bytes"
IMAGE_B64 = base64.b64encode(IMAGE_BYTES).decode("ascii")


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    from prokop import home as home_mod

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "prokop_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    yield tmp_path / "prokop_home"
    home_mod.reset_cache()


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class Recorder:
    """Записывает запросы и отдаёт ответы транспорта."""

    def __init__(self, responder) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


# --- OpenAIVisionDescriber ------------------------------------------------


def make_describer(
    responder,
    *,
    api_key: Optional[str] = VISION_KEY,
    max_tokens: int = 400,
    reasoning_effort: Optional[str] = None,
) -> tuple[OpenAIVisionDescriber, Recorder]:
    recorder = Recorder(responder)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    describer = OpenAIVisionDescriber(
        "https://vision.test/v1/",
        "GigaChat-2-Max",
        api_key=api_key,
        timeout=5.0,
        client=client,
        max_tokens=max_tokens,
        reasoning_effort=reasoning_effort,
    )
    return describer, recorder


def test_vision_describer_sends_openai_request_and_parses_content():
    describer, recorder = make_describer(
        lambda request: httpx.Response(
            200,
            json={"choices": [{"message": {"content": "  На фото кот.  "}}]},
        )
    )
    result = run(describer.describe(IMAGE_BYTES, "image/png", hint="что на фото?"))

    assert result == "На фото кот."
    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://vision.test/v1/chat/completions"
    assert request.headers.get("authorization") == f"Bearer {VISION_KEY}"

    body = json.loads(request.content.decode("utf-8"))
    assert body["model"] == "GigaChat-2-Max"
    assert body["max_tokens"] == 400
    assert body["temperature"] == 0.2
    assert "reasoning_effort" not in body
    message = body["messages"][0]
    assert message["role"] == "user"
    text_part, image_part = message["content"]
    assert text_part["type"] == "text"
    assert "модуль зрения" in text_part["text"]
    assert "что на фото?" in text_part["text"]
    assert image_part["type"] == "image_url"
    assert image_part["image_url"]["url"] == f"data:image/png;base64,{IMAGE_B64}"


def test_vision_describer_reasoning_effort_added_to_payload():
    describer, recorder = make_describer(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": "Кот"}}]}
        ),
        reasoning_effort="medium",
    )
    assert describer.reasoning_effort == "medium"
    assert run(describer.describe(IMAGE_BYTES, "image/png")) == "Кот"

    assert len(recorder.requests) == 1
    body = json.loads(recorder.requests[0].content.decode("utf-8"))
    assert body["reasoning_effort"] == "medium"
    assert body["model"] == "GigaChat-2-Max"
    assert body["max_tokens"] == 400
    assert body["temperature"] == 0.2
    message = body["messages"][0]
    assert message["role"] == "user"
    text_part, image_part = message["content"]
    assert text_part["type"] == "text"
    assert image_part["type"] == "image_url"
    assert image_part["image_url"]["url"] == f"data:image/png;base64,{IMAGE_B64}"


def test_vision_describer_empty_reasoning_effort_not_sent():
    describer, recorder = make_describer(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": "Кот"}}]}
        ),
        reasoning_effort="   ",
    )
    assert describer.reasoning_effort is None
    assert run(describer.describe(IMAGE_BYTES, "image/png")) == "Кот"
    body = json.loads(recorder.requests[0].content.decode("utf-8"))
    assert "reasoning_effort" not in body


def test_vision_describer_without_api_key_has_no_auth_header():
    describer, recorder = make_describer(
        lambda request: httpx.Response(
            200, json={"choices": [{"message": {"content": "Кот"}}]}
        ),
        api_key=None,
    )
    assert run(describer.describe(IMAGE_BYTES, "image/jpeg")) == "Кот"
    request = recorder.requests[0]
    assert "authorization" not in request.headers
    body = json.loads(request.content.decode("utf-8"))
    text_part = body["messages"][0]["content"][0]
    assert "Подпись/вопрос" not in text_part["text"]


def test_vision_describer_empty_content_or_choices_returns_none():
    for payload in [
        {"choices": [{"message": {"content": "   "}}]},
        {"choices": [{"message": {"content": None}}]},
        {"choices": []},
        {},
    ]:
        describer, _ = make_describer(
            lambda request, data=payload: httpx.Response(200, json=data)
        )
        assert run(describer.describe(IMAGE_BYTES, "image/jpeg")) is None


@pytest.mark.parametrize("status", [401, 404, 500])
def test_vision_describer_http_error_returns_none_without_secrets(status, caplog):
    describer, _ = make_describer(
        lambda request: httpx.Response(status, json={"error": "secret body"})
    )
    with caplog.at_level(logging.WARNING):
        assert run(describer.describe(IMAGE_BYTES, "image/jpeg")) is None
    assert VISION_KEY not in caplog.text
    assert IMAGE_B64 not in caplog.text
    assert "secret body" not in caplog.text
    assert str(status) in caplog.text


def test_vision_describer_network_error_returns_none_without_secrets(caplog):
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("vision down", request=request)

    describer, _ = make_describer(responder)
    with caplog.at_level(logging.WARNING):
        assert run(describer.describe(IMAGE_BYTES, "image/jpeg")) is None
    assert VISION_KEY not in caplog.text
    assert IMAGE_B64 not in caplog.text
    assert "vision down" not in caplog.text


def test_vision_describer_invalid_json_returns_none(caplog):
    describer, _ = make_describer(
        lambda request: httpx.Response(200, content=b"not json")
    )
    with caplog.at_level(logging.WARNING):
        assert run(describer.describe(IMAGE_BYTES, "image/jpeg")) is None
    assert VISION_KEY not in caplog.text


def test_vision_describer_empty_data_returns_none_without_request():
    describer, recorder = make_describer(
        lambda request: httpx.Response(200, json={})
    )
    assert run(describer.describe(b"", "image/jpeg")) is None
    assert recorder.requests == []


def test_vision_describer_acloss_keeps_injected_client_open():
    describer, recorder = make_describer(
        lambda request: httpx.Response(200, json={})
    )
    client = describer._client
    assert isinstance(describer, VisionDescriber)
    run(describer.aclose())
    assert client is not None and not client.is_closed
    run(client.aclose())


def test_vision_describer_aclose_without_client_is_safe():
    describer = OpenAIVisionDescriber("http://127.0.0.1:8787/v1", "model")
    run(describer.aclose())


# --- MediaIngest -----------------------------------------------------------


@dataclass
class FakeFetchedAdapter:
    fetched: Any = None
    error: Optional[Exception] = None

    def __post_init__(self) -> None:
        if self.fetched is None and self.error is None:
            self.fetched = FetchedAttachment(
                data=b"img", filename="photo.jpg", content_type="image/jpeg"
            )
        self.calls: list[str] = []

    async def fetch_attachment(self, attachment: str) -> Any:
        self.calls.append(attachment)
        if self.error is not None:
            raise self.error
        return self.fetched


class FakeDescriber:
    def __init__(
        self,
        result: Any = "Кот на столе",
        *,
        error: Optional[Exception] = None,
        delay: float = 0.0,
    ) -> None:
        self.result = result
        self.error = error
        self.delay = delay
        self.calls: list[tuple[bytes, str, str]] = []

    async def describe(
        self, data: bytes, content_type: str, *, hint: str = ""
    ) -> Optional[str]:
        self.calls.append((data, content_type, hint))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


def photo_event(
    text: str = "",
    *,
    attachments: Optional[list[str]] = None,
    message_type: MessageType = MessageType.PHOTO,
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(platform="max", chat_type="dm", chat_id="500"),
        message_type=message_type,
        attachments=list(attachments if attachments is not None else ["att-1"]),
        event_id="mid-1",
    )


def test_media_ingest_photo_without_caption_gets_description():
    event = photo_event("")
    adapter = FakeFetchedAdapter()
    describer = FakeDescriber("Кот на столе")

    result = run(MediaIngest(describer).ingest(adapter, event))

    assert result.text == "[Изображение: Кот на столе]"
    assert result.message_type is MessageType.PHOTO
    assert result.attachments == ["att-1"]
    assert event.text == "", "исходное событие не мутировано"
    assert adapter.calls == ["att-1"]
    assert describer.calls == [(b"img", "image/jpeg", "")]


def test_media_ingest_photo_with_caption_keeps_caption():
    event = photo_event("Что тут?")
    adapter = FakeFetchedAdapter()
    describer = FakeDescriber("Кот на столе")

    result = run(MediaIngest(describer).ingest(adapter, event))

    assert result.text == "Что тут?\n\n[Изображение: Кот на столе]"
    assert describer.calls[0][2] == "Что тут?"


def test_media_ingest_without_describer_gives_stub_without_fetch():
    adapter = FakeFetchedAdapter()
    result = run(MediaIngest(None).ingest(adapter, photo_event("")))

    assert result.text == IMAGE_UNCONFIGURED_TEXT
    assert "[" in result.text and "]" in result.text
    assert adapter.calls == []

    with_caption = run(MediaIngest(None).ingest(adapter, photo_event("Подпись")))
    assert with_caption.text == f"Подпись\n\n{IMAGE_UNCONFIGURED_TEXT}"


def test_media_ingest_fetch_none_gives_failed_stub():
    class NoneAdapter:
        async def fetch_attachment(self, attachment: str) -> None:
            return None

    result = run(MediaIngest(FakeDescriber()).ingest(NoneAdapter(), photo_event("")))
    assert result.text == IMAGE_FAILED_TEXT
    assert "[" in result.text and "]" in result.text
    with_caption = run(
        MediaIngest(FakeDescriber()).ingest(NoneAdapter(), photo_event("Подпись"))
    )
    assert with_caption.text == f"Подпись\n\n{IMAGE_FAILED_TEXT}"


def test_media_ingest_fetch_error_warns_without_details(caplog):
    adapter = FakeFetchedAdapter(error=RuntimeError("секрет-сети"))
    with caplog.at_level(logging.WARNING):
        result = run(MediaIngest(FakeDescriber()).ingest(adapter, photo_event("")))
    assert result.text == IMAGE_FAILED_TEXT
    assert "RuntimeError" in caplog.text
    assert "секрет-сети" not in caplog.text


def test_media_ingest_describer_error_or_none_gives_stub(caplog):
    adapter = FakeFetchedAdapter()
    with caplog.at_level(logging.WARNING):
        failed = run(
            MediaIngest(FakeDescriber(error=RuntimeError("boom"))).ingest(
                adapter, photo_event("")
            )
        )
    assert failed.text == IMAGE_FAILED_TEXT
    assert "RuntimeError" in caplog.text
    assert "boom" not in caplog.text
    assert "img" not in caplog.text

    empty = run(
        MediaIngest(FakeDescriber(result="   ")).ingest(adapter, photo_event(""))
    )
    assert empty.text == IMAGE_FAILED_TEXT


def test_media_ingest_describer_timeout_gives_stub(caplog):
    adapter = FakeFetchedAdapter()
    describer = FakeDescriber("поздно", delay=1.0)
    with caplog.at_level(logging.WARNING):
        result = run(
            MediaIngest(describer, timeout=0.01).ingest(adapter, photo_event(""))
        )
    assert result.text == IMAGE_FAILED_TEXT
    assert "таймаут" in caplog.text


def test_media_ingest_skips_non_photo_and_photo_without_attachments():
    adapter = FakeFetchedAdapter()
    describer = FakeDescriber()

    text_event = photo_event("обычный текст", message_type=MessageType.TEXT)
    assert run(MediaIngest(describer).ingest(adapter, text_event)) is text_event

    audio_event = photo_event("", message_type=MessageType.AUDIO)
    assert run(MediaIngest(describer).ingest(adapter, audio_event)) is audio_event

    bare_photo = photo_event("", attachments=[])
    assert run(MediaIngest(describer).ingest(adapter, bare_photo)) is bare_photo

    assert adapter.calls == []
    assert describer.calls == []


def test_media_ingest_propagates_cancelled():
    class CancelledDescriber:
        async def describe(self, data: bytes, content_type: str, *, hint: str = "") -> Optional[str]:
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        run(MediaIngest(CancelledDescriber()).ingest(FakeFetchedAdapter(), photo_event("")))

    adapter = FakeFetchedAdapter(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        run(MediaIngest(FakeDescriber()).ingest(adapter, photo_event("")))


# --- интеграция MAX + GatewayRuntime + зрение --------------------------------


class MaxVisionRouter:
    """Транспорт MAX: /me, /updates, скачивание фото, /messages."""

    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self.batches = [list(batch) for batch in batches]
        self.requests: list[httpx.Request] = []
        self.downloads: list[httpx.Request] = []
        self.messages: list[dict[str, Any]] = []
        self.polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/me":
            return httpx.Response(200, json=dict(BOT))
        if request.method == "GET" and path == "/updates":
            self.polls += 1
            batch = self.batches.pop(0) if self.batches else []
            return httpx.Response(200, json={"updates": batch, "marker": self.polls})
        if request.method == "GET" and path == "/files/photo.jpg":
            self.downloads.append(request)
            return httpx.Response(
                200, content=IMAGE_BYTES, headers={"content-type": "image/jpeg"}
            )
        if path.endswith("/actions"):
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path == "/messages":
            body: dict[str, Any] = {}
            if request.content:
                try:
                    parsed = json.loads(request.content.decode("utf-8"))
                    if isinstance(parsed, dict):
                        body = parsed
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = {}
            self.messages.append({"params": dict(request.url.params), "body": body})
            return httpx.Response(
                200,
                json={"message": {"body": {"mid": f"sent-{len(self.messages)}"}}},
            )
        return httpx.Response(404, json={"message": "not found"})


class VisionRouter:
    def __init__(self, reply: str = "На фото кот") -> None:
        self.reply = reply
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": self.reply}}]}
        )


def photo_update(
    text: str = "",
    *,
    chat_id: int = 500,
    chat_type: str = "dialog",
    mid: str = "mid-photo-1",
    url: str = PHOTO_URL,
) -> dict[str, Any]:
    return {
        "update_type": "message_created",
        "chat_id": chat_id,
        "message": {
            "sender": {"user_id": 42, "first_name": "Иван"},
            "recipient": {"chat_id": chat_id, "chat_type": chat_type},
            "body": {
                "mid": mid,
                "text": text,
                "attachments": [
                    {
                        "type": "image",
                        "payload": {"photo_id": "p1", "token": "att-token", "url": url},
                    }
                ],
            },
        },
    }


def make_max_runtime(
    router: MaxVisionRouter,
    vision_router: VisionRouter,
    turns: list[tuple[str, str]],
    *,
    media_ingest: Any = "vision",
) -> tuple[GatewayRuntime, MaxAdapter]:
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    if media_ingest == "vision":
        vision_client = httpx.AsyncClient(
            transport=httpx.MockTransport(vision_router)
        )
        describer = OpenAIVisionDescriber(
            "https://vision.test/v1",
            "GigaChat-2-Max",
            api_key=VISION_KEY,
            timeout=5.0,
            client=vision_client,
        )
        media_ingest = MediaIngest(describer, timeout=5.0)

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return "ответ"

    runtime = GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
        media_ingest=media_ingest,
    )
    return runtime, adapter


def test_max_photo_in_dm_gets_vision_description():
    router = MaxVisionRouter([[photo_update("")]])
    vision = VisionRouter("На фото кот")
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(router, vision, turns)

    run(runtime.run(once=True))

    assert turns == [("max:dm:500", "[Изображение: На фото кот]")]
    assert len(router.downloads) == 1
    assert router.downloads[0].headers.get("authorization") == TOKEN
    assert len(vision.requests) == 1
    request = vision.requests[0]
    assert str(request.url) == "https://vision.test/v1/chat/completions"
    assert request.headers.get("authorization") == f"Bearer {VISION_KEY}"
    body = json.loads(request.content.decode("utf-8"))
    image_url = body["messages"][0]["content"][1]["image_url"]["url"]
    assert image_url == f"data:image/jpeg;base64,{IMAGE_B64}"
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "500"
    assert router.messages[0]["body"].get("text") == "ответ"


def test_max_photo_in_group_without_mention_is_ignored():
    router = MaxVisionRouter(
        [[photo_update("", chat_id=-100, chat_type="chat")]]
    )
    vision = VisionRouter("На фото кот")
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(router, vision, turns)

    run(runtime.run(once=True))

    assert turns == []
    assert vision.requests == []
    assert router.downloads == []
    assert router.messages == []


def test_max_photo_in_group_with_mention_in_caption_is_processed():
    router = MaxVisionRouter(
        [[photo_update("@prokop_bot что на фото?", chat_id=-100, chat_type="chat")]]
    )
    vision = VisionRouter("На фото кот")
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(router, vision, turns)

    run(runtime.run(once=True))

    assert turns == [
        ("max:group:-100", "@prokop_bot что на фото?\n\n[Изображение: На фото кот]")
    ]
    assert len(vision.requests) == 1
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "-100"


class BrokenMediaIngest:
    async def ingest(self, adapter: Any, event: Any) -> Any:
        raise RuntimeError("секрет-ошибки-ингеста")


def test_runtime_media_ingest_failure_uses_fallback_text(caplog):
    router = MaxVisionRouter([[photo_update("")]])
    vision = VisionRouter()
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(
        router, vision, turns, media_ingest=BrokenMediaIngest()
    )
    with caplog.at_level(logging.WARNING):
        run(runtime.run(once=True))

    assert turns == [("max:dm:500", PHOTO_FALLBACK_TEXT)]
    assert PHOTO_FALLBACK_TEXT == "[Пользователь прислал изображение]"
    assert "RuntimeError" in caplog.text
    assert "секрет-ошибки-ингеста" not in caplog.text


def test_runtime_without_media_ingest_keeps_0181_behaviour():
    router = MaxVisionRouter([[photo_update("подпись")]])
    vision = VisionRouter()
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(
        router, vision, turns, media_ingest=None
    )
    run(runtime.run(once=True))

    assert turns == [("max:dm:500", "подпись")]
    assert vision.requests == []
    assert router.downloads == []


# --- проводка в CLI ---------------------------------------------------------

ENV = {
    "DEEPSEEK_API_KEY": "test-model-key",
    "PROKOP_MAX_TOKEN": "max-token-SECRET",
}

GATEWAY = {
    "enabled": True,
    "platforms": {
        "max": {
            "enabled": True,
            "token_env": "PROKOP_MAX_TOKEN",
            "allowed": ["42"],
            "allow_all": True,
        }
    },
}


def make_ctx(
    tmp_path: Path,
    *,
    auxiliary: Optional[dict[str, Any]] = None,
) -> Context:
    def loader(home: Path) -> Config:
        return Config.from_dict(
            {
                "model": {"provider": "deepseek", "model": "deepseek-chat"},
                "gateway": dict(GATEWAY),
                "auxiliary": dict(auxiliary or {}),
            }
        )

    return Context(
        home=tmp_path / "home",
        profile="test",
        env=ENV,
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
    )


def build_runtime(ctx: Context, gateway: Optional[dict[str, Any]] = None):
    from prokop.gateway.config import gateway_config_from_dict

    gw = gateway_config_from_dict(
        gateway if gateway is not None else GATEWAY
    )
    return commands._build_gateway_runtime(ctx, gw)


def test_build_runtime_with_vision_creates_describer(tmp_path, monkeypatch):
    monkeypatch.setenv("VISION_API_KEY", "vision-key-secret")
    ctx = make_ctx(
        tmp_path,
        auxiliary={
            "vision": {
                "provider": "gigachat",
                "model": "GigaChat-2-Max",
                "base_url": "http://127.0.0.1:8787/v1",
                "api_key_env": "VISION_API_KEY",
                "timeout": 12.5,
            }
        },
    )
    runtime = build_runtime(ctx)

    assert isinstance(runtime.media_ingest, MediaIngest)
    describer = runtime.media_ingest.describer
    assert isinstance(describer, OpenAIVisionDescriber)
    assert describer.base_url == "http://127.0.0.1:8787/v1"
    assert describer.model == "GigaChat-2-Max"
    assert describer._api_key == "vision-key-secret"
    assert describer.timeout == 12.5
    assert describer.reasoning_effort is None


def test_build_runtime_with_vision_reasoning_effort_passed(tmp_path, monkeypatch):
    monkeypatch.setenv("VISION_API_KEY", "vision-key-secret")
    ctx = make_ctx(
        tmp_path,
        auxiliary={
            "vision": {
                "provider": "gigachat",
                "model": "GigaChat-2-Max",
                "api_key_env": "VISION_API_KEY",
                "reasoning_effort": "high",
            }
        },
    )
    runtime = build_runtime(ctx)

    describer = runtime.media_ingest.describer
    assert isinstance(describer, OpenAIVisionDescriber)
    assert describer.reasoning_effort == "high"


def test_build_runtime_without_vision_has_media_ingest_without_describer(tmp_path):
    runtime = build_runtime(make_ctx(tmp_path))

    assert isinstance(runtime.media_ingest, MediaIngest)
    assert runtime.media_ingest.describer is None


@pytest.mark.parametrize(
    "provider,expected",
    [
        ("gigachat", "http://127.0.0.1:8787/v1"),
        ("openai-compatible", "https://api.openai.com/v1"),
        ("openrouter", "https://openrouter.ai/api/v1"),
    ],
)
def test_build_vision_describer_default_base_url_by_provider(provider, expected):
    config = Config.from_dict(
        {"auxiliary": {"vision": {"provider": provider, "model": "vision-model"}}}
    )
    describer = commands._build_vision_describer(config)
    assert isinstance(describer, OpenAIVisionDescriber)
    assert describer.base_url == expected
    assert describer.timeout == 90.0


def test_build_vision_describer_without_model_returns_none():
    config = Config.from_dict(
        {"auxiliary": {"vision": {"provider": "gigachat"}}}
    )
    assert commands._build_vision_describer(config) is None


def test_build_vision_describer_unknown_provider_without_base_url_returns_none():
    config = Config.from_dict(
        {"auxiliary": {"vision": {"provider": "unknown", "model": "m"}}}
    )
    assert commands._build_vision_describer(config) is None


def test_build_vision_describer_passes_reasoning_effort():
    config = Config.from_dict(
        {
            "auxiliary": {
                "vision": {
                    "provider": "gigachat",
                    "model": "vision-model",
                    "reasoning_effort": "high",
                }
            }
        }
    )
    describer = commands._build_vision_describer(config)
    assert isinstance(describer, OpenAIVisionDescriber)
    assert describer.reasoning_effort == "high"


def test_build_vision_describer_without_reasoning_effort_is_none():
    config = Config.from_dict(
        {"auxiliary": {"vision": {"provider": "gigachat", "model": "vision-model"}}}
    )
    describer = commands._build_vision_describer(config)
    assert isinstance(describer, OpenAIVisionDescriber)
    assert describer.reasoning_effort is None


def test_close_vision_describer_is_best_effort():
    closed: list[bool] = []

    class Describer:
        async def aclose(self) -> None:
            closed.append(True)

    class Runtime:
        media_ingest = MediaIngest(Describer())

    commands._close_vision_describer(Runtime())
    assert closed == [True]

    commands._close_vision_describer(object())

    class BadDescriber:
        async def aclose(self) -> None:
            raise RuntimeError("boom")

    class BadRuntime:
        media_ingest = MediaIngest(BadDescriber())

    commands._close_vision_describer(BadRuntime())  # не поднимает


# --- конфигурация auxiliary.vision ------------------------------------------


def test_config_parses_auxiliary_vision_slot():
    config = Config.from_dict(
        {
            "auxiliary": {
                "vision": {
                    "provider": "gigachat",
                    "model": "GigaChat-2-Max",
                    "base_url": "http://127.0.0.1:8787/v1",
                    "timeout": "30",
                    "api_key_env": " VISION_API_KEY ",
                }
            }
        }
    )
    aux = config.aux("vision")
    assert aux.provider == "gigachat"
    assert aux.model == "GigaChat-2-Max"
    assert aux.base_url == "http://127.0.0.1:8787/v1"
    assert aux.timeout == 30.0
    assert aux.api_key_env == "VISION_API_KEY"
    assert aux.reasoning_effort is None
    assert config.aux("other").api_key_env is None
    assert AuxiliaryModelConfig().api_key_env is None


def test_config_parses_auxiliary_vision_reasoning_effort():
    config = Config.from_dict(
        {
            "auxiliary": {
                "vision": {
                    "provider": "gigachat",
                    "model": "GigaChat-2-Max",
                    "reasoning_effort": "high",
                }
            }
        }
    )
    assert config.aux("vision").reasoning_effort == "high"


def test_config_auxiliary_strict_errors():
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": {"vision": {"modle": "x"}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": {"vision": {"api_key_env": 123}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": {"vision": {"api_key_env": " "}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": {"vision": {"timeout": "abc"}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": {"vision": {"timeout": 0}}})
    with pytest.raises(ConfigError):
        Config.from_dict({"auxiliary": "vision"})
    assert Config.from_dict({"auxiliary": None}).auxiliary == {}


# --- OCR в MediaIngest (0.21.0) --------------------------------------------


_UNSET = object()


class FakeOcr:
    def __init__(
        self,
        result: Any = _UNSET,
        *,
        error: Optional[Exception] = None,
        delay: float = 0.0,
        text: Any = _UNSET,
    ) -> None:
        if text is not _UNSET:
            self.text = text
        elif result is not _UNSET:
            self.text = result
        else:
            self.text = "Распознанный текст"
        self.error = error
        self.delay = delay
        self.calls: list[tuple[bytes, str, str, Optional[str]]] = []

    async def recognize(
        self,
        data: bytes,
        *,
        filename: str = "",
        content_type: str = "",
        purpose: Optional[str] = None,
    ) -> Optional[OcrResult]:
        self.calls.append((data, filename, content_type, purpose))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        if self.text is None:
            return None
        return OcrResult(
            text=self.text,
            pages=(self.text,),
            purpose=purpose or "text_recognition",
            page_count=1,
        )


def ocr_config(**overrides: Any) -> OcrConfig:
    params: dict[str, Any] = {
        "enabled": True,
        "timeout_s": 30.0,
        "purpose": "text_recognition",
        "fallback_vision": True,
        "min_text_chars": 5,
    }
    params.update(overrides)
    return OcrConfig(**params)


def webp_adapter() -> FakeFetchedAdapter:
    return FakeFetchedAdapter(
        fetched=FetchedAttachment(
            data=IMAGE_BYTES, filename="photo.webp", content_type="image/webp"
        )
    )


def test_media_ingest_ocr_success_uses_text_and_skips_describer():
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr("Счёт на оплату № 42")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, event
        )
    )

    assert result.text == f"{OCR_TEXT_PREFIX}Счёт на оплату № 42]"
    assert result.message_type is MessageType.PHOTO
    assert event.text == "", "исходное событие не мутировано"
    assert describer.calls == [], "describer при успешном OCR не вызывается"
    assert ocr.calls == [
        (IMAGE_BYTES, "photo.webp", "image/webp", "text_recognition")
    ]


def test_media_ingest_ocr_success_keeps_caption():
    event = photo_event("Что тут написано?")
    adapter = webp_adapter()
    describer = FakeDescriber()
    ocr = FakeOcr("Текст на картинке")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, event
        )
    )

    assert result.text == (
        f"Что тут написано?\n\n{OCR_TEXT_PREFIX}Текст на картинке]"
    )
    assert describer.calls == []


def test_media_ingest_ocr_short_text_falls_back_to_vision():
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr("абв")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config(min_text_chars=20)).ingest(
            adapter, event
        )
    )

    assert result.text == "[Изображение: Кот на столе]"
    assert len(ocr.calls) == 1
    assert len(describer.calls) == 1


@pytest.mark.parametrize("text", [None, "", "   "])
def test_media_ingest_ocr_none_or_empty_falls_back_to_vision(text):
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr(text=text)

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, event
        )
    )

    assert result.text == "[Изображение: Кот на столе]"
    assert len(describer.calls) == 1


def test_media_ingest_ocr_error_falls_back_to_vision_without_details(caplog):
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr(error=RuntimeError("секрет-ocr"))

    with caplog.at_level(logging.WARNING):
        result = run(
            MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
                adapter, event
            )
        )

    assert result.text == "[Изображение: Кот на столе]"
    assert "RuntimeError" in caplog.text
    assert "секрет-ocr" not in caplog.text
    assert len(describer.calls) == 1


def test_media_ingest_ocr_timeout_falls_back_to_vision(caplog):
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr("поздно", delay=1.0)

    with caplog.at_level(logging.WARNING):
        result = run(
            MediaIngest(
                describer,
                ocr=ocr,
                ocr_config=ocr_config(timeout_s=-5.0),
            ).ingest(adapter, event)
        )

    assert result.text == "[Изображение: Кот на столе]"
    assert "таймаут" in caplog.text


def test_media_ingest_fallback_vision_false_gives_failed_stub():
    event = photo_event("")
    adapter = webp_adapter()
    describer = FakeDescriber("Кот на столе")
    ocr = FakeOcr(text=None)

    result = run(
        MediaIngest(
            describer,
            ocr=ocr,
            ocr_config=ocr_config(fallback_vision=False),
        ).ingest(adapter, event)
    )

    assert result.text == IMAGE_FAILED_TEXT
    assert describer.calls == []


def test_media_ingest_ocr_without_describer_works_and_fails_to_stub():
    adapter = webp_adapter()
    ocr = FakeOcr("Текст распознан")
    result = run(
        MediaIngest(None, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, photo_event("")
        )
    )
    assert result.text == f"{OCR_TEXT_PREFIX}Текст распознан]"

    ocr_none = FakeOcr(text=None)
    failed = run(
        MediaIngest(None, ocr=ocr_none, ocr_config=ocr_config()).ingest(
            adapter, photo_event("")
        )
    )
    assert failed.text == IMAGE_FAILED_TEXT


def test_media_ingest_fetch_failure_with_ocr_skips_ocr_and_describer():
    ocr = FakeOcr("Текст")
    describer = FakeDescriber("Кот")
    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            FakeFetchedAdapter(error=RuntimeError("сеть")), photo_event("")
        )
    )
    assert result.text == IMAGE_FAILED_TEXT
    assert ocr.calls == []
    assert describer.calls == []


def test_media_ingest_ocr_none_keeps_020_behaviour():
    adapter = webp_adapter()
    # ocr=None и describer=None: заглушка без скачивания, даже если ocr_config задан.
    result = run(
        MediaIngest(None, ocr=None, ocr_config=ocr_config()).ingest(
            adapter, photo_event("")
        )
    )
    assert result.text == IMAGE_UNCONFIGURED_TEXT
    assert adapter.calls == []

    # ocr=None и describer задан: прежний путь [Изображение: ...].
    describer = FakeDescriber("Кот на столе")
    adapter2 = webp_adapter()
    described = run(
        MediaIngest(describer, ocr=None, ocr_config=ocr_config()).ingest(
            adapter2, photo_event("")
        )
    )
    assert described.text == "[Изображение: Кот на столе]"
    assert len(describer.calls) == 1


def test_media_ingest_ocr_table_hint_uses_rich_layout_purpose():
    ocr = FakeOcr("| A | B |")
    result = run(
        MediaIngest(
            None, ocr=ocr, ocr_config=ocr_config(purpose="text_recognition")
        ).ingest(webp_adapter(), photo_event("Распознай таблицу расходов"))
    )
    assert result.text.startswith("Распознай таблицу расходов\n\n[Текст на изображении: ")
    assert ocr.calls[0][3] == "rich_layout_recognition"

    ocr_en = FakeOcr("| A | B |")
    run(
        MediaIngest(
            None, ocr=ocr_en, ocr_config=ocr_config(purpose="text_recognition")
        ).ingest(webp_adapter(), photo_event("extract table please"))
    )
    assert ocr_en.calls[0][3] == "rich_layout_recognition"

    ocr_plain = FakeOcr("обычный текст")
    run(
        MediaIngest(
            None, ocr=ocr_plain, ocr_config=ocr_config(purpose="text_recognition")
        ).ingest(webp_adapter(), photo_event("что на фото?"))
    )
    assert ocr_plain.calls[0][3] == "text_recognition"

    ocr_cfg = FakeOcr("структура")
    run(
        MediaIngest(
            None, ocr=ocr_cfg, ocr_config=ocr_config(purpose="rich_layout_recognition")
        ).ingest(webp_adapter(), photo_event("просто текст"))
    )
    assert ocr_cfg.calls[0][3] == "rich_layout_recognition"


def test_close_vision_describer_also_closes_ocr():
    closed: list[str] = []

    class Resource:
        def __init__(self, name: str) -> None:
            self.name = name

        async def aclose(self) -> None:
            closed.append(self.name)

    class Runtime:
        media_ingest = MediaIngest(Resource("describer"), ocr=Resource("ocr"))

    commands._close_vision_describer(Runtime())
    assert sorted(closed) == ["describer", "ocr"]


class OcrRouter:
    def __init__(self, text: str = "Итого 42") -> None:
        self.text = text
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "ocr-max-1",
                "purpose": "text_recognition",
                "page_count": 1,
                "pages": [{"index": 0, "text": self.text}],
            },
        )


def test_max_photo_webp_ocr_replaces_vision_without_vision_request():
    router = MaxVisionRouter([[photo_update("")]])
    vision = VisionRouter("На фото кот")
    ocr_router = OcrRouter("Текст с монитора: итого 42")
    ocr_client = httpx.AsyncClient(transport=httpx.MockTransport(ocr_router))
    engine = DeepSeekOcrEngine(
        "https://api.deepseek.com/v1",
        api_key="ocr-key-SECRET",
        timeout=5.0,
        client=ocr_client,
    )
    media_ingest = MediaIngest(
        None,
        ocr=engine,
        ocr_config=ocr_config(min_text_chars=5),
    )
    turns: list[tuple[str, str]] = []
    runtime, _adapter = make_max_runtime(
        router, vision, turns, media_ingest=media_ingest
    )

    run(runtime.run(once=True))

    assert turns == [
        ("max:dm:500", "[Текст на изображении: Текст с монитора: итого 42]")
    ]
    assert vision.requests == [], "vision-запрос не уходил"
    assert len(router.downloads) == 1
    assert len(ocr_router.requests) == 1
    request = ocr_router.requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/tools/ocr"
    assert request.headers.get("authorization") == "Bearer ocr-key-SECRET"
    assert b'name="purpose"' in request.content
    assert b"text_recognition" in request.content
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "500"
    assert router.messages[0]["body"].get("text") == "ответ"


# --- DOCUMENT в MediaIngest и OCR-улучшения (0.23.0) -----------------------

PDF_BYTES = b"%PDF-1.4 fake document bytes"


class SequenceOcr:
    """OCR с заранее заданной последовательностью ответов по вызовам."""

    def __init__(self, texts: list[Any]) -> None:
        self.texts = list(texts)
        self.calls: list[tuple[bytes, str, str, Optional[str]]] = []

    async def recognize(
        self,
        data: bytes,
        *,
        filename: str = "",
        content_type: str = "",
        purpose: Optional[str] = None,
    ) -> Optional[OcrResult]:
        self.calls.append((data, filename, content_type, purpose))
        index = len(self.calls) - 1
        text = self.texts[index] if index < len(self.texts) else None
        if isinstance(text, Exception):
            raise text
        if text is None:
            return None
        return OcrResult(
            text=text,
            pages=(text,),
            purpose=purpose or "text_recognition",
            page_count=1,
        )


def document_event(
    text: str = "",
    *,
    attachments: Optional[list[str]] = None,
) -> InboundEvent:
    return photo_event(
        text,
        attachments=attachments,
        message_type=MessageType.DOCUMENT,
    )


def document_adapter(
    *,
    filename: str = "doc.pdf",
    content_type: str = "application/pdf",
    data: bytes = PDF_BYTES,
) -> FakeFetchedAdapter:
    return FakeFetchedAdapter(
        fetched=FetchedAttachment(
            data=data, filename=filename, content_type=content_type
        )
    )


def test_media_ingest_document_ocr_success_skips_describer():
    event = document_event("")
    adapter = document_adapter()
    describer = FakeDescriber("Не должен вызываться")
    ocr = FakeOcr("Текст договора поставки")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, event
        )
    )

    assert result.text == f"{OCR_FILE_TEXT_PREFIX}Текст договора поставки]"
    assert result.message_type is MessageType.DOCUMENT
    assert event.text == "", "исходное событие не мутировано"
    assert describer.calls == []
    assert ocr.calls == [
        (PDF_BYTES, "doc.pdf", "application/pdf", "text_recognition")
    ]


def test_media_ingest_document_ocr_keeps_caption_and_passes_hint():
    event = document_event("Распознай реквизиты")
    adapter = document_adapter()
    describer = FakeDescriber()
    ocr = FakeOcr("ООО Ромашка, ИНН 1234567890")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, event
        )
    )

    assert result.text == (
        "Распознай реквизиты\n\n"
        f"{OCR_FILE_TEXT_PREFIX}ООО Ромашка, ИНН 1234567890]"
    )
    assert ocr.calls[0][3] == "text_recognition"
    assert describer.calls == []


def test_media_ingest_document_without_ocr_gives_stub_without_fetch():
    adapter = document_adapter()
    describer = FakeDescriber()
    result = run(
        MediaIngest(describer, ocr=None, ocr_config=ocr_config()).ingest(
            adapter, document_event("")
        )
    )
    assert result.text == DOCUMENT_UNCONFIGURED_TEXT
    assert "распознавание документов не настроено" in result.text
    assert describer.calls == []
    assert adapter.calls == []

    with_caption = run(
        MediaIngest(describer, ocr=None).ingest(adapter, document_event("Подпись"))
    )
    assert with_caption.text == f"Подпись\n\n{DOCUMENT_UNCONFIGURED_TEXT}"


@pytest.mark.parametrize("text", [None, "", "   ", "абв"])
def test_media_ingest_document_ocr_short_or_empty_gives_stub(text):
    adapter = document_adapter()
    describer = FakeDescriber("Не должен вызываться")
    ocr = FakeOcr(text=text)

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config(min_text_chars=20)).ingest(
            adapter, document_event("")
        )
    )

    assert result.text == (
        "[Пользователь прислал файл «doc.pdf»; текст распознать не удалось]"
    )
    assert describer.calls == []
    assert len(ocr.calls) == 1


def test_media_ingest_document_ocr_error_gives_stub_without_details(caplog):
    adapter = document_adapter()
    describer = FakeDescriber()
    ocr = FakeOcr(error=RuntimeError("секрет-doc"))

    with caplog.at_level(logging.WARNING):
        result = run(
            MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
                adapter, document_event("")
            )
        )

    assert result.text.endswith("текст распознать не удалось]")
    assert "doc.pdf" in result.text
    assert "RuntimeError" in caplog.text
    assert "секрет-doc" not in caplog.text
    assert describer.calls == []


@pytest.mark.parametrize(
    "filename,content_type",
    [
        ("archive.zip", "application/zip"),
        ("notes.txt", "text/plain"),
        ("song.mp3", "audio/mpeg"),
    ],
)
def test_media_ingest_document_unsupported_type_skips_ocr(filename, content_type):
    adapter = document_adapter(filename=filename, content_type=content_type)
    describer = FakeDescriber()
    ocr = FakeOcr("не должен вызываться")

    result = run(
        MediaIngest(describer, ocr=ocr, ocr_config=ocr_config()).ingest(
            adapter, document_event("")
        )
    )

    assert result.text == (
        f"[Пользователь прислал файл «{filename}»; "
        "формат не поддерживается для OCR]"
    )
    assert ocr.calls == []
    assert describer.calls == []


def test_media_ingest_document_fetch_failure_gives_stub():
    class NoneAdapter:
        async def fetch_attachment(self, attachment: str) -> None:
            return None

    ocr = FakeOcr("текст")
    result = run(
        MediaIngest(None, ocr=ocr, ocr_config=ocr_config()).ingest(
            NoneAdapter(), document_event("")
        )
    )
    assert result.text == DOCUMENT_FETCH_FAILED_TEXT
    assert result.text == "[Пользователь прислал файл; загрузка не удалась]"
    assert ocr.calls == []


def test_media_ingest_document_uses_fallback_name_from_content_type():
    class NoNameAdapter:
        async def fetch_attachment(self, attachment: str) -> Any:
            return FetchedAttachment(
                data=PDF_BYTES, filename="", content_type="application/pdf"
            )

    ocr = FakeOcr("Текст из PDF")
    result = run(
        MediaIngest(None, ocr=ocr, ocr_config=ocr_config()).ingest(
            NoNameAdapter(), document_event("")
        )
    )
    assert result.text == f"{OCR_FILE_TEXT_PREFIX}Текст из PDF]"
    assert ocr.calls[0][1] == "file.pdf"
    assert ocr.calls[0][2] == "application/pdf"


def test_media_ingest_document_without_metadata_is_unsupported():
    class NoMetaAdapter:
        async def fetch_attachment(self, attachment: str) -> Any:
            return FetchedAttachment(data=PDF_BYTES, filename="", content_type="")

    ocr = FakeOcr("Текст")
    result = run(
        MediaIngest(None, ocr=ocr, ocr_config=ocr_config()).ingest(
            NoMetaAdapter(), document_event("")
        )
    )
    assert result.text == (
        "[Пользователь прислал файл «file.bin»; "
        "формат не поддерживается для OCR]"
    )
    assert ocr.calls == []


@pytest.mark.parametrize(
    "caption,purpose",
    [
        ("portable document", "text_recognition"),
        ("stable version", "text_recognition"),
        ("suitable option", "text_recognition"),
        ("Распознай таблицу расходов", "rich_layout_recognition"),
        ("extract table please", "rich_layout_recognition"),
    ],
)
def test_media_ingest_layout_hint_word_boundary(caption, purpose):
    ocr = FakeOcr("Длинный распознанный текст ответа")
    run(
        MediaIngest(
            None, ocr=ocr, ocr_config=ocr_config(purpose="text_recognition")
        ).ingest(document_adapter(), document_event(caption))
    )
    assert ocr.calls[0][3] == purpose


def test_media_ingest_rich_layout_short_retries_text_recognition_for_photo():
    ocr = SequenceOcr(
        ["<|ref|>a<|/ref|>", "достаточно длинный распознанный текст таблицы 42"]
    )
    describer = FakeDescriber("Не должен вызываться")
    result = run(
        MediaIngest(
            describer,
            ocr=ocr,
            ocr_config=ocr_config(min_text_chars=20),
        ).ingest(webp_adapter(), photo_event("распознай таблицу"))
    )
    assert result.text.endswith(
        "распознай таблицу\n\n"
        "[Текст на изображении: достаточно длинный распознанный текст таблицы 42]"
    )
    assert [call[3] for call in ocr.calls] == [
        "rich_layout_recognition",
        "text_recognition",
    ]
    assert ocr.calls[0][0] == ocr.calls[1][0]
    assert ocr.calls[0][1] == ocr.calls[1][1] == "photo.webp"
    assert describer.calls == []


def test_media_ingest_rich_layout_short_retries_text_recognition_for_document():
    ocr = SequenceOcr(
        ["<|ref|>a<|/ref|>", "полный текст договора после повтора OCR"]
    )
    describer = FakeDescriber()
    result = run(
        MediaIngest(
            describer,
            ocr=ocr,
            ocr_config=ocr_config(min_text_chars=20),
        ).ingest(document_adapter(), document_event("извлеки таблицу"))
    )
    assert result.text == (
        "извлеки таблицу\n\n"
        "[Текст из файла: полный текст договора после повтора OCR]"
    )
    assert [call[3] for call in ocr.calls] == [
        "rich_layout_recognition",
        "text_recognition",
    ]
    assert describer.calls == []


def test_media_ingest_rich_layout_and_text_fallback_both_short_uses_vision():
    ocr = SequenceOcr(["<|ref|>a<|/ref|>", "коротко"])
    describer = FakeDescriber("Кот на столе")
    result = run(
        MediaIngest(
            describer,
            ocr=ocr,
            ocr_config=ocr_config(min_text_chars=20),
        ).ingest(webp_adapter(), photo_event("таблица"))
    )
    assert result.text == "таблица\n\n[Изображение: Кот на столе]"
    assert len(ocr.calls) == 2
    assert len(describer.calls) == 1


def test_media_ingest_document_rich_layout_and_text_fallback_short_gives_stub():
    ocr = SequenceOcr(["<|ref|>a<|/ref|>", "коротко"])
    describer = FakeDescriber()
    result = run(
        MediaIngest(
            describer,
            ocr=ocr,
            ocr_config=ocr_config(min_text_chars=20),
        ).ingest(document_adapter(), document_event("таблица"))
    )
    assert result.text.endswith("текст распознать не удалось]")
    assert len(ocr.calls) == 2
    assert describer.calls == []


def test_runtime_document_fallback_text_constant():
    assert DOCUMENT_FALLBACK_TEXT == "[Пользователь прислал файл]"
    assert DOCUMENT_FAILED_TEXT.endswith("текст распознать не удалось]")
    assert DOCUMENT_UNSUPPORTED_TEXT.endswith("формат не поддерживается для OCR]")
