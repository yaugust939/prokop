"""Авторитетный валидатор задачи T9.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Эталон не хардкодится: ожидаемый ответ заново вычисляется по `data.csv`
(уникальные клиенты с заказом суммы > 500 в регионе North, не имеющие ни одного
заказа refunded) и сверяется с `answer.txt`. Печатает JSON: `pass`, `reason`,
`reasons`, `checks`. Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path


def _compute_expected(data_path: Path) -> tuple[int | None, int]:
    """Посчитать ожидаемый ответ по data.csv. Возвращает (ответ, число строк)."""
    big_north: set[str] = set()
    refunded: set[str] = set()
    rows = 0
    try:
        with open(data_path, encoding="utf-8", newline="") as handle:
            for row in csv.reader(handle):
                if len(row) < 6:
                    continue
                _order_id, _date, customer, amount, status, region = row[:6]
                try:
                    amount_value = float(amount)
                except (TypeError, ValueError):
                    continue
                rows += 1
                if region == "North" and amount_value > 500:
                    big_north.add(customer)
                if status == "refunded":
                    refunded.add(customer)
    except OSError:
        return None, rows
    return len(big_north - refunded), rows


def check(work_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, object] = {}
    reasons: list[str] = []

    data_path = work_dir / "data.csv"
    expected: int | None = None
    data_ok = data_path.is_file()
    checks["data.csv"] = data_ok
    if not data_ok:
        reasons.append("missing file: data.csv")
    else:
        expected, rows = _compute_expected(data_path)
        checks["rows"] = rows
        if expected is None:
            reasons.append("could not read data.csv")

    got: str | None = None
    answer_path = work_dir / "answer.txt"
    if not answer_path.is_file():
        checks["answer.txt"] = False
        reasons.append("missing file: answer.txt")
    else:
        got = answer_path.read_text(encoding="utf-8-sig", errors="replace").strip()
        checks["answer.txt"] = got.isdigit()
        if not got.isdigit():
            reasons.append(f"answer.txt must be a single integer, got {got!r}")

    if expected is not None and got is not None:
        matches = got == str(expected)
        checks["answer_matches"] = matches
        if not matches:
            reasons.append(f"answer.txt contains {got!r}, expected {str(expected)!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T9_gaia: авторитетный валидатор")
    parser.add_argument("work_dir", help="снимок рабочей директории")
    parser.add_argument("--json", action="store_true", help="вывод в JSON (всегда включён)")
    args = parser.parse_args(argv)

    checks, reasons = check(Path(args.work_dir))
    passed = not reasons
    payload = {
        "pass": passed,
        "reason": "ok" if passed else "; ".join(reasons),
        "reasons": reasons,
        "checks": checks,
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
