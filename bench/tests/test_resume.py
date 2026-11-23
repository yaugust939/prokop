"""Resume: продолжение прогона не повторяет готовые записи и не дублирует строки."""

from __future__ import annotations

import json

from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.tasks import load_task


def _runner(tmp_path) -> Runner:
    config = load_config(bench_dir() / "config.yaml")
    return Runner(config, bench_dir=bench_dir(), results_dir=tmp_path)


def test_resume_adds_only_missing_reps(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    runner = _runner(tmp_path)

    first = runner.run(["fake"], [task], k=1, run_id="resume-partial")
    second = runner.run(["fake"], [task], k=2, run_id="resume-partial")

    assert [row["rep"] for row in first] == [1]
    assert [row["rep"] for row in second] == [2]

    lines = runner.results_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert sorted(json.loads(line)["rep"] for line in lines) == [1, 2]


def test_resume_second_identical_call_writes_nothing(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    runner = _runner(tmp_path)

    runner.run(["fake"], [task], k=1, run_id="resume-twice")
    again = runner.run(["fake"], [task], k=1, run_id="resume-twice")

    assert again == []
    assert len(runner.results_file.read_text(encoding="utf-8").splitlines()) == 1
