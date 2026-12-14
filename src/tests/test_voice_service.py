"""Тесты ``VoiceService``: лимиты, расширения, файлы и сборка из конфигурации.

Без сети: движки подменяются фейками, для HTTP-сборки используется
``httpx.MockTransport``, атомарная запись проверяется через ``tmp_path``.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
import pytest

from prokop.voice import (
    MAX_TTS_INPUT_CHARS,
    SttConfig,
    TtsConfig,
    VoiceConfig,
    VoiceError,
    VoiceErrorCategory,
    VoiceService,
    build_voice_service,
)


def run(coro):
    return asyncio.run(coro)


class FakeStt:
    def __init__(self, text: str = "распознано", error: Exception | None = None) -> None:
        self.text = text
        self.error = error
        self.calls: list[tuple[bytes, str]] = []

    async def transcribe(self, audio: bytes, *, filename: str = "audio.ogg") -> str:
        self.calls.append((audio, filename))
        if self.error is not None:
            raise self.error
        return self.text


class FakeTts:
    def __init__(self, audio: bytes = b"RIFF-audio", error: Exception | None = None) -> None:
        self.audio = audio
        self.error = error
        self.calls: list[str] = []

    async def synthesize(self, text: str) -> bytes:
        self.calls.append(text)
        if self.error is not None:
            raise self.error
        return self.audio


def make_config(**overrides) -> VoiceConfig:
    base = dict(
        enabled=True,
        language="ru",
        max_bytes=16,
        stt=SttConfig(engine="command", command=["stt", "{input}"]),
        tts=TtsConfig(engine="command", command=["tts", "{output}"]),
    )
    base.update(overrides)
    return VoiceConfig(**base)


def make_service(stt=None, tts=None, **overrides):
    stt = stt if stt is not None else FakeStt()
    tts = tts if tts is not None else FakeTts()
    service = VoiceService(make_config(**overrides), stt_engine=stt, tts_engine=tts)
    return service, stt, tts


# --- распознавание ---------------------------------------------------------


def test_transcribe_bytes_passes_audio_and_filename():
    stt = FakeStt("  привет  ")
    service, _, _ = make_service(stt=stt, max_bytes=100)
    text = run(service.transcribe_bytes(b"audio-bytes", "voice.oga"))
    assert text == "привет"
    assert stt.calls == [(b"audio-bytes", "voice.oga")]


def test_transcribe_file_success(tmp_path):
    path = tmp_path / "voice.ogg"
    path.write_bytes(b"audio-bytes")
    stt = FakeStt("из файла")
    service, _, _ = make_service(stt=stt, max_bytes=100)
    assert run(service.transcribe_file(path)) == "из файла"
    assert stt.calls == [(b"audio-bytes", "voice.ogg")]


@pytest.mark.parametrize("filename", ["voice.txt", "voice", "voice.exe"])
def test_transcribe_bytes_bad_extension_is_invalid(filename):
    stt = FakeStt()
    service, _, _ = make_service(stt=stt, max_bytes=100)
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"audio", filename))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert stt.calls == []


def test_transcribe_bytes_empty_and_oversized_are_invalid():
    stt = FakeStt()
    service, _, _ = make_service(stt=stt, max_bytes=4)
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"12345", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert stt.calls == []


def test_transcribe_file_missing_directory_empty_and_bad_extension(tmp_path):
    stt = FakeStt()
    service, _, _ = make_service(stt=stt, max_bytes=100)

    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_file(tmp_path / "nope.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.INVALID

    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_file(tmp_path))
    assert excinfo.value.category is VoiceErrorCategory.INVALID

    empty = tmp_path / "empty.ogg"
    empty.write_bytes(b"")
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_file(empty))
    assert excinfo.value.category is VoiceErrorCategory.INVALID

    bad = tmp_path / "note.txt"
    bad.write_bytes(b"text")
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_file(bad))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert stt.calls == []


def test_transcribe_file_size_checked_by_stat_before_read(tmp_path, monkeypatch):
    path = tmp_path / "big.ogg"
    path.write_bytes(b"0123456789")
    stt = FakeStt()

    def boom(self):
        raise AssertionError("read_bytes не должен вызываться при превышении лимита")

    monkeypatch.setattr(Path, "read_bytes", boom)
    service, _, _ = make_service(stt=stt, max_bytes=4)
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_file(path))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert stt.calls == []


def test_empty_engine_transcript_is_invalid():
    stt = FakeStt("   ")
    service, _, _ = make_service(stt=stt, max_bytes=100)
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"audio", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.INVALID


# --- синтез ----------------------------------------------------------------


def test_synthesize_passes_russian_text_and_returns_bytes():
    tts = FakeTts(b"RIFF-bytes")
    service, _, _ = make_service(tts=tts)
    audio = run(service.synthesize("Привет, мир! Ёжик"))
    assert audio == b"RIFF-bytes"
    assert tts.calls == ["Привет, мир! Ёжик"]
    assert MAX_TTS_INPUT_CHARS == 10_000


def test_synthesize_empty_whitespace_and_too_long_are_invalid():
    tts = FakeTts()
    service, _, _ = make_service(tts=tts)
    for bad in ("", "   ", 42, None):
        with pytest.raises(VoiceError) as excinfo:
            run(service.synthesize(bad))  # type: ignore[arg-type]
        assert excinfo.value.category is VoiceErrorCategory.INVALID
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("я" * (MAX_TTS_INPUT_CHARS + 1)))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert tts.calls == []


def test_synthesize_accepts_max_length_text():
    tts = FakeTts(b"ok")
    service, _, _ = make_service(tts=tts)
    text = "я" * MAX_TTS_INPUT_CHARS
    assert run(service.synthesize(text)) == b"ok"
    assert tts.calls == [text]


def test_empty_engine_audio_is_engine_error():
    tts = FakeTts(b"")
    service, _, _ = make_service(tts=tts)
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.ENGINE


def test_synthesize_to_file_writes_atomically_without_tmp_leftovers(tmp_path):
    target = tmp_path / "nested" / "out.wav"
    target.parent.mkdir()
    target.write_bytes(b"old")
    tts = FakeTts(b"NEW-AUDIO")
    service, _, _ = make_service(tts=tts)

    result = run(service.synthesize_to_file("привет", target))
    assert result == target
    assert target.read_bytes() == b"NEW-AUDIO"
    leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    assert [p.name for p in target.parent.iterdir()] == ["out.wav"]


def test_synthesize_to_file_failure_preserves_old_file_and_cleans_tmp(
    tmp_path, monkeypatch
):
    target = tmp_path / "out.wav"
    target.write_bytes(b"old")

    def fail_replace(source, destination, **kwargs):
        raise OSError("replace failed")

    monkeypatch.setattr("prokop.voice.service.paths.replace_file", fail_replace)
    tts = FakeTts(b"NEW-AUDIO")
    service, _, _ = make_service(tts=tts)
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize_to_file("привет", target))
    assert excinfo.value.category is VoiceErrorCategory.INVALID
    assert target.read_bytes() == b"old"
    assert [p.name for p in tmp_path.iterdir()] == ["out.wav"]


# --- ненастроенные направления и сборка -----------------------------------


def test_disabled_voice_methods_are_unsupported():
    stt = FakeStt()
    tts = FakeTts()
    service = VoiceService(
        make_config(enabled=False), stt_engine=stt, tts_engine=tts
    )
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"audio", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    assert stt.calls == [] and tts.calls == []


def test_missing_direction_is_unsupported():
    service = VoiceService(make_config())
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"audio", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED


def test_build_voice_service_disabled_returns_service_without_engines():
    service = build_voice_service(VoiceConfig(), {})
    with pytest.raises(VoiceError) as excinfo:
        run(service.transcribe_bytes(b"audio", "a.ogg"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED


def test_build_voice_service_http_stt_only_and_tts_unsupported():
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={"text": "из http"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = VoiceConfig(
        enabled=True,
        language="ru",
        stt=SttConfig(engine="http", url="http://127.0.0.1:8080"),
        tts=None,
    )
    service = build_voice_service(config, {}, client=client)
    assert run(service.transcribe_bytes(b"audio", "a.ogg")) == "из http"
    assert seen and b'name="language"' in seen[0] and b"\r\n\r\nru\r\n" in seen[0]
    with pytest.raises(VoiceError) as excinfo:
        run(service.synthesize("привет"))
    assert excinfo.value.category is VoiceErrorCategory.UNSUPPORTED


def test_build_voice_service_missing_token_env_raises_auth():
    config = VoiceConfig(
        enabled=True,
        stt=SttConfig(
            engine="http",
            url="http://127.0.0.1:8080",
            token_env="MISSING_VOICE_TOKEN",
        ),
    )
    with pytest.raises(VoiceError) as excinfo:
        build_voice_service(config, {})
    assert excinfo.value.category is VoiceErrorCategory.AUTH
    assert "MISSING_VOICE_TOKEN" in str(excinfo.value)


def test_build_voice_service_rejects_bad_config_types_and_engines():
    with pytest.raises(VoiceError):
        build_voice_service("voice", {})  # type: ignore[arg-type]
    config = VoiceConfig(
        enabled=True,
        stt=SttConfig(engine="cloud", url="http://127.0.0.1:8080"),
    )
    with pytest.raises(VoiceError) as excinfo:
        build_voice_service(config, {})
    assert excinfo.value.category is VoiceErrorCategory.INVALID
