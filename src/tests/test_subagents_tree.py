"""Тесты дерева делегирования и проведения глубины (W10-2).

Проверяют: резервирование детей под общим счётчиком дерева (приёмка
``True True None`` для трёх итераций), потолки итераций/детей/стоимости/времени,
привязку бюджета ребёнка к дереву, снимок состояния, потокобезопасность,
а также движок: предпочтение ``spawn_child``, глубину в ``ChildSpec`` и отказ
при исчерпании бюджета дерева.
"""

from __future__ import annotations

import asyncio
import threading

from prokop.subagents.config import SubagentsConfig
from prokop.subagents.engine import DelegationEngine
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.tree import (
    TREE_EXHAUSTED_MESSAGE,
    DelegationTree,
    TreeBoundBudget,
    TreeLimits,
)


# --- 1. приёмка: три итерации дерева → два ребёнка --------------------------


def test_reserve_child_acceptance():
    tree = DelegationTree(iterations=3)
    assert tree.reserve_child() is not None
    assert tree.reserve_child() is not None
    assert tree.reserve_child() is None


# --- 2. лимиты ---------------------------------------------------------------


def test_limits_from_config():
    config = SubagentsConfig(
        tree_iteration_budget=10,
        tree_wall_seconds=60.0,
        tree_cost_budget=1.5,
        tree_max_children=3,
    )
    tree = DelegationTree.from_config(config)
    assert tree.limits == TreeLimits(
        iterations=10, wall_seconds=60.0, cost=1.5, max_children=3
    )
    assert tree.iteration_budget == 10
    assert tree.wall_seconds == 60.0
    assert tree.cost_budget == 1.5
    assert tree.max_children == 3


def test_limits_accept_config_and_dict():
    config = SubagentsConfig(tree_iteration_budget=4, tree_max_children=2)
    assert DelegationTree(config).limits.iterations == 4
    assert DelegationTree({"iterations": 6, "max_children": 1}).limits == TreeLimits(
        iterations=6, max_children=1
    )


def test_unbounded_tree_allows_children():
    tree = DelegationTree()
    assert tree.limits == TreeLimits()
    assert tree.exhausted is False
    for _ in range(20):
        assert tree.reserve_child() is not None
    assert tree.children_spawned == 20


def test_max_children_cap():
    tree = DelegationTree(max_children=2)
    assert tree.reserve_child() is not None
    assert tree.reserve_child() is not None
    assert tree.reserve_child() is None
    assert tree.children_spawned == 2


def test_reserve_children_is_atomic():
    tree = DelegationTree(iterations=5)
    assert tree.reserve_children(3) is True
    assert tree.children_spawned == 3
    assert tree.reserve_children(2) is False  # 3 + 2 >= 5
    assert tree.children_spawned == 3
    assert tree.reserve_children(1) is True
    assert tree.children_spawned == 4


# --- 3. привязанный бюджет ребёнка -----------------------------------------


def test_child_budget_shares_tree_counter():
    tree = DelegationTree(iterations=10)
    budget = tree.reserve_child()
    assert isinstance(budget, TreeBoundBudget)
    assert budget.limit == 9  # остаток после слота ребёнка
    assert budget.tree is tree
    assert budget.iterations_used == 0
    budget.consume_iteration()
    assert budget.iterations_used == 1
    assert tree.iterations_used == 1


def test_child_budget_respects_explicit_limit():
    tree = DelegationTree(iterations=10)
    budget = tree.reserve_child(child_limit=1)
    assert budget is not None and budget.limit == 1


def test_child_budget_stops_when_tree_exhausted():
    tree = DelegationTree(iterations=2)
    budget = tree.reserve_child()
    assert budget is not None
    assert budget.can_call_model() is True
    budget.consume_iteration()  # собственный лимит выбран, есть grace
    assert budget.can_call_model() is True
    budget.consume_iteration()  # дерево исчерпано
    assert tree.exhausted is True
    assert budget.can_call_model() is False


# --- 4. стоимость и время ----------------------------------------------------


def test_charge_cost_and_exhaustion():
    tree = DelegationTree(cost=1.0)
    tree.charge(0.4)
    assert tree.cost_used == 0.4
    assert tree.exhausted is False
    tree.charge(0.6)
    assert tree.cost_used == 1.0
    assert tree.exhausted is True
    assert tree.reserve_child() is None


def test_wall_clock_uses_injected_clock():
    now = [0.0]
    tree = DelegationTree(wall_seconds=10.0, clock=lambda: now[0])
    assert tree.elapsed_seconds() == 0.0
    now[0] = 5.0
    assert tree.elapsed_seconds() == 5.0
    assert tree.exhausted is False
    now[0] = 10.0
    assert tree.exhausted is True
    assert tree.reserve_child() is None


# --- 5. снимок и потокобезопасность -----------------------------------------


def test_snapshot_shape():
    tree = DelegationTree(iterations=5, cost=2.0, max_children=3)
    tree.reserve_child()
    tree.charge(0.5)
    snapshot = tree.snapshot()
    assert snapshot["iterations_used"] == 0
    assert snapshot["iterations_limit"] == 5
    assert snapshot["children_spawned"] == 1
    assert snapshot["max_children"] == 3
    assert snapshot["cost_used"] == 0.5
    assert snapshot["cost_limit"] == 2.0
    assert snapshot["exhausted"] is False
    assert isinstance(snapshot["elapsed_seconds"], float)


def test_reservations_are_thread_safe():
    tree = DelegationTree(max_children=10)
    barrier = threading.Barrier(16)
    granted: list[bool] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        ok = tree.reserve_child() is not None
        with lock:
            granted.append(ok)

    threads = [threading.Thread(target=worker) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(1 for ok in granted if ok) == 10
    assert tree.children_spawned == 10


# --- 6. движок: spawn_child, глубина, отказ ---------------------------------


def test_engine_prefers_spawn_child_over_spawn_fn():
    seen: dict[str, list[str]] = {"child": [], "old": []}

    async def spawn_child(spec: ChildSpec) -> SubagentResult:
        seen["child"].append(spec.goal)
        return SubagentResult(goal=spec.goal, summary="ok")

    async def spawn_fn(goal: str, context: str, role: str) -> SubagentResult:
        seen["old"].append(goal)
        return SubagentResult(goal=goal, summary="old")

    async def scenario():
        engine = DelegationEngine(spawn_child=spawn_child, spawn_fn=spawn_fn)
        receipt = await engine.delegate(goal="g")
        await engine.completions.next_completion()
        return receipt

    receipt = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert seen == {"child": ["g"], "old": []}


def test_engine_passes_depth_and_role_in_child_spec():
    specs: list[ChildSpec] = []

    async def spawn_child(spec: ChildSpec) -> SubagentResult:
        specs.append(spec)
        return SubagentResult(goal=spec.goal, role=spec.role, summary="ok")

    async def scenario():
        config = SubagentsConfig(max_depth=3, orchestration_enabled=True)
        engine = DelegationEngine(spawn_child=spawn_child, config=config, depth=1)
        receipt = await engine.handle_action(
            "spawn", goal="внук", context="ctx", role="orchestrator"
        )
        await engine.completions.next_completion()
        return receipt

    receipt = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert len(specs) == 1
    spec = specs[0]
    assert spec.goal == "внук"
    assert spec.context == "ctx"
    assert spec.role == "orchestrator"
    assert spec.depth == 2  # depth родителя 1 + 1
    assert spec.tree is not None


def test_engine_refuses_when_tree_exhausted():
    async def spawn_child(spec: ChildSpec) -> SubagentResult:
        return SubagentResult(goal=spec.goal, summary="ok")

    async def scenario():
        tree = DelegationTree(iterations=3)
        engine = DelegationEngine(spawn_child=spawn_child, tree=tree)
        first = await engine.handle_action("spawn", goal="a")
        second = await engine.handle_action("spawn", goal="b")
        third = await engine.handle_action("spawn", goal="c")
        return first, second, third

    first, second, third = asyncio.run(scenario())
    assert first["ok"] is True
    assert second["ok"] is True
    assert third == {"ok": False, "error": TREE_EXHAUSTED_MESSAGE}


def test_engine_batch_refused_without_partial_spawn():
    async def spawn_child(spec: ChildSpec) -> SubagentResult:
        return SubagentResult(goal=spec.goal, summary="ok")

    async def scenario():
        tree = DelegationTree(iterations=3)
        engine = DelegationEngine(spawn_child=spawn_child, tree=tree)
        receipt = await engine.handle_action(
            "spawn",
            tasks=[{"goal": "a"}, {"goal": "b"}, {"goal": "c"}],
        )
        return engine, receipt

    engine, receipt = asyncio.run(scenario())
    assert receipt == {"ok": False, "error": TREE_EXHAUSTED_MESSAGE}
    assert engine.list() == []  # частичных регистраций не осталось


def test_engine_still_supports_legacy_spawn_fn():
    async def spawn_fn(goal: str, context: str, role: str) -> SubagentResult:
        return SubagentResult(goal=goal, context=context, role=role, summary="legacy")

    async def scenario():
        engine = DelegationEngine(spawn_fn=spawn_fn)
        receipt = await engine.handle_action("spawn", goal="g", context="c")
        result = await engine.completions.next_completion()
        return receipt, result

    receipt, result = asyncio.run(scenario())
    assert receipt["ok"] is True
    assert result.summary == "legacy"
    assert result.status == SubagentStatus.DONE.value


def test_engine_uses_child_failure_status():
    async def spawn_child(spec: ChildSpec) -> SubagentResult:
        raise RuntimeError("сбой ребёнка")

    async def scenario():
        engine = DelegationEngine(spawn_child=spawn_child)
        await engine.delegate(goal="g")
        return await engine.completions.next_completion()

    result = asyncio.run(scenario())
    assert result.status == SubagentStatus.FAILED.value
    assert result.error and "сбой ребёнка" in result.error
