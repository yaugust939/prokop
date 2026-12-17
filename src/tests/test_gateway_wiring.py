"""Тесты связки CLI ↔ гейтвей: подкоманда `gateway` без сети.

Проверяется то, что видит человек и скрипт: `status` работает без ключа модели
и без сети, `run` без токена платформы — ошибка конфигурации, `run --once` с
подменённым рантаймом проходит, `--json` валиден, занятая блокировка профиля
даёт код ошибки исполнения, значения токенов не печатаются.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.gateway.state import GatewayState
from prokop.lockfile import FileLock

#: Ключ модели: нужен только команде `run`, `status` работает без него.
ENV = {
    "DEEPSEEK_API_KEY": "test-model-key",
    "PROKOP_TELEGRAM_TOKEN": "123456:SECRET-TELEGRAM-TOKEN",
}

#: Включённая секция гейтвея с одной платформой.
GATEWAY = {
    "enabled": True,
    "platforms": {"telegram": {"enabled": True, "allow_all": True}},
}


def gateway_config_loader(
    section: Optional[dict[str, Any]],
    toolsets_enabled: Optional[list[str]] = None,
    ocr: Optional[dict[str, Any]] = None,
):
    """Загрузчик конфигурации профиля с заданной секцией гейтвея."""

    def loader(home: Path) -> Config:
        config = Config()
        config.model.provider = "deepseek"
        config.model.model = "deepseek-chat"
        config.gateway = dict(section or {})
        if toolsets_enabled is not None:
            config.toolsets.enabled = list(toolsets_enabled)
        if ocr is not None:
            config.ocr = dict(ocr)
        return config

    return loader


def make_ctx(
    tmp_path: Path,
    *,
    gateway: Optional[dict[str, Any]] = None,
    env: Optional[dict[str, str]] = None,
    toolsets: Optional[list[str]] = None,
    **overrides: Any,
) -> Context:
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=gateway_config_loader(gateway, toolsets),
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


class FakeRuntime:
    """Рантайм-заглушка: записывает режим запуска и отдаёт состояние."""

    def __init__(self, error: Optional[Exception] = None) -> None:
        self.calls: list[bool] = []
        self.state = GatewayState(profile="test")
        self.state.bump("delivered", 3)
        self.adapters = [SimpleNamespace(platform="telegram")]
        self.error = error

    async def run(self, once: bool = False) -> None:
        self.calls.append(once)
        if self.error is not None:
            raise self.error


# --- status ----------------------------------------------------------------


def test_status_on_empty_profile(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["gateway", "status"], context=ctx) == EXIT_OK

    text = out(ctx)
    assert "гейтвей: выключен" in text
    assert "процесс: не запущен" in text
    assert "платформы: не настроены" in text


def test_status_json_is_valid_and_tells_about_disabled_gateway(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["--json", "gateway", "status"], context=ctx) == EXIT_OK

    payload = json.loads(out(ctx))
    assert payload["enabled"] is False
    assert payload["running"] is False
    assert payload["profile"] == "test"
    assert payload["platforms"] == []
    assert payload["pending"] == []
    assert payload["state_path"].endswith("state.json")


def test_status_shows_platforms_and_token_presence(tmp_path):
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    assert main(["--json", "gateway", "status"], context=ctx) == EXIT_OK

    payload = json.loads(out(ctx))
    assert payload["enabled"] is True
    telegram = payload["platforms"][0]
    assert telegram["platform"] == "telegram"
    assert telegram["enabled"] is True
    assert telegram["token_present"] is True
    assert telegram["token_env"] == "PROKOP_TELEGRAM_TOKEN"


def test_status_reports_pending_sessions_from_state(tmp_path):
    state = GatewayState(profile="test")
    state.mark_pending("telegram:dm:100", "дренаж")
    state.save(tmp_path / "home" / "gateway" / "state.json")

    ctx = make_ctx(tmp_path)
    assert main(["gateway", "status"], context=ctx) == EXIT_OK
    assert "ожидают возобновления: 1" in out(ctx)
    assert "telegram:dm:100" in out(ctx)


def test_status_does_not_print_token_value(tmp_path):
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    assert main(["gateway", "status"], context=ctx) == EXIT_OK
    assert "SECRET-TELEGRAM-TOKEN" not in out(ctx)
    assert "PROKOP_TELEGRAM_TOKEN" in out(ctx)


def test_status_works_without_model_key(tmp_path):
    """Локальная команда: ни ключа модели, ни сети."""
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env={"PROKOP_TELEGRAM_TOKEN": "t"})
    assert main(["gateway", "status"], context=ctx) == EXIT_OK


def test_status_json_has_allowed_chats_and_effective_require_mention(tmp_path):
    gateway = {
        "enabled": True,
        "require_mention": True,
        "platforms": {
            "max": {
                "enabled": True,
                "allow_all": True,
                "allowed_chats": ["-100", 200],
                "require_mention": False,
            },
            "telegram": {
                "enabled": True,
                "allow_all": True,
                "allowed_chats": ["-300"],
            },
        },
    }
    env = {
        "PROKOP_MAX_TOKEN": "max-secret-token",
        "PROKOP_TELEGRAM_TOKEN": "tg-secret-token",
    }
    ctx = make_ctx(tmp_path, gateway=gateway, env=env)
    assert main(["--json", "gateway", "status"], context=ctx) == EXIT_OK

    payload = json.loads(out(ctx))
    by_platform = {row["platform"]: row for row in payload["platforms"]}
    assert by_platform["max"]["allowed_chats"] == ["-100", "200"]
    assert by_platform["max"]["require_mention"] is False
    assert by_platform["telegram"]["allowed_chats"] == ["-300"]
    assert by_platform["telegram"]["require_mention"] is True
    assert payload["require_mention"] is True
    assert "max-secret-token" not in out(ctx)
    assert "tg-secret-token" not in out(ctx)


def test_status_text_shows_chats_and_mention_mode(tmp_path):
    gateway = {
        "enabled": True,
        "require_mention": True,
        "platforms": {
            "max": {
                "enabled": True,
                "allowed_chats": ["-100"],
                "require_mention": False,
                "allow_all": True,
            }
        },
    }
    ctx = make_ctx(tmp_path, gateway=gateway, env={"PROKOP_MAX_TOKEN": "t"})
    assert main(["gateway", "status"], context=ctx) == EXIT_OK

    text = out(ctx)
    assert "чаты: -100" in text
    assert "упоминание не требуется" in text


def test_status_json_reflects_toolsets_including_chat(tmp_path):
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV, toolsets=["core", "chat"])
    assert main(["--json", "gateway", "status"], context=ctx) == EXIT_OK

    payload = json.loads(out(ctx))
    assert payload["toolsets"] == ["core", "chat"]

    ctx_text = make_ctx(tmp_path, gateway=GATEWAY, env=ENV, toolsets=["core", "chat"])
    assert main(["gateway", "status"], context=ctx_text) == EXIT_OK
    assert "тулсеты: core, chat" in out(ctx_text)


def test_build_gateway_runtime_wires_addressing_and_builtin_commands(
    tmp_path, monkeypatch
):
    from prokop.cli import commands as commands_module
    from prokop.gateway.adapters import SendResult
    from prokop.gateway.commands import handle_builtin_command
    from prokop.gateway.config import gateway_config_from_dict

    class FakePolling:
        platform = "max"
        retry_safe = False
        cursor = None

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            return None

        async def get_updates(self, timeout: int = 25):
            return []

        def normalize(self, update):
            return None

        def set_cursor(self, cursor) -> bool:
            self.cursor = cursor
            return True

        async def send_text(self, chat_id, text, *, reply_to=None):
            return SendResult.success("1")

        async def set_typing(self, chat_id, *, action="typing") -> None:
            return None

    gateway = {
        "enabled": True,
        "require_mention": True,
        "platforms": {
            "max": {
                "enabled": True,
                "allow_all": True,
                "allowed_chats": ["-100"],
                "require_mention": False,
            }
        },
    }
    monkeypatch.setattr(
        commands_module, "build_adapters", lambda cfg, env: [FakePolling()]
    )
    ctx = make_ctx(tmp_path, gateway=gateway, env=ENV)
    gw = gateway_config_from_dict(gateway)

    runtime = commands_module._build_gateway_runtime(ctx, gw)

    assert runtime.event_command_handler is handle_builtin_command
    assert runtime.gateway.event_command_handler is handle_builtin_command
    assert runtime.addressing.require_mention is True
    assert runtime.addressing_by_platform["max"].require_mention is False
    gate = runtime.gateway.authorizer
    assert gate.authorize("max", "u", chat_id="-100").allowed is True
    assert gate.authorize("max", "u", chat_id="-200").allowed is False


# --- run -------------------------------------------------------------------


def test_run_without_token_is_usage_error(tmp_path):
    env = {"DEEPSEEK_API_KEY": "test-model-key"}
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=env)
    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_USAGE

    text = err(ctx)
    assert "PROKOP_TELEGRAM_TOKEN" in text
    assert "SECRET-TELEGRAM-TOKEN" not in text


def test_run_with_disabled_gateway_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, gateway={}, env=ENV)
    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_USAGE
    assert "gateway.enabled" in err(ctx)


def test_run_without_enabled_platforms_is_usage_error(tmp_path):
    gateway = {"enabled": True, "platforms": {"telegram": {"enabled": False}}}
    ctx = make_ctx(tmp_path, gateway=gateway, env=ENV)
    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_USAGE
    assert "ни одна платформа" in err(ctx)


def test_run_once_with_fake_runtime(tmp_path):
    runtime = FakeRuntime()
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    ctx.gateway_runtime_factory = lambda: runtime

    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_OK
    assert runtime.calls == [True]
    assert "остановлен" in out(ctx)


def test_run_json_payload(tmp_path):
    runtime = FakeRuntime()
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    ctx.gateway_runtime_factory = lambda: runtime

    assert main(["--json", "gateway", "run", "--once"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))

    assert payload["once"] is True
    assert payload["profile"] == "test"
    assert payload["platforms"] == ["telegram"]
    assert payload["stats"]["delivered"] == 3
    assert payload["pending"] == []
    assert payload["model"] == "deepseek-chat"


def test_run_passes_drain_seconds_flag_and_runs_until_stop(tmp_path):
    """Без `--once` рантайм запускается в долгом режиме."""
    runtime = FakeRuntime()
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    ctx.gateway_runtime_factory = lambda: runtime

    assert main(["gateway", "run", "--drain-seconds", "5"], context=ctx) == EXIT_OK
    assert runtime.calls == [False]


def test_run_connect_failure_is_runtime_error(tmp_path):
    """Отказ входа в платформу — код 2 (сбой исполнения), не конфигурации."""
    from prokop.gateway.runtime import GatewayConnectionError

    runtime = FakeRuntime(GatewayConnectionError("telegram", "401 Unauthorized"))
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    ctx.gateway_runtime_factory = lambda: runtime

    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_RUNTIME
    text = err(ctx)
    assert "telegram" in text
    assert "SECRET-TELEGRAM-TOKEN" not in text


def test_run_real_connect_failure_is_runtime_error(tmp_path, monkeypatch):
    """Сквозной путь спеки: адаптер не пустил по авторизации → код 2.

    Рантайм собирается настоящий (не через шов), сеть подменена транспортом:
    `getMe` отвечает 401, поэтому `connect()` падает, опрос не начинается.
    """
    import httpx

    from prokop.cli import commands as commands_module
    from prokop.gateway.telegram import TelegramAdapter

    def responder(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ok": False, "description": "Unauthorized"})

    def build(cfg: Any, env: Any) -> list[Any]:
        return [
            TelegramAdapter(
                "1:SECRET-TOKEN",
                client=httpx.AsyncClient(transport=httpx.MockTransport(responder)),
            )
        ]

    monkeypatch.setattr(commands_module, "build_adapters", build)
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)

    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_RUNTIME
    text = err(ctx)
    assert "telegram" in text
    assert "SECRET-TOKEN" not in text


def test_run_with_busy_lock_is_runtime_error(tmp_path):
    """Занятая блокировка профиля — ошибка исполнения, а не «второй гейтвей»."""
    holder = FileLock(tmp_path / "home" / "gateway" / "gateway.lock", timeout=1.0)
    assert holder.acquire() is True
    try:
        ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
        assert main(["gateway", "run", "--once"], context=ctx) == EXIT_RUNTIME
        assert "уже запущен" in err(ctx)
    finally:
        holder.release()


def test_run_releases_lock_after_once(tmp_path):
    """Успешный проход не оставляет профиль залоченным."""
    holder = FileLock(tmp_path / "home" / "gateway" / "gateway.lock", timeout=0.2)

    runtime = FakeRuntime()

    async def run_with_lock(once: bool = False) -> None:
        assert holder.acquire() is True
        holder.release()

    runtime.run = run_with_lock  # type: ignore[method-assign]
    ctx = make_ctx(tmp_path, gateway=GATEWAY, env=ENV)
    ctx.gateway_runtime_factory = lambda: runtime

    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_OK
    assert holder.acquire() is True
    holder.release()


def test_missing_subcommand_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["gateway"], context=ctx) == EXIT_USAGE
    assert "укажите подкоманду" in err(ctx)


# --- экспорт пакета --------------------------------------------------------


def test_gateway_package_exports_public_api():
    import prokop.gateway as gateway

    for name in (
        "AddressingPolicy",
        "VkAdapter",
        "GatewayState",
        "GatewayRuntime",
        "gateway_config_from_dict",
        "build_adapters",
    ):
        assert hasattr(gateway, name), name
        assert name in gateway.__all__, name

    # Прежние экспорты не сломаны.
    for name in ("Gateway", "SenderGate", "AgentCache", "InboundEvent"):
        assert hasattr(gateway, name), name


# --- проводка OCR в _build_gateway_runtime (0.21.0) -------------------------


def _runtime_with_ocr(tmp_path, ocr: Optional[dict[str, Any]]):
    from prokop.cli import commands as commands_module
    from prokop.gateway.config import gateway_config_from_dict

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=dict(ENV),
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=gateway_config_loader(GATEWAY, ocr=ocr),
    )
    gw = gateway_config_from_dict(GATEWAY)
    return commands_module._build_gateway_runtime(ctx, gw)


def test_build_runtime_with_ocr_enabled_wires_engine(tmp_path):
    from prokop.gateway.vision import MediaIngest
    from prokop.ocr import DeepSeekOcrEngine, OcrConfig

    runtime = _runtime_with_ocr(
        tmp_path,
        {
            "enabled": True,
            "api_key_env": "DEEPSEEK_API_KEY",
            "base_url": "https://ocr.test/v1",
            "timeout_s": 120,
            "max_chars": 4000,
            "purpose": "rich_layout_recognition",
            "min_text_chars": 15,
        },
    )

    assert isinstance(runtime.media_ingest, MediaIngest)
    assert isinstance(runtime.media_ingest.ocr_config, OcrConfig)
    assert runtime.media_ingest.ocr_config.enabled is True
    assert runtime.media_ingest.ocr_config.min_text_chars == 15
    engine = runtime.media_ingest.ocr
    assert isinstance(engine, DeepSeekOcrEngine)
    assert engine.base_url == "https://ocr.test/v1"
    assert engine.timeout == 120.0
    assert engine.max_chars == 4000
    assert engine.purpose == "rich_layout_recognition"
    assert engine.api_key_env == "DEEPSEEK_API_KEY"
    assert engine._api_key == ENV["DEEPSEEK_API_KEY"]
    assert runtime.media_ingest.describer is None


def test_build_runtime_without_ocr_keeps_020_shape(tmp_path):
    from prokop.gateway.vision import MediaIngest

    runtime = _runtime_with_ocr(tmp_path, None)
    media = runtime.media_ingest
    assert isinstance(media, MediaIngest)
    assert media.describer is None
    assert media.ocr is None
    assert media.ocr_config is None

    disabled = _runtime_with_ocr(tmp_path, {"enabled": False})
    assert disabled.media_ingest.ocr is None
    assert disabled.media_ingest.ocr_config is None


def test_build_runtime_with_broken_ocr_section_raises_config_error(tmp_path):
    import pytest

    from prokop.config import ConfigError

    with pytest.raises(ConfigError):
        _runtime_with_ocr(tmp_path, {"enabled": True, "unknown": 1})
    with pytest.raises(ConfigError):
        _runtime_with_ocr(tmp_path, {"enabled": "yes"})
