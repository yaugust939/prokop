"""Сквозные прогоны мигрированных задач T6–T9 на заглушке `fake`.

Каждая задача должна проходить fake-прогон, а испорченный ответ — падать на
авторитетном валидаторе. Это проверка контракта задач, а не полный бенчмарк.
"""

from __future__ import annotations

import copy

import pytest

from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner
from bench.harness.tasks import load_task

MIGRATED = ["T6_logsearch", "T7_browser", "T8_swe", "T9_gaia"]


def _bench_and_config():
    bench = bench_dir()
    return bench, load_config(bench / "config.yaml")


def _run(bench, config, task, tmp_path, run_id):
    runner = Runner(config, bench_dir=bench, results_dir=tmp_path / run_id)
    return runner.run(["fake"], [task], k=1, run_id=run_id)


@pytest.mark.parametrize("task_id", MIGRATED)
def test_fake_pass(task_id, tmp_path):
    bench, config = _bench_and_config()
    task = load_task(bench / "tasks" / task_id)

    rows = _run(bench, config, task, tmp_path, f"fake-{task_id}")

    assert len(rows) == 1
    row = rows[0]
    assert row["pass"] is True, row["reasons"]
    assert row["timeout"] is False


@pytest.mark.parametrize("task_id", MIGRATED)
def test_corrupted_answer_fails(task_id, tmp_path):
    bench, config = _bench_and_config()
    task = copy.deepcopy(load_task(bench / "tasks" / task_id))
    if task_id == "T8_swe":
        # Без исправления остаётся баг из генератора — тест не проходит.
        task.fake.get("files", {}).pop("invoice.py", None)
    else:
        task.fake.setdefault("files", {})["answer.txt"] = "WRONG-ANSWER"

    rows = _run(bench, config, task, tmp_path, f"bad-{task_id}")

    assert len(rows) == 1
    assert rows[0]["pass"] is False, rows[0]["checks"]
