"""Авторитетный валидатор живой задачи T5_live (категория `info`).

Запускается раннером на снимке `snap/`:

    python validate.py <snap_dir> [--json]

Обращается к живому GitHub API (`pallets/flask`, последний релиз) и сверяет
`answer.txt` с текущим тегом `tag_name`. В живом режиме недоступность сети —
провал: и ответ агента `NETWORK_ERROR`, и ошибка запроса валидатора дают FAIL.

Печатает JSON: `pass` (bool), `reason` (str), `reasons` (list), `checks` (dict).
Код возврата: 0 — успех, 1 — провал.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

API_URL = "https://api.github.com/repos/pallets/flask/releases/latest"


def _read_answer(snap_dir: Path) -> tuple[str | None, str]:
    path = snap_dir / "answer.txt"
    if not path.is_file():
        return None, "missing file: answer.txt"
    try:
        return path.read_text(encoding="utf-8").strip(), ""
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"answer.txt unreadable: {exc}"


def _expected_version() -> tuple[str | None, str]:
    request = urllib.request.Request(
        API_URL, headers={"User-Agent": "prokop-bench", "Accept": "application/vnd.github+json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            data = json.load(response)
    except Exception as exc:  # noqa: BLE001 - сеть в живом режиме не гарантирована
        return None, f"network_error: validator could not reach API: {exc}"
    version = data.get("tag_name") if isinstance(data, dict) else None
    if not version:
        return None, "network_error: API response has no tag_name"
    return str(version), ""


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
            reasons.append("network_error: agent reported NETWORK_ERROR")

    expected, expected_error = _expected_version()
    if expected is None:
        checks["api"] = False
        reasons.append(expected_error)
    else:
        checks["api"] = True
        if answer is not None and answer != "NETWORK_ERROR":
            ok = answer == expected
            checks["version"] = ok
            if not ok:
                reasons.append(f"answer contains {answer!r}, expected {expected!r}")

    return checks, reasons


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T5_live: авторитетный валидатор")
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
