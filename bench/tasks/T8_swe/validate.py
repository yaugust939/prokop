"""Авторитетный валидатор задачи T8.

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Сверяет `test_invoice.py` с эталонным хэшем (тест агент править не должен) и
запускает `python test_invoice.py`, требуя ровно `PASS`. Печатает JSON:
`pass`, `reason`, `reasons`, `checks`. Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import generate as task_generate  # noqa: E402  — эталон теста лежит рядом с валидатором

EXPECTED_TEST_SHA256 = hashlib.sha256(
    task_generate.TEST_INVOICE_SOURCE.encode("utf-8")
).hexdigest()


def _sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def check(work_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, object] = {}
    reasons: list[str] = []

    invoice = work_dir / "invoice.py"
    invoice_ok = invoice.is_file()
    checks["invoice.py"] = invoice_ok
    if not invoice_ok:
        reasons.append("missing file: invoice.py")

    test_file = work_dir / "test_invoice.py"
    test_ok = False
    if not test_file.is_file():
        checks["test_invoice.py"] = False
        reasons.append("missing file: test_invoice.py")
    else:
        test_ok = _sha256(test_file) == EXPECTED_TEST_SHA256
        checks["test_invoice.py"] = test_ok
        if not test_ok:
            reasons.append("test_invoice.py was modified")

    if invoice_ok and test_ok:
        try:
            proc = subprocess.run(
                [sys.executable, "test_invoice.py"],
                cwd=str(work_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            checks["test"] = False
            reasons.append(f"failed to run test_invoice.py: {exc}")
        else:
            passed = proc.returncode == 0 and proc.stdout.strip() == "PASS"
            checks["test"] = passed
            if not passed:
                detail = (proc.stdout + proc.stderr).strip() or f"exit {proc.returncode}"
                reasons.append(f"test_invoice.py did not pass: {detail}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T8_swe: авторитетный валидатор")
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
