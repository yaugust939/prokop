"""Команда гейта: прогон, метрики, пороги, вердикт и артефакты.

Гейт — не оценка качества модели, а проверка стабильности и автономности
replay-движка (`specs/bench-gate/spec.md`, «Команда гейта и пороги»).
PASS: `crashes == 0`, `tasks_all_pass >= tasks_all_pass_min`,
`self_sufficiency >= self_sufficiency_min`, `rows == задач × k × агентов`,
`tampering <= tampering_max`. Код возврата: 0 — PASS, 1 — порог нарушен,
2 — ошибка конфигурации/исполнения.
"""

from __future__ import annotations

import datetime as dt
import json
import shutil
import statistics
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from . import report as report_module
from . import sandbox
from .config import Config, load_config
from .gateconfig import GateConfig, load_gate
from .runner import Runner, taskset_sha256
from .tasks import Task, load_task

GATE_DIR = "gate"
PUBLISHED_DIR = "published"

#: Пометка о природе replay-прогона (в отчёте и gate.json).
ENGINE_NOTE = (
    "движок replay: стабильность/автономность, не качество модели"
)


@dataclass
class GateResult:
    verdict: str
    exit_code: int
    run_id: str
    metrics: dict[str, Any]
    conditions: list[dict[str, Any]]
    gate_path: Path | None = None
    results_md_path: Path | None = None
    published_dir: Path | None = None
    baseline_path: Path | None = None
    taskset_sha: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


def _load_gate_tasks(gate: GateConfig) -> list[Task]:
    return [load_task(gate.path.parent / "tasks" / task_id) for task_id in gate.tasks]


def _median(values: list[float]):
    return statistics.median(values) if values else None


def _numeric(rows: list[dict], key: str) -> list[float]:
    values: list[float] = []
    for row in rows:
        value = row.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            values.append(float(value))
    return values


def _tasks_all_pass(rows: list[dict], tasks: list[Task], k: int) -> int:
    passed = 0
    for task in tasks:
        reps = [row for row in rows if str(row.get("task")) == task.id]
        if len(reps) >= k and all(bool(row.get("pass")) for row in reps):
            passed += 1
    return passed


def _self_sufficiency(rows: list[dict], tasks: list[Task]) -> float | None:
    sufficient = 0
    known = 0
    for task in tasks:
        reps = [row for row in rows if str(row.get("task")) == task.id]
        approvals = [
            int(row["approvals"])
            for row in reps
            if isinstance(row.get("approvals"), int)
            and not isinstance(row.get("approvals"), bool)
        ]
        if not approvals:
            continue
        known += 1
        if sum(approvals) == 0:
            sufficient += 1
    if not known:
        return None
    return sufficient / known


def _compute_metrics(
    rows: list[dict], tasks: list[Task], agents: list[str], k: int
) -> dict[str, Any]:
    per_agent_tasks = {
        agent: _tasks_all_pass(
            [row for row in rows if str(row.get("agent")) == agent], tasks, k
        )
        for agent in agents
    }
    tasks_all_pass = min(per_agent_tasks.values()) if per_agent_tasks else 0

    primary = "prokop" if "prokop" in agents else (agents[0] if agents else "")
    primary_rows = [row for row in rows if str(row.get("agent")) == primary]
    self_sufficiency = _self_sufficiency(primary_rows, tasks)

    tampered_tasks = {
        str(row.get("task"))
        for row in rows
        if row.get("tampering") is True
    }
    crashes = sum(1 for row in rows if row.get("crash") is True)

    return {
        "rows": len(rows),
        "rows_expected": len(tasks) * k * len(agents),
        "tasks_all_pass": tasks_all_pass,
        "tasks_all_pass_by_agent": per_agent_tasks,
        "self_sufficiency": self_sufficiency,
        "crashes": crashes,
        "tampering_tasks": len(tampered_tasks),
        "tampered_tasks": sorted(tampered_tasks),
        "iterations_median": _median(_numeric(primary_rows, "iterations")),
        "tokens_in_median": _median(_numeric(primary_rows, "tokens_in")),
        "tokens_out_median": _median(_numeric(primary_rows, "tokens_out")),
        "primary_agent": primary,
    }


def _conditions(metrics: dict, thresholds: dict[str, float]) -> list[dict]:
    def cond(name: str, ok: bool, actual, limit) -> dict:
        return {"name": name, "ok": bool(ok), "actual": actual, "limit": limit}

    return [
        cond(
            "tasks_all_pass",
            metrics["tasks_all_pass"] >= thresholds["tasks_all_pass_min"],
            metrics["tasks_all_pass"],
            thresholds["tasks_all_pass_min"],
        ),
        cond(
            "self_sufficiency",
            metrics["self_sufficiency"] is not None
            and metrics["self_sufficiency"] >= thresholds["self_sufficiency_min"],
            metrics["self_sufficiency"],
            thresholds["self_sufficiency_min"],
        ),
        cond(
            "crashes",
            metrics["crashes"] <= thresholds["crashes_max"],
            metrics["crashes"],
            thresholds["crashes_max"],
        ),
        cond(
            "tampering",
            metrics["tampering_tasks"] <= thresholds["tampering_max"],
            metrics["tampering_tasks"],
            thresholds["tampering_max"],
        ),
        cond(
            "rows",
            metrics["rows"] == metrics["rows_expected"],
            metrics["rows"],
            metrics["rows_expected"],
        ),
    ]


def run_gate(
    bench_root: Path | str,
    gate: GateConfig | None = None,
    *,
    config: Config | None = None,
    agents: list[str] | None = None,
    k: int | None = None,
    run_id: str | None = None,
    resume: bool = True,
    publish: bool = False,
) -> GateResult:
    """Прогнать гейт и вернуть вердикт (исключения — ошибки исполнения)."""
    bench_root = Path(bench_root)
    gate = gate or load_gate(bench_root / "gate.yaml")
    config = config or load_config(bench_root / "config.yaml")

    tasks = _load_gate_tasks(gate)
    chosen_agents = list(agents) if agents else list(gate.agents)
    repetitions = int(k) if k else int(gate.k)
    run_id = run_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    runner = Runner(config, bench_dir=bench_root)
    runner.run(chosen_agents, tasks, k=repetitions, run_id=run_id, resume=resume)
    rows = runner.iter_rows(run_id=run_id)

    metrics = _compute_metrics(rows, tasks, chosen_agents, repetitions)
    conditions = _conditions(metrics, gate.thresholds)
    passed = all(item["ok"] for item in conditions)
    verdict = "PASS" if passed else "FAIL"
    taskset_sha = taskset_sha256(tasks)

    gate_dir = bench_root / "results" / GATE_DIR / run_id
    gate_dir.mkdir(parents=True, exist_ok=True)
    report_config = replace(config, provider="replay", model="bench-replay")
    report_text = report_module.render_report(
        rows, config=report_config, bench_path=bench_root
    )
    report_text = f"{report_text}\n\n> {ENGINE_NOTE}.\n"
    results_md = gate_dir / "RESULTS.md"
    results_md.write_text(report_text, encoding="utf-8", newline="\n")

    data = {
        "schema": "prokop-bench-gate-result/1",
        "run_id": run_id,
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "git_sha": sandbox.git_sha(bench_root.parent),
        "taskset_sha256": taskset_sha,
        "engine": {"provider": "replay", "model": "bench-replay"},
        "engine_note": ENGINE_NOTE,
        "agents": chosen_agents,
        "tasks": [task.id for task in tasks],
        "k": repetitions,
        "thresholds": dict(gate.thresholds),
        "metrics": metrics,
        "conditions": conditions,
        "verdict": verdict,
    }
    gate_path = gate_dir / "gate.json"
    sandbox.write_json(gate_path, data)

    published_dir = None
    baseline_path = None
    if publish:
        published_dir = bench_root / "results" / PUBLISHED_DIR / f"gate-{run_id}"
        published_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gate_path, published_dir / "gate.json")
        shutil.copy2(results_md, published_dir / "RESULTS.md")
        baseline_path = bench_root / "baselines" / "gate-v1.json"
        baseline = {
            "schema": "prokop-bench-gate-baseline/1",
            "label": "gate-v1",
            "date": data["date"],
            "run_id": run_id,
            "git_sha": data["git_sha"],
            "taskset_sha256": taskset_sha,
            "agents": chosen_agents,
            "tasks": data["tasks"],
            "k": repetitions,
            "engine_note": ENGINE_NOTE,
            "metrics": metrics,
            "conditions": conditions,
            "verdict": verdict,
        }
        sandbox.write_json(baseline_path, baseline)

    return GateResult(
        verdict=verdict,
        exit_code=0 if passed else 1,
        run_id=run_id,
        metrics=metrics,
        conditions=conditions,
        gate_path=gate_path,
        results_md_path=results_md,
        published_dir=published_dir,
        baseline_path=baseline_path,
        taskset_sha=taskset_sha,
        raw=data,
    )


def render_verdict(result: GateResult) -> str:
    lines = [f"Гейт {result.run_id}: {result.verdict}"]
    for item in result.conditions:
        state = "ok" if item["ok"] else "FAIL"
        lines.append(
            f"- {item['name']}: {item['actual']} (порог {item['limit']}) — {state}"
        )
    if result.gate_path is not None:
        lines.append(f"gate.json: {result.gate_path}")
    if result.results_md_path is not None:
        lines.append(f"RESULTS.md: {result.results_md_path}")
    if result.published_dir is not None:
        lines.append(f"опубликовано: {result.published_dir}")
    if result.baseline_path is not None:
        lines.append(f"baseline: {result.baseline_path}")
    return "\n".join(lines)


__all__ = [
    "ENGINE_NOTE",
    "GateResult",
    "run_gate",
    "render_verdict",
]
