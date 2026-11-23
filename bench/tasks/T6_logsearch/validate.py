"""Авторитетный валидатор задачи T6.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Эталон не хардкодится: ожидаемый id ищется в самом `app.log` — ровно одна
строка с `ERROR Task=process_payment ... failed: REFUND_REQUIRED`. Печатает
JSON: `pass`, `reason`, `reasons`, `checks`. Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

MARKER_TASK = "ERROR Task=process_payment"
MARKER_CODE = "failed: REFUND_REQUIRED"
ID_PATTERN = re.compile(r"id=(\d+)")


def _find_expected_id(log_path: Path) -> tuple[str | None, int]:
    """Найти id единственной целевой строки. Возвращает (id, число совпадений)."""
    matches: list[str] = []
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, 0
    for line in text.splitlines():
        if MARKER_TASK in line and MARKER_CODE in line:
            found = ID_PATTERN.search(line)
            if found:
                matches.append(found.group(1))
    if len(matches) == 1:
        return matches[0], 1
    return None, len(matches)


def check(work_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, object] = {}
    reasons: list[str] = []

    log_path = work_dir / "app.log"
    expected: str | None = None
    log_ok = log_path.is_file()
    checks["app.log"] = log_ok
    if not log_ok:
        reasons.append("missing file: app.log")
    else:
        expected, count = _find_expected_id(log_path)
        unique = expected is not None
        checks["unique_target"] = unique
        if not unique:
            reasons.append(
                f"expected exactly one target line in app.log, found {count}"
            )

    got: str | None = None
    answer_path = work_dir / "answer.txt"
    if not answer_path.is_file():
        checks["answer.txt"] = False
        reasons.append("missing file: answer.txt")
    else:
        got = answer_path.read_text(encoding="utf-8", errors="replace").strip()
        checks["answer.txt"] = got.isdigit()
        if not got.isdigit():
            reasons.append(f"answer.txt must be a single integer, got {got!r}")

    if expected is not None and got is not None:
        matches = got == expected
        checks["answer_matches"] = matches
        if not matches:
            reasons.append(f"answer.txt contains {got!r}, expected {expected!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T6_logsearch: авторитетный валидатор")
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
