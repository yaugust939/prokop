"""Тесты CLI голоса: ``voice transcribe|say``, коды 1/2, JSON и чек ``doctor``.

Сеть не используется: голосовой сервис подменяется через
``ctx.voice_service_factory``; команды ``command`` в ``doctor`` только ищут
бинарь в ``PATH`` и не запускают его; HTTP-ветка ``doctor`` не создаёт
HTTP-клиент.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.voice import VoiceError, VoiceErrorCategory, VoiceConfig


class FakeVoiceService:
    def __init__(
        self,
        *,
        transcript: str = "привет из голоса",
        audio: bytes = b"RIFF-audio",
        transcribe_error: Optional[Exception] = None,
        say_error: Optional[Exception] = None,
    ) -> None:
        self.transcript = transcript
        self.audio = audio
        self.transcribe_error = transcribe_error
        self.say_error = say_error
        self.transcribe_calls: list[str] = []
        self.say_calls: list[tuple[str, str]] = []

    async def transcribe_file(self, path: str) -> str:
        self.transcribe_calls.append(str(path))
        if self.transcribe_error is not None:
            raise self.transcribe_error
        return self.transcript

    async def synthesize_to_file(self, text: str, out_path: str) -> Path:
        self.say_calls.append((text, str(out_path)))
        if self.say_error is not None:
            raise self.say_error
        target = Path(out_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(self.audio)
        return target


def section(
    *,
    enabled: bool = True,
    stt: bool = True,
    tts: bool = True,
    language: str = "ru",
    stt_language: Optional[str] = None,
    tts_format: str = "wav",
) -> dict[str, Any]:
    data: dict[str, Any] = {"enabled": enabled, "language": language}
    if stt:
        stt_cfg: dict[str, Any] = {
            "engine": "command",
            "command": ["fake-stt", "{input}"],
        }
        if stt_language is not None:
            stt_cfg["language"] = stt_language
        data["stt"] = stt_cfg
    if tts:
        data["tts"] = {
            "engine": "command",
            "command": ["fake-tts", "{output}"],
            "format": tts_format,
        }
    return data


def context_loader(voice: Any, *, model: bool = False):
    def loader(home: Path) -> Config:
        config = Config()
        if model:
            config.model.provider = "deepseek"
            config.model.model = "deepseek-chat"
        config.voice = voice
        return config

    return loader


def make_ctx(
    tmp_path: Path,
    *,
    voice: Any = None,
    factory: Any = None,
    env: Optional[dict[str, str]] = None,
    model: bool = False,
) -> Context:
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=context_loader(voice if voice is not None else {}, model=model),
        voice_service_factory=factory,
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def factory_for(fake: FakeVoiceService, calls: Optional[list] = None):
    def factory(voice_cfg: VoiceConfig, env: Any) -> FakeVoiceService:
        if calls is not None:
            calls.append((voice_cfg, env))
        return fake

    return factory


# --- voice transcribe ------------------------------------------------------


def test_voice_transcribe_text_mode(tmp_path):
    audio = tmp_path / "voice.oga"
    audio.write_bytes(b"audio")
    fake = FakeVoiceService(transcript="распознанный текст")
    factory_calls: list = []
    ctx = make_ctx(
        tmp_path,
        voice=section(language="ru"),
        factory=factory_for(fake, factory_calls),
    )

    assert main(["voice", "transcribe", str(audio)], context=ctx) == EXIT_OK
    assert out(ctx).strip() == "распознанный текст"
    assert fake.transcribe_calls == [str(audio)]
    assert len(factory_calls) == 1
    parsed_cfg, env = factory_calls[0]
    assert isinstance(parsed_cfg, VoiceConfig)
    assert parsed_cfg.enabled is True
    assert parsed_cfg.language == "ru"
    assert env is ctx.env


def test_voice_transcribe_json(tmp_path):
    audio = tmp_path / "голос.ogg"
    audio.write_bytes(b"audio")
    fake = FakeVoiceService(transcript="привет")
    ctx = make_ctx(
        tmp_path,
        voice=section(language="ru"),
        factory=factory_for(fake),
    )

    assert main(["voice", "transcribe", str(audio), "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload == {
        "text": "привет",
        "language": "ru",
        "file": str(audio),
    }
    assert "привет" in out(ctx), "кириллица не экранируется"


def test_voice_transcribe_json_global_flag_and_stt_language(tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    fake = FakeVoiceService(transcript="hello")
    ctx = make_ctx(
        tmp_path,
        voice=section(language="ru", stt_language="en"),
        factory=factory_for(fake),
    )

    assert main(["--json", "voice", "transcribe", str(audio)], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["language"] == "en"
    assert payload["text"] == "hello"


def test_voice_transcribe_disabled_is_usage_error(tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    fake = FakeVoiceService()
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        voice={"enabled": False},
        factory=factory_for(fake, calls),
    )

    assert main(["voice", "transcribe", str(audio)], context=ctx) == EXIT_USAGE
    assert "голос выключен" in err(ctx)
    assert calls == [] and fake.transcribe_calls == []


def test_voice_transcribe_without_stt_is_usage_error(tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        voice=section(stt=False, tts=True),
        factory=factory_for(FakeVoiceService(), calls),
    )

    assert main(["voice", "transcribe", str(audio)], context=ctx) == EXIT_USAGE
    assert "STT не настроен" in err(ctx)
    assert calls == []


def test_voice_say_without_tts_is_usage_error(tmp_path):
    ctx = make_ctx(
        tmp_path,
        voice=section(stt=True, tts=False),
        factory=factory_for(FakeVoiceService()),
    )
    assert main(["voice", "say", "привет", "--out", str(tmp_path / "o.wav")], context=ctx) == EXIT_USAGE
    assert "TTS не настроен" in err(ctx)


def test_voice_transcribe_broken_section_is_config_error(tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        voice={"enabled": True, "stt": {"engine": "cloud"}},
        factory=factory_for(FakeVoiceService(), calls),
    )

    assert main(["voice", "transcribe", str(audio)], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "engine" in err(ctx)
    assert calls == []


# --- voice say -------------------------------------------------------------


def test_voice_say_json_writes_file(tmp_path):
    target = tmp_path / "out" / "speech.wav"
    audio = b"RIFF-audio-123"
    fake = FakeVoiceService(audio=audio)
    ctx = make_ctx(
        tmp_path,
        voice=section(tts_format="wav"),
        factory=factory_for(fake),
    )

    assert (
        main(
            ["voice", "say", "Привет, Ёжик", "--out", str(target), "--json"],
            context=ctx,
        )
        == EXIT_OK
    )
    assert target.read_bytes() == audio
    assert fake.say_calls == [("Привет, Ёжик", str(target))]
    payload = json.loads(out(ctx))
    assert payload == {
        "path": str(target),
        "format": "wav",
        "bytes": len(audio),
    }


def test_voice_say_text_mode_and_custom_format(tmp_path):
    target = tmp_path / "out.mp3"
    audio = b"MP3"
    fake = FakeVoiceService(audio=audio)
    ctx = make_ctx(
        tmp_path,
        voice=section(tts_format="mp3"),
        factory=factory_for(fake),
    )

    assert (
        main(
            ["voice", "say", "привет", "--out", str(target), "--json"],
            context=ctx,
        )
        == EXIT_OK
    )
    payload = json.loads(out(ctx))
    assert payload["format"] == "mp3"
    assert payload["bytes"] == 3

    ctx2 = make_ctx(
        tmp_path,
        voice=section(tts_format="wav"),
        factory=factory_for(FakeVoiceService(audio=b"WAV")),
    )
    assert (
        main(["voice", "say", "привет", "--out", str(tmp_path / "o.wav")], context=ctx2)
        == EXIT_OK
    )
    assert "Сохранено:" in out(ctx2)
    assert str(tmp_path / "o.wav") in out(ctx2)


def test_voice_say_requires_out(tmp_path):
    calls: list = []
    ctx = make_ctx(
        tmp_path,
        voice=section(),
        factory=factory_for(FakeVoiceService(), calls),
    )

    assert main(["voice", "say", "привет"], context=ctx) == EXIT_USAGE
    assert "--out" in err(ctx)
    assert calls == []


# --- коды возврата по категориям ошибок -----------------------------------


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        (VoiceErrorCategory.INVALID, EXIT_USAGE),
        (VoiceErrorCategory.TIMEOUT, EXIT_RUNTIME),
        (VoiceErrorCategory.NETWORK, EXIT_RUNTIME),
        (VoiceErrorCategory.AUTH, EXIT_RUNTIME),
        (VoiceErrorCategory.ENGINE, EXIT_RUNTIME),
        (VoiceErrorCategory.UNSUPPORTED, EXIT_RUNTIME),
    ],
)
def test_voice_error_categories_map_to_exit_codes(tmp_path, category, expected):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")
    secret = "secret-token-must-not-leak"
    fake = FakeVoiceService(
        transcribe_error=VoiceError(category, f"сбой категории {category.value}")
    )
    ctx = make_ctx(
        tmp_path,
        voice=section(),
        factory=factory_for(fake),
    )

    assert main(["voice", "transcribe", str(audio)], context=ctx) == expected
    assert f"сбой категории {category.value}" in err(ctx)
    assert secret not in err(ctx)


def test_voice_say_timeout_is_runtime_error(tmp_path):
    fake = FakeVoiceService(
        say_error=VoiceError(VoiceErrorCategory.TIMEOUT, "синтез не успел")
    )
    ctx = make_ctx(
        tmp_path,
        voice=section(),
        factory=factory_for(fake),
    )
    assert (
        main(["voice", "say", "привет", "--out", str(tmp_path / "o.wav")], context=ctx)
        == EXIT_RUNTIME
    )
    assert "синтез не успел" in err(ctx)


def test_voice_factory_error_maps_to_runtime(tmp_path):
    audio = tmp_path / "voice.ogg"
    audio.write_bytes(b"audio")

    def factory(voice_cfg: VoiceConfig, env: Any):
        raise VoiceError(VoiceErrorCategory.AUTH, "не задана переменная VOICE_TOKEN")

    ctx = make_ctx(tmp_path, voice=section(), factory=factory)
    assert main(["voice", "transcribe", str(audio)], context=ctx) == EXIT_RUNTIME
    assert "VOICE_TOKEN" in err(ctx)


# --- doctor: voice ---------------------------------------------------------


def _doctor_ctx(tmp_path: Path, voice: Any, *, env: Optional[dict[str, str]] = None) -> Context:
    return make_ctx(tmp_path, voice=voice, env=env if env is not None else {})


def test_doctor_voice_disabled_ok(tmp_path):
    ctx = _doctor_ctx(tmp_path, {})
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "OK voice: выключен (voice.enabled: false)" in out(ctx)


def test_doctor_voice_disabled_json_check(tmp_path):
    ctx = _doctor_ctx(tmp_path, {})
    assert main(["doctor", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    voice_checks = [c for c in payload["checks"] if c["check"] == "voice"]
    assert len(voice_checks) == 1
    assert voice_checks[0]["ok"] is True
    assert voice_checks[0]["detail"] == "выключен (voice.enabled: false)"


def test_doctor_voice_enabled_command_binary_found_without_running(tmp_path):
    marker = tmp_path / "marker.txt"
    fake_bin = tmp_path / "fake_voice.py"
    fake_bin.write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )
    voice = {
        "enabled": True,
        "language": "ru",
        "stt": {"engine": "command", "command": [str(fake_bin), "{input}"]},
        "tts": {
            "engine": "command",
            "command": [str(fake_bin), "{output}"],
            "format": "wav",
        },
    }
    ctx = _doctor_ctx(tmp_path, voice, env={"PATH": ""})
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "OK voice: включён:" in text
    assert "STT: command" in text
    assert str(fake_bin) in text
    assert "язык ru" in text
    assert "TTS: command" in text
    assert "формат wav" in text
    assert not marker.exists(), "doctor не должен запускать command-движок"


def test_doctor_voice_enabled_missing_binary_is_warning_code_zero(tmp_path):
    voice = {
        "enabled": True,
        "stt": {
            "engine": "command",
            "command": ["prokop-no-such-voice-binary", "{input}"],
        },
    }
    ctx = _doctor_ctx(tmp_path, voice, env={"PATH": ""})
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "-- voice: предупреждение:" in text
    assert "prokop-no-such-voice-binary" in text

    ctx_json = _doctor_ctx(tmp_path, voice, env={"PATH": ""})
    assert main(["doctor", "--json"], context=ctx_json) == EXIT_OK
    payload = json.loads(out(ctx_json))
    voice_check = [c for c in payload["checks"] if c["check"] == "voice"][0]
    assert voice_check["ok"] is False
    assert voice_check["detail"].startswith("предупреждение:")


def test_doctor_voice_broken_section_is_warning_code_zero(tmp_path):
    ctx = _doctor_ctx(tmp_path, {"enabled": True, "stt": {"engine": "http"}})
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "-- voice: предупреждение: секция voice некорректна" in text
    assert "url" in text


def test_doctor_voice_http_does_not_create_client_or_network(tmp_path, monkeypatch):
    import httpx

    def boom(*args: Any, **kwargs: Any):
        raise AssertionError("doctor не должен создавать HTTP-клиент")

    monkeypatch.setattr(httpx, "AsyncClient", boom)
    voice = {
        "enabled": True,
        "language": "ru",
        "stt": {"engine": "http", "url": "http://127.0.0.1:8080", "model": "whisper-1"},
        "tts": {
            "engine": "http",
            "url": "http://localhost:9000",
            "format": "mp3",
        },
    }
    ctx = _doctor_ctx(tmp_path, voice)
    assert main(["doctor"], context=ctx) == EXIT_OK
    text = out(ctx)
    assert "OK voice: включён:" in text
    assert "STT: http" in text
    assert "http://127.0.0.1:8080" in text
    assert "язык ru" in text
    assert "TTS: http" in text
    assert "http://localhost:9000" in text
    assert "формат mp3" in text


def test_doctor_voice_remote_http_requires_allow_remote(tmp_path):
    voice = {
        "enabled": True,
        "stt": {"engine": "http", "url": "https://stt.example.com"},
    }
    ctx = _doctor_ctx(tmp_path, voice)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "-- voice: предупреждение:" in out(ctx)
    assert "allow_remote" in out(ctx)

    voice_ok = dict(voice)
    voice_ok["allow_remote"] = True
    ctx_ok = _doctor_ctx(tmp_path, voice_ok)
    assert main(["doctor"], context=ctx_ok) == EXIT_OK
    assert "OK voice: включён:" in out(ctx_ok)
    assert "https://stt.example.com" in out(ctx_ok)
