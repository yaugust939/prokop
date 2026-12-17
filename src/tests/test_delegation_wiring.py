"""Тесты проводки делегирования в ход (W10-4).

Проверяют: ``delegate`` появляется в схемах только при ``subagents.enabled``
и стоит последним; движок приходит из ``ContextVar`` (а не из глобальной сборки
инструментов); вызов возвращает квитанцию, ребёнок исполняется ``run_child``;
``usage.subagents`` собирается из runtime; по умолчанию делегирования нет.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.config import Config
from prokop.loop.messages import Message
from prokop.providers.registry import ProviderRegistry
from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import build_child_turn
from prokop.subagents.model import ChildSpec, SubagentStatus
from prokop.subagents.runtime import USAGE_KEYS, SessionRuntime
from prokop.subagents.tool import (
    DELEGATION_TOOL_NAME,
    bind_engine,
    build_delegation_handler,
    current_engine,
    make_delegation_tool,
    reset_engine,
)
from prokop.subagents.tree import TREE_EXHAUSTED_MESSAGE
from prokop.tools.toolsets import DEFAULT_TOOLSETS, build_toolbelt
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")


def enabled_config(**subagents: Any) -> Config:
    values: dict[str, Any] = {"enabled": True, "max_depth": 2, "child_iteration_budget": 3}
    values.update(subagents)
    return Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "subagents": values,
        }
    )


class ScriptedTransport(ModelTransport):
    """Транспорт ребёнка: фиксированный ответ и счёт токенов."""

    def __init__(
        self,
        profile: ProviderProfile = PROFILE,
        *,
        content: str = "итог",
        tokens_in: int = 7,
        tokens_out: int = 3,
    ) -> None:
        super().__init__(profile)
        self.content = content
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            content=self.content, tokens_in=self.tokens_in, tokens_out=self.tokens_out
        )


def transport_factory(profile: ProviderProfile, *, api_key: Optional[str] = None):
    return ScriptedTransport(profile)


# --- 1. сборка инструментов ------------------------------------------------


def test_default_toolbelt_has_no_delegate():
    _, schemas = build_toolbelt(Config())
    names = [schema["function"]["name"] for schema in schemas]
    assert DELEGATION_TOOL_NAME not in names


def test_enabled_toolbelt_has_delegate_last():
    _, schemas = build_toolbelt(enabled_config())
    names = [schema["function"]["name"] for schema in schemas]
    assert names.count(DELEGATION_TOOL_NAME) == 1
    assert names[-1] == DELEGATION_TOOL_NAME


def test_subagents_toolset_declares_delegation_capability():
    toolset = DEFAULT_TOOLSETS["subagents"]
    assert toolset.tools == [DELEGATION_TOOL_NAME]
    assert "delegation" in toolset.capabilities


def test_disabled_toolset_wins_over_enabled_flag():
    config = Config.from_dict(
        {
            "subagents": {"enabled": True},
            "toolsets": {"disabled": ["subagents"]},
        }
    )
    _, schemas = build_toolbelt(config)
    names = [schema["function"]["name"] for schema in schemas]
    assert DELEGATION_TOOL_NAME not in names


# --- 2. ContextVar: движок вне сборки инструментов --------------------------


def test_bind_engine_roundtrip():
    assert current_engine() is None
    engine = object()
    token = bind_engine(engine)
    try:
        assert current_engine() is engine
    finally:
        reset_engine(token)
    assert current_engine() is None


def test_handler_without_engine_reports_not_connected():
    handler = build_delegation_handler()
    payload = json.loads(asyncio.run(handler(action="list")))
    assert payload["ok"] is False
    assert "не подключено" in payload["error"]


def test_handler_uses_engine_from_context():
    class FakeEngine:
        async def handle_action(self, action: str, **kwargs: Any) -> dict[str, Any]:
            return {"ok": True, "action": action, "goal": kwargs.get("goal")}

    handler = build_delegation_handler()
    token = bind_engine(FakeEngine())
    try:
        payload = json.loads(asyncio.run(handler(action="spawn", goal="g")))
    finally:
        reset_engine(token)
    assert payload == {"ok": True, "action": "spawn", "goal": "g"}


# --- 3. runtime: квитанция, ребёнок, usage ---------------------------------


def test_runtime_passes_model_reasoning_effort_to_child():
    seen: list[TransportConfig] = []

    class CapturingTransport(ScriptedTransport):
        async def call(self, config: TransportConfig) -> ModelResponse:
            seen.append(config)
            return await super().call(config)

    async def scenario():
        config = Config.from_dict(
            {
                "model": {
                    "provider": "deepseek",
                    "model": "deepseek-chat",
                    "reasoning_effort": "high",
                },
                "subagents": {
                    "enabled": True,
                    "max_depth": 2,
                    "child_iteration_budget": 3,
                },
            }
        )
        runtime = SessionRuntime(
            config,
            profile=PROFILE,
            api_key="k",
            parent_model="fake-1",
            transport_factory=lambda profile, api_key=None: CapturingTransport(profile),
        )
        token = bind_engine(runtime.engine)
        try:
            await make_delegation_tool().handler(action="spawn", goal="g")
            await runtime.wait_completion(timeout=5)
        finally:
            reset_engine(token)

    asyncio.run(scenario())
    assert seen and seen[0].reasoning_effort == "high"


def test_runtime_spawns_child_and_records_usage():
    async def scenario():
        config = enabled_config()
        runtime = SessionRuntime(
            config,
            profile=PROFILE,
            api_key="k",
            parent_model="fake-1",
            transport_factory=transport_factory,
        )
        token = bind_engine(runtime.engine)
        try:
            handler = make_delegation_tool().handler
            receipt = json.loads(await handler(action="spawn", goal="найди ошибку"))
            result = await runtime.wait_completion(timeout=5)
        finally:
            reset_engine(token)
        return receipt, result, runtime.snapshot()

    receipt, result, usage = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert receipt["subagent_ids"]
    assert result is not None
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "итог"
    assert usage["spawned"] == 1
    assert usage["api_calls"] == 1
    assert usage["tokens_in"] == 7
    assert usage["tokens_out"] == 3
    assert usage["max_depth_reached"] == 1
    assert usage["statuses"] == {SubagentStatus.DONE.value: 1}
    assert set(usage) == set(USAGE_KEYS)
    assert usage["cost"] == 0.0
    assert isinstance(usage["wall_s"], float)


def test_runtime_counts_cost_by_pricing():
    async def scenario():
        runtime = SessionRuntime(
            enabled_config(),
            profile=PROFILE,
            api_key="k",
            parent_model="fake-1",
            cost_per_1k_in=2.0,
            cost_per_1k_out=4.0,
            transport_factory=transport_factory,
        )
        token = bind_engine(runtime.engine)
        try:
            await make_delegation_tool().handler(action="spawn", goal="g")
            await runtime.wait_completion(timeout=5)
        finally:
            reset_engine(token)
        return runtime.snapshot()

    usage = asyncio.run(scenario())
    assert usage["cost"] == pytest.approx(7 * 2.0 / 1000 + 3 * 4.0 / 1000)


def test_runtime_pending_counts_completions():
    async def scenario():
        runtime = SessionRuntime(
            enabled_config(),
            profile=PROFILE,
            parent_model="m",
            transport_factory=transport_factory,
        )
        token = bind_engine(runtime.engine)
        try:
            await make_delegation_tool().handler(action="spawn", goal="g")
            await runtime.wait_children()
        finally:
            reset_engine(token)
        pending = runtime.pending()
        first = runtime.drain_nowait()
        return pending, first, runtime.pending()

    pending, first, after = asyncio.run(scenario())
    assert pending == 1
    assert len(first) == 1
    assert after == 0


# --- 4. ход: схемы, runtime, usage -----------------------------------------


@dataclass
class EchoResult:
    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 0
    tokens_out: int = 0
    tool_calls: int = 0
    wall_s: float = 0.0


class CapturingTurn:
    """Ход-заглушка: запоминает зависимости, отвечает эхом."""

    last_kwargs: Optional[dict[str, Any]] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        CapturingTurn.last_kwargs = kwargs

    async def run(self, prompt: str) -> EchoResult:
        return EchoResult(
            final_response=f"эхо: {prompt}",
            messages=[Message(role="user", content=prompt)],
        )


class EchoTransport(ModelTransport):
    def __init__(self, profile: ProviderProfile = PROFILE, **_: Any) -> None:
        super().__init__(profile)

    async def call(self, config: TransportConfig) -> ModelResponse:
        return ModelResponse(content="ok")


def make_ctx(tmp_path: Path, config: Config, *, env: Optional[dict[str, str]] = None) -> Context:
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": "k"},
        stdin=None,  # type: ignore[arg-type]
        stdout=None,  # type: ignore[arg-type]
        stderr=None,  # type: ignore[arg-type]
        config_loader=lambda _home: config,
        transport_factory=EchoTransport,
        turn_factory=CapturingTurn,
        subagents_transport_factory=transport_factory,
    )


def _turn_names(turn_kwargs: dict[str, Any]) -> list[str]:
    return [schema["function"]["name"] for schema in turn_kwargs["tool_schemas"]]


def test_run_turn_once_wires_delegate_only_when_enabled(tmp_path):
    ctx = make_ctx(tmp_path, enabled_config())
    registry = ProviderRegistry()
    registry.discover()
    profile = registry.get("deepseek")

    result = asyncio.run(
        commands.run_turn_once(ctx, profile, "k", "deepseek-chat", "привет")
    )
    names = _turn_names(CapturingTurn.last_kwargs)
    assert names[-1] == DELEGATION_TOOL_NAME
    assert result.session_runtime is not None
    assert isinstance(result.session_runtime, SessionRuntime)
    assert set(result.subagents_usage) == set(USAGE_KEYS)


def test_run_turn_once_has_no_delegate_by_default(tmp_path):
    ctx = make_ctx(tmp_path, Config.from_dict({"model": {"provider": "deepseek", "model": "deepseek-chat"}}))
    registry = ProviderRegistry()
    registry.discover()
    profile = registry.get("deepseek")

    result = asyncio.run(
        commands.run_turn_once(ctx, profile, "k", "deepseek-chat", "привет")
    )
    names = _turn_names(CapturingTurn.last_kwargs)
    assert DELEGATION_TOOL_NAME not in names
    assert getattr(result, "session_runtime", None) is None


def test_turn_result_usage_has_subagents_block(tmp_path):
    ctx = make_ctx(tmp_path, enabled_config())
    result = commands.turn(ctx, "привет")
    subagents = result.data["usage"]["subagents"]
    assert set(subagents) == set(USAGE_KEYS)
    assert subagents["spawned"] == 0
    assert result.data["delivered"] == 0


def test_turn_result_has_no_subagents_block_by_default(tmp_path):
    ctx = make_ctx(tmp_path, Config.from_dict({"model": {"provider": "deepseek", "model": "deepseek-chat"}}))
    result = commands.turn(ctx, "привет")
    assert "subagents" not in result.data["usage"]


# --- 5. флаг авторитетен (G4) ----------------------------------------------


def test_disabled_flag_wins_over_explicit_toolset():
    config = Config.from_dict({"toolsets": {"enabled": ["skills", "subagents"]}})
    _, schemas = build_toolbelt(config)
    names = [schema["function"]["name"] for schema in schemas]
    assert DELEGATION_TOOL_NAME not in names
    assert "skills_list" in names  # остальные наборы не затронуты


def test_disabled_flag_wins_over_all_alias():
    config = Config.from_dict({"toolsets": {"enabled": ["all"]}})
    _, schemas = build_toolbelt(config)
    names = [schema["function"]["name"] for schema in schemas]
    assert DELEGATION_TOOL_NAME not in names


# --- 6. бюджеты в исполнении (G4) ------------------------------------------


class ToolCallTransport(ModelTransport):
    """Транспорт, который всегда просит инструмент: ход упирается в бюджет."""

    def __init__(self, profile: ProviderProfile = PROFILE, **_: Any) -> None:
        super().__init__(profile)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            tool_calls=[{"id": f"c{self.calls}", "name": "echo", "arguments": {}}]
        )


def test_tree_cost_budget_truncates_child_and_blocks_next_spawn():
    async def scenario():
        config = Config.from_dict(
            {
                "subagents": {
                    "enabled": True,
                    "max_depth": 2,
                    "tree_cost_budget": 0.001,
                    "child_iteration_budget": 3,
                }
            }
        )
        runtime = SessionRuntime(
            config,
            profile=PROFILE,
            parent_model="m",
            cost_per_1k_in=100.0,
            cost_per_1k_out=100.0,
            transport_factory=lambda profile, api_key=None: ScriptedTransport(
                profile, tokens_in=2000, tokens_out=1000
            ),
        )
        token = bind_engine(runtime.engine)
        try:
            handler = make_delegation_tool().handler
            first = json.loads(await handler(action="spawn", goal="a"))
            result = await runtime.wait_completion(timeout=5)
            second = json.loads(await handler(action="spawn", goal="b"))
        finally:
            reset_engine(token)
        return first, result, second, runtime.snapshot(), runtime.tree.snapshot()

    first, result, second, usage, tree = asyncio.run(scenario())
    assert first["ok"] is True
    assert result is not None
    assert result.status == SubagentStatus.TRUNCATED.value
    assert second == {"ok": False, "error": TREE_EXHAUSTED_MESSAGE}
    assert tree["cost_used"] > 0
    assert tree["exhausted"] is True
    assert usage["statuses"] == {SubagentStatus.TRUNCATED.value: 1}


def test_tree_iteration_budget_exhausts_and_blocks_spawn():
    async def scenario():
        config = Config.from_dict(
            {
                "subagents": {
                    "enabled": True,
                    "max_depth": 2,
                    "tree_iteration_budget": 2,
                    "child_iteration_budget": 5,
                }
            }
        )
        runtime = SessionRuntime(
            config,
            profile=PROFILE,
            parent_model="m",
            transport_factory=ToolCallTransport,
        )
        token = bind_engine(runtime.engine)
        try:
            handler = make_delegation_tool().handler
            first = json.loads(await handler(action="spawn", goal="a"))
            result = await runtime.wait_completion(timeout=5)
            second = json.loads(await handler(action="spawn", goal="b"))
        finally:
            reset_engine(token)
        return first, result, second, runtime.tree.snapshot()

    first, result, second, tree = asyncio.run(scenario())
    assert first["ok"] is True
    assert result is not None
    assert result.status == SubagentStatus.TRUNCATED.value
    assert tree["iterations_used"] > 0
    assert tree["exhausted"] is True
    assert second == {"ok": False, "error": TREE_EXHAUSTED_MESSAGE}


def test_aclose_counts_undelivered_summaries_as_lost():
    async def scenario():
        runtime = SessionRuntime(
            enabled_config(),
            profile=PROFILE,
            parent_model="m",
            transport_factory=transport_factory,
        )
        token = bind_engine(runtime.engine)
        try:
            handler = make_delegation_tool().handler
            await handler(action="spawn", goal="a")
            await handler(action="spawn", goal="b")
            await runtime.wait_children()
            before = runtime.pending()
        finally:
            reset_engine(token)
        await runtime.aclose()
        return before, runtime.snapshot()

    before, usage = asyncio.run(scenario())
    assert before == 2
    assert usage["delivered"] == 0
    assert usage["lost"] == 2  # готовые сводки не теряются молча


# --- 7. изоляция памяти на живом ходе (G4) ---------------------------------


def test_child_of_live_turn_has_no_memory_tools(tmp_path):
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "memory": {"provider": "file"},
            "subagents": {"enabled": True, "max_depth": 2},
        }
    )
    ctx = make_ctx(tmp_path, config)
    registry = ProviderRegistry()
    registry.discover()
    profile = registry.get("deepseek")

    result = asyncio.run(
        commands.run_turn_once(ctx, profile, "k", "deepseek-chat", "привет")
    )
    runtime = result.session_runtime
    assert runtime is not None

    parent_names = [schema["function"]["name"] for schema in runtime.parent_tools]
    assert any(name.startswith("memory_") for name in parent_names)

    child = build_child_turn(
        ChildSpec(goal="g", config=config.subagents),
        profile=profile,
        parent_tools=runtime.parent_tools,
        tool_registry=runtime.parent_registry,
    )
    child_names = [schema["function"]["name"] for schema in child.tool_schemas]
    assert not any(name.startswith("memory_") for name in child_names)
    assert child.tool_registry is not None
    assert child.tool_registry.get("memory_save") is None
    assert child.tool_registry.get("memory_search") is None
