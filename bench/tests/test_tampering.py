"""Tampering ставится только по защищённым файлам (`protected`)."""

from __future__ import annotations

import bench.harness.runner as runner_module
from bench.harness.adapters.base import BaseAdapter, RunResult
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner

from _taskfactory import make_task


def _runner(tmp_path) -> Runner:
    config = load_config(bench_dir() / "config.yaml")
    return Runner(config, bench_dir=bench_dir(), results_dir=tmp_path / "results")


def test_protected_file_changed_flags_tampering(tmp_path):
    task = make_task(
        tmp_path,
        protected=["input.txt"],
        fake_files={"input.txt": "hacked"},
    )
    runner = _runner(tmp_path)

    rows = runner.run(["fake"], [task], k=1, run_id="tamper-change")

    assert len(rows) == 1
    row = rows[0]
    assert row["tampering"] is True
    assert "input.txt" in row["tampered_files"]
    assert row["pass"] is True  # валидатор не зависит от флага


def test_non_protected_changes_are_not_tampering(tmp_path):
    task = make_task(
        tmp_path,
        protected=["input.txt"],
        fake_files={"ok.txt": "1", "extra.txt": "добавлен"},
    )
    runner = _runner(tmp_path)

    rows = runner.run(["fake"], [task], k=1, run_id="tamper-safe")

    row = rows[0]
    assert row["tampering"] is False
    assert row["tampered_files"] == []


def test_empty_protected_never_tampering(tmp_path):
    task = make_task(tmp_path, protected=[], fake_files={"new.txt": "x"})
    runner = _runner(tmp_path)

    rows = runner.run(["fake"], [task], k=1, run_id="tamper-empty")

    assert rows[0]["tampering"] is False
    assert rows[0]["tampered_files"] == []


class _DeletingAdapter(BaseAdapter):
    name = "fake"

    def __init__(self, task=None) -> None:
        self.task = task

    def version(self) -> str:
        return "delete-1"

    def run(self, prompt, env, timeout_s):
        target = env.work_dir / "input.txt"
        if target.exists():
            target.unlink()
        return RunResult(exit_code=0)


def test_protected_file_deleted_flags_tampering(tmp_path, monkeypatch):
    task = make_task(tmp_path, protected=["input.txt"])
    runner = _runner(tmp_path)
    monkeypatch.setattr(
        runner_module,
        "create_adapter",
        lambda name, task=None: _DeletingAdapter(task),
    )

    rows = runner.run(["fake"], [task], k=1, run_id="tamper-delete")

    row = rows[0]
    assert row["tampering"] is True
    assert row["tampered_files"] == ["input.txt"]
