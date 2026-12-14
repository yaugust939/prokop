"""Общие примитивы исполнения для терминальных бэкендов.

Локальный и контейнерный бэкенды делят один контракт: окружение дочернего
процесса в UTF-8, детекция смены директории по маркеру ``cd``, убийство
дерева процессов и признак shell-синтаксиса в строке. Поведение команды не
должно зависеть от того, где она исполняется, поэтому примитивы живут в
одном месте, а бэкенды их переиспользуют.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Mapping, Optional

#: Переменные, включающие UTF-8-режим вывода у дочернего процесса.
UTF8_ENV: dict[str, str] = {"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}

#: Кодировка вывода команд: не зависит от локали платформы.
OUTPUT_ENCODING = "utf-8"


def child_env(
    ambient: Optional[Mapping[str, str]] = None,
    *overrides: Optional[Mapping[str, str]],
) -> dict[str, str]:
    """Собрать окружение дочернего процесса.

    Порядок приоритетов:

    1. окружение процесса (``ambient``);
    2. UTF-8-режим вывода — перекрывает окружение процесса, чтобы результат
       не зависел от локали и переменных машины;
    3. явные слои вызывающего кода (аргумент команды, снимок сессии) — их
       значения важнее, они не перезаписываются.
    """
    merged: dict[str, str] = dict(ambient or {})
    merged.update(UTF8_ENV)
    for layer in overrides:
        if layer:
            merged.update(layer)
    return merged


def kill_tree(proc: subprocess.Popen) -> None:
    """Принудительно убить процесс (и по возможности его детей)."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            import signal

            sig = getattr(signal, "SIGKILL", signal.SIGTERM)
            os.killpg(os.getpgid(proc.pid), sig)
    except (OSError, ProcessLookupError):
        pass
    finally:
        try:
            proc.kill()
        except OSError:
            pass


#: Последний ``cd <путь>`` в цепочке команд определяет итоговую директорию.
CD_RE = re.compile(r"(?:^|[&|;])\s*cd(?:\s+|\s*/\S+\s+)([^&|;\r\n]+)", re.IGNORECASE)

#: Признаки shell-синтаксиса: такую строку нельзя исполнить как argv.
_SHELL_META = re.compile(r"[;|&`<>]|\$\(|\n")


def has_shell_meta(text: str) -> bool:
    """Содержит ли строка shell-синтаксис (метасимволы, подстановку, перевод строки)."""
    return bool(_SHELL_META.search(text or ""))


def detect_cd(command: str, cwd: str) -> Optional[str]:
    """Извлечь итоговую директорию из последнего ``cd`` в команде.

    ``cwd`` — база для относительных путей (директория, в которой команда
    начнёт исполнение). Возвращается абсолютный разрешённый путь или ``None``,
    если перехода директории в команде нет.
    """
    matches = list(CD_RE.finditer(command or ""))
    if not matches:
        return None
    target = matches[-1].group(1).strip().strip('"').strip("'")
    if not target:
        return str(Path.home())
    path = Path(target).expanduser()
    if not path.is_absolute():
        path = Path(cwd) / path
    return str(path.resolve())
