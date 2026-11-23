"""Сквозной прогон T1 через раннер: results.jsonl, work/, manifest.json."""

from __future__ import annotations

import json

from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.tasks import load_task


def test_run_t1_end_to_end(tmp_path):
    bench = bench_dir()
    config = load_config(bench / "config.yaml")
    task = load_task(bench / "tasks" / "T1_files")
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path)

    rows = runner.run(["fake"], [task], k=1, run_id="test-run")

    assert len(rows) == 1
    row = rows[0]
    assert row["pass"] is True
    assert row["task"] == "T1_files"
    assert row["category"] == "core"
    assert row["agent"] == "fake"
    assert row["tokens_in"] is None
    assert row["timeout"] is False

    assert runner.results_file.is_file()
    stored = [json.loads(line) for line in runner.results_file.read_text(encoding="utf-8").splitlines()]
    assert len(stored) == 1 and stored[0]["pass"] is True

    rep_dir = runner.runs_dir / "test-run" / "fake" / "T1_files" / "rep1"
    assert (rep_dir / "work" / "sum.txt").is_file()
    manifest = json.loads((runner.runs_dir / "test-run" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["agents"] == ["fake"]
    assert manifest["tasks"] == ["T1_files"]
    assert manifest["k"]["T1_files"] == 1
    assert manifest["timeouts_s"]["fake"] == config.timeout_for("fake")
    assert manifest["engine"]["provider"] == config.provider


def test_resume_skips_finished_rows(tmp_path):
    bench = bench_dir()
    config = load_config(bench / "config.yaml")
    task = load_task(bench / "tasks" / "T1_files")
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path)

    first = runner.run(["fake"], [task], k=1, run_id="resume-run")
    second = runner.run(["fake"], [task], k=1, run_id="resume-run")

    assert len(first) == 1
    assert second == []
    lines = runner.results_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_manifest_k_from_config(tmp_path):
    bench = bench_dir()
    config = load_config(bench / "config.yaml")
    task = load_task(bench / "tasks" / "T1_files")
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path)

    runner.run(["fake"], [task], k=2, run_id="k2-run")
    manifest = json.loads((runner.runs_dir / "k2-run" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["k"]["T1_files"] == 2
