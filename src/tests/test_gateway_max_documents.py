"""Тесты входящих документов MAX → OCR → текст хода (0.23.0).

Сети нет: ``httpx.MockTransport`` для MAX и DeepSeek OCR API, фейковый
диспетчер хода. Проверяются факты: документ в личном диалоге скачивается с
хоста MAX с ``Authorization``, уходит в OCR как multipart ``file`` +
``purpose``, ход получает непустой текст ``[Текст из файла: ...]`` и ответ
доставляется в ``chat_id``; группа без упоминания игнорируется; без OCR и
при неподдерживаемом формате ход получает заглушку и не падает.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

import httpx
import pytest

import prokop.gateway.vision as vision_module
from prokop.gateway.adapters import SendResult
from prokop.gateway.auth import SenderGate
from prokop.gateway.commands import handle_builtin_command
from prokop.gateway.events import Author, InboundEvent, MessageType, Source
from prokop.gateway.max import (
    MaxAdapter,
    _attachment_filename,
)
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.gateway.vision import (
    DOCUMENT_FALLBACK_TEXT,
    MediaIngest,
)
from prokop.ocr import DeepSeekOcrEngine, OcrConfig

TOKEN = "max-docs-token-SECRET"
OCR_KEY = "ocr-docs-key-SECRET"
BOT = {"user_id": 999, "username": "prokop_bot", "name": "Prokop Bot"}
PDF_BYTES = b"%PDF-1.4 contract bytes"
OCR_TEXT = "Текст договора из OCR"
BASE_URL = "https://fu.oneme.ru/files/"


def run(coro: Any) -> Any:
    return asyncio.run(coro)


class MaxDocRouter:
    """Транспорт MAX: /me, /updates, скачивание файла, /messages."""

    def __init__(
        self,
        batches: list[list[dict[str, Any]]],
        *,
        files: Optional[dict[str, tuple[bytes, str]]] = None,
        fail_download: bool = False,
    ) -> None:
        self.batches = [list(batch) for batch in batches]
        self.files = files or {
            "/files/report.pdf": (PDF_BYTES, "application/pdf")
        }
        self.fail_download = fail_download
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
        if request.method == "GET" and path in self.files:
            self.downloads.append(request)
            if self.fail_download:
                return httpx.Response(500, json={"message": "fail"})
            data, content_type = self.files[path]
            return httpx.Response(
                200, content=data, headers={"content-type": content_type}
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


class OcrRouter:
    def __init__(self, text: str = OCR_TEXT) -> None:
        self.text = text
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "ocr-doc-1",
                "purpose": "text_recognition",
                "page_count": 1,
                "pages": [{"index": 0, "text": self.text}],
            },
        )


def document_update(
    text: str = "",
    *,
    chat_id: int = 500,
    chat_type: str = "dialog",
    mid: str = "mid-doc-1",
    url: str = BASE_URL + "report.pdf",
    payload_type: str = "file",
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
                        "type": payload_type,
                        "payload": {
                            "url": url,
                            "token": "att-token",
                            "filename": "report.pdf",
                        },
                    }
                ],
            },
        },
    }


def make_ocr_media_ingest(ocr_router: OcrRouter) -> MediaIngest:
    client = httpx.AsyncClient(transport=httpx.MockTransport(ocr_router))
    engine = DeepSeekOcrEngine(
        "https://api.deepseek.com/v1",
        api_key=OCR_KEY,
        timeout=5.0,
        client=client,
    )
    return MediaIngest(
        None,
        ocr=engine,
        ocr_config=OcrConfig(
            enabled=True,
            timeout_s=5.0,
            purpose="text_recognition",
            fallback_vision=True,
            min_text_chars=5,
        ),
    )


def make_runtime(
    router: MaxDocRouter,
    turns: list[tuple[str, str]],
    *,
    media_ingest: Any = None,
) -> GatewayRuntime:
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return "ответ"

    return GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
        media_ingest=media_ingest,
    )


def test_max_document_dm_ocr_processed_and_reply_sent():
    router = MaxDocRouter([[document_update("", mid="mid-doc-1")]])
    ocr_router = OcrRouter()
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=make_ocr_media_ingest(ocr_router)
    )

    run(runtime.run(once=True))

    assert turns == [("max:dm:500", f"[Текст из файла: {OCR_TEXT}]")]
    assert len(router.downloads) == 1
    download = router.downloads[0]
    assert download.headers.get("authorization") == TOKEN
    assert download.url.host == "fu.oneme.ru"
    assert len(ocr_router.requests) == 1
    request = ocr_router.requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/tools/ocr"
    assert request.headers.get("authorization") == f"Bearer {OCR_KEY}"
    assert b'name="purpose"' in request.content
    assert b"text_recognition" in request.content
    assert b'name="file"' in request.content
    assert b'filename="report.pdf"' in request.content
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "500"
    assert router.messages[0]["body"].get("text") == "ответ"


def test_max_document_group_without_mention_is_ignored():
    router = MaxDocRouter(
        [[document_update("", chat_id=-100, chat_type="chat")]]
    )
    ocr_router = OcrRouter()
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=make_ocr_media_ingest(ocr_router)
    )

    run(runtime.run(once=True))

    assert turns == []
    assert router.downloads == []
    assert ocr_router.requests == []
    assert router.messages == []


def test_max_document_group_with_mention_in_caption_is_processed():
    router = MaxDocRouter(
        [
            [
                document_update(
                    "@prokop_bot распознай",
                    chat_id=-100,
                    chat_type="chat",
                )
            ]
        ]
    )
    ocr_router = OcrRouter()
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=make_ocr_media_ingest(ocr_router)
    )

    run(runtime.run(once=True))

    assert turns == [
        (
            "max:group:-100",
            f"@prokop_bot распознай\n\n[Текст из файла: {OCR_TEXT}]",
        )
    ]
    assert len(ocr_router.requests) == 1
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "-100"


def test_max_document_without_ocr_gets_nonempty_stub_and_reply():
    router = MaxDocRouter([[document_update("")]])
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=MediaIngest(None, ocr=None)
    )

    run(runtime.run(once=True))

    assert turns == [
        (
            "max:dm:500",
            "[Пользователь прислал файл «файл»; распознавание документов не настроено]",
        )
    ]
    assert router.downloads == []
    assert len(router.messages) == 1
    assert router.messages[0]["params"].get("chat_id") == "500"


def test_max_document_fetch_failure_gives_nonempty_stub():
    router = MaxDocRouter([[document_update("")]], fail_download=True)
    ocr_router = OcrRouter()
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=make_ocr_media_ingest(ocr_router)
    )

    run(runtime.run(once=True))

    assert turns == [("max:dm:500", "[Пользователь прислал файл; загрузка не удалась]")]
    assert len(router.downloads) == 1
    assert ocr_router.requests == []
    assert len(router.messages) == 1


def test_max_document_unsupported_zip_does_not_call_ocr():
    router = MaxDocRouter(
        [[document_update("", url=BASE_URL + "archive.zip")]],
        files={"/files/archive.zip": (b"PK\x03\x04", "application/zip")},
    )
    ocr_router = OcrRouter()
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(
        router, turns, media_ingest=make_ocr_media_ingest(ocr_router)
    )

    run(runtime.run(once=True))

    assert turns == [
        (
            "max:dm:500",
            "[Пользователь прислал файл «archive.zip»; формат не поддерживается для OCR]",
        )
    ]
    assert ocr_router.requests == []
    assert len(router.messages) == 1


def test_max_document_with_media_ingest_none_keeps_previous_behaviour():
    router = MaxDocRouter([[document_update("подпись")]])
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(router, turns, media_ingest=None)

    run(runtime.run(once=True))

    assert turns == [("max:dm:500", "подпись")]
    assert router.downloads == []
    assert len(router.messages) == 1


def test_max_document_ingest_error_uses_document_fallback(monkeypatch):
    class BrokenIngest:
        async def ingest(self, adapter: Any, event: Any) -> Any:
            raise RuntimeError("boom")

    router = MaxDocRouter([[document_update("")]])
    turns: list[tuple[str, str]] = []
    runtime = make_runtime(router, turns, media_ingest=BrokenIngest())

    run(runtime.run(once=True))

    assert turns == [("max:dm:500", DOCUMENT_FALLBACK_TEXT)]
    assert turns[0][1] == "[Пользователь прислал файл]"
    assert len(router.messages) == 1


def test_max_document_event_message_type():
    from prokop.gateway.max import MaxAdapter as Adapter

    # Прямая проверка _content: file → DOCUMENT и URL вложения.
    kind, found = Adapter._content(
        [
            {
                "type": "file",
                "payload": {"url": BASE_URL + "report.pdf", "token": "t"},
            }
        ]
    )
    assert kind is MessageType.DOCUMENT
    assert found == [BASE_URL + "report.pdf"]


@pytest.mark.parametrize(
    "mime,expected",
    [
        ("application/pdf", "attachment.pdf"),
        ("application/msword", "attachment.doc"),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "attachment.docx",
        ),
        ("application/vnd.ms-powerpoint", "attachment.ppt"),
        (
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
            "attachment.pptx",
        ),
        ("image/webp", "attachment.webp"),
    ],
)
def test_attachment_filename_office_types(mime, expected):
    assert _attachment_filename("", mime) == expected
    assert _attachment_filename("/", mime) == expected
    assert _attachment_filename("", None) == "attachment.bin"


def test_vision_module_exports_document_constants():
    assert vision_module.DOCUMENT_FALLBACK_TEXT == DOCUMENT_FALLBACK_TEXT


def test_runtime_ignores_telegram_document_without_changing_caption():
    class TelegramAdapterStub:
        platform = "telegram"
        retry_safe = False

        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        async def set_typing(self, chat_id: str) -> None:
            return None

        async def send_text(self, chat_id: str, text: str, **kwargs: Any) -> Any:
            self.sent.append((chat_id, text))
            return SendResult.success("m1")

    turns: list[tuple[str, str]] = []
    adapter = TelegramAdapterStub()

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return "ответ"

    runtime = GatewayRuntime(
        [],
        run_turn=turn,
        state=GatewayState(),
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
        media_ingest=MediaIngest(None, ocr=None),
    )
    event = InboundEvent(
        text="договор во вложении",
        author=Author("u1", "Иван"),
        source=Source(platform="telegram", chat_type="dm", chat_id="77"),
        message_type=MessageType.DOCUMENT,
        attachments=["file-1"],
        event_id="ev-1",
    )

    run(runtime._process(adapter, event))  # type: ignore[arg-type]

    assert turns == [("telegram:dm:77", "договор во вложении")]
    assert adapter.sent == [("77", "ответ")]
