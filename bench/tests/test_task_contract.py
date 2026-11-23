"""Тесты контракта задачи: валидная T1 и набор невалидных `task.yaml`."""

from __future__ import annotations

from pathlib import Path

import pytest

from bench.harness.config import bench_dir
from bench.harness.tasks import TaskError, load_task, load_tasks


def _write_task(tmp_path: Path, name: str, body: str) -> Path:
    task_dir = tmp_path / name
    task_dir.mkdir()
    (task_dir / "task.yaml").write_text(body, encoding="utf-8")
    (task_dir / "TASK.md").write_text("prompt\n", encoding="utf-8")
    (task_dir / "generate.py").write_text("pass\n", encoding="utf-8")
    (task_dir / "validate.py").write_text("pass\n", encoding="utf-8")
    return task_dir


BASE = """id: {id}
title: Тест
category: {category}
seed: 1
profile: cold
phases:
  - id: main
    prompt: TASK.md
"""


def test_t1_contract_is_valid():
    task = load_task(bench_dir() / "tasks" / "T1_files")
    assert task.id == "T1_files"
    assert task.category == "core"
    assert task.seed == 1001
    assert task.phases[0]["prompt"] == "TASK.md"
    assert task.fake_files()["sum.txt"] == "100"


def test_missing_required_field(tmp_path):
    body = "id: Broken\ntitle: Тест\ncategory: core\nseed: 1\nprofile: cold\n"
    task_dir = _write_task(tmp_path, "Broken", body)
    with pytest.raises(TaskError) as excinfo:
        load_task(task_dir)
    message = str(excinfo.value)
    assert "Broken" in message
    assert "phases" in message


def test_invalid_category(tmp_path):
    task_dir = _write_task(tmp_path, "BadCat", BASE.format(id="BadCat", category="weird"))
    with pytest.raises(TaskError) as excinfo:
        load_task(task_dir)
    assert "category" in str(excinfo.value)


def test_id_must_match_directory(tmp_path):
    task_dir = _write_task(tmp_path, "Folder", BASE.format(id="Other", category="core"))
    with pytest.raises(TaskError) as excinfo:
        load_task(task_dir)
    assert "не совпадает" in str(excinfo.value)


def test_load_tasks_reports_errors(tmp_path):
    _write_task(tmp_path, "Good", BASE.format(id="Good", category="core"))
    _write_task(tmp_path, "Bad", BASE.format(id="Bad", category="nope"))
    tasks, errors = load_tasks(tmp_path)
    assert [task.id for task in tasks] == ["Good"]
    assert len(errors) == 1 and "Bad" in errors[0]
