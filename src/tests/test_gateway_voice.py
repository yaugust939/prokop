"""Тесты шва входящего голоса в гейтвее и загрузки вложения Telegram.

Сети нет: фейковый адаптер, фейковый ``voice_ingest`` и ``httpx.MockTransport``.
Проверяются факты: транскрипт уходит в ``run_turn`` вместо пустого текста;
ошибка распознавания даёт ответ в чат, счётчик ``voice_failures`` и не
запускает ход; без ``voice_ingest`` поведение 0.12.0 не меняется; Telegram
скачивает вложение через ``getFile``, а сбои и превышение лимита дают ``None``
и предупреждение без токена.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass

import httpx
import pytest

from prokop.gateway.adapters import (
    FetchedAttachment,
    PlatformAdapter,
    SendResult,
)
from prokop.gateway.auth import SenderGate
from prokop.gateway.events import Author, InboundEvent, MessageType, Source
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import VOICE_FAILURE_TEXT, GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.gateway.telegram import MAX_ATTACHMENT_BYTES, TelegramAdapter
from prokop.gateway.vk import VkAdapter
from prokop.voice import VoiceError, VoiceErrorCategory

TOKEN = "123456:SECRET-TELEGRAM-TOKEN"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Ни один тест не должен писать в реальный ``~/.prokop``."""
    from prokop import home as home_mod

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "prokop_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    yield tmp_path / "prokop_home"
    home_mod.reset_cache()


def run(coro):
    return asyncio.run(coro)


# --- фейковый адаптер и voice_ingest --------------------------------------


class FakeAdapter:
    """Адаптер платформы без сети: отдаёт заготовленные пачки событий."""

    platform = "telegram"
    retry_safe = False

    def __init__(self, batches=None) -> None:
        self.batches = list(batches or [])
        self.cursor = None
        self.sent: list[tuple[str, str]] = []
        self.typing: list[str] = []
        self.fetch_calls: list[str] = []

    async def connect(self):
        return None

    async def disconnect(self):
        return None

    async def get_updates(self, timeout=25):
        return self.batches.pop(0) if self.batches else []

    def normalize(self, update):
        return update

    def set_cursor(self, cursor):
        self.cursor = cursor
        return True

    async def send_text(self, chat_id, text, *, reply_to=None, event_id=None, thread_id=None):
        self.sent.append((chat_id, text))
        return SendResult.success("1")

    async def set_typing(self, chat_id, *, action="typing"):
        self.typing.append(chat_id)

    async def fetch_attachment(self, attachment):
        self.fetch_calls.append(attachment)
        return FetchedAttachment(data=b"audio", filename="voice.oga")


@dataclass
class FakeVoiceIngest:
    result: str | None = "привет голосом"
    error: Exception | None = None

    def __post_init__(self) -> None:
        self.calls: list[tuple[object, InboundEvent]] = []

    async def ingest(self, adapter, event):
        self.calls.append((adapter, event))
        if self.error is not None:
            raise self.error
        return self.result


def voice_event(
    text: str = "",
    *,
    attachments: list[str] | None = None,
    message_type: MessageType = MessageType.AUDIO,
    event_id: str = "1",
    chat_id: str = "100",
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(platform="telegram", chat_type="dm", chat_id=chat_id),
        message_type=message_type,
        attachments=list(attachments if attachments is not None else ["file-id-1"]),
        event_id=event_id,
    )


def make_runtime(adapter, *, run_turn, voice_ingest=None, state=None):
    return GatewayRuntime(
        [adapter],
        run_turn=run_turn,
        state=state if state is not None else GatewayState(),
        authorizer=SenderGate(allow_all=True),
        voice_ingest=voice_ingest,
    )


# --- шов гейтвея ----------------------------------------------------------


def test_audio_transcript_replaces_text_for_turn():
    event = voice_event()
    adapter = FakeAdapter([[event]])
    ingest = FakeVoiceIngest(result="привет голосом")
    turns: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return f"эхо: {text}"

    runtime = make_runtime(adapter, run_turn=turn, voice_ingest=ingest)
    run(runtime.run(once=True))

    assert turns == [("telegram:dm:100", "привет голосом")]
    assert adapter.sent == [("100", "эхо: привет голосом")]
    assert adapter.typing == ["100"]
    assert len(ingest.calls) == 1
    called_adapter, called_event = ingest.calls[0]
    assert called_adapter is adapter
    assert called_event is event
    # Исходное событие не мутировано: подмена идёт через replace.
    assert event.text == ""
    assert runtime.stats.get("voice_failures") is None


def test_ingest_failure_replies_and_skips_turn(caplog):
    adapter = FakeAdapter([[voice_event(attachments=["file-id-audio"])]])
    ingest = FakeVoiceIngest(
        error=VoiceError(VoiceErrorCategory.AUTH, "секрет-сообщение-движка")
    )
    turns: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return "не должно быть"

    runtime = make_runtime(adapter, run_turn=turn, voice_ingest=ingest)
    with caplog.at_level(logging.WARNING):
        run(runtime.run(once=True))

    assert turns == []
    assert adapter.sent == [("100", VOICE_FAILURE_TEXT)]
    assert VOICE_FAILURE_TEXT == "Не удалось распознать голосовое сообщение."
    assert runtime.stats.get("voice_failures") == 1
    assert "VoiceError" in caplog.text
    assert "auth" in caplog.text
    # Ни аудио, ни текст ошибки движка в лог не попадают.
    assert "file-id-audio" not in caplog.text
    assert "секрет-сообщение-движка" not in caplog.text


def test_without_voice_ingest_audio_behaves_like_012():
    event = voice_event(text="подпись как есть", attachments=["file-id-1"])
    adapter = FakeAdapter([[event]])
    turns: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return f"эхо: {text}"

    runtime = make_runtime(adapter, run_turn=turn, voice_ingest=None)
    run(runtime.run(once=True))

    assert turns == [("telegram:dm:100", "подпись как есть")]
    assert adapter.sent == [("100", "эхо: подпись как есть")]
    assert adapter.fetch_calls == []
    assert runtime.stats.get("voice_failures") is None


def test_non_audio_and_audio_without_attachments_skip_ingest():
    text_event = voice_event(
        "обычный текст",
        attachments=[],
        message_type=MessageType.TEXT,
        event_id="1",
        chat_id="100",
    )
    bare_audio = voice_event(
        "аудио без вложений", attachments=[], event_id="2", chat_id="101"
    )
    adapter = FakeAdapter([[text_event, bare_audio]])
    ingest = FakeVoiceIngest(result="не должен вызываться")
    turns: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        turns.append((session, text))
        return text

    runtime = make_runtime(adapter, run_turn=turn, voice_ingest=ingest)
    run(runtime.run(once=True))

    assert ingest.calls == []
    assert sorted(turns) == [
        ("telegram:dm:100", "обычный текст"),
        ("telegram:dm:101", "аудио без вложений"),
    ]
    assert runtime.stats.get("voice_failures") is None


# --- Telegram fetch_attachment --------------------------------------------


class Recorder:
    def __init__(self, responder):
        self.responder = responder
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responder(request)


def make_telegram(responder):
    recorder = Recorder(responder)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return TelegramAdapter(TOKEN, client=client), recorder


def test_telegram_fetch_attachment_success():
    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getFile"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"file_id": "fid", "file_path": "voice/file_1.oga"}},
            )
        return httpx.Response(
            200,
            content=b"OggS-audio-bytes",
            headers={"content-type": "audio/ogg"},
        )

    adapter, recorder = make_telegram(responder)
    fetched = run(adapter.fetch_attachment("fid"))

    assert isinstance(fetched, FetchedAttachment)
    assert fetched.data == b"OggS-audio-bytes"
    assert fetched.filename == "file_1.oga"
    assert fetched.content_type == "audio/ogg"

    assert len(recorder.requests) == 2
    get_file, download = recorder.requests
    assert str(get_file.url).endswith("/getFile")
    assert json.loads(get_file.content.decode("utf-8")) == {"file_id": "fid"}
    assert "/file/bot" in str(download.url)
    assert str(download.url).endswith("/voice/file_1.oga")


def test_telegram_fetch_attachment_empty_id_returns_none(caplog):
    adapter, recorder = make_telegram(
        lambda request: httpx.Response(200, json={"ok": True, "result": {}})
    )
    with caplog.at_level(logging.WARNING):
        assert run(adapter.fetch_attachment("")) is None
    assert recorder.requests == []
    assert TOKEN not in caplog.text


def test_telegram_fetch_attachment_getfile_404_returns_none_without_token(caplog):
    adapter, _ = make_telegram(
        lambda request: httpx.Response(
            404, json={"ok": False, "description": "Bad Request: file not found"}
        )
    )
    with caplog.at_level(logging.WARNING):
        assert run(adapter.fetch_attachment("fid")) is None
    assert TOKEN not in caplog.text


def test_telegram_fetch_attachment_network_error_returns_none_without_token(caplog):
    def responder(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down", request=request)

    adapter, _ = make_telegram(responder)
    with caplog.at_level(logging.WARNING):
        assert run(adapter.fetch_attachment("fid")) is None
    assert TOKEN not in caplog.text
    assert "network down" not in caplog.text


def test_telegram_fetch_attachment_download_error_returns_none_without_token(caplog):
    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "voice/file_1.oga"}}
            )
        return httpx.Response(403, content=b"forbidden")

    adapter, _ = make_telegram(responder)
    with caplog.at_level(logging.WARNING):
        assert run(adapter.fetch_attachment("fid")) is None
    assert TOKEN not in caplog.text


def test_telegram_fetch_attachment_missing_file_path_returns_none():
    adapter, recorder = make_telegram(
        lambda request: httpx.Response(200, json={"ok": True, "result": {"file_id": "fid"}})
    )
    assert run(adapter.fetch_attachment("fid")) is None
    assert len(recorder.requests) == 1


def test_telegram_fetch_attachment_size_limit(monkeypatch, caplog):
    monkeypatch.setattr("prokop.gateway.telegram.MAX_ATTACHMENT_BYTES", 4)

    def responder(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/getFile"):
            return httpx.Response(
                200, json={"ok": True, "result": {"file_path": "voice/file_1.oga"}}
            )
        return httpx.Response(200, content=b"0123456789")

    adapter, _ = make_telegram(responder)
    with caplog.at_level(logging.WARNING):
        assert run(adapter.fetch_attachment("fid")) is None
    assert TOKEN not in caplog.text
    assert MAX_ATTACHMENT_BYTES == 20 * 1024 * 1024


def test_default_fetch_attachment_is_unsupported():
    class Minimal(PlatformAdapter):
        async def connect(self):
            return None

        async def disconnect(self):
            return None

        async def send_text(self, chat_id, text, *, reply_to=None):
            return SendResult.success()

        async def set_typing(self, chat_id, *, action="typing"):
            return None

        async def chat_info(self, chat_id):
            from prokop.gateway.adapters import ChatInfo

            return ChatInfo(chat_id=chat_id)

    assert run(Minimal().fetch_attachment("fid")) is None
    assert run(MaxAdapter("max-token").fetch_attachment("fid")) is None
    assert run(VkAdapter("vk-token", 123).fetch_attachment("fid")) is None
    # Runtime по-прежнему принимает адаптер как PollingAdapter.
    assert isinstance(MaxAdapter("max-token"), PlatformAdapter)
