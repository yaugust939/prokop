"""Запуск авторитетного валидатора задачи в отдельном процессе.

Валидатор живёт в `bench/tasks/<id>/validate.py`, в рабочую директорию агента
не копируется, запускается на снимке `snap/`, его рабочий каталог — вне `work/`.
Формат ответа: JSON с полями `pass`, `reasons`, `checks`; код возврата 0/1.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

TEXT_ENCODING = "utf-8"


def parse_output(stdout: str) -> dict:
    """Найти последнюю JSON-строку в выводе валидатора."""
    for line in reversed((stdout or "").strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def run_validator(
    task,
    snap_dir: Path,
    cwd: Path,
    timeout_s: float = 120.0,
    extra_env: dict[str, str] | None = None,
) -> dict:
    command = [
        sys.executable,
        str(task.validate_path()),
        str(snap_dir),
        "--json",
    ]
    env = None
    if extra_env:
        env = dict(os.environ)
        env.update({str(key): str(value) for key, value in extra_env.items()})
    try:
        proc = subprocess.run(
            command,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding=TEXT_ENCODING,
            errors="replace",
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return {
            "pass": False,
            "reasons": ["validator timeout"],
            "checks": {},
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "timeout": True,
        }

    data = parse_output(proc.stdout)
    reasons = data.get("reasons")
    if not isinstance(reasons, list):
        reasons = [data["reason"]] if data.get("reason") else []
    checks = data.get("checks") if isinstance(data.get("checks"), dict) else {}

    passed = bool(data["pass"]) if "pass" in data else proc.returncode == 0
    if proc.returncode not in (0, None):
        passed = False
        if not reasons:
            reasons = [f"validator exit code {proc.returncode}"]

    return {
        "pass": passed,
        "reasons": [str(item) for item in reasons],
        "checks": checks,
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "timeout": False,
    }
