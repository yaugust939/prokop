"""Авторитетный валидатор задачи T3.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Запускает `script.py` из снимка с N = 15 и N = 30 и сверяет вывод с эталонным
FizzBuzz. Печатает JSON: `pass` (bool), `reason` (str), `reasons` (list),
`checks` (dict). Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

CASES = (15, 30)


def reference(n: int) -> list[str]:
    out: list[str] = []
    for i in range(1, n + 1):
        if i % 15 == 0:
            out.append("FizzBuzz")
        elif i % 3 == 0:
            out.append("Fizz")
        elif i % 5 == 0:
            out.append("Buzz")
        else:
            out.append(str(i))
    return out


def _run_script(script: Path, n: int, cwd: Path) -> tuple[list[str] | None, str]:
    try:
        proc = subprocess.run(
            [sys.executable, str(script), str(n)],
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
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()], ""


def check(snap_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    script = snap_dir / "script.py"
    if not script.is_file():
        checks["script.py"] = False
        reasons.append("missing file: script.py")
        return checks, reasons
    checks["script.py"] = True

    for n in CASES:
        got, error = _run_script(script, n, snap_dir)
        key = f"n={n}"
        if got is None:
            checks[key] = False
            reasons.append(f"n={n}: {error}")
            continue
        expected = reference(n)
        ok = got == expected
        checks[key] = ok
        if not ok:
            reasons.append(f"n={n}: got {got!r}, expected {expected!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T3_fizzbuzz: авторитетный валидатор")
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
