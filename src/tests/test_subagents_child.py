"""Тесты сборки и прогона дочернего хода (W10-3).

Проверяют изоляцию ребёнка (пустая история, отсутствие памяти родителя, свежий
транспорт), системный промпт из цели и контекста, тулсеты по роли
(``leaf`` без делегирования, ``orchestrator`` с ним), бюджет из среза ``child_*``
и статусы ``run_child``: ``DONE``, ``TRUNCATED``, ``FAILED``, ``STOPPED``,
обрезку сводки.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from prokop.loop.system_prompt import is_stale
from prokop.loop.turn import DEFAULT_MAX_ITERATIONS
from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import (
    CHILD_PLATFORM,
    SUMMARY_MAX_CHARS,
    TRUNCATED_SUMMARY,
    TreeBudgets,
    build_child_turn,
    run_child,
    truncate_summary,
)
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.isolation import build_child_system_prompt
from prokop.subagents.model import ChildSpec, SubagentStatus
from prokop.subagents.tool import delegation_tool_schema
from prokop.subagents.tree import DelegationTree
from prokop.tools.registry import Tool, ToolRegistry
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig
from prokop.transport.http_transport import ChatCompletionsTransport

PROFILE = ProviderProfile(name="fake")


def make_config(**overrides: Any) -> SubagentsConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "max_depth": 2,
        "orchestration_enabled": True,
        "child_iteration_budget": 2,
        "child_wall_seconds": 30.0,
        "child_cost_budget": 0.5,
    }
    values.update(overrides)
    return SubagentsConfig(**values)


class ScriptedTransport(ModelTransport):
    """Транспорт-заглушка: отдаёт заранее заданные ответы или падает."""

    def __init__(self, *responses: Any) -> None:
        super().__init__(PROFILE)
        self.responses = list(responses)
        self.calls: list[TransportConfig] = []

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls.append(config)
        if not self.responses:
            return ModelResponse(content="готово")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class AlwaysToolCallsTransport(ModelTransport):
    """Транспорт, который всегда просит инструмент: ход упирается в бюджет."""

    def __init__(self) -> None:
        super().__init__(PROFILE)
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            tool_calls=[
                {"id": f"call-{self.calls}", "name": "echo", "arguments": {}}
            ]
        )


class ParentMemory:
    """Фейковая память родителя: считает вызовы синхронизации."""

    def __init__(self) -> None:
        self.sync_calls = 0

    async def sync_turn(self, *args: Any, **kwargs: Any) -> None:
        self.sync_calls += 1


# --- 1. изоляция и свежесть --------------------------------------------------


def test_build_child_turn_is_isolated_and_fresh():
    spec = ChildSpec(goal="найди ошибку", context="модуль X", config=make_config())
    turn = build_child_turn(spec, profile=PROFILE, api_key="k", parent_model="parent/m")

    assert turn.messages == []
    assert turn.memory is None
    from prokop.providers.resilient import ResilientTransport

    inner = turn.transport.inner if isinstance(turn.transport, ResilientTransport) else turn.transport
    assert isinstance(inner, ChatCompletionsTransport)
    assert inner.api_key == "k"
    assert turn.model == "parent/m"  # модель родителя унаследована
    assert turn.provider == "fake"
    assert turn.platform == CHILD_PLATFORM

    other = build_child_turn(spec, profile=PROFILE)
    assert other.transport is not turn.transport


def test_build_child_turn_passes_reasoning_effort():
    spec = ChildSpec(goal="g", config=make_config())
    with_effort = build_child_turn(
        spec, profile=PROFILE, reasoning_effort="high"
    )
    assert with_effort.reasoning_effort == "high"
    default = build_child_turn(spec, profile=PROFILE)
    assert default.reasoning_effort is None


def test_child_system_prompt_from_goal_and_context():
    spec = ChildSpec(
        goal="найди ошибку", context="модуль X", role="leaf", config=make_config()
    )
    turn = build_child_turn(spec, profile=PROFILE, parent_model="m")
    expected = build_child_system_prompt(goal="найди ошибку", context="модуль X", role="leaf")
    assert turn.system_prompt_state.content == expected
    assert (
        is_stale(
            turn.system_prompt_state,
            model=turn.model,
            provider=turn.provider,
            platform=turn.platform,
        )
        is False
    )


def test_child_prompt_survives_prologue():
    spec = ChildSpec(goal="цель", context="контекст", config=make_config())
    turn = build_child_turn(
        spec, profile=PROFILE, transport=ScriptedTransport(ModelResponse(content="ok"))
    )
    before = turn.system_prompt_state.content
    asyncio.run(turn.run("цель"))
    assert turn.system_prompt_state.content == before


# --- 2. тулсеты по роли ------------------------------------------------------


def _parent_tools() -> list[dict[str, Any]]:
    return [
        delegation_tool_schema(),
        {
            "type": "function",
            "function": {"name": "echo", "description": "", "parameters": {}},
        },
        {
            "type": "function",
            "function": {"name": "memory_write", "description": "", "parameters": {}},
        },
    ]


def test_leaf_child_has_no_delegation_tool():
    spec = ChildSpec(goal="g", role="leaf", config=make_config())
    turn = build_child_turn(spec, profile=PROFILE, parent_tools=_parent_tools())
    names = [schema["function"]["name"] for schema in turn.tool_schemas]
    assert "delegate" not in names
    assert "memory_write" not in names  # запись в общую память заблокирована
    assert "echo" in names


def test_orchestrator_child_gets_delegation_tool():
    spec = ChildSpec(goal="g", role="orchestrator", config=make_config())
    turn = build_child_turn(spec, profile=PROFILE, parent_tools=_parent_tools())
    names = [schema["function"]["name"] for schema in turn.tool_schemas]
    assert "delegate" in names
    assert "echo" in names


def test_orchestrator_downgraded_without_orchestration():
    spec = ChildSpec(
        goal="g", role="orchestrator", config=make_config(orchestration_enabled=False)
    )
    turn = build_child_turn(spec, profile=PROFILE, parent_tools=_parent_tools())
    names = [schema["function"]["name"] for schema in turn.tool_schemas]
    assert "delegate" not in names


def test_registry_is_restricted_to_visible_tools():
    def handler(**kwargs: Any) -> str:
        return "{}"

    def make_tool(name: str) -> Tool:
        return Tool(
            name=name,
            toolset="core",
            schema={"description": "", "parameters": {}},
            handler=handler,
        )

    registry = ToolRegistry()
    registry.register(make_tool("echo"))
    registry.register(make_tool("memory_write"))

    spec = ChildSpec(goal="g", config=make_config())
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        parent_tools=[make_tool("echo").openai_schema(), make_tool("memory_write").openai_schema()],
        tool_registry=registry,
    )
    assert turn.tool_registry is not None
    assert turn.tool_registry.get("echo") is not None
    assert turn.tool_registry.get("memory_write") is None


# --- 3. модель и бюджеты -----------------------------------------------------


def test_model_priority_explicit_then_config_then_parent():
    explicit = build_child_turn(
        ChildSpec(goal="g", model="spec/m", config=make_config(child_model="cfg/m")),
        profile=PROFILE,
        parent_model="parent/m",
    )
    assert explicit.model == "spec/m"
    from_config = build_child_turn(
        ChildSpec(goal="g", config=make_config(child_model="cfg/m")),
        profile=PROFILE,
        parent_model="parent/m",
    )
    assert from_config.model == "cfg/m"
    inherited = build_child_turn(
        ChildSpec(goal="g", config=make_config()), profile=PROFILE, parent_model="parent/m"
    )
    assert inherited.model == "parent/m"
    assert ChildSpec(goal="g").effective_model() is None


def test_budgets_come_from_child_slice():
    spec = ChildSpec(goal="g", config=make_config())
    turn = build_child_turn(spec, profile=PROFILE)
    assert turn.budgets.iteration_budget == 2
    assert turn.budgets.run_budget_seconds == 30.0
    assert turn.budgets.cost_budget == 0.5
    assert turn.max_iterations == 2


def test_default_budgets_are_unbounded():
    spec = ChildSpec(goal="g", config=SubagentsConfig())
    turn = build_child_turn(spec, profile=PROFILE)
    assert turn.budgets.iteration_budget is None
    assert turn.budgets.run_budget_seconds is None
    assert turn.budgets.cost_budget is None
    assert turn.max_iterations == DEFAULT_MAX_ITERATIONS


# --- 4. статусы run_child ----------------------------------------------------


def test_run_child_done():
    spec = ChildSpec(goal="g", config=make_config())
    transport = ScriptedTransport(ModelResponse(content="итог"))
    result = asyncio.run(
        run_child(spec, profile=PROFILE, transport=transport, parent_model="m")
    )
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "итог"
    assert result.api_calls == 1
    assert result.model == "m"
    assert result.role == "leaf"
    assert len(transport.calls) == 1
    assert transport.calls[0].model == "m"


def test_run_child_truncated_when_budget_exhausted():
    spec = ChildSpec(
        goal="g",
        config=make_config(child_iteration_budget=1),
    )
    transport = AlwaysToolCallsTransport()
    result = asyncio.run(run_child(spec, profile=PROFILE, transport=transport))
    assert result.status == SubagentStatus.TRUNCATED.value
    assert result.api_calls == 1
    assert result.summary == TRUNCATED_SUMMARY


def test_run_child_failed_on_provider_error():
    spec = ChildSpec(goal="g", config=make_config())
    transport = ScriptedTransport(RuntimeError("boom"))
    result = asyncio.run(run_child(spec, profile=PROFILE, transport=transport))
    assert result.status == SubagentStatus.FAILED.value
    assert result.error and "boom" in result.error


def test_run_child_stopped_on_cancellation():
    spec = ChildSpec(goal="g", config=make_config())
    transport = ScriptedTransport(asyncio.CancelledError("стоп"))
    result = asyncio.run(run_child(spec, profile=PROFILE, transport=transport))
    assert result.status == SubagentStatus.STOPPED.value
    assert result.summary


def test_run_child_truncates_long_summary():
    spec = ChildSpec(goal="g", config=make_config())
    long_text = "а" * (SUMMARY_MAX_CHARS + 500)
    result = asyncio.run(
        run_child(
            spec,
            profile=PROFILE,
            transport=ScriptedTransport(ModelResponse(content=long_text)),
        )
    )
    assert len(result.summary) <= SUMMARY_MAX_CHARS
    assert result.summary.endswith("…")


@pytest.mark.parametrize(
    "text,limit,expected",
    [
        ("коротко", 100, "коротко"),
        ("  обрезать пробелы  ", 100, "обрезать пробелы"),
        ("абв", 2, "а…"),
        (None, 10, ""),
        ("текст", 0, "текст"),
    ],
)
def test_truncate_summary(text, limit, expected):
    assert truncate_summary(text, limit) == expected


# --- 5. память родителя не трогается ----------------------------------------


def test_parent_memory_is_not_touched():
    memory = ParentMemory()
    spec = ChildSpec(goal="g", config=make_config())
    turn = build_child_turn(spec, profile=PROFILE, parent_memory=memory)
    assert turn.memory is None

    result = asyncio.run(
        run_child(
            spec,
            profile=PROFILE,
            transport=ScriptedTransport(ModelResponse(content="ok")),
            parent_memory=memory,
        )
    )
    assert result.status == SubagentStatus.DONE.value
    assert memory.sync_calls == 0


def test_child_result_carries_subagent_id_and_role():
    spec = ChildSpec(goal="g", role="orchestrator", config=make_config())
    result = asyncio.run(
        run_child(
            spec,
            profile=PROFILE,
            transport=ScriptedTransport(ModelResponse(content="ok")),
            subagent_id="abc123",
        )
    )
    assert result.subagent_id == "abc123"
    assert result.role == "orchestrator"
    assert result.goal == "g"


# --- 6. бюджеты в исполнении (G4) -------------------------------------------


class TokenTransport(ModelTransport):
    """Транспорт с фиксированным расходом токенов (для счёта себестоимости)."""

    def __init__(self, tokens_in: int = 2000, tokens_out: int = 1000) -> None:
        super().__init__(PROFILE)
        self.tokens_in = tokens_in
        self.tokens_out = tokens_out
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(
            content="итог", tokens_in=self.tokens_in, tokens_out=self.tokens_out
        )


def test_child_cost_budget_truncates_with_pricing():
    spec = ChildSpec(
        goal="g",
        config=make_config(child_cost_budget=0.01, child_iteration_budget=None),
    )
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        transport=TokenTransport(),
        cost_per_1k_in=100.0,
        cost_per_1k_out=100.0,
    )
    assert turn.cost_per_1k_in == 100.0
    assert turn.cost_per_1k_out == 100.0

    result = asyncio.run(
        run_child(
            spec,
            profile=PROFILE,
            transport=TokenTransport(),
            cost_per_1k_in=100.0,
            cost_per_1k_out=100.0,
        )
    )
    # 2000/1000 токенов по 100 за 1k ≈ 300 единиц при потолке 0.01.
    assert result.status == SubagentStatus.TRUNCATED.value


def test_iteration_budget_is_bound_to_tree():
    tree = DelegationTree(iterations=10)
    budget = tree.reserve_child()
    assert budget is not None
    assert budget.limit == 9
    spec = ChildSpec(
        goal="g",
        config=make_config(child_iteration_budget=None),
        tree=tree,
        iteration_budget=budget,
    )
    transport = ScriptedTransport(ModelResponse(content="ok"))
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        transport=transport,
        iteration_budget=budget,
    )

    assert isinstance(turn.budgets, TreeBudgets)
    assert turn.budgets.iteration_budget == budget.limit
    asyncio.run(turn.run("g"))
    assert turn.budgets.iterations_used == 1
    assert tree.iterations_used == 1  # итерация ушла в общий счётчик дерева


# --- 7. изоляция памяти (G4) ------------------------------------------------


class ParentMemory:
    """Фейковая память родителя: чтение, запись, схемы."""

    def __init__(self) -> None:
        self.sync_calls = 0
        self.calls: list[str] = []

    async def prefetch(self, query: str) -> str:
        return "факт: Х"

    async def sync_turn(self, *args: Any, **kwargs: Any) -> None:
        self.sync_calls += 1

    def tool_schemas(self) -> list[dict[str, Any]]:
        return [
            {"type": "function", "function": {"name": "memory_save", "parameters": {}}},
            {"type": "function", "function": {"name": "memory_search", "parameters": {}}},
            {"type": "function", "function": {"name": "memory_forget", "parameters": {}}},
        ]

    async def handle_tool_call(self, name: str, args: dict[str, Any]) -> str:
        self.calls.append(name)
        return '{"ok": true}'


def test_child_memory_inherit_is_read_only():
    parent = ParentMemory()
    spec = ChildSpec(goal="g", config=make_config(child_memory="inherit"))
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        parent_memory=parent,
        parent_tools=parent.tool_schemas(),
    )
    assert turn.memory is not None
    assert asyncio.run(turn.memory.prefetch("q")) == "факт: Х"
    assert [schema["function"]["name"] for schema in turn.memory.tool_schemas()] == [
        "memory_search"
    ]
    names = [schema["function"]["name"] for schema in turn.tool_schemas]
    assert "memory_search" in names
    assert "memory_save" not in names and "memory_forget" not in names
    assert asyncio.run(turn.memory.handle_tool_call("memory_search", {})) == '{"ok": true}'
    assert asyncio.run(turn.memory.handle_tool_call("memory_save", {})) is None
    assert asyncio.run(turn.memory.sync_turn("u", "a", [])) is None
    assert parent.sync_calls == 0
    assert parent.calls == ["memory_search"]


def test_child_off_has_no_memory_even_with_parent():
    parent = ParentMemory()
    spec = ChildSpec(goal="g", config=make_config(child_memory="off"))
    turn = build_child_turn(spec, profile=PROFILE, parent_memory=parent)
    assert turn.memory is None


def test_child_gets_only_schemas_with_handler():
    def handler(**kwargs: Any) -> str:
        return "{}"

    def make_tool(name: str) -> Tool:
        return Tool(
            name=name,
            toolset="core",
            schema={"description": "", "parameters": {}},
            handler=handler,
        )

    registry = ToolRegistry()
    registry.register(make_tool("echo"))
    parent_tools = [
        make_tool("echo").openai_schema(),
        make_tool("ghost").openai_schema(),
        {"type": "function", "function": {"name": "memory_save", "parameters": {}}},
    ]
    spec = ChildSpec(goal="g", config=make_config())
    turn = build_child_turn(
        spec, profile=PROFILE, parent_tools=parent_tools, tool_registry=registry
    )
    assert [schema["function"]["name"] for schema in turn.tool_schemas] == ["echo"]
    assert turn.tool_registry is not None
    assert turn.tool_registry.get("echo") is not None
    assert turn.tool_registry.get("ghost") is None
    assert turn.tool_registry.get("memory_save") is None
