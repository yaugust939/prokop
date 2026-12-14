"""Тесты доставки, учёта и runtime верификации (W11-6).

Проверяют: блок проверки в ``pump.format_completion`` (отказ с замечаниями и
предлагаемой правкой, принятие), отсутствие блока без вердикта, отдельный учёт
проверяющего в ``usage.subagents`` (``spawned``/``statuses`` не растут,
появляется ключ ``verify``), отсутствие инструментов и ``max_iterations = 1``
у проверяющего, а также что ``self``-проверка не превращает успешного ребёнка
в ``truncated`` после ``run_child``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import pytest

from prokop.config import Config
from prokop.providers.profile import ProviderProfile
from prokop.subagents.child import build_child_turn
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.pump import format_completion
from prokop.subagents.runtime import USAGE_KEYS, SessionRuntime
from prokop.subagents.tree import DelegationTree
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

PROFILE = ProviderProfile(name="fake")
REJECT = (
    '{"ok": false, "issues": ["потерян пункт", "неверная цифра"], '
    '"corrected": "уточнённая сводка"}'
)


def subagent_config(**overrides: Any) -> Config:
    values: dict[str, Any] = {
        "enabled": True,
        "max_depth": 2,
        "child_iteration_budget": 3,
    }
    values.update(overrides)
    return Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "subagents": values,
        }
    )


class QueueTransport(ModelTransport):
    """Транспорт ребёнка: берёт следующий ответ из общей очереди."""

    def __init__(
        self, profile: ProviderProfile, responses: list[ModelResponse]
    ) -> None:
        super().__init__(profile)
        self.responses = responses
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return self.responses.pop(0)


def queue_factory(responses: list[ModelResponse]):
    def factory(profile: ProviderProfile, *, api_key: Optional[str] = None):
        return QueueTransport(profile, responses)

    return factory


# --- 1. блок проверки в доставке ---------------------------------------------


def test_pump_reject_block_has_issues_and_correction():
    result = SubagentResult(
        goal="найди ошибку",
        status=SubagentStatus.DONE.value,
        summary="исходная сводка",
        subagent_id="ab12",
        verified=False,
        verify_mode="reviewer",
        verify_issues=["потерян пункт", "неверная цифра"],
        verify_correction="уточнённая сводка",
    )
    text = format_completion(result)
    assert text.startswith("Субагент ab12 завершён (done): найди ошибку")
    assert "исходная сводка" in text
    assert "Проверка: не пройдена (2 замечания)" in text
    assert "- потерян пункт" in text
    assert "- неверная цифра" in text
    assert "Предлагаемая правка: уточнённая сводка" in text
    assert result.status == SubagentStatus.DONE.value  # отказ не меняет статус


def test_pump_accept_block():
    result = SubagentResult(
        goal="g",
        summary="сводка",
        subagent_id="s1",
        verified=True,
        verify_mode="self",
    )
    text = format_completion(result)
    assert "Проверка: пройдена" in text
    assert "не пройдена" not in text


def test_pump_without_verdict_has_no_block():
    result = SubagentResult(
        goal="g", summary="сводка", subagent_id="s1", verify_mode="reviewer"
    )
    assert format_completion(result) == "Субагент s1 завершён (done): g\nсводка"


# --- 2. проверяющему не нужны инструменты ------------------------------------


class EchoRegistry:
    pass


def _echo_schema() -> dict[str, Any]:
    return {"type": "function", "function": {"name": "echo", "parameters": {}}}


def test_verifier_turn_has_no_tools_and_one_iteration():
    from prokop.tools.registry import Tool, ToolRegistry

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="echo",
            toolset="core",
            schema={"description": "", "parameters": {}},
            handler=lambda **_: "{}",
        )
    )
    config = subagent_config()
    spec = ChildSpec(
        goal="проверь сводку",
        purpose="verify",
        allow_tools=False,
        config=config.subagents,
    )
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        transport=QueueTransport(PROFILE, [ModelResponse(content='{"ok": true}')]),
        parent_tools=[_echo_schema()],
        tool_registry=registry,
    )
    assert turn.tool_schemas == []
    assert turn.max_iterations == 1
    assert turn.tool_registry is not None
    assert turn.tool_registry.get("echo") is None


def test_work_child_still_gets_tools_and_budget():
    from prokop.tools.registry import Tool, ToolRegistry

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="echo",
            toolset="core",
            schema={"description": "", "parameters": {}},
            handler=lambda **_: "{}",
        )
    )
    spec = ChildSpec(goal="работа", config=subagent_config().subagents)
    turn = build_child_turn(
        spec,
        profile=PROFILE,
        transport=QueueTransport(PROFILE, [ModelResponse(content="итог")]),
        parent_tools=[_echo_schema()],
        tool_registry=registry,
    )
    assert [schema["function"]["name"] for schema in turn.tool_schemas] == ["echo"]
    assert turn.max_iterations == 3


# --- 3. runtime: отдельный учёт проверяющего ---------------------------------


def test_runtime_counts_verifier_separately():
    responses = [
        ModelResponse(content="исходная сводка работы", tokens_in=10, tokens_out=4),
        ModelResponse(content=REJECT, tokens_in=5, tokens_out=2),
    ]

    async def scenario():
        runtime = SessionRuntime(
            subagent_config(verify="reviewer", verify_model="prov/checker"),
            profile=PROFILE,
            parent_model="m",
            cost_per_1k_in=1.0,
            cost_per_1k_out=2.0,
            transport_factory=queue_factory(responses),
        )
        receipt = await runtime.engine.delegate(goal="задача")
        result = await runtime.wait_completion(timeout=5)
        return receipt, result, runtime.snapshot()

    receipt, result, usage = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert result is not None
    assert result.verified is False
    assert result.verify_mode == "reviewer"
    assert result.summary == "исходная сводка работы"

    # Рабочий ребёнок — как раньше: проверяющий в spawned/statuses не входит.
    assert usage["spawned"] == 1
    assert usage["api_calls"] == 1
    assert usage["tokens_in"] == 10
    assert usage["tokens_out"] == 4
    assert usage["statuses"] == {SubagentStatus.DONE.value: 1}
    assert usage["max_depth_reached"] == 1
    assert usage["cost"] == pytest.approx(10 * 1.0 / 1000 + 4 * 2.0 / 1000)

    verify = usage["verify"]
    assert set(verify) == {
        "mode",
        "spawned",
        "api_calls",
        "tokens_in",
        "tokens_out",
        "cost",
        "ok",
        "rejected",
        "skipped",
        "skipped_reasons",
    }
    assert verify["mode"] == "reviewer"
    assert verify["spawned"] == 1
    assert verify["api_calls"] == 1
    assert verify["tokens_in"] == 5
    assert verify["tokens_out"] == 2
    assert verify["cost"] == pytest.approx(5 * 1.0 / 1000 + 2 * 2.0 / 1000)
    assert verify["ok"] == 0
    assert verify["rejected"] == 1
    assert verify["skipped"] == 0
    assert verify["skipped_reasons"] == {}
    assert set(usage) == set(USAGE_KEYS) | {"verify"}


def test_runtime_self_counts_verdict_and_keeps_usage_flat():
    responses = [
        ModelResponse(content="исходная сводка работы", tokens_in=10, tokens_out=4),
        ModelResponse(content='{"ok": true}', tokens_in=1, tokens_out=1),
    ]

    async def scenario():
        runtime = SessionRuntime(
            subagent_config(verify="self"),
            profile=PROFILE,
            parent_model="m",
            transport_factory=queue_factory(responses),
        )
        await runtime.engine.delegate(goal="задача")
        result = await runtime.wait_completion(timeout=5)
        return result, runtime.snapshot()

    result, usage = asyncio.run(scenario())
    assert result.verified is True
    assert result.verify_mode == "self"
    assert usage["spawned"] == 1
    assert usage["api_calls"] == 2  # оба хода ребёнка
    assert usage["tokens_in"] == 11
    verify = usage["verify"]
    assert verify["mode"] == "self"
    assert verify["spawned"] == 0
    assert verify["api_calls"] == 0
    assert verify["ok"] == 1
    assert verify["rejected"] == 0


def test_self_check_does_not_turn_child_truncated():
    """Бюджет дерева исчерпан после самопроверки — статус остаётся ``done``."""

    async def scenario():
        tree = DelegationTree(cost=0.015)
        responses = [
            ModelResponse(content="исходная сводка работы", tokens_in=10),
            ModelResponse(content='{"ok": true}', tokens_in=10),
        ]
        runtime = SessionRuntime(
            subagent_config(verify="self"),
            profile=PROFILE,
            parent_model="m",
            cost_per_1k_in=1.0,
            cost_per_1k_out=0.0,
            tree=tree,
            transport_factory=queue_factory(responses),
        )
        await runtime.engine.delegate(goal="задача")
        result = await runtime.wait_completion(timeout=5)
        return result, tree, runtime.snapshot()

    result, tree, usage = asyncio.run(scenario())
    assert result.verified is True
    assert tree.exhausted is True  # стоимость проверки исчерпала дерево
    assert result.status == SubagentStatus.DONE.value  # но статус не сброшен
    assert usage["statuses"] == {SubagentStatus.DONE.value: 1}


def test_runtime_skip_reason_reaches_snapshot_and_log(caplog):
    """Пропуск предфильтра в reviewer: причина в usage.verify и в журнале."""
    responses = [ModelResponse(content="ok", tokens_in=1, tokens_out=1)]

    async def scenario():
        runtime = SessionRuntime(
            subagent_config(verify="reviewer"),
            profile=PROFILE,
            parent_model="m",
            transport_factory=queue_factory(responses),
        )
        await runtime.engine.delegate(goal="задача")
        result = await runtime.wait_completion(timeout=5)
        return result, runtime.snapshot()

    with caplog.at_level(logging.INFO, logger="prokop.subagents.verify"):
        result, usage = asyncio.run(scenario())

    assert result.verified is None
    verify = usage["verify"]
    assert verify["spawned"] == 0
    assert verify["skipped"] == 1
    assert any("короче порога" in reason for reason in verify["skipped_reasons"])
    assert "верификация пропущена (reviewer)" in caplog.text
    assert "короче порога" in caplog.text

