"""Тесты режима ``reviewer`` в движке делегирования (W11-5).

Проверяют: хук после статуса и до ``completions.put``, проверяющий — отдельный
``leaf``-ребёнок без инструментов на глубине проверяемого (не +1), рекурсии нет,
отказ не меняет сводку/статус, пропуск при исчерпанном бюджете дерева и
предфильтре, свёртку пакета с маркером «проверка не пройдена» и счётчики
``verify_stats``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from prokop.subagents.config import SubagentsConfig
from prokop.subagents.engine import DelegationEngine, consolidate_batch_results
from prokop.subagents.model import ChildSpec, SubagentResult, SubagentStatus
from prokop.subagents.tree import DelegationTree
from prokop.subagents.verify import (
    REVIEWER_INSTRUCTIONS,
    VERIFY_OFF,
    VERIFY_PURPOSE,
    VERIFY_REVIEWER,
)

REJECT = '{"ok": false, "issues": ["потерян пункт"], "corrected": "уточнено"}'
ACCEPT = '{"ok": true}'


def make_config(**overrides: Any) -> SubagentsConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "max_depth": 3,
        "verify": VERIFY_REVIEWER,
        "verify_model": "prov/checker",
    }
    values.update(overrides)
    return SubagentsConfig(**values)


class Spawner:
    """Подставной ``spawn_child``: работа и проверяющий по назначению спеки."""

    def __init__(
        self,
        *,
        work_summary: str = "исходная сводка работы",
        verdict: str = ACCEPT,
        work_status: str = SubagentStatus.DONE.value,
        verifier_status: str = SubagentStatus.DONE.value,
        raise_on_verify: bool = False,
        tokens: tuple[int, int] = (0, 0),
        cost: float = 0.0,
    ) -> None:
        self.work_summary = work_summary
        self.verdict = verdict
        self.work_status = work_status
        self.verifier_status = verifier_status
        self.raise_on_verify = raise_on_verify
        self.tokens = tokens
        self.cost = cost
        self.specs: list[ChildSpec] = []

    async def __call__(self, spec: ChildSpec) -> SubagentResult:
        self.specs.append(spec)
        if spec.purpose == VERIFY_PURPOSE:
            if self.raise_on_verify:
                raise RuntimeError("проверяющий упал")
            verifier = SubagentResult(
                goal=spec.goal,
                context=spec.context,
                status=self.verifier_status,
                summary=self.verdict,
                api_calls=1,
            )
            verifier.tokens_in, verifier.tokens_out = self.tokens
            verifier.cost = self.cost
            return verifier
        return SubagentResult(
            goal=spec.goal,
            context=spec.context,
            status=self.work_status,
            summary=self.work_summary,
            api_calls=1,
        )

    @property
    def work_specs(self) -> list[ChildSpec]:
        return [spec for spec in self.specs if spec.purpose != VERIFY_PURPOSE]

    @property
    def verify_specs(self) -> list[ChildSpec]:
        return [spec for spec in self.specs if spec.purpose == VERIFY_PURPOSE]


def scenario(
    engine: DelegationEngine, *, goal: str = "задача", context: str = "материал"
):
    async def run():
        receipt = await engine.delegate(goal=goal, context=context)
        result = await engine.completions.next_completion()
        return receipt, result

    return asyncio.run(run())


# --- 1. одиночный ребёнок -----------------------------------------------------


def test_reviewer_reject_keeps_summary_and_status():
    spawner = Spawner(verdict=REJECT)
    engine = DelegationEngine(spawn_child=spawner, config=make_config(), depth=1)
    receipt, result = scenario(engine)

    assert receipt["ok"] is True
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка работы"  # сводка не переписана
    assert result.verified is False
    assert result.verify_mode == VERIFY_REVIEWER
    assert result.verify_issues == ["потерян пункт"]
    assert result.verify_correction == "уточнено"

    stats = engine.verify_stats()
    assert stats["mode"] == VERIFY_REVIEWER
    assert stats["spawned"] == 1
    assert stats["rejected"] == 1
    assert stats["ok"] == 0
    assert stats["skipped"] == 0


def test_reviewer_accept_sets_verified_true():
    spawner = Spawner(verdict=ACCEPT)
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)

    assert result.verified is True
    assert result.verify_mode == VERIFY_REVIEWER
    assert result.verify_issues == []
    assert result.verify_correction == ""
    assert engine.verify_stats()["ok"] == 1


def test_reviewer_spec_shape_and_depth():
    spawner = Spawner()
    engine = DelegationEngine(spawn_child=spawner, config=make_config(), depth=1)
    scenario(engine)

    work_spec = spawner.work_specs[0]
    verify_spec = spawner.verify_specs[0]
    assert verify_spec.purpose == VERIFY_PURPOSE
    assert verify_spec.verify == VERIFY_OFF
    assert verify_spec.allow_tools is False
    assert verify_spec.role == "leaf"
    assert verify_spec.depth == work_spec.depth == 2  # не +1
    assert verify_spec.goal == REVIEWER_INSTRUCTIONS
    assert "СВОДКА:\nисходная сводка работы" in verify_spec.context
    assert verify_spec.model == "prov/checker"
    assert verify_spec.tree is engine.tree
    assert verify_spec.iteration_budget is not None


# --- 2. пропуски --------------------------------------------------------------


def test_budget_exhausted_skips_without_failure():
    verifier_calls: list[ChildSpec] = []

    async def spawn(spec: ChildSpec) -> SubagentResult:
        if spec.purpose == VERIFY_PURPOSE:
            verifier_calls.append(spec)
            return SubagentResult(goal=spec.goal, summary=ACCEPT)
        spec.iteration_budget.consume_iteration()  # съедаем бюджет дерева
        return SubagentResult(goal=spec.goal, summary="исходная сводка работы")

    async def run():
        tree = DelegationTree(iterations=2)
        engine = DelegationEngine(spawn_child=spawn, config=make_config(), tree=tree)
        await engine.delegate(goal="g")
        return engine, await engine.completions.next_completion()

    engine, result = asyncio.run(run())
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка работы"
    assert result.verified is None
    assert verifier_calls == []
    assert engine.verify_stats()["skipped"] == 1
    assert engine.verify_stats()["skipped_reasons"] == {
        "бюджет дерева исчерпан": 1
    }
    assert engine.verify_stats()["spawned"] == 0


def test_precheck_skips_short_summary():
    spawner = Spawner(work_summary="ok")
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)
    assert result.verified is None
    assert spawner.verify_specs == []
    assert engine.verify_stats()["skipped"] == 1
    assert any(
        "короче порога" in reason
        for reason in engine.verify_stats()["skipped_reasons"]
    )


def test_unparsed_verdict_is_none_not_failure():
    spawner = Spawner(verdict="всё хорошо, без JSON")
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)
    assert result.status == SubagentStatus.DONE.value
    assert result.summary == "исходная сводка работы"
    assert result.verified is None
    stats = engine.verify_stats()
    assert stats["spawned"] == 1
    assert stats["skipped"] == 1
    assert stats["skipped_reasons"] == {"вердикт не разобран": 1}


def test_verifier_spawn_error_does_not_break_delivery():
    spawner = Spawner(raise_on_verify=True)
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)
    assert result.status == SubagentStatus.DONE.value
    assert result.verified is None
    assert engine.verify_stats()["skipped"] == 1
    assert engine.verify_stats()["skipped_reasons"] == {
        "сбой проверяющего (RuntimeError)": 1
    }


def test_verifier_failed_status_gives_none():
    spawner = Spawner(verdict=ACCEPT, verifier_status=SubagentStatus.FAILED.value)
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)
    assert result.verified is None
    stats = engine.verify_stats()
    assert stats["skipped"] == 1
    assert stats["skipped_reasons"] == {"проверяющий в статусе failed": 1}


def test_legacy_spawn_fn_skips_verification():
    async def spawn_fn(goal: str, context: str, role: str) -> SubagentResult:
        return SubagentResult(goal=goal, summary="исходная сводка работы")

    async def run():
        engine = DelegationEngine(spawn_fn=spawn_fn, config=make_config())
        await engine.delegate(goal="g")
        return engine, await engine.completions.next_completion()

    engine, result = asyncio.run(run())
    assert result.verified is None
    assert engine.verify_stats()["skipped"] == 1
    assert engine.verify_stats()["skipped_reasons"] == {
        "нет колбэка spawn_child": 1
    }


def test_off_mode_never_spawns_verifier():
    spawner = Spawner()
    engine = DelegationEngine(spawn_child=spawner, config=make_config(verify="off"))
    scenario(engine)
    assert spawner.verify_specs == []
    assert engine.verify_stats()["mode"] == "off"


# --- 3. рекурсии нет ----------------------------------------------------------


def test_verifier_is_not_verified_again():
    spawner = Spawner(verdict=REJECT)
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    _receipt, result = scenario(engine)

    assert result.verified is False
    assert [spec.purpose for spec in spawner.specs] == ["work", VERIFY_PURPOSE]
    assert spawner.verify_specs[0].verify == VERIFY_OFF
    assert engine.verify_stats()["spawned"] == 1


# --- 4. счётчики --------------------------------------------------------------


def test_verify_stats_accumulate_usage():
    spawner = Spawner(tokens=(12, 7), cost=0.25)
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    scenario(engine)
    stats = engine.verify_stats()
    assert stats["api_calls"] == 1
    assert stats["tokens_in"] == 12
    assert stats["tokens_out"] == 7
    assert stats["cost"] == pytest.approx(0.25)


def test_verify_stats_snapshot_is_a_copy():
    engine = DelegationEngine(spawn_child=Spawner(), config=make_config())
    stats = engine.verify_stats()
    stats["spawned"] = 99
    assert engine.verify_stats()["spawned"] == 0


# --- 5. пакет ------------------------------------------------------------------


def test_batch_marks_rejected_child_and_combines_issues():
    async def spawn(spec: ChildSpec) -> SubagentResult:
        if spec.purpose == VERIFY_PURPOSE:
            bad = "плохая сводка" in spec.context
            return SubagentResult(
                goal=spec.goal,
                summary=REJECT if bad else ACCEPT,
                api_calls=1,
            )
        bad = "bad" in spec.context
        return SubagentResult(
            goal=spec.goal,
            context=spec.context,
            summary="плохая сводка" if bad else "хорошая сводка",
            api_calls=1,
        )

    async def run():
        engine = DelegationEngine(spawn_child=spawn, config=make_config())
        receipt = await engine.delegate(
            tasks=[
                {"goal": "a", "context": "bad"},
                {"goal": "b", "context": "good"},
            ]
        )
        result = await engine.completions.next_completion()
        return engine, receipt, result

    engine, receipt, result = asyncio.run(run())
    bad_id, good_id = receipt["subagent_ids"]
    assert result.status == SubagentStatus.DONE.value
    assert result.verified is False
    assert result.verify_mode == VERIFY_REVIEWER
    assert result.verify_issues == ["потерян пункт"]
    assert f"[{bad_id}, проверка не пройдена] плохая сводка" in result.summary
    assert f"[{good_id}] хорошая сводка" in result.summary
    assert engine.verify_stats()["ok"] == 1
    assert engine.verify_stats()["rejected"] == 1


# --- 6. свёртка пакета (единица) ---------------------------------------------


def test_consolidate_without_verdicts_preserves_old_shape():
    children = [
        SubagentResult(goal="a", summary="r:a", subagent_id="sa1"),
        SubagentResult(goal="b", summary="r:b", subagent_id="sa2"),
    ]
    result = consolidate_batch_results("dlg-1", children)
    assert result.verified is None
    assert result.verify_mode == ""
    assert result.verify_issues == []
    assert result.summary == "[sa1] r:a\n[sa2] r:b"
    assert "verified" not in result.to_dict()


def test_consolidate_combines_flags_issues_and_marker():
    children = [
        SubagentResult(
            goal="a",
            summary="r:a",
            subagent_id="sa1",
            verified=False,
            verify_mode=VERIFY_REVIEWER,
            verify_issues=["e1"],
            verify_correction="c1",
        ),
        SubagentResult(
            goal="b",
            summary="r:b",
            subagent_id="sa2",
            verified=True,
            verify_mode=VERIFY_REVIEWER,
        ),
        SubagentResult(goal="c", summary="r:c", subagent_id="sa3"),
    ]
    result = consolidate_batch_results("dlg-2", children)
    assert result.verified is False
    assert result.verify_mode == VERIFY_REVIEWER
    assert result.verify_issues == ["e1"]
    assert result.verify_correction == "c1"
    assert "[sa1, проверка не пройдена] r:a" in result.summary
    assert "[sa2] r:b" in result.summary
    assert "[sa3] r:c" in result.summary
    assert result.status == SubagentStatus.DONE.value


def test_consolidate_all_verified_true():
    children = [
        SubagentResult(goal="a", summary="r:a", subagent_id="sa1", verified=True),
        SubagentResult(goal="b", summary="r:b", subagent_id="sa2", verified=True),
    ]
    assert consolidate_batch_results("dlg-3", children).verified is True


# --- 7. журнал причин пропуска -------------------------------------------------


def test_skip_reason_is_logged_for_reviewer(caplog):
    spawner = Spawner(work_summary="ok")  # предфильтр: короче порога
    engine = DelegationEngine(spawn_child=spawner, config=make_config())
    with caplog.at_level(logging.INFO, logger="prokop.subagents.verify"):
        scenario(engine)
    assert "верификация пропущена (reviewer)" in caplog.text
    assert "короче порога" in caplog.text

