"""Тесты отчёта гейта: агрегаты итераций/токенов/стоимости/подтверждений."""

from __future__ import annotations

import yaml

from bench.harness.config import bench_dir
from bench.harness.report import render_report, summarize


def _row(**overrides) -> dict:
    row = {
        "agent": "prokop",
        "task": "T1_files",
        "pass": True,
        "wall_s": 1.0,
        "iterations": 3,
        "tokens_in": 360,
        "tokens_out": 120,
        "cost": None,
        "approvals": 0,
        "denials": 0,
        "crash": False,
        "self_sufficiency": 1.0,
    }
    row.update(overrides)
    return row


def test_summarize_medians_and_totals():
    rows = [
        _row(iterations=1, tokens_in=10, tokens_out=5, wall_s=0.5),
        _row(iterations=3, tokens_in=30, tokens_out=15, wall_s=1.5),
        _row(iterations=5, tokens_in=50, tokens_out=25, wall_s=2.5),
    ]
    stats = summarize(rows)

    assert stats["k"] == 3
    assert stats["iterations_median"] == 3
    assert stats["tokens_in_median"] == 30
    assert stats["tokens_out_median"] == 15
    assert stats["median_s"] == 1.5
    assert stats["approvals_sum"] == 0
    assert stats["crashes"] == 0
    assert stats["self_sufficiency_task"] == 1.0
    assert stats["cost_sum"] is None


def test_summarize_cost_and_approvals():
    rows = [
        _row(cost=0.25, approvals=2, crash=True),
        _row(cost=0.75, approvals=0, crash=False, **{"pass": False}),
    ]
    stats = summarize(rows)

    assert stats["cost_sum"] == 1.0
    assert stats["approvals_sum"] == 2
    assert stats["crashes"] == 1
    assert stats["self_sufficiency_task"] == 0.0
    assert stats["pass@1"] == 0.5
    assert stats["pass@k"] == 1.0
    assert stats["pass^k"] == 0.0


def test_self_sufficiency_unknown_without_approvals():
    rows = [_row(approvals=None), _row(approvals=None)]
    stats = summarize(rows)
    assert stats["approvals_sum"] is None
    assert stats["self_sufficiency_task"] is None


def test_render_report_has_gate_columns():
    text = render_report([_row()])

    header = next(line for line in text.splitlines() if line.startswith("| Агент |"))
    for column in (
        "k",
        "pass@1",
        "pass@k",
        "pass^k",
        "с (мед/мин/макс)",
        "итерации (мед)",
        "токены in/out (мед)",
        "стоимость",
        "подтв.",
        "крэши",
        "самодост.",
    ):
        assert column in header

    data_lines = [
        line
        for line in text.splitlines()
        if line.startswith("| prokop | T1_files |")
    ]
    assert data_lines, "нет строки данных"
    cells = [cell.strip() for cell in data_lines[0].strip("|").split("|")]
    headers = [cell.strip() for cell in header.strip("|").split("|")]
    cost_cell = cells[headers.index("стоимость")]
    self_cell = cells[headers.index("самодост.")]
    assert cost_cell == "n/a"  # тариф null → n/a
    assert self_cell == "1.00"


def test_prices_yaml_null_means_na():
    prices = yaml.safe_load(
        (bench_dir() / "prices.yaml").read_text(encoding="utf-8")
    )
    assert prices["schema"] == "prokop-bench-prices/1"
    assert prices["models"]["bench-replay"] is None
    assert prices["models"]["fake"] is None
