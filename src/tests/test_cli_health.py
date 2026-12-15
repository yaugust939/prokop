"""Тесты CLI T09: providers health и doctor (без сети)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any, Optional

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.providers.health import HealthState
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry

KEY = "sk-health-cli-secret-123456"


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


class SpyTransport:
    def __init__(self):
        self.health_checks = 0
        self.closed = False

    async def health_check(self) -> bool:
        self.health_checks += 1
        return True

    async def close(self) -> None:
        self.closed = True


def _ctx(
    tmp_path: Path,
    config: Config,
    *,
    env: Optional[dict[str, str]] = None,
    factory: Any = None,
) -> Context:
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: config,
        registry_factory=_registry,
        transport_factory=factory
        or (lambda *a, **kw: (_ for _ in ()).throw(AssertionError("сеть не должна вызываться"))),
    )
    return ctx


def _config(**extra: Any) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "toolsets": {"enabled": []},
    }
    data.update(extra)
    return Config.from_dict(data)


# --- providers health ------------------------------------------------------


def test_providers_health_empty_and_corrupt_code_zero(tmp_path):
    cfg = _config()
    ctx = _ctx(tmp_path, cfg, env={})
    assert main(["providers", "health", "--json"], context=ctx) == EXIT_OK
    data = json.loads(ctx.stdout.getvalue())
    assert data["providers"] == {}

    path = tmp_path / "home" / "state" / "health.json"
    path.parent.mkdir(parents=True)
    path.write_text("{битый json", encoding="utf-8")
    ctx2 = _ctx(tmp_path, cfg, env={})
    assert main(["providers", "health", "--json"], context=ctx2) == EXIT_OK
    assert json.loads(ctx2.stdout.getvalue())["providers"] == {}


def test_providers_health_shows_provider_and_key_without_secret(tmp_path):
    path = tmp_path / "home" / "state" / "health.json"
    state = HealthState(path=path, now_fn=lambda: 100.0)
    state.mark_provider_failure("deepseek", "rate_limit", cooldown_s=60.0, max_cooldown_s=600.0)
    state.mark_key_auth_failed("deepseek", "abcd1234")
    ctx = _ctx(tmp_path, _config(), env={})
    assert main(["providers", "health", "--json"], context=ctx) == EXIT_OK
    raw = ctx.stdout.getvalue()
    assert "sk-health-cli-secret" not in raw
    data = json.loads(raw)
    provider = data["providers"]["deepseek"]
    assert provider["state"] == "cooldown"
    assert provider["last_category"] == "rate_limit"
    assert provider["cooldown_until"] == 160.0
    key = provider["keys"]["abcd1234"]
    assert key["state"] == "disabled"
    assert key["last_category"] == "auth"
    for field in ("state", "cooldown_until", "failures", "last_category"):
        assert field in provider
        assert field in key

    text_ctx = _ctx(tmp_path, _config(), env={})
    assert main(["providers", "health"], context=text_ctx) == EXIT_OK
    text = text_ctx.stdout.getvalue()
    assert "deepseek" in text
    assert "abcd1234" in text
    assert KEY not in text


# --- doctor ----------------------------------------------------------------


def test_doctor_without_live_does_not_call_transport_factory(tmp_path):
    calls: list[Any] = []

    def factory(*args, **kwargs):
        calls.append((args, kwargs))
        return SpyTransport()

    ctx = _ctx(tmp_path, _config(), env={}, factory=factory)
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert calls == [], "doctor без --live не обращается к провайдеру"
    text = ctx.stdout.getvalue()
    assert "провайдеры (resilience)" in text
    assert "трасса" in text
    assert "hooks" in text


def test_doctor_missing_key_reference_fails_code_one(tmp_path):
    cfg = _config(
        providers={
            "deepseek": {"keys": ["env:DEEPSEEK_API_KEY_2"]},
        }
    )
    ctx = _ctx(tmp_path, cfg, env={"DEEPSEEK_API_KEY": KEY})
    code = main(["doctor"], context=ctx)
    assert code == 1
    output = ctx.stdout.getvalue()
    assert "DEEPSEEK_API_KEY_2" in output
    assert KEY not in output


def test_doctor_warns_fallback_ignored_with_router(tmp_path):
    cfg = _config(
        router={
            "enabled": True,
            "models": {"m": {"provider": "deepseek"}},
            "routes": {"text": ["m"]},
        },
        providers={
            "fallback": {"chain": [{"provider": "backup", "model": "m"}]},
        },
    )
    ctx = _ctx(tmp_path, cfg, env={"DEEPSEEK_API_KEY": KEY})
    # router-секция может не пройти из-за отсутствия backup в реестре маршрутов?
    # Здесь маршрут указывает только deepseek; проверяем предупреждение.
    assert main(["doctor"], context=ctx) == EXIT_OK
    assert "игнорируется" in ctx.stdout.getvalue()


def test_doctor_warns_unsupported_hooks(tmp_path):
    cfg = _config(
        hooks={"command": "echo no", "exec": ["true"], "plugins": ["x"]}
    )
    ctx = _ctx(tmp_path, cfg, env={})
    assert main(["doctor"], context=ctx) == EXIT_OK
    output = ctx.stdout.getvalue()
    for name in ("command", "exec", "plugins"):
        assert name in output
    assert "не исполняются" in output or "не поддерживаются" in output


def test_doctor_live_prints_warning_and_calls_fake_transport(tmp_path):
    calls: list[Any] = []
    transport = SpyTransport()

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        calls.append(profile.name)
        return transport

    cfg = _config()
    ctx = _ctx(tmp_path, cfg, env={"DEEPSEEK_API_KEY": KEY}, factory=factory)
    assert main(["--json", "doctor", "--live"], context=ctx) == EXIT_OK
    assert calls == ["deepseek"]
    assert transport.health_checks == 1
    assert transport.closed is True
    data = json.loads(ctx.stdout.getvalue())
    details = " ".join(check["detail"] for check in data["checks"])
    assert "токен" in details.lower() or "расходует" in details.lower()
    assert "live" in details.lower() or "проверка" in details.lower()
    assert KEY not in ctx.stdout.getvalue()


def test_doctor_reports_unknown_fallback_provider_code_one(tmp_path):
    cfg = _config(
        providers={
            "fallback": {"chain": [{"provider": "ghost", "model": "m"}]},
        }
    )
    ctx = _ctx(tmp_path, cfg, env={})
    assert main(["doctor"], context=ctx) == 1
    output = ctx.stdout.getvalue()
    assert "ghost" in output
    assert "не найдены в реестре" in output


def test_doctor_live_checks_every_chain_provider(tmp_path):
    calls: list[str] = []

    def factory(profile, api_key=None, timeout=0.0, **kwargs):
        calls.append(profile.name)
        return SpyTransport()

    cfg = _config(
        providers={
            "backup": {"keys": ["env:BACKUP_KEY"]},
            "fallback": {
                "chain": [{"provider": "backup", "model": "backup-model"}]
            },
        }
    )
    env = {"DEEPSEEK_API_KEY": KEY, "BACKUP_KEY": "sk-backup-secret-123456"}
    ctx = _ctx(tmp_path, cfg, env=env, factory=factory)
    assert main(["--json", "doctor", "--live"], context=ctx) == EXIT_OK
    assert calls == ["deepseek", "backup"]
    data = json.loads(ctx.stdout.getvalue())
    live_checks = [
        check for check in data["checks"] if "(live)" in check["check"]
    ]
    assert len(live_checks) == 2
    assert all(check["ok"] for check in live_checks)
    raw = ctx.stdout.getvalue()
    assert "sk-backup-secret-123456" not in raw
