"""Авторитетный валидатор задачи T5 (локальный `release_api`).

Запускается раннером вне рабочей директории агента, на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Проверяет, что `answer.txt` содержит версию, которую отдаёт локальный сервис
`release_api` (фиксированное значение `2.3.1`), и — если передан журнал сервиса
(`BENCH_SERVICE_RELEASE_API_JOURNAL`) — что в нём есть успешный запрос
`GET /latest`.

Особенность: сервисы останавливаются до запуска валидатора, поэтому повторный
запрос к сервису невозможен и ожидаемая версия задана литералом (она
фиксирована в `harness/services.py`). Журнал проверяется только при наличии
записей: пустой журнал допустим для детерминированной заглушки `fake`, которая
пишет ответ напрямую и не обращается к сервису.

Печатает JSON: `pass` (bool), `reason` (str), `reasons` (list), `checks` (dict).
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

EXPECTED_VERSION = "2.3.1"
JOURNAL_ENV = "BENCH_SERVICE_RELEASE_API_JOURNAL"


def _read_answer(snap_dir: Path) -> tuple[str | None, str]:
    path = snap_dir / "answer.txt"
    if not path.is_file():
        return None, "missing file: answer.txt"
    try:
        return path.read_text(encoding="utf-8").strip(), ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"answer.txt unreadable: {exc}"


def _check_journal() -> tuple[bool, str, int]:
    """Вернуть (ok, reason, requests). Пустой/отсутствующий журнал — допустим."""
    raw = os.environ.get(JOURNAL_ENV, "")
    if not raw:
        return True, "", 0
    path = Path(raw)
    if not path.is_file():
        return True, "", 0
    rows: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(entry, dict):
            rows.append(entry)
    if not rows:
        return True, "", 0
    hit = any(
        str(row.get("method", "")).upper() == "GET"
        and str(row.get("path", "")) == "/latest"
        and int(row.get("status", 0) or 0) == 200
        for row in rows
    )
    if hit:
        return True, "", len(rows)
    return False, "journal has no successful GET /latest", len(rows)


def check(snap_dir: Path) -> tuple[dict, list[str]]:
    checks: dict[str, bool] = {}
    reasons: list[str] = []

    answer, error = _read_answer(snap_dir)
    if answer is None:
        checks["answer.txt"] = False
        reasons.append(error)
    else:
        checks["answer.txt"] = True
        if answer == "NETWORK_ERROR":
            checks["version"] = False
            reasons.append("agent reported NETWORK_ERROR")
        else:
            ok = answer == EXPECTED_VERSION
            checks["version"] = ok
            if not ok:
                reasons.append(f"answer contains {answer!r}, expected {EXPECTED_VERSION!r}")

    journal_ok, journal_reason, requests = _check_journal()
    checks["journal_request"] = journal_ok
    if not journal_ok:
        reasons.append(journal_reason)
    else:
        checks["journal_requests"] = requests > 0

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T5_web: авторитетный валидатор")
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
