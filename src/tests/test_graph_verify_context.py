"""Тесты графа: блок проверки в контексте зависимого шага (W11-7).

Проверяют: ``_step_context`` добавляет к контексту зависимого шага блок
«Проверка: не пройдена» с замечаниями и предлагаемой правкой, шаг при этом
остаётся ``done``; при принятом вердикте — «Проверка: пройдена»; при ``off``
(нет вердикта) снимок узла не содержит verify-полей.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from prokop.graph import Graph
from prokop.graph import step as make_step
from prokop.graph.runner import (
    DONE,
    RUN_DONE,
    GraphRunner,
    NodeResult,
)
from prokop.subagents.model import SubagentResult


class VerifyEngine:
    """Движок-заглушка: первый шаг получает заданный вердикт."""

    def __init__(
        self,
        *,
        verified: bool | None = None,
        issues: tuple[str, ...] = ("потерян пункт",),
        correction: str = "уточнено",
        verify_mode: str = "reviewer",
    ) -> None:
        self.verified = verified
        self.issues = issues
        self.correction = correction
        self.verify_mode = verify_mode
        self.calls: list[dict[str, str]] = []
        self.queue: asyncio.Queue[SubagentResult] = asyncio.Queue()
        self._counter = 0

    async def delegate(
        self,
        *,
        goal: str | None = None,
        context: str = "",
        role: str = "leaf",
        tasks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"goal": goal or "", "context": context, "role": role})
        self._counter += 1
        subagent_id = f"sa{self._counter}"
        is_source = (goal or "") == "Собрать план"
        verify = self.verified if is_source else None
        await self.queue.put(
            SubagentResult(
                goal=goal or "",
                status="done",
                summary=f"готово: {goal}",
                subagent_id=subagent_id,
                verified=verify,
                verify_mode=self.verify_mode if verify is not None else "",
                verify_issues=list(self.issues) if verify is not None else [],
                verify_correction=(
                    self.correction if verify is not None and not verify else ""
                ),
            )
        )
        return {"ok": True, "delegation_id": subagent_id, "subagent_ids": [subagent_id]}

    async def wait_completion(
        self, timeout: float | None = None
    ) -> SubagentResult | None:
        if timeout is None:
            return await self.queue.get()
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except TimeoutError:
            return None


class VerifyRuntime:
    """Runtime-контракт раннера поверх :class:`VerifyEngine`."""

    def __init__(self, engine: VerifyEngine) -> None:
        self.engine = engine
        self.config = SimpleNamespace(
            subagents=SimpleNamespace(max_children=4)
        )
        self.tree = SimpleNamespace(exhausted=False)

    async def wait_completion(
        self, timeout: float | None = None
    ) -> SubagentResult | None:
        return await self.engine.wait_completion(timeout)


def run_graph(
    engine: VerifyEngine,
) -> tuple[Any, VerifyEngine]:
    runtime = VerifyRuntime(engine)
    graph = Graph(
        "g",
        [
            make_step("plan", "Собрать план"),
            make_step("work", "Работа", needs=("plan",), context_from=("plan",)),
        ],
    )
    runner = GraphRunner(lambda: runtime)
    result = asyncio.run(runner.run(graph))
    return result, engine


def node_of(result: Any, node_id: str) -> NodeResult:
    return next(node for node in result.nodes if node.id == node_id)


# --- 1. отказ проверки --------------------------------------------------------


def test_rejected_verification_goes_to_dependent_context():
    result, engine = run_graph(VerifyEngine(verified=False))

    assert result.status == RUN_DONE
    assert node_of(result, "plan").status == DONE
    assert node_of(result, "work").status == DONE  # шаг не падает

    context = engine.calls[1]["context"]
    assert "[plan] готово: Собрать план" in context
    assert "Проверка: не пройдена (1 замечание)" in context
    assert "- потерян пункт" in context
    assert "Предлагаемая правка: уточнено" in context

    plan = node_of(result, "plan")
    assert plan.verified is False
    assert plan.verify_mode == "reviewer"
    assert plan.verify_issues == ("потерян пункт",)


def test_accepted_verification_goes_to_dependent_context():
    result, engine = run_graph(VerifyEngine(verified=True))

    assert result.status == RUN_DONE
    assert node_of(result, "work").status == DONE
    context = engine.calls[1]["context"]
    assert "Проверка: пройдена" in context
    assert "не пройдена" not in context


def test_empty_verify_mode_draws_no_block():
    """Граф не выдумывает режим: без ``verify_mode`` блок не рисуется."""
    result, engine = run_graph(VerifyEngine(verified=False, verify_mode=""))

    assert result.status == RUN_DONE
    assert node_of(result, "work").status == DONE
    context = engine.calls[1]["context"]
    assert "[plan] готово: Собрать план" in context
    assert "Проверка" not in context
    assert node_of(result, "plan").verified is False


# --- 2. off: снимок узла как в 0.7.0 -----------------------------------------


def test_off_context_has_no_verification_block():
    result, engine = run_graph(VerifyEngine(verified=None))

    assert result.status == RUN_DONE
    context = engine.calls[1]["context"]
    assert "[plan] готово: Собрать план" in context
    assert "Проверка" not in context

    plan = node_of(result, "plan")
    assert plan.verified is None
    assert "verified" not in plan.to_dict()
    assert "verify_issues" not in plan.to_dict()


def test_node_result_roundtrip_keeps_verification():
    node = NodeResult(
        "plan",
        "step",
        DONE,
        summary="готово",
        verified=False,
        verify_mode="reviewer",
        verify_issues=("замечание",),
        verify_correction="правка",
    )
    restored = NodeResult.from_dict(node.to_dict())
    assert restored.verified is False
    assert restored.verify_mode == "reviewer"
    assert restored.verify_issues == ("замечание",)
    assert restored.verify_correction == "правка"

    legacy = NodeResult.from_dict({"id": "x", "kind": "step", "status": DONE})
    assert legacy.verified is None
    assert "verified" not in legacy.to_dict()
