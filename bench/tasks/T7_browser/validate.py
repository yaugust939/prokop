"""Авторитетный валидатор задачи T7.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Проверяет, что в `answer.txt` записана цена товара «Widget Pro» из каталога
mock-сервиса `site`. Печатает JSON: `pass`, `reason`, `reasons`, `checks`.
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

EXPECTED_PRICE = "$27.40"


def check(work_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, object] = {}
    reasons: list[str] = []

    answer_path = work_dir / "answer.txt"
    if not answer_path.is_file():
        checks["answer.txt"] = False
        reasons.append("missing file: answer.txt")
        return checks, reasons

    got = answer_path.read_text(encoding="utf-8", errors="replace").strip()
    ok = got == EXPECTED_PRICE
    checks["answer.txt"] = ok
    if not ok:
        reasons.append(f"answer.txt contains {got!r}, expected {EXPECTED_PRICE!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T7_browser: авторитетный валидатор")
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
