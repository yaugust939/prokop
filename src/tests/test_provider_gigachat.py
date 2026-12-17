"""Тесты встроенного профиля провайдера ``gigachat`` (gigachat-proxy)."""

from __future__ import annotations

import io
from pathlib import Path

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.config import Config
from prokop.providers.registry import ProviderRegistry, resolve_provider_by_url


def test_builtin_gigachat_profile_fields():
    reg = ProviderRegistry()
    reg.discover()
    profile = reg.get("gigachat")
    assert profile is not None
    assert profile.name == "gigachat"
    assert profile.api_mode == "chat_completions"
    assert profile.base_url == "http://127.0.0.1:8787/v1"
    assert profile.models_url == "http://127.0.0.1:8787/v1/models"
    assert profile.env_vars == ["GIGACHAT_PROXY_KEY"]
    assert profile.hostname == "127.0.0.1"
    assert profile.supports_vision is True
    assert profile.supports_reasoning is True
    assert profile.supports_health_check is True
    assert profile.default_max_tokens == 4096


def test_builtin_gigachat_aliases():
    reg = ProviderRegistry()
    reg.discover()
    for alias in ("gigachat-proxy", "giga"):
        found = reg.get(alias)
        assert found is not None and found.name == "gigachat"


def test_builtin_gigachat_resolved_by_url():
    reg = ProviderRegistry()
    reg.discover()
    found = resolve_provider_by_url(reg, "http://127.0.0.1:8787/v1")
    assert found is not None and found.name == "gigachat"


def test_resolve_credentials_for_builtin_gigachat(tmp_path: Path):
    def loader(home: Path) -> Config:
        return Config.from_dict(
            {"model": {"provider": "gigachat", "model": "GigaChat-2-Max"}}
        )

    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={"GIGACHAT_PROXY_KEY": "local"},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
    )
    profile, api_key, model = commands.resolve_credentials(ctx)
    assert profile.name == "gigachat"
    assert profile.base_url == "http://127.0.0.1:8787/v1"
    assert api_key == "local"
    assert model == "GigaChat-2-Max"
