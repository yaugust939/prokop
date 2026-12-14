"""Проводка голоса в гейтвей: ``_build_gateway_runtime`` и ``voice_ingest``.

Без сети: адаптеры создаются, но ``connect()`` не вызывается; голосовой
сервис подменяется фабрикой контекста или собирается из HTTP-конфига без
запросов.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import EXIT_USAGE, Context
from prokop.cli.main import main
from prokop.config import Config, ConfigError
from prokop.gateway.config import gateway_config_from_dict
from prokop.voice import (
    HttpSttEngine,
    VoiceIngest,
    VoiceService,
)

ENV = {
    "DEEPSEEK_API_KEY": "test-model-key",
    "PROKOP_TELEGRAM_TOKEN": "123456:SECRET-TELEGRAM-TOKEN",
}

GATEWAY = {
    "enabled": True,
    "platforms": {
        "telegram": {
            "enabled": True,
            "token_env": "PROKOP_TELEGRAM_TOKEN",
            "allowed": ["42"],
            "allow_all": True,
        }
    },
}

VOICE_HTTP_STT = {
    "enabled": True,
    "language": "ru",
    "stt": {"engine": "http", "url": "http://127.0.0.1:8080"},
}


class FakeVoiceService:
    async def transcribe_bytes(self, audio: bytes, filename: str = "audio.ogg") -> str:
        return "транскрипт"

    async def transcribe_file(self, path: str) -> str:
        return "транскрипт"

    async def synthesize(self, text: str) -> bytes:
        return b"audio"

    async def synthesize_to_file(self, text: str, out_path: str) -> Path:
        target = Path(out_path)
        target.write_bytes(b"audio")
        return target


def make_ctx(
    tmp_path: Path,
    *,
    gateway: Optional[dict[str, Any]] = None,
    voice: Optional[dict[str, Any]] = None,
    env: Optional[dict[str, str]] = None,
    factory: Any = None,
) -> Context:
    def loader(home: Path) -> Config:
        config = Config()
        config.model.provider = "deepseek"
        config.model.model = "deepseek-chat"
        config.gateway = dict(gateway or {})
        config.voice = dict(voice or {})
        return config

    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        voice_service_factory=factory,
    )


def build_runtime(ctx: Context, gateway: Optional[dict[str, Any]] = None):
    gw = gateway_config_from_dict(gateway if gateway is not None else GATEWAY)
    return commands._build_gateway_runtime(ctx, gw)


def test_runtime_gets_voice_ingest_when_voice_stt_configured(tmp_path):
    fake = FakeVoiceService()
    calls: list = []

    def factory(voice_cfg: Any, env: Any) -> FakeVoiceService:
        calls.append((voice_cfg, env))
        return fake

    ctx = make_ctx(
        tmp_path, gateway=GATEWAY, voice=VOICE_HTTP_STT, env=ENV, factory=factory
    )
    runtime = build_runtime(ctx)

    assert isinstance(runtime.voice_ingest, VoiceIngest)
    assert runtime.voice_ingest.service is fake
    assert len(calls) == 1
    voice_cfg, env = calls[0]
    assert voice_cfg.enabled is True
    assert voice_cfg.stt is not None
    assert env is ctx.env
    assert [adapter.platform for adapter in runtime.adapters] == ["telegram"]


def test_runtime_gets_voice_ingest_with_real_http_service(tmp_path):
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=VOICE_HTTP_STT, env=ENV)
    runtime = build_runtime(ctx)

    assert isinstance(runtime.voice_ingest, VoiceIngest)
    service = runtime.voice_ingest.service
    assert isinstance(service, VoiceService)
    assert isinstance(service.stt_engine, HttpSttEngine)
    assert service.tts_engine is None


def test_runtime_without_voice_has_no_voice_ingest(tmp_path):
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice={}, env=ENV)
    runtime = build_runtime(ctx)
    assert runtime.voice_ingest is None


def test_runtime_with_disabled_voice_has_no_voice_ingest(tmp_path):
    voice = {"enabled": False, "stt": {"engine": "http", "url": "http://127.0.0.1:8080"}}
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=voice, env=ENV)
    runtime = build_runtime(ctx)
    assert runtime.voice_ingest is None


def test_runtime_without_stt_has_no_voice_ingest(tmp_path):
    voice = {
        "enabled": True,
        "tts": {"engine": "command", "command": ["fake-tts", "{output}"]},
    }
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=voice, env=ENV)
    runtime = build_runtime(ctx)
    assert runtime.voice_ingest is None


def test_runtime_broken_voice_raises_config_error(tmp_path):
    voice = {"enabled": True, "stt": {"engine": "cloud"}}
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=voice, env=ENV)

    with pytest.raises(ConfigError) as excinfo:
        build_runtime(ctx)
    assert "engine" in str(excinfo.value)


def test_gateway_run_broken_voice_is_usage_error_code_1(tmp_path):
    voice = {"enabled": True, "stt": {"engine": "cloud"}}
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=voice, env=ENV)

    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in ctx.stderr.getvalue()
    assert "engine" in ctx.stderr.getvalue()


def test_gateway_run_does_not_leak_voice_token(tmp_path):
    voice = {
        "enabled": True,
        "allow_remote": False,
        "stt": {
            "engine": "http",
            "url": "http://127.0.0.1:8080",
            "token_env": "MISSING_VOICE_TOKEN",
        },
    }
    ctx = make_ctx(tmp_path, gateway=GATEWAY, voice=voice, env=ENV)
    # Нет переменной токена: сборка сервиса — ошибка auth (код 2), но не утечка.
    code = main(["gateway", "run", "--once"], context=ctx)
    text = ctx.stderr.getvalue()
    assert code == 2
    assert "MISSING_VOICE_TOKEN" in text
    assert "SECRET-TELEGRAM-TOKEN" not in text
