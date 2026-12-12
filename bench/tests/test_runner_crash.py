"""Тесты раннера: поля гейта в записи, фильтр run_id, манифест, crash."""

from __future__ import annotations

import json
import shutil

from bench.harness import runner as runner_module
from bench.harness.adapters.base import RunResult
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner, harness_sha256, taskset_sha256
from bench.harness.tasks import load_task


def _runner(tmp_path) -> Runner:
    bench = bench_dir()
    return Runner(load_config(bench / "config.yaml"), bench_dir=bench, results_dir=tmp_path)


def _task(task_id: str = "T1_files"):
    return load_task(bench_dir() / "tasks" / task_id)


def test_row_gate_fields(tmp_path):
    runner = _runner(tmp_path)
    task = _task()
    result = RunResult(
        exit_code=1,
        stdout="out",
        stderr="err",
        usage={"tokens_in": 7, "tokens_out": 3},
        iterations=4,
        tool_calls=2,
        approvals=0,
        denials=2,
        replay_calls=5,
        crashed=True,
    )
    row = runner._row(
        run_id="r",
        agent_name="prokop",
        agent_version="v",
        task=task,
        rep=1,
        passed=False,
        reasons=["x"],
        tampering=True,
        tampered_files=["check.py"],
        wall_s=1.5,
        result=result,
        timeout=False,
    )

    assert row["crash"] is True
    assert row["approvals"] == 0
    assert row["denials"] == 2
    assert row["replay"] == 5
    assert row["self_sufficiency"] == 1.0
    assert row["tokens_in"] == 7
    assert row["tokens_out"] == 3
    assert row["iterations"] == 4


def test_self_sufficiency_mapping(tmp_path):
    runner = _runner(tmp_path)
    task = _task()

    def row_for(approvals):
        result = RunResult(exit_code=0, approvals=approvals)
        return runner._row(
            run_id="r",
            agent_name="prokop",
            agent_version="v",
            task=task,
            rep=1,
            passed=True,
            reasons=[],
            tampering=False,
            tampered_files=[],
            wall_s=0.1,
            result=result,
            timeout=False,
        )

    assert row_for(0)["self_sufficiency"] == 1.0
    assert row_for(3)["self_sufficiency"] == 0.0
    assert row_for(None)["self_sufficiency"] is None


def test_iter_rows_filters_run_id(tmp_path):
    runner = _runner(tmp_path)
    runner.append_row({"run_id": "a", "agent": "fake", "task": "T1_files", "pass": True})
    runner.append_row({"run_id": "b", "agent": "fake", "task": "T2_git", "pass": False})

    assert len(runner.iter_rows()) == 2
    only_a = runner.iter_rows(run_id="a")
    assert len(only_a) == 1 and only_a[0]["task"] == "T1_files"


def test_manifest_taskset_and_seeds(tmp_path):
    runner = _runner(tmp_path)
    t1 = _task("T1_files")
    t2 = _task("T2_git")

    assert taskset_sha256([t1]) == taskset_sha256([t1])
    assert taskset_sha256([t1, t2]) == taskset_sha256([t2, t1])
    assert taskset_sha256([t1]) != taskset_sha256([t1, t2])

    runner.run(["fake"], [t1], k=1, run_id="manifest-run")
    manifest = json.loads(
        (runner.runs_dir / "manifest-run" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["taskset_sha256"] == taskset_sha256([t1])
    assert manifest["seeds"] == {"T1_files": 1001}
    assert manifest["harness_sha256"] == harness_sha256()


def test_taskset_covers_replay_scenario(tmp_path):
    source = bench_dir() / "tasks" / "T1_files"
    copy = tmp_path / "tasks" / "T1_files"
    shutil.copytree(source, copy)
    task = load_task(copy)

    before = taskset_sha256([task])
    data = json.loads((copy / "replay.json").read_text(encoding="utf-8"))
    data["responses"] = data["responses"][:1]
    (copy / "replay.json").write_text(json.dumps(data), encoding="utf-8")
    after = taskset_sha256([task])

    assert before != after


def test_harness_sha256_is_stable_and_sensitive(tmp_path):
    assert harness_sha256() == harness_sha256()
    assert len(harness_sha256()) == 64

    root = tmp_path / "harness"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n", encoding="utf-8")
    before = harness_sha256(root)
    (root / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert harness_sha256(root) != before


def test_run_rejects_zero_k(tmp_path):
    runner = _runner(tmp_path)
    task = _task()
    try:
        runner.run(["fake"], [task], k=0, run_id="k0")
    except ValueError as exc:
        assert "k" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка k=0")


def test_runner_records_crash(tmp_path, monkeypatch):
    runner = _runner(tmp_path)
    task = _task()

    class _CrashAdapter:
        name = "prokop"

        def version(self) -> str:
            return "crash-stub"

        def prepare(self, env) -> None:
            return None

        def run(self, prompt, env, timeout_s):
            return RunResult(
                exit_code=3,
                stderr="boom",
                approvals=1,
                denials=0,
                replay_calls=0,
                crashed=True,
            )

    monkeypatch.setattr(runner_module, "create_adapter", lambda name, task=None: _CrashAdapter())
    rows = runner.run(["prokop"], [task], k=1, run_id="crash-run")

    assert len(rows) == 1
    row = rows[0]
    assert row["crash"] is True
    assert row["exit_code"] == 3
    assert row["approvals"] == 1
    assert row["self_sufficiency"] == 0.0
