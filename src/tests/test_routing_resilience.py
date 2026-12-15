"""Тесты T11: роутер + resilience (без сети)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Optional

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_RUNTIME, main
from prokop.config import Config
from prokop.loop.errors import ErrorKind, classify_error
from prokop.providers.errors import ProviderError, key_id_of
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

KEY1 = "sk-routing-key-one-111111"
KEY2 = "sk-routing-key-two-222222"


class ScriptedTransport(ModelTransport):
    def __init__(self, profile, log, created):
        super().__init__(profile)
        self.log = log
        self.created = created
        self.api_key = None
        self.models: list[str] = []
        self.keys: list[Optional[str]] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.models.append(config.model)
        self.keys.append(self.api_key)
        self.log.append((self.profile.name, config.model, self.api_key))
        if config.model == "primary-model":
            raise ProviderError("transient", status=503, provider="deepseek", message="down")
        if config.model == "fallback-model":
            raise ProviderError("transient", status=503, provider="deepseek", message="down")
        return ModelResponse(content=f"ok:{config.model}", usage_present=True, tokens_in=1, tokens_out=1)

    async def close(self) -> None:
        return None


class KeyRotatingTransport(ModelTransport):
    def __init__(self, profile, log):
        super().__init__(profile)
        self.log = log
        self.api_key = None
        self.calls: list[tuple[str, Optional[str]]] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls.append((config.model, self.api_key))
        self.log.append((self.profile.name, config.model, self.api_key))
        if self.api_key == KEY1:
            raise ProviderError(
                "rate_limit", status=429, provider="deepseek",
                key_id=key_id_of(KEY1), message="limit",
            )
        return ModelResponse(content="ok-key2", usage_present=True, tokens_in=1, tokens_out=1)

    async def close(self) -> None:
        return None


def _registry() -> ProviderRegistry:
    registry = ProviderRegistry()
    registry.register(
        ProviderProfile(
            name="deepseek",
            api_mode="chat_completions",
            env_vars=["DEEPSEEK_API_KEY"],
            base_url="https://deepseek.example.invalid/v1",
        )
    )
    registry.register(
        ProviderProfile(
            name="backup",
            api_mode="chat_completions",
            env_vars=["BACKUP_KEY"],
            base_url="https://backup.example.invalid/v1",
        )
    )
    return registry


def _config(**providers: Any) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "toolsets": {"enabled": []},
        "router": {
            "enabled": True,
            "models": {
                "primary-model": {
                    "provider": "deepseek",
                    "input_per_1k": 1.0,
                    "output_per_1k": 2.0,
                },
                "fallback-model": {
                    "provider": "deepseek",
                    "input_per_1k": 0.5,
                    "output_per_1k": 1.0,
                },
            },
            "routes": {"text": ["primary-model", "fallback-model"]},
        },
        "providers": {
            "retry": {"max_attempts": 3, "base_s": 0.001, "cap_s": 0.002},
            **providers,
        },
    }
    return Config.from_dict(data)


def _ctx(tmp_path: Path, cfg: Config, *, env: Optional[dict[str, str]] = None, factory=None):
    log: list[Any] = []
    created: list[str] = []

    def default_factory(profile, api_key=None, timeout=0.0, **kwargs):
        created.append(profile.name)
        return ScriptedTransport(profile, log, created)

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": KEY1},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
        registry_factory=_registry,
        transport_factory=factory or default_factory,
    )
    return ctx, log, created


def test_router_503_three_requests_per_candidate_then_router_fallback(tmp_path):
    cfg = _config(
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]},
    )
    # fallback-model in router succeeds — сделаем его успешным для проверки перехода роутера.
    class MixedTransport(ScriptedTransport):
        async def call(self, config):
            self.models.append(config.model)
            self.keys.append(self.api_key)
            self.log.append((self.profile.name, config.model, self.api_key))
            if config.model == "primary-model":
                raise ProviderError("transient", status=503, provider="deepseek", message="down")
            return ModelResponse(content="router fallback ok", usage_present=True, tokens_in=1, tokens_out=1)

    created: list[str] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        created.append(profile.name)
        return MixedTransport(profile, log, created)

    log: list[Any] = []
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": KEY1},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
        registry_factory=_registry,
        transport_factory=factory,
    )
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["response"] == "router fallback ok"
    primary_calls = [entry for entry in log if entry[1] == "primary-model"]
    fallback_calls = [entry for entry in log if entry[1] == "fallback-model"]
    assert len(primary_calls) == 3, "ровно max_attempts на кандидата, без двойного ретрая"
    assert len(fallback_calls) == 1
    # providers.fallback (backup) при router.enabled игнорируется
    assert "backup" not in created


def test_router_providers_fallback_is_ignored(tmp_path):
    cfg = _config(
        retry={"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002},
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]},
    )
    # Оба кандидата роутера падают; providers.fallback не должен вызываться.
    ctx, log, created = _ctx(tmp_path, cfg, env={"DEEPSEEK_API_KEY": KEY1})
    code = main(["turn", "привет"], context=ctx)
    assert code == EXIT_RUNTIME
    assert "backup" not in created
    assert all(name == "deepseek" for name, _, _ in log)


def test_router_429_rotates_key_without_provider_switch(tmp_path):
    cfg = _config(
        retry={"max_attempts": 3, "retry_after_cap_s": 60.0},
        deepseek={"keys": ["env:DEEPSEEK_KEY_2"]},
    )
    # Профиль deepseek ищет DEEPSEEK_API_KEY, providers.<имя>.keys добавляет второй.
    log: list[Any] = []
    created: list[str] = []
    transport = KeyRotatingTransport(_registry().get("deepseek"), log)

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        created.append(profile.name)
        return transport

    env = {"DEEPSEEK_API_KEY": KEY1, "DEEPSEEK_KEY_2": KEY2}
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env,
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
        registry_factory=_registry,
        transport_factory=factory,
    )
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["response"] == "ok-key2"
    assert transport.calls and transport.calls[0][0] == "primary-model"
    assert [key for _, key in transport.calls] == [KEY1, KEY2]
    assert created == ["deepseek"], "провайдер не менялся"
    assert payload["usage"]["provider_switches"] == 0
    assert payload["usage"]["retries"] == 1


def test_explicit_provider_bypasses_router_and_uses_providers_fallback(tmp_path):
    cfg = _config(
        retry={"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002},
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]},
    )
    created: list[str] = []
    log: list[Any] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        created.append(profile.name)
        if profile.name == "deepseek":
            class PrimaryFail(ModelTransport):
                def __init__(self, p):
                    super().__init__(p)
                    self.api_key = None
                async def call(self, config):
                    log.append((self.profile.name, config.model, self.api_key))
                    raise ProviderError("transient", status=500, provider="deepseek", message="500")
                async def close(self):
                    return None
            return PrimaryFail(profile)
        class BackupOk(ModelTransport):
            def __init__(self, p):
                super().__init__(p)
                self.api_key = None
            async def call(self, config):
                log.append((self.profile.name, config.model, self.api_key))
                return ModelResponse(content="fallback via providers.fallback", usage_present=True, tokens_in=1, tokens_out=1)
            async def close(self):
                return None
        return BackupOk(profile)

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": KEY1, "BACKUP_KEY": "sk-backup-key-333"},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
        registry_factory=_registry,
        transport_factory=factory,
    )
    assert main([
        "--json", "turn", "привет", "--provider", "deepseek", "--model", "explicit-model"
    ], context=ctx) == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["response"] == "fallback via providers.fallback"
    assert "backup" in created
    assert any(model == "backup-model" for _, model, _ in log)
    assert all(name in {"deepseek", "backup"} for name, _, _ in log)
    assert payload["usage"]["provider_switches"] == 1


def test_provider_error_classification_for_routing():
    assert classify_error(ProviderError("rate_limit", status=429)).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("transient", status=503)).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("network")).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("invalid", status=400)).kind is ErrorKind.INVALID_REQUEST
