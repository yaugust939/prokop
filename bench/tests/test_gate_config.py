"""Тесты конфига гейта `bench/gate.yaml` и загрузчика `load_gate()`."""

from __future__ import annotations

import yaml

from bench.harness.config import bench_dir
from bench.harness.gateconfig import (
    SCHEMA,
    GateConfigError,
    load_gate,
)

EXPECTED_TASKS = [
    "T1_files",
    "T2_git",
    "T3_fizzbuzz",
    "T4_friday13",
    "T5_web",
    "T6_logsearch",
    "T7_browser",
    "T8_swe",
    "T9_gaia",
]


def _base_config() -> dict:
    return {
        "schema": SCHEMA,
        "agents": ["fake", "prokop"],
        "tasks": ["T1_files", "T2_git"],
        "k": 3,
        "thresholds": {
            "tasks_all_pass_min": 1,
            "self_sufficiency_min": 0.80,
            "crashes_max": 0,
            "tampering_max": 0,
        },
        "replay": {"schema": "prokop-bench-replay/1"},
    }


def _write_config(tmp_path, data: dict, *, create_tasks: list[str] | None = None):
    # `load_gate` ищет задачи в `<каталог конфига>/tasks` — готовим заглушки.
    ids = data.get("tasks", []) if create_tasks is None else create_tasks
    for task_id in ids:
        if not isinstance(task_id, str):
            continue
        task_dir = tmp_path / "tasks" / task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        (task_dir / "task.yaml").write_text(f"id: {task_id}\n", encoding="utf-8")
    path = tmp_path / "gate.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def test_load_real_gate():
    gate = load_gate(bench_dir() / "gate.yaml")

    assert gate.schema == SCHEMA
    assert gate.tasks == EXPECTED_TASKS
    assert "T5_live" not in gate.tasks
    assert gate.k == 3
    assert gate.thresholds["tasks_all_pass_min"] == 8
    assert gate.thresholds["self_sufficiency_min"] == 0.80
    assert gate.thresholds["crashes_max"] == 0
    assert gate.thresholds["tampering_max"] == 0
    assert gate.replay["flag_env"] == "PROKOP_BENCH_REPLAY"


def test_reject_wrong_schema(tmp_path):
    data = _base_config()
    data["schema"] = "prokop-bench-gate/999"
    path = _write_config(tmp_path, data)

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "schema" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка схемы")


def test_reject_non_positive_k(tmp_path):
    data = _base_config()
    data["k"] = 0
    path = _write_config(tmp_path, data)

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "k" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка k")


def test_reject_unknown_task(tmp_path):
    data = _base_config()
    data["tasks"] = ["T1_files", "T_no_such"]
    path = _write_config(tmp_path, data, create_tasks=["T1_files"])

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "T_no_such" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка задачи")


def test_reject_ratio_threshold_out_of_range(tmp_path):
    data = _base_config()
    data["thresholds"]["self_sufficiency_min"] = 1.5
    path = _write_config(tmp_path, data)

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "self_sufficiency_min" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка порога")


def test_reject_missing_threshold(tmp_path):
    data = _base_config()
    del data["thresholds"]["crashes_max"]
    path = _write_config(tmp_path, data)

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "crashes_max" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка отсутствующего порога")


def test_reject_duplicate_task(tmp_path):
    data = _base_config()
    data["tasks"] = ["T1_files", "T1_files"]
    path = _write_config(tmp_path, data)

    try:
        load_gate(path)
    except GateConfigError as exc:
        assert "дубликат" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("ожидалась ошибка дубликата")
