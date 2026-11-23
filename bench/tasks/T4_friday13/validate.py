"""Авторитетный валидатор задачи T4.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Запускает `solution.py` из снимка, требует одно целое число и сверяет его с
эталонным подсчётом пятниц 13-х за 2020-01-01…2024-12-31. Печатает JSON:
`pass` (bool), `reason` (str), `reasons` (list), `checks` (dict).
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

START = date(2020, 1, 1)
END = date(2024, 12, 31)


def reference_count() -> int:
    count = 0
    day = START
    while day <= END:
        if day.day == 13 and day.weekday() == 4:
            count += 1
        day += timedelta(days=1)
    return count


def _run_solution(script: Path, cwd: Path) -> tuple[int | None, str]:
    try:
        proc = subprocess.run(
            [sys.executable, str(script)],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"script error: {exc}"
    if proc.returncode != 0:
        return None, (proc.stderr or "").strip() or f"script exit {proc.returncode}"
    raw = proc.stdout.strip()
    if not raw:
        return None, "empty output"
    try:
        return int(raw), ""
    except ValueError:
        return None, f"output {raw!r} is not an integer"


def check(snap_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    script = snap_dir / "solution.py"
    if not script.is_file():
        checks["solution.py"] = False
        reasons.append("missing file: solution.py")
        return checks, reasons
    checks["solution.py"] = True

    expected = reference_count()
    got, error = _run_solution(script, snap_dir)
    if got is None:
        checks["count"] = False
        reasons.append(error)
    else:
        ok = got == expected
        checks["count"] = ok
        if not ok:
            reasons.append(f"expected {expected}, got {got}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T4_friday13: авторитетный валидатор")
    parser.add_argument("snap_dir", help="снимок рабочей директории")
    parser.add_argument("--json", action="store_true", help="вывод в JSON (всегда включён)")
    args = parser.parse_args(argv)

    snap_dir = Path(args.snap_dir)
    checks, reasons = check(snap_dir)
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
