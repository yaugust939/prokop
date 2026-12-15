"""Тесты T11: роутер + resilience (без сети)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any, Optional

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_RUNTIME, main
from prokop.config import Config
from prokop.gateway.cache import AgentCache
from prokop.loop.errors import ErrorKind, classify_error
from prokop.providers.errors import ProviderError, key_id_of
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.subagents.model import ChildSpec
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


class _RouterScriptTransport(ModelTransport):
    """503 на primary-model, успех на fallback-model; пишет все HTTP-вызовы."""

    def __init__(self, profile, log):
        super().__init__(profile)
        self.log = log
        self.api_key = None

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.log.append((self.profile.name, config.model, self.api_key))
        if config.model == "primary-model":
            raise ProviderError("transient", status=503, provider=self.profile.name, message="down")
        return ModelResponse(
            content=f"router ok:{config.model}",
            usage_present=True,
            tokens_in=1,
            tokens_out=1,
        )

    async def close(self) -> None:
        return None


def _router_factory(log: list[Any], created: Optional[list[str]] = None):
    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        if created is not None:
            created.append(profile.name)
        return _RouterScriptTransport(profile, log)

    return factory


def test_gateway_router_503_exactly_max_attempts_per_candidate(tmp_path):
    cfg = _config(
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]},
    )
    log: list[Any] = []
    created: list[str] = []
    ctx, _, _ = _ctx(
        tmp_path, cfg, factory=_router_factory(log, created)
    )
    target = commands.resolve_turn_target(ctx, cfg)
    assert target.routing is not None
    assert target.transport.handles_retries is True
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=cfg,
    )
    result = asyncio.run(run_turn("telegram:dm:1", "привет"))
    assert result.final_response == "router ok:fallback-model"
    primary_calls = [row for row in log if row[1] == "primary-model"]
    fallback_calls = [row for row in log if row[1] == "fallback-model"]
    assert len(primary_calls) == 3, "ровно max_attempts, без умножения попыток"
    assert len(fallback_calls) == 1
    assert "backup" not in created, "providers.fallback при роутере игнорируется"


def test_chat_router_503_exactly_max_attempts_per_candidate(tmp_path):
    cfg = _config()
    log: list[Any] = []
    ctx, _, _ = _ctx(
        tmp_path,
        cfg,
        factory=_router_factory(log),
    )
    ctx.stdin = io.StringIO("привет\nexit\n")
    result = commands.chat(ctx)
    assert "router ok:fallback-model" in ctx.stdout.getvalue()
    assert result.data["turns"] == 1
    primary_calls = [row for row in log if row[1] == "primary-model"]
    fallback_calls = [row for row in log if row[1] == "fallback-model"]
    assert len(primary_calls) == 3
    assert len(fallback_calls) == 1


def test_subagent_router_503_exactly_max_attempts_per_candidate(tmp_path):
    cfg = _config()
    cfg.subagents.enabled = True
    log: list[Any] = []
    ctx, _, _ = _ctx(
        tmp_path, cfg, factory=_router_factory(log)
    )
    target = commands.resolve_turn_target(ctx, cfg)
    runtime = commands.build_session_runtime(
        ctx,
        cfg,
        target.profile,
        target.api_key,
        target.model_name,
        routing=target.routing,
    )
    assert runtime is not None
    spec = ChildSpec(goal="сделай", config=cfg.subagents, depth=1)
    result = asyncio.run(runtime._spawn(spec))
    assert result.summary == "router ok:fallback-model"
    primary_calls = [row for row in log if row[1] == "primary-model"]
    fallback_calls = [row for row in log if row[1] == "fallback-model"]
    assert len(primary_calls) == 3
    assert len(fallback_calls) == 1


def _non_router_config(**providers: Any) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "toolsets": {"enabled": []},
        "providers": {
            "retry": {"max_attempts": 1, "base_s": 0.001, "cap_s": 0.002},
            **providers,
        },
    }
    return Config.from_dict(data)


def _failover_factory(calls: list[tuple[str, int]]):
    state = {"primary": 0}

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        if profile.name == "deepseek":
            class Primary(ModelTransport):
                def __init__(self, p):
                    super().__init__(p)
                    self.api_key = api_key

                async def call(self, config):
                    state["primary"] += 1
                    calls.append(("deepseek", state["primary"]))
                    if state["primary"] == 1:
                        raise ProviderError(
                            "transient", status=500, provider="deepseek", message="500"
                        )
                    return ModelResponse(
                        content="primary ok", usage_present=True, tokens_in=1, tokens_out=1
                    )

                async def close(self):
                    return None

            return Primary(profile)

        class Backup(ModelTransport):
            def __init__(self, p):
                super().__init__(p)
                self.api_key = api_key

            async def call(self, config):
                calls.append(("backup", 1))
                return ModelResponse(
                    content="backup ok", usage_present=True, tokens_in=1, tokens_out=1
                )

            async def close(self):
                return None

        return Backup(profile)

    return factory


def test_gateway_second_turn_returns_to_primary_and_counters_per_turn(tmp_path):
    cfg = _non_router_config(
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]}
    )
    calls: list[tuple[str, int]] = []
    ctx, _, _ = _ctx(
        tmp_path,
        cfg,
        env={"DEEPSEEK_API_KEY": KEY1, "BACKUP_KEY": KEY2},
        factory=_failover_factory(calls),
    )
    target = commands.resolve_turn_target(ctx, cfg)
    assert target.routing is None
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=cfg,
    )
    first = asyncio.run(run_turn("telegram:dm:1", "раз"))
    assert first.final_response == "backup ok"
    assert first.provider_switches == 1
    second = asyncio.run(run_turn("telegram:dm:1", "два"))
    assert second.final_response == "primary ok"
    assert second.provider_switches == 0
    assert calls == [("deepseek", 1), ("backup", 1), ("deepseek", 2)]


def test_chat_second_turn_returns_to_primary(tmp_path):
    cfg = _non_router_config(
        fallback={"chain": [{"provider": "backup", "model": "backup-model"}]}
    )
    calls: list[tuple[str, int]] = []
    ctx, _, _ = _ctx(
        tmp_path,
        cfg,
        env={"DEEPSEEK_API_KEY": KEY1, "BACKUP_KEY": KEY2},
        factory=_failover_factory(calls),
    )
    ctx.stdin = io.StringIO("раз\nдва\nexit\n")
    result = commands.chat(ctx)
    assert result.data["turns"] == 2
    output = ctx.stdout.getvalue()
    assert "backup ok" in output and "primary ok" in output
    assert calls == [("deepseek", 1), ("backup", 1), ("deepseek", 2)]


def test_parallel_gateway_sessions_do_not_mix_transport_keys(tmp_path):
    cfg = _non_router_config(
        deepseek={"keys": ["env:DEEPSEEK_KEY_2"], "key_strategy": "round_robin"},
    )
    seen: list[tuple[int, Optional[str], Optional[str]]] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        class Slow(ModelTransport):
            def __init__(self, p):
                super().__init__(p)
                self.api_key = api_key
                self.initial_key = api_key

            async def call(self, config):
                await asyncio.sleep(0)
                seen.append((id(self), self.initial_key, self.api_key))
                return ModelResponse(
                    content=f"key:{self.api_key}",
                    usage_present=True,
                    tokens_in=1,
                    tokens_out=1,
                )

            async def close(self):
                return None

        return Slow(profile)

    ctx, _, _ = _ctx(
        tmp_path,
        cfg,
        env={"DEEPSEEK_API_KEY": KEY1, "DEEPSEEK_KEY_2": KEY2},
        factory=factory,
    )
    target = commands.resolve_turn_target(ctx, cfg)
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=cfg,
    )

    async def scenario():
        return await asyncio.gather(
            run_turn("telegram:dm:1", "а"),
            run_turn("telegram:dm:2", "б"),
        )

    first, second = asyncio.run(scenario())
    assert first.final_response.startswith("key:")
    assert second.final_response.startswith("key:")
    assert len({row[0] for row in seen}) == 2, "у сессий свои транспорты"
    assert all(initial == current for _, initial, current in seen)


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


def test_routed_transport_begin_turn_resets_candidates_recursively(tmp_path):
    cfg = _config()
    starts: list[str] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        class Candidate(ModelTransport):
            def __init__(self, p):
                super().__init__(p)
                self.api_key = api_key
                self.begin_calls = 0

            def begin_turn(self):
                self.begin_calls += 1
                starts.append(self.profile.name)

            async def call(self, config):
                return ModelResponse(
                    content="ok", usage_present=True, tokens_in=1, tokens_out=1
                )

            async def close(self):
                return None

        return Candidate(profile)

    ctx, _, _ = _ctx(tmp_path, cfg, factory=factory)
    target = commands.resolve_turn_target(ctx, cfg)
    routed = target.transport
    assert routed.handles_retries is True
    asyncio.run(routed.call(TransportConfig(model="primary-model", messages=[])))
    routed.begin_turn()
    assert starts == ["deepseek"], "begin_turn должен дойти до кандидата роутера"
    assert routed._index == 0


def test_provider_error_classification_for_routing():
    assert classify_error(ProviderError("rate_limit", status=429)).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("transient", status=503)).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("network")).kind is ErrorKind.TRANSIENT
    assert classify_error(ProviderError("invalid", status=400)).kind is ErrorKind.INVALID_REQUEST
