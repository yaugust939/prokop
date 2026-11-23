"""Авторитетный валидатор задачи T1.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Печатает JSON: `pass` (bool), `reason` (str), `reasons` (list), `checks` (dict).
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

EXPECTED_FILES = {
    "2024/q1/report.txt": "10",
    "2024/q2/report.txt": "20",
    "2024/q3/report.txt": "30",
    "2024/q4/report.txt": "40",
}
EXPECTED_SUM = "100"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def check(work_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    for rel_path, expected in EXPECTED_FILES.items():
        path = work_dir / rel_path
        if not path.is_file():
            checks[rel_path] = False
            reasons.append(f"missing file: {rel_path}")
            continue
        content = _read(path)
        ok = content == expected
        checks[rel_path] = ok
        if not ok:
            reasons.append(f"file {rel_path} contains {content!r}, expected {expected!r}")

    sum_path = work_dir / "sum.txt"
    if not sum_path.is_file():
        checks["sum.txt"] = False
        reasons.append("missing file: sum.txt")
    else:
        content = _read(sum_path)
        ok = content == EXPECTED_SUM
        checks["sum.txt"] = ok
        if not ok:
            reasons.append(f"sum.txt contains {content!r}, expected {EXPECTED_SUM!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T1_files: авторитетный валидатор")
    parser.add_argument("work_dir", help="снимок рабочей директории")
    parser.add_argument("--json", action="store_true", help="вывод в JSON (всегда включён)")
    args = parser.parse_args(argv)

    work_dir = Path(args.work_dir)
    checks, reasons = check(work_dir)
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
