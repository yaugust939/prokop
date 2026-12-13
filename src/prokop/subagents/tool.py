"""Инструмент делегирования (OpenAI function-calling).

Один инструмент с управляющими действиями: породить (одиночную цель или
пакет задач), список активных субагентов, подрулить, остановить.
Делегирование всегда асинхронно: вызов сразу возвращает идентификатор
делегирования и субагентов, результат приходит позже через очередь.

Движок не хранится в инструменте: схема собирается чистой
(``build_toolbelt(config)``), а действующий движок приходит из ``ContextVar``
на время хода (:func:`bind_engine`/:func:`reset_engine`). Так у каждого
ребёнка-оркестратора может быть свой движок со своей глубиной, а глобальная
сборка инструментов остаётся без состояния.
"""

from __future__ import annotations

import json
from contextvars import ContextVar, Token
from typing import Any, Awaitable, Callable, Optional

from prokop.tools.registry import Tool, ToolRegistry, get_registry

DELEGATION_TOOL_NAME = "delegate"

#: Набор инструментов, в который входит делегирование.
DELEGATION_TOOLSET = "subagents"

DELEGATION_TOOL_DESCRIPTION = (
    "Поручи подзадачу другому агенту или управляй активными субагентами. "
    "Действия: spawn — породить субагента (одиночная цель либо пакет задач, "
    "исполняемый параллельно); list — список активных субагентов; steer — "
    "подрулить субагента по id; stop — остановить субагента по id. "
    "Делегирование асинхронно: результат приходит отдельно."
)

DELEGATION_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action": {
            "type": "string",
            "enum": ["spawn", "list", "steer", "stop"],
            "description": "Управляющее действие.",
        },
        "goal": {
            "type": "string",
            "description": "Цель одной порождаемой задачи (для action=spawn).",
        },
        "context": {
            "type": "string",
            "description": "Дополнительный контекст для задачи.",
        },
        "role": {
            "type": "string",
            "enum": ["leaf", "orchestrator"],
            "description": "Роль субагента (по умолчанию leaf).",
        },
        "tasks": {
            "type": "array",
            "description": "Пакет задач для параллельного исполнения.",
            "items": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "context": {"type": "string"},
                    "role": {
                        "type": "string",
                        "enum": ["leaf", "orchestrator"],
                    },
                },
                "required": ["goal"],
            },
        },
        "subagent_id": {
            "type": "string",
            "description": "Идентификатор субагента (для action=steer/stop).",
        },
        "steer": {
            "type": "string",
            "description": "Текст подруливания (для action=steer).",
        },
    },
    "required": ["action"],
}

#: Действующий движок делегирования на время хода (у корня и у каждого ребёнка).
_ENGINE: ContextVar[Optional[Any]] = ContextVar("prokop_delegation_engine", default=None)


def bind_engine(engine: Any) -> Token:
    """Привязать движок к текущему контексту; вернуть токен для сброса."""
    return _ENGINE.set(engine)


def reset_engine(token: Optional[Token]) -> None:
    """Вернуть движок к прежнему значению (безопасно при чужом токене)."""
    if token is None:
        return
    try:
        _ENGINE.reset(token)
    except ValueError:  # токен из другого контекста — просто снимаем привязку
        _ENGINE.set(None)


def current_engine() -> Optional[Any]:
    """Действующий движок делегирования (``None`` — не подключён)."""
    return _ENGINE.get()


def delegation_tool_schema() -> dict[str, Any]:
    """Полная схема инструмента в формате OpenAI function-calling."""
    return {
        "type": "function",
        "function": {
            "name": DELEGATION_TOOL_NAME,
            "description": DELEGATION_TOOL_DESCRIPTION,
            "parameters": DELEGATION_PARAMETERS,
        },
    }


def build_delegation_handler(engine: Any = None) -> Callable[..., Awaitable[str]]:
    """Собрать обработчик инструмента.

    ``engine`` фиксирует движок намертво (совместимость и тесты); без него
    движок берётся из ``ContextVar`` в момент вызова — тогда один и тот же
    инструмент работает у родителя и у ребёнка-оркестратора.
    """

    async def handler(**kwargs: Any) -> str:
        active = engine if engine is not None else current_engine()
        if active is None:
            return json.dumps(
                {"ok": False, "error": "делегирование не подключено"},
                ensure_ascii=False,
            )
        action = kwargs.pop("action", "list")
        payload = await active.handle_action(action, **kwargs)
        return json.dumps(payload, ensure_ascii=False)

    return handler


def make_delegation_tool(engine: Any = None, *, toolset: str = "core") -> Tool:
    """Запись инструмента делегирования для реестра инструментов."""
    return Tool(
        name=DELEGATION_TOOL_NAME,
        toolset=toolset,
        schema={
            "description": DELEGATION_TOOL_DESCRIPTION,
            "parameters": DELEGATION_PARAMETERS,
        },
        handler=build_delegation_handler(engine),
        is_async=True,
    )


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Идемпотентно зарегистрировать делегирование в реестре (набор ``subagents``)."""
    reg = registry if registry is not None else get_registry()
    if reg.get(DELEGATION_TOOL_NAME) is not None:
        return
    reg.register(make_delegation_tool(toolset=DELEGATION_TOOLSET))
