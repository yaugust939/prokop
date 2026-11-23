"""Тесты адаптера `fake`: детерминированный ответ и `null` для метрик."""

from __future__ import annotations

from pathlib import Path

import pytest

from bench.harness.adapters import create_adapter
from bench.harness.adapters.fake import FakeAdapter
from bench.harness.adapters.base import RunEnv
from bench.harness.config import bench_dir
from bench.harness.tasks import load_task


def _env(tmp_path: Path, task) -> RunEnv:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    return RunEnv(
        run_id="test",
        agent="fake",
        agent_version="fake-1",
        task=task,
        run_dir=tmp_path,
        work_dir=work,
        snap_dir=tmp_path / "snap",
        profile_dir=tmp_path / "profile",
    )


def test_unknown_adapter_rejected():
    with pytest.raises(ValueError):
        create_adapter("no-such-agent")


def test_fake_writes_fixture_files(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    adapter = create_adapter("fake", task)
    result = adapter.run("prompt", env, timeout_s=5)

    assert result.exit_code == 0
    assert (env.work_dir / "2024" / "q1" / "report.txt").read_text(encoding="utf-8").strip() == "10"
    assert (env.work_dir / "sum.txt").read_text(encoding="utf-8").strip() == "100"


def test_fake_metrics_are_null(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    result = FakeAdapter(task).run("prompt", env, timeout_s=5)

    assert result.usage is None
    assert result.iterations is None
    assert result.tool_calls is None
    assert result.trace_path is None


def test_fake_is_deterministic(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    first = _env(tmp_path / "a", task)
    second = _env(tmp_path / "b", task)
    adapter = FakeAdapter(task)
    adapter.run("prompt", first, timeout_s=5)
    adapter.run("prompt", second, timeout_s=5)

    for rel in ("2024/q1/report.txt", "2024/q4/report.txt", "sum.txt"):
        assert (first.work_dir / rel).read_bytes() == (second.work_dir / rel).read_bytes()
