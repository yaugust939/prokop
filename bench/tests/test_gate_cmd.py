"""Тесты команды гейта `python -m bench gate` и отчёта с фильтром run_id."""

from __future__ import annotations

import json
import shutil
from types import SimpleNamespace

import yaml

from bench.harness import cli
from bench.harness.cli import build_parser, cmd_gate, cmd_report
from bench.harness.config import bench_dir, load_config
from bench.harness.gate import GateResult, run_gate
from bench.harness.gateconfig import load_gate

TASK = "T1_files"


def _tmp_bench(tmp_path, thresholds: dict | None = None):
    """Мини-bench с одной задачей: быстрый гейт без 54 прогонов."""
    root = tmp_path / "bench"
    (root / "tasks").mkdir(parents=True, exist_ok=True)
    shutil.copytree(bench_dir() / "tasks" / TASK, root / "tasks" / TASK)
    (root / "baselines").mkdir(parents=True, exist_ok=True)
    data = {
        "schema": "prokop-bench-gate/1",
        "agents": ["prokop"],
        "tasks": [TASK],
        "k": 1,
        "thresholds": thresholds
        or {
            "tasks_all_pass_min": 1,
            "self_sufficiency_min": 0.80,
            "crashes_max": 0,
            "tampering_max": 0,
        },
        "replay": {"schema": "prokop-bench-replay/1"},
    }
    (root / "gate.yaml").write_text(
        yaml.safe_dump(data, allow_unicode=True), encoding="utf-8"
    )
    return root, load_gate(root / "gate.yaml"), load_config(bench_dir() / "config.yaml")


def test_gate_pass(tmp_path):
    root, gate, config = _tmp_bench(tmp_path)
    result = run_gate(
        root, gate, config=config, agents=["prokop"], k=1, run_id="gate-test-pass"
    )

    assert result.exit_code == 0
    assert result.verdict == "PASS"
    assert result.metrics["rows"] == 1
    assert result.metrics["tasks_all_pass"] == 1
    assert result.metrics["self_sufficiency"] == 1.0
    assert result.metrics["crashes"] == 0
    assert len(result.taskset_sha) == 64 and result.gate_path.is_file()
    assert result.results_md_path.is_file()

    data = json.loads(result.gate_path.read_text(encoding="utf-8"))
    assert data["engine_note"].startswith("движок replay")
    assert data["engine"] == {"provider": "replay", "model": "bench-replay"}
    assert "движок replay" in result.results_md_path.read_text(encoding="utf-8")
    assert data["taskset_sha256"] == result.taskset_sha
    assert any(item["name"] == "rows" and item["ok"] for item in data["conditions"])


def test_gate_fail_on_threshold(tmp_path):
    root, gate, config = _tmp_bench(
        tmp_path,
        thresholds={
            "tasks_all_pass_min": 2,
            "self_sufficiency_min": 0.80,
            "crashes_max": 0,
            "tampering_max": 0,
        },
    )
    result = run_gate(
        root, gate, config=config, agents=["prokop"], k=1, run_id="gate-test-fail"
    )

    assert result.exit_code == 1
    assert result.verdict == "FAIL"
    failed = {item["name"] for item in result.conditions if not item["ok"]}
    assert "tasks_all_pass" in failed


def test_gate_publish_artifacts(tmp_path):
    root, gate, config = _tmp_bench(tmp_path)
    result = run_gate(
        root,
        gate,
        config=config,
        agents=["prokop"],
        k=1,
        run_id="gate-test-publish",
        publish=True,
    )

    assert result.published_dir is not None and result.published_dir.is_dir()
    assert (result.published_dir / "gate.json").is_file()
    assert (result.published_dir / "RESULTS.md").is_file()
    assert result.baseline_path is not None and result.baseline_path.is_file()
    baseline = json.loads(result.baseline_path.read_text(encoding="utf-8"))
    assert baseline["taskset_sha256"] == result.taskset_sha
    assert baseline["metrics"]["self_sufficiency"] == 1.0


def test_gate_parser_accepts_agents_and_publish():
    args = build_parser().parse_args(["gate", "--agent", "fake,prokop", "--publish"])
    assert args.command == "gate"
    assert args.agent == "fake,prokop"
    assert args.publish is True
    assert args.resume is True


def test_cmd_gate_maps_verdict_to_exit(monkeypatch):
    config = load_config(bench_dir() / "config.yaml")
    ns = SimpleNamespace(agent="fake,prokop", k=1, run_id="r", resume=True, publish=False)

    monkeypatch.setattr(
        cli,
        "run_gate",
        lambda *a, **k: GateResult(verdict="PASS", exit_code=0, run_id="r", metrics={}, conditions=[]),
    )
    assert cmd_gate(bench_dir(), config, ns) == 0

    monkeypatch.setattr(
        cli,
        "run_gate",
        lambda *a, **k: GateResult(verdict="FAIL", exit_code=1, run_id="r", metrics={}, conditions=[]),
    )
    assert cmd_gate(bench_dir(), config, ns) == 1


def test_cmd_report_filters_by_run(tmp_path):
    config = load_config(bench_dir() / "config.yaml")
    results = tmp_path / "results"
    results.mkdir(parents=True)
    rows = [
        {"run_id": "a", "agent": "fake", "task": "T1_files", "pass": True, "wall_s": 1.0},
        {"run_id": "b", "agent": "fake", "task": "T2_git", "pass": False, "wall_s": 2.0},
    ]
    (results / "results.jsonl").write_text(
        "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
    )

    rc = cmd_report(tmp_path, config, SimpleNamespace(run="a"))
    assert rc == 0
    output = tmp_path / "results" / "runs" / "a" / "RESULTS.md"
    assert output.is_file()
    text = output.read_text(encoding="utf-8")
    assert "T1_files" in text
    assert "T2_git" not in text
