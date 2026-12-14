"""Тесты ``VoiceIngest``: вложение → транскрипт, подпись, ошибки адаптера.

Без сети: фейковый адаптер с ``fetch_attachment`` и фейковый STT-движок.
"""

from __future__ import annotations

import asyncio

import pytest

from prokop.gateway.adapters import FetchedAttachment
from prokop.gateway.events import Author, InboundEvent, MessageType, Source
from prokop.voice import (
    VoiceConfig,
    VoiceError,
    VoiceErrorCategory,
    VoiceIngest,
    VoiceService,
)


def run(coro):
    return asyncio.run(coro)


class FakeStt:
    def __init__(self, text: str = "распознано") -> None:
        self.text = text
        self.calls: list[tuple[bytes, str]] = []

    async def transcribe(self, audio: bytes, *, filename: str = "audio.ogg") -> str:
        self.calls.append((audio, filename))
        return self.text


class FakeAdapter:
    def __init__(self, fetched=None, error: Exception | None = None) -> None:
        self.fetched = fetched
        self.error = error
        self.calls: list[str] = []

    async def fetch_attachment(self, attachment: str):
        self.calls.append(attachment)
        if self.error is not None:
            raise self.error
        return self.fetched


class NoFetchAdapter:
    pass


def make_ingest(stt=None, *, max_bytes: int = 100):
    stt = stt if stt is not None else FakeStt()
    service = VoiceService(
        VoiceConfig(enabled=True, language="ru", max_bytes=max_bytes),
        stt_engine=stt,
    )
    return VoiceIngest(service), stt


def audio_event(
    text: str = "",
    *,
    attachments: list[str] | None = None,
    message_type: MessageType = MessageType.AUDIO,
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(platform="telegram", chat_type="dm", chat_id="100"),
        message_type=message_type,
        attachments=list(attachments if attachments is not None else ["file-id-1"]),
        event_id="1",
    )


def test_ingest_returns_transcript_for_audio_attachment():
    adapter = FakeAdapter(
        FetchedAttachment(data=b"ogg-bytes", filename="voice.oga", content_type="audio/ogg")
    )
    ingest, stt = make_ingest(FakeStt("привет из голоса"))
    result = run(ingest.ingest(adapter, audio_event()))
    assert result == "привет из голоса"
    assert adapter.calls == ["file-id-1"]
    assert stt.calls == [(b"ogg-bytes", "voice.oga")]


def test_ingest_keeps_caption_before_transcript():
    adapter = FakeAdapter(FetchedAttachment(data=b"ogg-bytes", filename="voice.oga"))
    ingest, _ = make_ingest(FakeStt("транскрипт"))
    result = run(ingest.ingest(adapter, audio_event("  подпись  ")))
    assert result == "подпись\nтранскрипт"


def test_ingest_fetch_attachment_none_is_unsupported():
    adapter = FakeAdapter(None)
    ingest, stt = make_ingest()
    with pytest.raises(VoiceError) as excinfo:
        run(ingest.ingest(adapter, audio_event()))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    assert stt.calls == []


def test_ingest_adapter_without_fetch_method_is_unsupported():
    ingest, stt = make_ingest()
    with pytest.raises(VoiceError) as excinfo:
        run(ingest.ingest(NoFetchAdapter(), audio_event()))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    assert stt.calls == []


def test_ingest_empty_attachments_or_non_audio_returns_none():
    adapter = FakeAdapter(FetchedAttachment(data=b"x", filename="voice.oga"))
    ingest, stt = make_ingest()
    assert run(ingest.ingest(adapter, audio_event(attachments=[]))) is None
    assert (
        run(
            ingest.ingest(
                adapter,
                audio_event("текст", message_type=MessageType.TEXT, attachments=["a"]),
            )
        )
        is None
    )
    assert adapter.calls == []
    assert stt.calls == []


def test_ingest_fetch_error_wrapped_without_leaking_message():
    adapter = FakeAdapter(error=RuntimeError("секрет-сети"))
    ingest, stt = make_ingest()
    with pytest.raises(VoiceError) as excinfo:
        run(ingest.ingest(adapter, audio_event()))
    assert excinfo.value.category is VoiceErrorCategory.NETWORK
    assert "RuntimeError" in str(excinfo.value)
    assert "секрет-сети" not in str(excinfo.value)
    assert stt.calls == []


def test_ingest_empty_data_bad_extension_and_oversized_are_invalid():
    ingest, stt = make_ingest(max_bytes=4)
    for fetched in (
        FetchedAttachment(data=b"", filename="voice.oga"),
        FetchedAttachment(data=b"1234", filename="voice.txt"),
        FetchedAttachment(data=b"12345", filename="voice.oga"),
    ):
        adapter = FakeAdapter(fetched)
        with pytest.raises(VoiceError) as excinfo:
            run(ingest.ingest(adapter, audio_event()))
        assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert stt.calls == []


def test_ingest_empty_transcript_is_invalid():
    adapter = FakeAdapter(FetchedAttachment(data=b"1234", filename="voice.oga"))
    ingest, _ = make_ingest(FakeStt("   "))
    with pytest.raises(VoiceError) as excinfo:
        run(ingest.ingest(adapter, audio_event()))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
