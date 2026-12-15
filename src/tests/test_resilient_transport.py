"""Тесты ResilientTransport и фабрики: ретраи, ключи, фолбэк, здоровье."""

from __future__ import annotations

import asyncio
import json

import pytest

from prokop.config import Config
from prokop.providers.config import FallbackConfig, FallbackTarget, RetryConfig
from prokop.providers.errors import ProviderError, key_id_of
from prokop.providers.factory import build_provider_transport
from prokop.providers.health import HealthState
from prokop.providers.keypool import KeyPool
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.providers.resilient import ProviderTarget, ResilientTransport, backoff_delay
from prokop.transport.base import ModelResponse, TransportConfig

KEY1 = "sk-resilient-key-one-123456"
KEY2 = "sk-resilient-key-two-987654321"


class ScriptedTransport:
    """Фейковый транспорт: очередь исходов, логирует запросы и api_key."""

    def __init__(self, profile, outcomes=None, *, name="transport"):
        self.profile = profile
        self.outcomes = list(outcomes or [])
        self.name = name
        self.requests: list[TransportConfig] = []
        self.api_keys: list[str | None] = []
        self.api_key = None
        self.closed = False

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.requests.append(config)
        self.api_keys.append(self.api_key)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
        else:
            outcome = ModelResponse(content="ok")
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    async def close(self) -> None:
        self.closed = True


def _profile(name: str) -> ProviderProfile:
    return ProviderProfile(
        name=name,
        api_mode="chat_completions",
        env_vars=[],
        base_url=f"https://{name}.example.invalid/v1",
    )


def _err(category: str, *, status=None, retry_after=None, provider="primary", key_id=None):
    return ProviderError(
        category,
        status=status,
        retry_after=retry_after,
        provider=provider,
        key_id=key_id,
        message=f"{category} error",
    )


def _cfg(model="primary-model") -> TransportConfig:
    return TransportConfig(
        model=model,
        messages=[
            {"role": "system", "content": "стабильный системный промпт"},
            {"role": "user", "content": "привет"},
        ],
        tools=[{"type": "function", "function": {"name": "echo"}}],
        max_tokens=64,
    )


def _sleep_recorder():
    delays: list[float] = []

    def sleep(delay: float) -> None:
        delays.append(delay)

    return delays, sleep


def _run(coro):
    return asyncio.run(coro)


# --- ретраи ----------------------------------------------------------------


def test_503_retries_exactly_max_attempts_then_raises():
    primary = ScriptedTransport(_profile("primary"), [_err("transient", status=503)] * 5)
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=3, base_s=1.0, cap_s=2.0),
        sleep_fn=sleep,
    )
    with pytest.raises(ProviderError) as excinfo:
        _run(transport.call(_cfg()))
    assert excinfo.value.category == "transient"
    assert excinfo.value.status == 503
    assert len(primary.requests) == 3
    assert transport.retries == 2
    assert transport.provider_switches == 0
    assert len(delays) == 2
    assert 0.0 <= delays[0] <= 1.0
    assert 0.0 <= delays[1] <= 2.0


def test_max_attempts_one_makes_single_call():
    primary = ScriptedTransport(_profile("primary"), [_err("transient", status=500)])
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=1),
        sleep_fn=lambda delay: None,
    )
    with pytest.raises(ProviderError):
        _run(transport.call(_cfg()))
    assert len(primary.requests) == 1
    assert transport.retries == 0


def test_backoff_delay_is_full_jitter():
    delays = [backoff_delay(0, base_s=1.0, cap_s=2.0) for _ in range(50)]
    assert all(0.0 <= delay <= 1.0 for delay in delays)
    assert all(0.0 <= delay <= 4.0 for delay in [backoff_delay(2, 1.0, 4.0)])
    assert max(delays) > 0.0


# --- фолбэк и залипание ----------------------------------------------------


def test_500_primary_falls_back_and_sticks_within_turn():
    primary = ScriptedTransport(
        _profile("primary"), [_err("transient", status=500)] * 3 + [ModelResponse(content="primary ok")]
    )
    backup = ScriptedTransport(
        _profile("backup"),
        [
            ModelResponse(content="backup ok", model="backup-model", provider="backup", usage_present=True),
            ModelResponse(content="backup ok", model="backup-model", provider="backup", usage_present=True),
        ],
    )
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=3, base_s=0.001, cap_s=0.002),
        fallback=FallbackConfig(
            chain=(FallbackTarget("backup", "backup-model"),),
            cooldown_s=60,
            max_cooldown_s=600,
            max_wait_s=120,
        ),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=sleep,
    )

    cfg = _cfg()
    response = _run(transport.call(cfg))
    assert response.content == "backup ok"
    assert response.model == "backup-model"
    assert response.provider == "backup"
    assert response.usage_present is True
    assert len(primary.requests) == 3, "primary исчерпал max_attempts=3"
    assert len(backup.requests) == 1
    assert transport.retries == 2
    assert transport.provider_switches == 1
    assert transport.current_provider == "backup"

    # Промпт/сообщения/инструменты те же байты; изменено только имя модели цели.
    primary_req = primary.requests[0]
    backup_req = backup.requests[0]
    assert backup_req.messages == primary_req.messages
    assert json.dumps(backup_req.messages, ensure_ascii=False, sort_keys=True) == json.dumps(
        primary_req.messages, ensure_ascii=False, sort_keys=True
    )
    assert backup_req.tools == primary_req.tools
    assert backup_req.max_tokens == primary_req.max_tokens
    assert backup_req.model == "backup-model"

    # Второй вызов в том же ходе залипает на backup.
    second = _run(transport.call(cfg))
    assert second.content == "backup ok"
    assert len(primary.requests) == 3, "primary больше не вызывается в этом ходе"
    assert len(backup.requests) == 2
    assert transport.provider_switches == 1

    # Новый экземпляр транспорта (новый ход) снова начинает с primary.
    primary_new = ScriptedTransport(
        _profile("primary"), [ModelResponse(content="primary new ok")]
    )
    backup_new = ScriptedTransport(_profile("backup"), [ModelResponse(content="backup new")])
    new_transport = ResilientTransport(
        primary_new,
        provider="primary",
        model="primary-model",
        policy=RetryConfig(max_attempts=1),
        fallback=FallbackConfig(chain=(FallbackTarget("backup", "backup-model"),)),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup_new,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=lambda delay: None,
    )
    assert _run(new_transport.call(cfg)).content == "primary new ok"
    assert len(primary_new.requests) == 1
    assert len(backup_new.requests) == 0
    assert new_transport.provider_switches == 0


def test_same_model_backup_request_is_byte_identical():
    primary = ScriptedTransport(_profile("primary"), [_err("transient", status=500)])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="ok")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        model="same-model",
        policy=RetryConfig(max_attempts=1),
        chain=[
            ProviderTarget(
                provider="backup",
                model="same-model",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=lambda delay: None,
    )
    cfg = _cfg("same-model")
    _run(transport.call(cfg))
    assert json.dumps(
        vars(primary.requests[0]), default=lambda o: o.__dict__, sort_keys=True, ensure_ascii=False
    ) == json.dumps(
        vars(backup.requests[0]), default=lambda o: o.__dict__, sort_keys=True, ensure_ascii=False
    )


# --- категории без переключения -------------------------------------------


@pytest.mark.parametrize("category", ["invalid", "context"])
def test_invalid_and_context_do_not_retry_or_switch(category):
    primary = ScriptedTransport(_profile("primary"), [_err(category, status=400)])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="не должен")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=3),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=lambda delay: None,
    )
    with pytest.raises(ProviderError) as excinfo:
        _run(transport.call(_cfg()))
    assert excinfo.value.category == category
    assert len(primary.requests) == 1
    assert len(backup.requests) == 0
    assert transport.retries == 0
    assert transport.provider_switches == 0


def test_auth_single_key_switches_to_backup():
    pool = KeyPool("primary", {"K": KEY1}, env_vars=["K"], now_fn=lambda: 1.0)
    primary = ScriptedTransport(_profile("primary"), [_err("auth", status=401)])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="backup ok")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=3),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=lambda delay: None,
    )
    response = _run(transport.call(_cfg()))
    assert response.content == "backup ok"
    assert len(primary.requests) == 1
    assert len(backup.requests) == 1
    assert transport.provider_switches == 1
    assert pool.snapshot()[0]["state"] == "disabled"
    assert KEY1 not in repr(transport.health.snapshot())


def test_auth_without_backup_raises():
    pool = KeyPool("primary", {"K": KEY1}, env_vars=["K"], now_fn=lambda: 1.0)
    primary = ScriptedTransport(_profile("primary"), [_err("auth", status=401)])
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=3),
        sleep_fn=lambda delay: None,
    )
    with pytest.raises(ProviderError) as excinfo:
        _run(transport.call(_cfg()))
    assert excinfo.value.category == "auth"
    assert len(primary.requests) == 1
    assert transport.provider_switches == 0


# --- ключи и Retry-After ---------------------------------------------------


def test_429_on_key1_uses_key2_immediately_without_sleep():
    env = {"K1": KEY1, "K2": KEY2}
    pool = KeyPool("primary", env, env_vars=["K1", "K2"], now_fn=lambda: 100.0)
    primary = ScriptedTransport(_profile("primary"))
    primary.outcomes = [_err("rate_limit", status=429, key_id=key_id_of(KEY1)), ModelResponse(content="ok")]
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=3, retry_after_cap_s=60),
        sleep_fn=sleep,
    )
    response = _run(transport.call(_cfg()))
    assert response.content == "ok"
    assert len(primary.requests) == 2
    assert primary.api_keys == [KEY1, KEY2]
    assert delays == [], "ротация ключа без ожидания"
    assert transport.retries == 1
    assert transport.provider_switches == 0
    assert pool.snapshot()[0]["state"] == "cooldown"
    assert pool.snapshot()[0]["cooldown_until"] == 100.0 + 30.0, "кулдаун без Retry-After"


def test_retry_after_is_respected_with_injected_sleep():
    pool = KeyPool("primary", {"K": KEY1}, env_vars=["K"], now_fn=lambda: 100.0)
    primary = ScriptedTransport(_profile("primary"))
    primary.outcomes = [
        _err("rate_limit", status=429, retry_after=7.0, key_id=key_id_of(KEY1)),
        ModelResponse(content="ok after wait"),
    ]
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=3, retry_after_cap_s=60),
        sleep_fn=sleep,
    )
    response = _run(transport.call(_cfg()))
    assert response.content == "ok after wait"
    assert delays == [7.0]
    assert len(primary.requests) == 2
    assert transport.retries == 1


def test_retry_after_over_cap_does_not_wait_and_falls_back():
    pool = KeyPool("primary", {"K": KEY1}, env_vars=["K"], now_fn=lambda: 100.0)
    primary = ScriptedTransport(_profile("primary"), [_err("rate_limit", status=429, retry_after=999.0)])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="backup ok")])
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=3, retry_after_cap_s=60),
        chain=[
            ProviderTarget(
                provider="backup",
                model="backup-model",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=sleep,
    )
    response = _run(transport.call(_cfg()))
    assert response.content == "backup ok"
    assert delays == []
    assert transport.provider_switches == 1
    assert len(primary.requests) == 1


def test_max_wait_s_blocks_wait_and_error_is_raised():
    primary = ScriptedTransport(_profile("primary"), [_err("rate_limit", status=429, retry_after=7.0)])
    delays, sleep = _sleep_recorder()
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=3, retry_after_cap_s=60),
        fallback=FallbackConfig(max_wait_s=5.0, chain=()),
        sleep_fn=sleep,
    )
    with pytest.raises(ProviderError):
        _run(transport.call(_cfg()))
    assert delays == []
    assert len(primary.requests) == 1


# --- health ----------------------------------------------------------------


def test_health_file_valid_and_no_secrets(tmp_path):
    health_file = tmp_path / "state" / "health.json"
    pool = KeyPool("primary", {"K": KEY1}, env_vars=["K"], now_fn=lambda: 100.0)
    primary = ScriptedTransport(_profile("primary"), [ModelResponse(content="ok")])
    health = HealthState(path=health_file, now_fn=lambda: 100.0)
    transport = ResilientTransport(
        primary,
        provider="primary",
        keypool=pool,
        policy=RetryConfig(max_attempts=1),
        health=health,
        sleep_fn=lambda delay: None,
    )
    _run(transport.call(_cfg()))
    assert health_file.exists()
    text = health_file.read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["version"] == 1
    assert data["providers"]["primary"]["state"] == "ok"
    assert key_id_of(KEY1) in data["providers"]["primary"]["keys"]
    assert KEY1 not in text


def test_corrupt_health_file_does_not_break_call(tmp_path):
    health_file = tmp_path / "health.json"
    health_file.write_text("{битый json", encoding="utf-8")
    health = HealthState(path=health_file, now_fn=lambda: 1.0)
    assert health.providers == {}
    primary = ScriptedTransport(_profile("primary"), [ModelResponse(content="ok")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=1),
        health=health,
        sleep_fn=lambda delay: None,
    )
    assert _run(transport.call(_cfg())).content == "ok"
    data = json.loads(health_file.read_text(encoding="utf-8"))
    assert data["version"] == 1


def test_failed_primary_is_marked_in_health(tmp_path):
    health_file = tmp_path / "health.json"
    health = HealthState(path=health_file, now_fn=lambda: 100.0)
    primary = ScriptedTransport(_profile("primary"), [_err("transient", status=500)])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="backup ok")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=1),
        fallback=FallbackConfig(chain=(FallbackTarget("backup", "m"),), cooldown_s=60, max_cooldown_s=600),
        chain=[
            ProviderTarget(
                provider="backup",
                model="m",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        health=health,
        sleep_fn=lambda delay: None,
    )
    _run(transport.call(_cfg()))
    snapshot = health.snapshot()
    assert snapshot["providers"]["primary"]["state"] == "cooldown"
    assert snapshot["providers"]["primary"]["last_category"] == "transient"
    assert snapshot["providers"]["primary"]["cooldown_until"] == 160.0
    assert snapshot["providers"]["backup"]["state"] == "ok"


# --- фабрика ---------------------------------------------------------------


def _registry():
    registry = ProviderRegistry()
    registry.register(
        ProviderProfile(
            name="primary",
            api_mode="chat_completions",
            env_vars=["PRIMARY_KEY"],
            base_url="https://primary.example.invalid/v1",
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


def test_factory_builds_resilient_with_chain_and_keys():
    created: list[tuple[str, str | None]] = []
    responses = {
        "primary": [_err("transient", status=500), _err("transient", status=500)],
        "backup": [ModelResponse(content="backup via factory")],
    }

    def factory(profile, api_key=None, timeout=None, **kwargs):
        created.append((profile.name, api_key))
        return ScriptedTransport(profile, list(responses.get(profile.name, [])))

    config = Config.from_dict(
        {
            "providers": {
                "retry": {"max_attempts": 2, "base_s": 0.001, "cap_s": 0.002},
                "primary": {"keys": ["env:PRIMARY_KEY_2"]},
                "fallback": {
                    "chain": [{"provider": "backup", "model": "backup-model"}],
                },
            }
        }
    )
    env = {
        "PRIMARY_KEY": KEY1,
        "PRIMARY_KEY_2": "sk-primary-second-000001",
        "BACKUP_KEY": "sk-backup-key-000002",
    }
    delays, sleep = _sleep_recorder()
    transport = build_provider_transport(
        _registry().get("primary"),
        model="primary-model",
        api_key=KEY1,
        env=env,
        config=config,
        registry=_registry(),
        transport_factory=factory,
        sleep_fn=sleep,
        now_fn=lambda: 100.0,
    )
    assert isinstance(transport, ResilientTransport)
    assert transport.handles_retries is True
    assert transport.policy.max_attempts == 2
    assert len(transport.targets) == 2
    assert transport.targets[1].model == "backup-model"
    assert transport.health.path is None, "без явного health файл не пишется"

    response = _run(transport.call(_cfg()))
    assert response.content == "backup via factory"
    assert transport.provider_switches == 1
    assert transport.retries == 1
    assert [name for name, _ in created] == ["primary", "backup"]


def test_factory_without_new_sections_is_plain_retries():
    created = []

    def factory(profile, api_key=None, timeout=None, **kwargs):
        created.append((profile.name, api_key))
        return ScriptedTransport(profile, [_err("transient", status=503)] * 3)

    profile = ProviderProfile(
        name="primary",
        api_mode="chat_completions",
        env_vars=["PRIMARY_KEY"],
        base_url="https://primary.example.invalid/v1",
    )
    transport = build_provider_transport(
        profile,
        model="primary-model",
        api_key=KEY1,
        env={"PRIMARY_KEY": KEY1},
        config=Config.from_dict({}),
        transport_factory=factory,
        sleep_fn=lambda delay: None,
    )
    assert transport.policy.max_attempts == 3
    assert len(transport.targets) == 1
    with pytest.raises(ProviderError):
        _run(transport.call(_cfg()))
    assert len(transport.targets[0].transport.requests) == 3
    assert transport.retries == 2
    assert transport.provider_switches == 0
    assert transport.health.path is None


def test_factory_does_not_mutate_transport_factory_reference():
    original = object()

    def factory(profile, api_key=None, timeout=None, **kwargs):
        return ScriptedTransport(profile, [ModelResponse(content="ok")])

    holder = {"transport_factory": factory}
    profile = _profile("primary")
    transport = build_provider_transport(
        profile,
        model="m",
        api_key=KEY1,
        env={"PRIMARY_KEY": KEY1},
        config=Config.from_dict({}),
        transport_factory=holder["transport_factory"],
        sleep_fn=lambda delay: None,
    )
    assert holder["transport_factory"] is factory
    assert holder["transport_factory"] is not original
    assert _run(transport.call(_cfg())).content == "ok"


def test_close_closes_primary_and_backup():
    primary = ScriptedTransport(_profile("primary"), [ModelResponse(content="ok")])
    backup = ScriptedTransport(_profile("backup"), [ModelResponse(content="ok")])
    transport = ResilientTransport(
        primary,
        provider="primary",
        policy=RetryConfig(max_attempts=1),
        chain=[
            ProviderTarget(
                provider="backup",
                model="m",
                transport=backup,
                profile=_profile("backup"),
            )
        ],
        sleep_fn=lambda delay: None,
    )
    _run(transport.close())
    assert primary.closed is True
    assert backup.closed is True
