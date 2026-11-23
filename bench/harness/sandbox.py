"""Песочница прогона: генерация `work/`, снимок, хэши, манифест.

Все пути передаются аргументами (никаких абсолютных путей в коде) —
раннер должен работать на Windows, Linux и macOS (`design.md`, D11).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import redact as redact_module

TEXT_ENCODING = "utf-8"
MASK_BYTES = b"***"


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


def hash_paths(root: Path, relative_paths) -> dict[str, str]:
    """sha256 только перечисленных файлов (относительно `root`).

    Отсутствующие файлы в результат не попадают: их исчезновение ловится
    сравнением с исходным снимком хэшей.
    """
    root = Path(root)
    hashes: dict[str, str] = {}
    for rel_path in relative_paths or []:
        rel = Path(str(rel_path)).as_posix()
        path = root / rel
        if path.is_file():
            hashes[rel] = sha256_file(path)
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


def _scrub_bytes(data: bytes, secrets: list[str]) -> bytes:
    """Убрать значения секретов из содержимого файла, не ломая бинарные данные.

    Если файл — корректный UTF-8, применяются и точные значения, и шаблоны
    ключей (`redact_text`). Иначе (бинарник) заменяются только точные байтовые
    последовательности: декодировать произвольные байты ради шаблонов нельзя.
    """
    try:
        text = data.decode(TEXT_ENCODING)
    except UnicodeDecodeError:
        text = None
    if text is not None:
        return redact_module.redact_text(text, secrets).encode(TEXT_ENCODING)
    result = data
    for secret in secrets:
        result = result.replace(secret.encode(TEXT_ENCODING), MASK_BYTES)
    return result


def _scrub_names(root: Path, secrets: list[str]) -> None:
    """Переименовать файлы и каталоги, в имени которых засветился секрет."""
    paths = sorted(root.rglob("*"), key=lambda item: len(item.parts), reverse=True)
    for path in paths:
        cleaned = redact_module.redact_text(path.name, secrets)
        # `*` недопустим в именах файлов Windows — заменяем на безопасный символ.
        cleaned = cleaned.replace("*", "x")
        if not cleaned or cleaned == path.name:
            continue
        target = path.with_name(cleaned)
        if target.exists():
            continue
        try:
            path.rename(target)
        except OSError:
            continue


def scrub_tree(root: Path, secrets=None) -> Path:
    """Зачистить дерево от значений секретов (по умолчанию — всегда).

    Вызывается после валидатора: вердикт считается по неотредактированному
    снимку, а в архив (`work/`, `snap/`, `profile/`, журналы сервисов и прочие
    файлы `rep_dir`) попадают уже обезвреженные данные.
    """
    root = Path(root)
    if not root.exists():
        return root
    secrets = [str(item) for item in (secrets or []) if item]
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        cleaned = _scrub_bytes(data, secrets)
        if cleaned == data:
            continue
        try:
            path.write_bytes(cleaned)
        except OSError:
            continue
    _scrub_names(root, secrets)
    return root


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


def run_process(
    command,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
):
    """Запустить процесс в отдельной группе и вернуть `RunResult`.

    POSIX: процесс стартует в новой сессии (`start_new_session`), поэтому его
    pgid равен pid и `os.killpg` накрывает всё дерево. Windows: группа
    создаётся через `CREATE_NEW_PROCESS_GROUP`, а дерево снимается
    `taskkill /T /F /PID`.

    По истечении `timeout` дерево процессов останавливается, а вызывающему
    пробрасывается `subprocess.TimeoutExpired` — так адаптер отличает таймаут
    от обычного ненулевого кода возврата.
    """
    from .adapters.base import RunResult

    popen_kwargs: dict = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    started = time.monotonic()
    proc = subprocess.Popen(
        command,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding=TEXT_ENCODING,
        errors="replace",
        **popen_kwargs,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_tree(proc.pid)
        try:
            proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
        raise
    return RunResult(
        exit_code=proc.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        wall_s=time.monotonic() - started,
    )


def kill_process_tree(pid: int) -> None:
    """Остановить дерево процессов агента (POSIX: killpg, Windows: taskkill)."""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(pid)],
            capture_output=True,
            check=False,
        )
        return
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    time.sleep(0.1)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
