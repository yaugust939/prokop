"""Диспетчеризация вызовов инструментов.

Маршрутизирует вызовы модели к обработчикам. Ошибки унифицируются в
формат с маркером, обрезаются по лимиту и очищаются от структурных
токенов. Ошибки контракта (не-JSON результат) превращаются в ошибки.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional

from prokop.logging_setup import get_logger
from prokop.tools.registry import Tool, ToolRegistry, get_registry, validate_result

log = get_logger("tools.dispatcher")

#: Маркер ошибки в результате инструмента.
TOOL_ERROR_MARKER = "[TOOL_ERROR]"

#: Структурные токены, вычищаемые из ошибок.
_STRUCTURAL_RE = re.compile(
    r"(</?[a-zA-Z][a-zA-Z0-9_:-]*>|<!\[CDATA\[|\]\]>|```)",
)

#: Колбэк подтверждения опасных операций.
ApprovalCallback = Callable[[str, str], Awaitable[bool]]


class ToolDispatchError(Exception):
    """Ошибка исполнения инструмента."""


def _format_error(message: str, limit: int) -> str:
    """Унифицировать ошибку: маркер, очистка, обрезка."""
    cleaned = _STRUCTURAL_RE.sub("", message)
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1] + "…"
    return json.dumps({"error": f"{TOOL_ERROR_MARKER} {cleaned}"}, ensure_ascii=False)


def _command_text(args: dict[str, Any]) -> Optional[str]:
    """Текст команды для политики и аудита: строка или argv-список."""
    value = args.get("command")
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return " ".join(str(part) for part in value)
    return None


#: Маскировка секретов в команде перед записью в аудит (не перед запуском).
_SECRET_REPLACERS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)(--?[\w-]*(?:token|key|secret|password)[\w-]*(?:\s+|=)\s*)(\S+)"
        ),
        r"\1***",
    ),
    (
        re.compile(r"(?i)\b([A-Z0-9_]*(?:TOKEN|KEY|SECRET|PASSWORD)[A-Z0-9_]*=)(\S+)"),
        r"\1***",
    ),
    (re.compile(r"(?i)(Bearer\s+)([A-Za-z0-9._~+/=-]+)"), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "sk-***"),
    (re.compile(r"\bghp_[A-Za-z0-9]{10,}"), "ghp-***"),
)


def mask_command(command: str) -> str:
    """Скрыть значения секретов в команде (для аудита, не для исполнения)."""
    masked = command or ""
    for pattern, replacement in _SECRET_REPLACERS:
        masked = pattern.sub(replacement, masked)
    return masked


async def handle_function_call(
    name: str,
    args: dict[str, Any],
    *,
    registry: Optional[ToolRegistry] = None,
    approval: Optional[ApprovalCallback] = None,
) -> str:
    """Выполнить вызов инструмента и вернуть JSON-строку результата.

    Перед вызовом применяется коэрция аргументов по схеме. Если инструмент
    требует одобрения (см. ``safety``), вызывается ``approval``; отказ
    превращается в ошибку.
    """
    from prokop.security.audit import get_audit
    from prokop.security.policy import Decision, get_policy
    from prokop.tools.coercion import coerce_arguments

    reg = registry or get_registry()
    tool = reg.get(name)
    if tool is None:
        return _format_error(f"неизвестный инструмент: {name}", 2000)

    args = coerce_arguments(args, tool.openai_schema()["function"]["parameters"])

    command_text = _command_text(args)
    if name == "run_command" and command_text is not None:
        decision = get_policy().check_command(command_text)
        # В аудит — команда с замаскированными секретами: токены не храним.
        get_audit().record(
            replace(decision, subject=mask_command(decision.subject)),
            source=f"tool:{name}",
        )
        if decision.decision is Decision.DENY:
            return _format_error(f"команда запрещена политикой: {decision.reason}", 2000)
        if decision.decision is Decision.ASK:
            if approval is None or not await approval(name, command_text):
                return _format_error("команда не одобрена пользователем", 2000)

    handler = tool.handler
    try:
        if tool.is_async or inspect.iscoroutinefunction(handler):
            result = await handler(**args)
        else:
            result = handler(**args)
        return validate_result(result)
    except (TypeError, ValueError) as exc:
        return _format_error(f"ошибка контракта: {exc}", tool.result_limit)
    except Exception as exc:  # noqa: BLE001 — любую ошибку инструмента унифицируем
        log.warning("Инструмент %s завершился ошибкой: %s", name, exc)
        return _format_error(str(exc), tool.result_limit)
