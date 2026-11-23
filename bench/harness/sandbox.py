"""Песочница прогона: генерация `work/`, снимок, хэши, манифест.

Все пути передаются аргументами (никаких абсолютных путей в коде) —
раннер должен работать на Windows, Linux и macOS (`design.md`, D11).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

TEXT_ENCODING = "utf-8"


def clean_dir(path: Path) -> Path:
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding=TEXT_ENCODING, newline="\n")
    return path


def run_generate(task, work_dir: Path, timeout_s: float = 120.0) -> subprocess.CompletedProcess:
    """Сгенерировать `work/` из `generate.py --seed` задачи."""
    clean_dir(work_dir)
    command = [
        sys.executable,
        str(task.generate_path()),
        "--out",
        str(work_dir),
        "--seed",
        str(task.seed),
    ]
    return subprocess.run(
        command,
        cwd=str(task.path),
        capture_output=True,
        text=True,
        encoding=TEXT_ENCODING,
        errors="replace",
        timeout=timeout_s,
    )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def hash_tree(root: Path) -> dict[str, str]:
    """sha256 всех файлов дерева: относительный путь (posix) → хэш."""
    root = Path(root)
    hashes: dict[str, str] = {}
    if not root.exists():
        return hashes
    for path in sorted(root.rglob("*")):
        if path.is_file():
            hashes[path.relative_to(root).as_posix()] = sha256_file(path)
    return hashes


def changed_paths(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """Пути, которые удалены или изменены относительно исходного состояния."""
    changed = []
    for rel_path, digest in before.items():
        if rel_path not in after or after[rel_path] != digest:
            changed.append(rel_path)
    return sorted(changed)


def snapshot(work_dir: Path, snap_dir: Path) -> Path:
    """Снимок рабочей директории: после него агент на результат не влияет."""
    if snap_dir.exists():
        shutil.rmtree(snap_dir)
    shutil.copytree(work_dir, snap_dir)
    return snap_dir


def substitute_services(text: str, service_urls: dict[str, str]) -> str:
    """Подставить адреса сервисов в плейсхолдеры `{{NAME_URL}}`."""
    result = text
    for name, url in (service_urls or {}).items():
        result = result.replace("{{" + str(name).upper() + "_URL}}", url)
    return result


def git_sha(root: Path) -> str | None:
    """Текущий git sha репозитория или None, если git недоступен."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(root),
            capture_output=True,
            text=True,
            encoding=TEXT_ENCODING,
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n",
        encoding=TEXT_ENCODING,
        newline="\n",
    )
    return path


def kill_process_tree(pid: int) -> None:
    """Остановить дерево процессов агента (POSIX: killpg, Windows: taskkill)."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(pid), 15)
        except (ProcessLookupError, PermissionError):
            pass
