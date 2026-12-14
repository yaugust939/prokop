"""Инструмент ``run_command``: одна команда терминала без оболочки.

Набор ``coding``: инструмент включается явно, в ``core`` его нет. Политику
команды (``DENY``/``ASK``/allow) применяет диспетчер до вызова обработчика
(``prokop.tools.dispatcher``) и пишет решение в журнал безопасности; здесь —
разбор argv, ограничение рабочего каталога, исполнение и упаковка результата.

Каждый вызов создаёт новый бэкенд, поэтому ``cd`` из прошлого вызова не
сохраняется: рабочий каталог передаётся аргументом ``cwd`` (внутри рабочего
корня). Бэкенд выбирается секцией ``backends`` профиля (``local``, ``docker``
или ``ssh``) через :func:`prokop.backends.config.backend_from_profile`: тихого
отката на локальное исполнение нет. Команда в виде строки разбирается
``shlex``; shell-метасимволы запрещены — строка не передаётся оболочке.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from pathlib import Path
from typing import Any, Optional

from prokop.backends.base import TerminalBackend
from prokop.backends.config import backend_from_profile
from prokop.backends.errors import InfrastructureError
from prokop.backends.result import DEFAULT_MAX_OUTPUT_CHARS, truncate_output
from prokop.tools.registry import ToolRegistry, get_registry, register

#: Имя набора инструментов: команды доступны только в ``coding``.
TOOLSET = "coding"

#: Имя инструмента.
TOOL_NAME = "run_command"

#: Таймаут по умолчанию и его потолок (секунды).
DEFAULT_TIMEOUT = 120.0
MAX_TIMEOUT = 600.0

#: Лимит результата инструмента (символы).
RESULT_LIMIT = 20000

#: Переменная окружения с корнем рабочего пространства агента.
WORKSPACE_ENV = "PROKOP_WORKSPACE"

#: Shell-метасимволы: без оболочки они бессмысленны и опасны.
_SHELL_META = re.compile(r"[;|&`<>]|\$\(|\n")

#: Подсказка к инфраструктурному сбою бэкенда: что чинить в конфигурации.
BACKEND_HINT = (
    "проверьте секцию backends профиля: Docker должен быть включён "
    "(backends.enabled: true) и доступен, либо верните локальный режим "
    "(backends.type: local)"
)

#: Подсказка к сбою ssh-бэкенда: хост, ключ и клиент, без отката на local.
SSH_BACKEND_HINT = (
    "проверьте секцию backends.ssh профиля (host, user, identity_file, "
    "known_hosts, remote_workdir), доступность клиента ssh и ключ хоста; "
    "тихого отката на локальное исполнение нет — вернуть его можно только "
    "явно: backends.type: local"
)

SCHEMA: dict[str, Any] = {
    "description": (
        "Выполнить одну команду без оболочки: argv-список (предпочтительно) "
        "или строка, которая разбирается shlex. Метасимволы оболочки, выход "
        "за рабочий корень и опасные команды отклоняются."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": ["string", "array"],
                "items": {"type": "string"},
                "description": (
                    "Команда: argv-список или строка без shell-метасимволов."
                ),
            },
            "cwd": {
                "type": "string",
                "description": "Рабочий каталог внутри рабочего корня.",
            },
            "timeout": {
                "type": "number",
                "description": (
                    f"Таймаут в секундах (по умолчанию {DEFAULT_TIMEOUT:g}, "
                    f"потолок {MAX_TIMEOUT:g})."
                ),
            },
        },
        "required": ["command"],
    },
}


class CommandRefused(ValueError):
    """Команда не прошла локальные ограничения инструмента."""


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _backend_error(message: str) -> str:
    """Инфраструктурный сбой бэкенда: причина и подсказка, без отката на local.

    Подсказка выбирается по тому, какой бэкенд назван в причине: иначе
    выключенный ssh получил бы совет про Docker и увёл пользователя не туда.
    """
    lowered = message.lower()
    if "docker" in lowered:
        hint = BACKEND_HINT
    elif "ssh" in lowered:
        hint = SSH_BACKEND_HINT
    else:
        hint = "проверьте окружение исполнения команд (терминал, права, PATH)"
    return json.dumps(
        {"ok": False, "error": message, "hint": hint}, ensure_ascii=False
    )


def _seconds(value: Optional[float]) -> float:
    """Таймаут команды: значение по умолчанию с потолком."""
    if value is None:
        return DEFAULT_TIMEOUT
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(0.1, min(seconds, MAX_TIMEOUT))


def workspace_root() -> Path:
    """Корень рабочего пространства: ``PROKOP_WORKSPACE`` или текущий каталог."""
    raw = os.environ.get(WORKSPACE_ENV)
    base = Path(raw).expanduser() if raw else Path.cwd()
    try:
        return base.resolve()
    except OSError:  # pragma: no cover — resolve почти всегда работает
        return base.absolute()


def resolve_cwd(cwd: Optional[str]) -> Path:
    """Каталог команды: существует и лежит внутри рабочего корня."""
    root = workspace_root()
    target = Path(cwd).expanduser() if cwd else root
    if not target.is_absolute():
        target = root / target
    try:
        resolved = target.resolve()
    except OSError as exc:
        raise CommandRefused(f"рабочий каталог недоступен: {cwd}") from exc
    if resolved != root and root not in resolved.parents:
        raise CommandRefused(f"cwd вне рабочего корня: {cwd}")
    if not resolved.is_dir():
        raise CommandRefused(f"рабочий каталог не найден: {cwd}")
    return resolved


def parse_argv(command: Any) -> list[str]:
    """Команда → argv без оболочки; строка с метасимволами отклоняется."""
    if isinstance(command, str):
        text = command.strip()
        if not text:
            raise CommandRefused("пустая команда")
        match = _SHELL_META.search(text)
        if match:
            raise CommandRefused(
                f"shell-метасимвол {match.group(0)!r} запрещён: "
                "передайте argv-список и одну команду"
            )
        try:
            argv = shlex.split(text, posix=True)
        except ValueError as exc:
            raise CommandRefused(f"команда не разбирается: {exc}") from exc
    elif isinstance(command, (list, tuple)):
        argv = [str(item) for item in command]
    else:
        raise CommandRefused("command должен быть строкой или списком строк")
    if not argv or not argv[0].strip():
        raise CommandRefused("пустая команда")
    if any("\x00" in part for part in argv):
        raise CommandRefused("NUL в аргументе недопустим")
    return argv


def handle_run_command(
    command: Any = "",
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    **_extra: Any,
) -> str:
    """Обработчик инструмента ``run_command``.

    Политика безопасности уже применена диспетчером; здесь только разбор
    argv, проверка каталога и запуск без оболочки.
    """
    try:
        argv = parse_argv(command)
        directory = resolve_cwd(cwd)
    except CommandRefused as exc:
        return _error(str(exc))

    seconds = _seconds(timeout)
    try:
        backend: TerminalBackend = backend_from_profile(
            workdir=str(workspace_root()), timeout=seconds
        )
        result = backend.run_argv(argv, cwd=str(directory), timeout=seconds)
    except InfrastructureError as exc:
        return _backend_error(str(exc))

    output, output_cut = truncate_output(result.output, DEFAULT_MAX_OUTPUT_CHARS)
    stderr, stderr_cut = truncate_output(result.stderr, 2000)
    payload: dict[str, Any] = {
        "ok": result.ok,
        "exit_code": result.exit_code,
        "output": output,
        "stderr": stderr,
        "truncated": bool(result.truncated or output_cut or stderr_cut),
        "timed_out": bool(result.timed_out),
    }
    # Поле backend появляется только для не-локального исполнения: старые
    # потребители ответа инструмента не видят новых ключей.
    if backend.name != "local":
        payload["backend"] = backend.name
    if result.dump_path:
        payload["dump_path"] = result.dump_path
    return json.dumps(payload, ensure_ascii=False)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать ``run_command`` в реестре (идемпотентно)."""
    reg = registry or get_registry()
    if reg.get(TOOL_NAME) is not None:
        return
    register(
        TOOL_NAME,
        TOOLSET,
        SCHEMA,
        handle_run_command,
        result_limit=RESULT_LIMIT,
        registry=reg,
    )


register_tools()
