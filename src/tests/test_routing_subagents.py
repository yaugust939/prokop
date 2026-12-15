"""Тесты роутинга субагентов: маршрут subagent и приоритет явной модели."""

from __future__ import annotations

import asyncio

import pytest

from prokop.config import Config
from prokop.loop.system_prompt import build_tail_part, prompt_hash
from prokop.providers.profile import ProviderProfile
from prokop.providers.registry import ProviderRegistry
from prokop.routing.router import build_routing_session
from prokop.routing.routed_transport import RoutedTransport
from prokop.subagents.child import build_child_turn
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.model import ChildSpec, SubagentStatus
from prokop.subagents.runtime import SessionRuntime
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.transport.http_transport import ChatCompletionsTransport

ENV = {"DEEPSEEK_API_KEY": "dummy-key-for-tests"}
PARENT_PROFILE = ProviderProfile(name="fake")


class ScriptedTransport(ModelTransport):
    def __init__(self, profile=PARENT_PROFILE, *, content="ответ ребёнка"):
        super().__init__(profile)
        self.content = content
        self.calls: list[str] = []
        self.tokens_in = 10
        self.tokens_out = 5

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls.append(config.model)
        return ModelResponse(
            content=self.content,
            tokens_in=self.tokens_in,
            tokens_out=self.tokens_out,
        )


def make_registry() -> ProviderRegistry:
    registry = ProviderRegistry()
    registry.discover()
    return registry


def make_session(tmp_path, *, subagent_route=("sub-model",), extra_models=None, log=None):
    models = {
        "text-model": {
            "provider": "deepseek",
            "input_per_1k": 1.0,
            "output_per_1k": 2.0,
        },
        "sub-model": {
            "provider": "deepseek",
            "input_per_1k": 0.5,
            "output_per_1k": 1.0,
        },
    }
    models.update(extra_models or {})
    routes = {"text": ["text-model"], "subagent": list(subagent_route)}
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "parent-model"},
            "subagents": {
                "enabled": True,
                "max_depth": 2,
                "child_iteration_budget": 3,
            },
            "router": {"enabled": True, "models": models, "routes": routes},
        }
    )
    log = log if log is not None else []

    def factory(profile, api_key=None, timeout=None, **kwargs):
        transport = ScriptedTransport(profile)
        transport.calls = log  # общий журнал моделей для проверок
        return transport

    session = build_routing_session(
        config,
        make_registry(),
        ENV,
        tmp_path,
        transport_factory=factory,
        config_tz="UTC",
    )
    assert session is not None
    return config, session, log


# --- build_child_turn ------------------------------------------------------


def test_build_child_turn_without_routing_keeps_old_behaviour():
    spec = ChildSpec(goal="сделай", config=SubagentsConfig())
    turn = build_child_turn(spec, profile=PARENT_PROFILE, parent_model="parent-model")
    assert turn.model == "parent-model"
    assert turn.provider == "fake"
    from prokop.providers.resilient import ResilientTransport

    inner = turn.transport.inner if isinstance(turn.transport, ResilientTransport) else turn.transport
    assert isinstance(inner, ChatCompletionsTransport)


def test_build_child_turn_routing_uses_subagent_route(tmp_path):
    _, session, log = make_session(tmp_path)
    spec = ChildSpec(goal="сделай отчёт", config=SubagentsConfig())
    turn = build_child_turn(
        spec,
        profile=PARENT_PROFILE,
        parent_model="parent-model",
        routing=session,
    )

    assert isinstance(turn.transport, RoutedTransport)
    assert turn.model == "sub-model"
    assert turn.provider == "deepseek"
    # Хвост системного промпта — модель и провайдер решения роутера.
    tail = build_tail_part(
        model="sub-model", provider="deepseek", platform="subagent"
    )
    assert turn.system_prompt_state.tail_hash == prompt_hash(tail)
    parent_tail = build_tail_part(
        model="parent-model", provider="fake", platform="subagent"
    )
    assert turn.system_prompt_state.tail_hash != prompt_hash(parent_tail)

    result = asyncio.run(turn.run("сделай отчёт"))
    assert result.failed is False
    assert result.final_response == "ответ ребёнка"
    assert log == ["sub-model"]


def test_child_model_beats_router(tmp_path):
    _, session, _ = make_session(tmp_path)
    config = SubagentsConfig.from_dict({"child_model": "explicit-child"})
    spec = ChildSpec(goal="сделай", config=config)
    turn = build_child_turn(
        spec,
        profile=PARENT_PROFILE,
        parent_model="parent-model",
        routing=session,
    )
    assert turn.model == "explicit-child"
    assert turn.provider == "fake"
    assert not isinstance(turn.transport, RoutedTransport)
    from prokop.providers.resilient import ResilientTransport

    inner = turn.transport.inner if isinstance(turn.transport, ResilientTransport) else turn.transport
    assert isinstance(inner, ChatCompletionsTransport)


def test_verify_model_beats_router(tmp_path):
    _, session, log = make_session(tmp_path)
    spec = ChildSpec(
        goal="проверь",
        model="verify-model",
        purpose="verify",
        allow_tools=False,
        config=SubagentsConfig(),
    )
    turn = build_child_turn(
        spec,
        profile=PARENT_PROFILE,
        parent_model="parent-model",
        routing=session,
    )
    assert turn.model == "verify-model"
    assert turn.provider == "fake"
    assert not isinstance(turn.transport, RoutedTransport)
    assert log == []


# --- SessionRuntime --------------------------------------------------------


def test_runtime_routes_child_by_subagent_route(tmp_path):
    config, session, log = make_session(tmp_path)
    runtime_factory_calls: list[str] = []

    def runtime_factory(profile, api_key=None, timeout=None, **kwargs):
        runtime_factory_calls.append(profile.name)
        return ScriptedTransport(profile)

    async def scenario():
        runtime = SessionRuntime(
            config,
            profile=PARENT_PROFILE,
            api_key="",
            parent_model="parent-model",
            transport_factory=runtime_factory,
            routing=session,
        )
        receipt = await runtime.engine.delegate(goal="сделай отчёт")
        assert receipt["ok"] is True
        result = await runtime.wait_completion(timeout=5)
        await runtime.aclose()
        return result, runtime.snapshot()

    result, usage = asyncio.run(scenario())
    assert result is not None
    assert result.status == SubagentStatus.DONE.value
    assert result.model == "sub-model"
    assert result.summary == "ответ ребёнка"
    assert log == ["sub-model"]
    assert runtime_factory_calls == [], "старая фабрика runtime не используется"
    assert usage["spawned"] == 1
    assert usage["tokens_in"] == 10
    assert usage["tokens_out"] == 5


def test_runtime_child_model_beats_router(tmp_path):
    config, session, log = make_session(tmp_path, subagent_route=("sub-model",))
    config.subagents.child_model = "explicit-child"
    runtime_calls: list[str] = []

    def runtime_factory(profile, api_key=None, timeout=None, **kwargs):
        transport = ScriptedTransport(profile, content="явная модель")
        original_call = transport.call

        async def call(cfg):
            runtime_calls.append(cfg.model)
            return await original_call(cfg)

        transport.call = call  # type: ignore[method-assign]
        return transport

    async def scenario():
        runtime = SessionRuntime(
            config,
            profile=PARENT_PROFILE,
            api_key="k",
            parent_model="parent-model",
            transport_factory=runtime_factory,
            routing=session,
        )
        await runtime.engine.delegate(goal="сделай")
        result = await runtime.wait_completion(timeout=5)
        await runtime.aclose()
        return result

    result = asyncio.run(scenario())
    assert result is not None
    assert result.status == SubagentStatus.DONE.value
    assert result.model == "explicit-child"
    assert runtime_calls == ["explicit-child"]
    assert log == [], "маршрут subagent не должен использоваться при child_model"


def test_child_provider_consistent_with_decision(tmp_path):
    _, session, _ = make_session(tmp_path)
    spec = ChildSpec(goal="сделай", config=SubagentsConfig())
    turn = build_child_turn(
        spec,
        profile=PARENT_PROFILE,
        parent_model="parent-model",
        routing=session,
    )
    # Провайдер не родительский: и turn.provider, и хвост — из решения.
    expected_tail = build_tail_part(
        model="sub-model", provider="deepseek", platform="subagent"
    )
    fake_tail = build_tail_part(
        model="sub-model", provider="fake", platform="subagent"
    )
    assert turn.provider == "deepseek"
    assert turn.system_prompt_state.tail_hash == prompt_hash(expected_tail)
    assert turn.system_prompt_state.tail_hash != prompt_hash(fake_tail)


def test_child_missing_provider_raises_explicit_error():
    from prokop.routing.router import (
        ModelDecision,
        RoutingError,
    )

    class StubRouting:
        def __init__(self) -> None:
            self.registry = ProviderRegistry()  # пустой реестр

        def decide(self, request):
            return ModelDecision(
                task_kind="subagent",
                model="m",
                provider="ghost-provider",
                reason="route:subagent#0",
            )

        def build_transport(self, decision):
            raise AssertionError("транспорт не должен строиться")

    spec = ChildSpec(goal="сделай", config=SubagentsConfig())
    with pytest.raises(RoutingError) as exc:
        build_child_turn(
            spec,
            profile=PARENT_PROFILE,
            parent_model="parent-model",
            routing=StubRouting(),
        )
    assert "ghost-provider" in str(exc.value)


def test_runtime_without_routing_keeps_parent_model(tmp_path):
    config, session, log = make_session(tmp_path)
    called_models: list[str] = []

    def runtime_factory(profile, api_key=None, timeout=None, **kwargs):
        transport = ScriptedTransport(profile, content="без роутера")
        original_call = transport.call

        async def call(cfg):
            called_models.append(cfg.model)
            return await original_call(cfg)

        transport.call = call  # type: ignore[method-assign]
        return transport

    async def scenario():
        runtime = SessionRuntime(
            config,
            profile=PARENT_PROFILE,
            api_key="k",
            parent_model="parent-model",
            transport_factory=runtime_factory,
        )
        await runtime.engine.delegate(goal="сделай")
        result = await runtime.wait_completion(timeout=5)
        await runtime.aclose()
        return result

    result = asyncio.run(scenario())
    assert result is not None
    assert result.status == SubagentStatus.DONE.value
    assert result.model == "parent-model"
    assert called_models == ["parent-model"]
    assert log == []
