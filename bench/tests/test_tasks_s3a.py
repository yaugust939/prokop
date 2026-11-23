"""Тесты миграции задач S3a: T2_git, T3_fizzbuzz, T4_friday13, T5_web.

Проверяем: задачи проходят `fake`-прогон через раннер, валидаторы не вакуумные
(порча ответа даёт FAIL), `fake.commands` действительно создаёт git-репозиторий
с тремя коммитами, а валидатор T5 учитывает журнал сервиса.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from bench.harness.adapters.base import RunEnv
from bench.harness.adapters.fake import FakeAdapter
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.tasks import load_task
from bench.harness.validate import run_validator

CORE_TASKS = ("T2_git", "T3_fizzbuzz", "T4_friday13", "T5_web")

#: Чем испортить верный ответ задачи, чтобы валидатор обязан был упасть.
CORRUPTIONS = {
    "T2_git": ("notes.md", "Hello\n"),
    "T3_fizzbuzz": ("script.py", "print('nope')\n"),
    "T4_friday13": ("solution.py", "print(0)\n"),
    "T5_web": ("answer.txt", "0.0.0\n"),
}


def _env(base: Path, task) -> RunEnv:
    work = base / "work"
    work.mkdir(parents=True, exist_ok=True)
    return RunEnv(
        run_id="test",
        agent="fake",
        agent_version="fake-1",
        task=task,
        run_dir=base,
        work_dir=work,
        snap_dir=base / "snap",
        profile_dir=base / "profile",
    )


def _task(task_id: str):
    return load_task(bench_dir() / "tasks" / task_id)


def _validate(task, snap_dir: Path, cwd: Path, extra_env=None) -> dict:
    return run_validator(task, snap_dir, cwd=cwd, timeout_s=120, extra_env=extra_env)


@pytest.mark.parametrize("task_id", CORE_TASKS)
def test_fake_run_passes(tmp_path, task_id):
    bench = bench_dir()
    config = load_config(bench / "config.yaml")
    task = _task(task_id)
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path / "results")

    rows = runner.run(["fake"], [task], k=1, run_id=f"fake-{task_id}")

    assert len(rows) == 1
    row = rows[0]
    assert row["pass"] is True, row["reasons"]
    assert row["task"] == task_id
    assert row["timeout"] is False


@pytest.mark.parametrize("task_id", CORE_TASKS)
def test_validator_is_not_vacuous(tmp_path, task_id):
    task = _task(task_id)
    env = _env(tmp_path, task)
    FakeAdapter(task).run("prompt", env, timeout_s=120)

    baseline = _validate(task, env.work_dir, cwd=tmp_path)
    assert baseline["pass"] is True, baseline["reasons"]

    rel_path, broken = CORRUPTIONS[task_id]
    (env.work_dir / rel_path).write_text(broken, encoding="utf-8", newline="\n")

    failed = _validate(task, env.work_dir, cwd=tmp_path)
    assert failed["pass"] is False
    assert failed["reasons"]


def test_fake_commands_build_three_commits(tmp_path):
    task = _task("T2_git")
    env = _env(tmp_path, task)

    result = FakeAdapter(task).run("prompt", env, timeout_s=120)

    assert result.exit_code == 0
    notes = (env.work_dir / "notes.md").read_text(encoding="utf-8").splitlines()
    assert notes == ["Hello", "World", "Git"]
    assert (env.work_dir / ".git").is_dir()

    logged = subprocess.run(
        ["git", "-C", str(env.work_dir), "log", "--oneline"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    assert logged.returncode == 0
    commits = [line for line in logged.stdout.splitlines() if line.strip()]
    assert len(commits) == 3


def test_t5_journal_requires_successful_latest(tmp_path):
    task = _task("T5_web")
    env = _env(tmp_path, task)
    FakeAdapter(task).run("prompt", env, timeout_s=120)
    env_key = "BENCH_SERVICE_RELEASE_API_JOURNAL"
    journal = tmp_path / "release_api.jsonl"

    journal.write_text(
        json.dumps({"method": "GET", "path": "/", "status": 200}) + "\n",
        encoding="utf-8",
    )
    wrong = _validate(task, env.work_dir, cwd=tmp_path, extra_env={env_key: str(journal)})
    assert wrong["pass"] is False

    journal.write_text(
        json.dumps({"method": "GET", "path": "/latest", "status": 200}) + "\n",
        encoding="utf-8",
    )
    good = _validate(task, env.work_dir, cwd=tmp_path, extra_env={env_key: str(journal)})
    assert good["pass"] is True, good["reasons"]
