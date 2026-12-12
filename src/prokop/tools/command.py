"""Инструмент ``run_command``: одна команда терминала через бэкенд.

Набор ``coding``: инструмент включается явно, в ``core`` его нет. Политику
команды (``DENY``/``ASK``/allow) применяет диспетчер до вызова обработчика
(``prokop.tools.dispatcher``) и пишет решение в журнал безопасности; здесь —
только исполнение на терминальном бэкенде и упаковка результата.

Одна команда — один новый процесс; состояние окружения и текущая директория
переживают спавны силами бэкенда.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from prokop.backends.config import backend_config_from_dict, resolve_backend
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

SCHEMA: dict[str, Any] = {
    "description": (
        "Выполнить одну команду оболочки в терминальном бэкенде и вернуть "
        "код выхода, stdout и stderr. Опасные и запрещённые команды "
        "отклоняются политикой безопасности до исполнения."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Команда оболочки (одна строка).",
            },
            "cwd": {
                "type": "string",
                "description": "Рабочая директория команды (по умолчанию — текущая).",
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


def _error(message: str) -> str:
    return json.dumps({"ok": False, "error": message}, ensure_ascii=False)


def _seconds(value: Optional[float]) -> float:
    """Таймаут команды: значение по умолчанию с потолком."""
    if value is None:
        return DEFAULT_TIMEOUT
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    return max(0.1, min(seconds, MAX_TIMEOUT))


def handle_run_command(
    command: str = "",
    cwd: Optional[str] = None,
    timeout: Optional[float] = None,
    **_extra: Any,
) -> str:
    """Обработчик инструмента ``run_command``.

    Политика безопасности уже применена диспетчером; здесь только запуск.
    """
    text = str(command or "").strip()
    if not text:
        return _error("пустая команда")

    seconds = _seconds(timeout)
    backend = resolve_backend(
        backend_config_from_dict({"workdir": cwd, "timeout": seconds})
    )
    result = backend.run(text, cwd=cwd, timeout=seconds)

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
