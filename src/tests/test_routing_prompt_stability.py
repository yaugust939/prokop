"""Байт-стабильность системного промпта при fallback внутри хода."""

from __future__ import annotations

import asyncio

import pytest

from prokop.config import Config
from prokop.loop.system_prompt import build_system_prompt, is_stale, prompt_hash
from prokop.loop.turn import AgentTurn
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.classifier import TaskRequest
from prokop.routing.router import build_routing_session
from prokop.routing.routed_transport import RoutedTransport
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

ENV = {"DEEPSEEK_API_KEY": "dummy-key-for-tests"}


def make_registry() -> ProviderRegistry:
    reg = ProviderRegistry()
    reg.register(
        ProviderProfile(
            name="deepseek",
            api_mode="chat_completions",
            env_vars=["DEEPSEEK_API_KEY"],
        )
    )
    return reg


class ScriptedTransport:
    def __init__(self, outcomes, log, seen):
        self.outcomes = {k: list(v) for k, v in outcomes.items()}
        self.log = log
        self.seen = seen

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.log.append(config.model)
        self.seen.append(config)
        queue = self.outcomes.get(config.model) or []
        if not queue:
            return ModelResponse(content="пусто")
        outcome = queue.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class EchoTransport(ModelTransport):
    def __init__(self, content: str = "ответ"):
        super().__init__(ProviderProfile(name="fake"))
        self.content = content

    async def call(self, config: TransportConfig) -> ModelResponse:
        return ModelResponse(content=self.content)


def make_session(tmp_path, outcomes, log, seen):
    section = {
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
    }
    config = Config.from_dict({"router": section})

    def factory(profile, api_key=None, timeout=None, **kwargs):
        return ScriptedTransport(outcomes, log, seen)

    session = build_routing_session(
        config,
        make_registry(),
        ENV,
        tmp_path,
        transport_factory=factory,
        config_tz="UTC",
    )
    assert session is not None
    return session


def test_system_prompt_hash_and_bytes_stable_after_fallback(tmp_path):
    log: list[str] = []
    seen: list[TransportConfig] = []
    session = make_session(
        tmp_path,
        {
            "primary-model": [RuntimeError("429 rate limit")],
            "fallback-model": [
                ModelResponse(content="второй ответ", tokens_in=10, tokens_out=5)
            ],
        },
        log,
        seen,
    )
    decision = session.decide(TaskRequest("привет"))
    transport = RoutedTransport(decision, session=session)

    initial_state = build_system_prompt(
        identity="Тестовый агент",
        model=decision.model,
        provider=decision.provider,
        platform="cli",
    )
    bytes_before = (initial_state.content or "").encode("utf-8")
    hash_before = initial_state.hash
    content_hash_before = prompt_hash(initial_state.content or "")
    tail_before = initial_state.tail_hash

    turn = AgentTurn(
        transport=transport,
        model=decision.model,
        provider=decision.provider,
        identity="Тестовый агент",
        platform="cli",
        system_prompt=initial_state,
    )
    result = asyncio.run(turn.run("привет"))

    # Fallback состоялся внутри хода: ответ от второй модели.
    assert result.failed is False
    assert result.final_response == "второй ответ"
    assert log == ["primary-model", "fallback-model"]
    assert transport.usage_snapshot()["fallbacks"][0]["error_kind"] == "transient"

    # Решение хода и системный промпт не пересобраны.
    assert turn.model == decision.model == "primary-model"
    assert turn.provider == decision.provider == "deepseek"
    state_after = turn.system_prompt_state
    assert state_after is initial_state
    assert (state_after.content or "").encode("utf-8") == bytes_before
    assert state_after.hash == hash_before
    assert prompt_hash(state_after.content or "") == content_hash_before
    assert state_after.tail_hash == tail_before
    assert "Модель: primary-model" in (state_after.content or "")
    assert "Модель: fallback-model" not in (state_after.content or "")

    # Модель-fallback получила тот же системный промпт байт-в-байт.
    assert seen[1].model == "fallback-model"
    assert seen[1].messages[0]["content"] == state_after.content
    assert seen[1].messages[0]["content"].encode("utf-8") == bytes_before


def test_model_change_between_turns_triggers_single_rebuild(tmp_path):
    state = build_system_prompt(
        identity="Тестовый агент",
        model="primary-model",
        provider="deepseek",
        platform="cli",
    )
    assert not is_stale(state, model="primary-model", provider="deepseek", platform="cli")
    assert is_stale(state, model="fallback-model", provider="deepseek", platform="cli")

    first = AgentTurn(
        transport=EchoTransport("первый"),
        model="fallback-model",
        provider="deepseek",
        identity="Тестовый агент",
        platform="cli",
        system_prompt=state,
    )
    asyncio.run(first.run("привет"))
    rebuilt = first.system_prompt_state
    assert rebuilt is not state
    assert "Модель: fallback-model" in (rebuilt.content or "")
    hash_rebuilt = rebuilt.hash

    second = AgentTurn(
        transport=EchoTransport("второй"),
        model="fallback-model",
        provider="deepseek",
        identity="Тестовый агент",
        platform="cli",
        system_prompt=rebuilt,
    )
    asyncio.run(second.run("ещё"))
    assert second.system_prompt_state is rebuilt
    assert second.system_prompt_state.hash == hash_rebuilt
