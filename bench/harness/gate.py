"""Команда гейта: прогон, метрики, пороги, вердикт и артефакты.

Гейт — не оценка качества модели, а проверка стабильности и автономности
replay-движка (`specs/bench-gate/spec.md`, «Команда гейта и пороги»).

PASS: `crashes == 0`, `tasks_all_pass >= tasks_all_pass_min`,
`self_sufficiency >= self_sufficiency_min` (если измерима),
`tampering <= tampering_max`, полный набор ключей `(agent, task, rep)`
без пропусков и дубликатов. Код возврата: 0 — PASS, 1 — порог/регрессия,
2 — ошибка конфигурации или replay-сценария.

`--publish` обновляет baseline **только при PASS**; сверка с baseline —
отдельный шаг (`--compare-baseline`) и ничего не перезаписывает.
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
from .gateconfig import GateConfig, GateConfigError, load_gate
from .runner import Runner, harness_sha256, taskset_sha256
from .tasks import Task, load_task

GATE_DIR = "gate"
PUBLISHED_DIR = "published"
BASELINE_NAME = "gate-v1.json"

#: Код возврата replay-запуска при ошибке конфигурации/сценария.
REPLAY_CONFIG_EXIT = 2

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
    harness_sha: str = ""
    comparison: dict[str, Any] | None = None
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


def _key(row: dict) -> tuple[str, str, int]:
    try:
        rep = int(row.get("rep", 0))
    except (TypeError, ValueError):
        rep = 0
    return (str(row.get("agent")), str(row.get("task")), rep)


def _index_rows(rows: list[dict]) -> tuple[dict[tuple[str, str, int], dict], int]:
    """Индекс по ключу `(agent, task, rep)` и число дубликатов."""
    index: dict[tuple[str, str, int], dict] = {}
    duplicates = 0
    for row in rows:
        key = _key(row)
        if key in index:
            duplicates += 1
        index[key] = row
    return index, duplicates


def _expected_keys(tasks: list[Task], agents: list[str], k: int) -> set[tuple[str, str, int]]:
    return {
        (agent, task.id, rep)
        for agent in agents
        for task in tasks
        for rep in range(1, k + 1)
    }


def _tasks_all_pass(
    index: dict[tuple[str, str, int], dict],
    tasks: list[Task],
    agents: list[str],
    k: int,
) -> dict[str, int]:
    """Число задач, где все k повторов реально есть и успешны (по агенту)."""
    result: dict[str, int] = {}
    for agent in agents:
        passed = 0
        for task in tasks:
            ok = True
            for rep in range(1, k + 1):
                row = index.get((agent, task.id, rep))
                if row is None or not bool(row.get("pass")):
                    ok = False
                    break
            if ok:
                passed += 1
        result[agent] = passed
    return result


def _self_sufficiency(
    index: dict[tuple[str, str, int], dict],
    tasks: list[Task],
    agent: str,
    k: int,
) -> float | None:
    sufficient = 0
    known = 0
    for task in tasks:
        approvals: list[int] = []
        for rep in range(1, k + 1):
            row = index.get((agent, task.id, rep))
            if row is None:
                continue
            value = row.get("approvals")
            if isinstance(value, int) and not isinstance(value, bool):
                approvals.append(value)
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
    index, duplicates = _index_rows(rows)
    per_agent_tasks = _tasks_all_pass(index, tasks, agents, k)
    tasks_all_pass = min(per_agent_tasks.values()) if per_agent_tasks else 0

    primary = "prokop" if "prokop" in agents else (agents[0] if agents else "")
    primary_rows = [row for key, row in index.items() if key[0] == primary]
    self_sufficiency = _self_sufficiency(index, tasks, primary, k)

    expected = _expected_keys(tasks, agents, k)
    actual = set(index)
    missing = sorted(expected - actual)
    extra = sorted(actual - expected)

    tampered_tasks = {
        str(row.get("task")) for row in rows if row.get("tampering") is True
    }
    config_errors = [
        row
        for row in rows
        if row.get("exit_code") == REPLAY_CONFIG_EXIT and not row.get("timeout")
    ]
    crashes = sum(
        1
        for row in rows
        if row.get("crash") is True
        and row.get("exit_code") != REPLAY_CONFIG_EXIT
    )

    return {
        "rows": len(rows),
        "rows_expected": len(expected),
        "unique_rows": len(actual),
        "duplicate_rows": duplicates,
        "missing_rows": [list(item) for item in missing[:20]],
        "missing_count": len(missing),
        "unexpected_rows": [list(item) for item in extra[:20]],
        "unexpected_count": len(extra),
        "tasks_all_pass": tasks_all_pass,
        "tasks_all_pass_by_agent": per_agent_tasks,
        "self_sufficiency": self_sufficiency,
        "crashes": crashes,
        "replay_config_errors": len(config_errors),
        "tampering_tasks": len(tampered_tasks),
        "tampered_tasks": sorted(tampered_tasks),
        "iterations_median": _median(_numeric(primary_rows, "iterations")),
        "tokens_in_median": _median(_numeric(primary_rows, "tokens_in")),
        "tokens_out_median": _median(_numeric(primary_rows, "tokens_out")),
        "primary_agent": primary,
    }


def _conditions(metrics: dict, thresholds: dict[str, float]) -> list[dict]:
    def cond(
        name: str,
        ok: bool,
        actual,
        limit,
        *,
        measured: bool = True,
    ) -> dict:
        return {
            "name": name,
            "ok": bool(ok),
            "measured": bool(measured),
            "actual": actual,
            "limit": limit,
        }

    self_suff = metrics["self_sufficiency"]
    rows_ok = (
        metrics["missing_count"] == 0
        and metrics["unexpected_count"] == 0
        and metrics["duplicate_rows"] == 0
    )
    return [
        cond(
            "tasks_all_pass",
            metrics["tasks_all_pass"] >= thresholds["tasks_all_pass_min"],
            metrics["tasks_all_pass"],
            thresholds["tasks_all_pass_min"],
        ),
        cond(
            "self_sufficiency",
            self_suff is None or self_suff >= thresholds["self_sufficiency_min"],
            self_suff,
            thresholds["self_sufficiency_min"],
            measured=self_suff is not None,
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
            rows_ok,
            metrics["rows"],
            metrics["rows_expected"],
        ),
    ]


def _compare_baseline(
    metrics: dict,
    verdict: str,
    taskset_sha: str,
    baseline_path: Path,
) -> dict[str, Any]:
    """Сверка текущего прогона с baseline без его перезаписи."""
    if not baseline_path.is_file():
        return {
            "ok": True,
            "skipped": True,
            "reason": f"baseline не найден: {baseline_path}",
            "checks": [],
        }
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "ok": True,
            "skipped": True,
            "reason": f"baseline не читается: {exc}",
            "checks": [],
        }

    base_metrics = baseline.get("metrics") or {}
    pairs = [
        ("verdict", verdict, baseline.get("verdict")),
        ("tasks_all_pass", metrics["tasks_all_pass"], base_metrics.get("tasks_all_pass")),
        (
            "self_sufficiency",
            metrics["self_sufficiency"],
            base_metrics.get("self_sufficiency"),
        ),
        (
            "iterations_median",
            metrics["iterations_median"],
            base_metrics.get("iterations_median"),
        ),
        ("taskset_sha256", taskset_sha, baseline.get("taskset_sha256")),
    ]
    checks = [
        {"name": name, "ok": actual == expected, "actual": actual, "baseline": expected}
        for name, actual, expected in pairs
    ]
    return {
        "ok": all(item["ok"] for item in checks),
        "skipped": False,
        "baseline_run_id": baseline.get("run_id"),
        "checks": checks,
    }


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
    compare_baseline: Path | str | None = None,
) -> GateResult:
    """Прогнать гейт и вернуть вердикт (исключения — ошибки исполнения)."""
    bench_root = Path(bench_root)
    gate = gate or load_gate(bench_root / "gate.yaml")
    config = config or load_config(bench_root / "config.yaml")

    tasks = _load_gate_tasks(gate)
    chosen_agents = list(agents) if agents else list(gate.agents)
    if k is not None and int(k) <= 0:
        raise GateConfigError(f"k должен быть > 0, получено {k}")
    repetitions = int(k) if k is not None else int(gate.k)
    run_id = run_id or dt.datetime.now().strftime("%Y%m%d-%H%M%S")

    runner = Runner(config, bench_dir=bench_root)
    runner.run(chosen_agents, tasks, k=repetitions, run_id=run_id, resume=resume)
    rows = runner.iter_rows(run_id=run_id)

    metrics = _compute_metrics(rows, tasks, chosen_agents, repetitions)
    conditions = _conditions(metrics, gate.thresholds)
    taskset_sha = taskset_sha256(tasks)
    harness_sha = harness_sha256()

    # Ошибка replay-сценария/конфигурации — это код 2, а не «агент упал».
    if metrics["replay_config_errors"]:
        conditions.append(
            {
                "name": "replay_config",
                "ok": False,
                "measured": True,
                "actual": metrics["replay_config_errors"],
                "limit": 0,
            }
        )

    threshold_passed = all(item["ok"] for item in conditions)
    threshold_verdict = "PASS" if threshold_passed else "FAIL"

    comparison: dict[str, Any] | None = None
    comparison_ok = True
    if compare_baseline is not None:
        comparison = _compare_baseline(
            metrics, threshold_verdict, taskset_sha, Path(compare_baseline)
        )
        comparison_ok = bool(comparison.get("skipped") or comparison.get("ok"))
        if not comparison_ok:
            conditions.append(
                {
                    "name": "baseline",
                    "ok": False,
                    "measured": True,
                    "actual": "regression",
                    "limit": "равенство baseline",
                }
            )

    passed = threshold_passed and comparison_ok
    if metrics["replay_config_errors"]:
        verdict, exit_code = "ERROR", 2
    elif passed:
        verdict, exit_code = "PASS", 0
    else:
        verdict, exit_code = "FAIL", 1

    gate_dir = bench_root / "results" / GATE_DIR / run_id
    gate_dir.mkdir(parents=True, exist_ok=True)
    report_config = replace(config, provider="replay", model="bench-replay")
    report_text = report_module.render_report(
        rows, config=report_config, bench_path=bench_root
    )
    report_text = f"{report_text}\n\n> {ENGINE_NOTE}.\n"
    results_md = gate_dir / "RESULTS.md"
    results_md.write_text(report_text, encoding="utf-8", newline="\n")

    # Публикация — только для PASS; FAIL baseline не перезаписывает.
    publish_requested = bool(publish)
    published_dir: Path | None = None
    baseline_path: Path | None = None
    publish_skipped: str | None = None
    if publish_requested:
        if verdict == "PASS":
            published_dir = bench_root / "results" / PUBLISHED_DIR / f"gate-{run_id}"
            baseline_path = bench_root / "baselines" / BASELINE_NAME
        else:
            publish_skipped = f"вердикт {verdict}: baseline не обновляется"

    data = {
        "schema": "prokop-bench-gate-result/1",
        "run_id": run_id,
        "date": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "git_sha": sandbox.git_sha(bench_root.parent),
        "taskset_sha256": taskset_sha,
        "harness_sha256": harness_sha,
        "engine": {"provider": "replay", "model": "bench-replay"},
        "engine_note": ENGINE_NOTE,
        "agents": chosen_agents,
        "tasks": [task.id for task in tasks],
        "k": repetitions,
        "thresholds": dict(gate.thresholds),
        "metrics": metrics,
        "conditions": conditions,
        "verdict": verdict,
        "publish": {
            "requested": publish_requested,
            "published": published_dir is not None,
            "skipped_reason": publish_skipped,
        },
        "baseline_comparison": comparison,
    }
    gate_path = gate_dir / "gate.json"
    sandbox.write_json(gate_path, data)

    if published_dir is not None:
        published_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(gate_path, published_dir / "gate.json")
        shutil.copy2(results_md, published_dir / "RESULTS.md")
        baseline = {
            "schema": "prokop-bench-gate-baseline/1",
            "label": "gate-v1",
            "date": data["date"],
            "run_id": run_id,
            "git_sha": data["git_sha"],
            "taskset_sha256": taskset_sha,
            "harness_sha256": harness_sha,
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
        exit_code=exit_code,
        run_id=run_id,
        metrics=metrics,
        conditions=conditions,
        gate_path=gate_path,
        results_md_path=results_md,
        published_dir=published_dir,
        baseline_path=baseline_path,
        taskset_sha=taskset_sha,
        harness_sha=harness_sha,
        comparison=comparison,
        raw=data,
    )


def _condition_state(item: dict) -> str:
    if not item.get("measured", True):
        return "n/a (не измерено)"
    return "ok" if item["ok"] else "FAIL"


def render_verdict(result: GateResult) -> str:
    lines = [f"Гейт {result.run_id}: {result.verdict}"]
    for item in result.conditions:
        lines.append(
            f"- {item['name']}: {item['actual']} (порог {item['limit']}) — "
            f"{_condition_state(item)}"
        )
    if result.comparison is not None:
        if result.comparison.get("skipped"):
            lines.append(f"- baseline: {result.comparison.get('reason')}")
        else:
            state = "ok" if result.comparison.get("ok") else "регрессия"
            bad = [
                item["name"]
                for item in result.comparison.get("checks", [])
                if not item["ok"]
            ]
            tail = f"; расходятся: {', '.join(bad)}" if bad else ""
            lines.append(f"- baseline: {state}{tail}")
    if result.gate_path is not None:
        lines.append(f"gate.json: {result.gate_path}")
    if result.results_md_path is not None:
        lines.append(f"RESULTS.md: {result.results_md_path}")
    if result.published_dir is not None:
        lines.append(f"опубликовано: {result.published_dir}")
    elif result.raw.get("publish", {}).get("requested"):
        lines.append(f"публикация пропущена: {result.raw['publish'].get('skipped_reason')}")
    if result.baseline_path is not None:
        lines.append(f"baseline: {result.baseline_path}")
    return "\n".join(lines)


__all__ = [
    "ENGINE_NOTE",
    "REPLAY_CONFIG_EXIT",
    "GateResult",
    "run_gate",
    "render_verdict",
]
