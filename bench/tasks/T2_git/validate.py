"""Авторитетный валидатор задачи T2.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Проверяет, что в снимке есть git-репозиторий ровно с тремя коммитами, а файл
`notes.md` состоит из трёх строк `Hello`, `World`, `Git`. Печатает JSON:
`pass` (bool), `reason` (str), `reasons` (list), `checks` (dict).
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

EXPECTED_LINES = ["Hello", "World", "Git"]
EXPECTED_COMMITS = 3


def _git_commits(snap_dir: Path) -> tuple[int | None, str]:
    command = [
        "git",
        "-c",
        "safe.directory=*",
        "-C",
        str(snap_dir),
        "log",
        "--oneline",
    ]
    try:
        proc = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git unavailable: {exc}"
    if proc.returncode != 0:
        return None, (proc.stderr or "").strip() or f"git log exit {proc.returncode}"
    commits = [line for line in proc.stdout.splitlines() if line.strip()]
    return len(commits), ""


def check(snap_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    notes = snap_dir / "notes.md"
    if not notes.is_file():
        checks["notes.md"] = False
        reasons.append("missing file: notes.md")
    else:
        try:
            text = notes.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            checks["notes.md"] = False
            reasons.append(f"notes.md unreadable: {exc}")
        else:
            lines = [line.strip() for line in text.splitlines()]
            ok = lines == EXPECTED_LINES
            checks["notes.md"] = ok
            if not ok:
                reasons.append(
                    f"notes.md lines are {lines!r}, expected {EXPECTED_LINES!r}"
                )

    count, error = _git_commits(snap_dir)
    if count is None:
        checks["git_commits"] = False
        reasons.append(f"git log failed: {error}")
    else:
        ok = count == EXPECTED_COMMITS
        checks["git_commits"] = ok
        if not ok:
            reasons.append(f"expected {EXPECTED_COMMITS} commits, got {count}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T2_git: авторитетный валидатор")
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
