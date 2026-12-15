"""Hooks жизненного цикла PROKOP (0.14.0).

Наблюдатели регистрируются только кодом; команды/плагины из конфигурации не
исполняются. Пакет даёт неизменяемые события, реестр и асинхронный диспетчер с
ограниченной очередью, таймаутами, изоляцией ошибок и сливом при завершении.
"""

from prokop.hooks.config import (
    HooksConfig,
    hooks_config_from_dict,
)
from prokop.hooks.dispatcher import (
    HookDispatcher,
    HookError,
    HookRegistry,
)
from prokop.hooks.events import (
    EVENT_NAMES,
    ON_SESSION_END,
    ON_TOOL_RESULT,
    ON_TURN_END,
    OnSessionEnd,
    OnToolResult,
    OnTurnEnd,
    SessionEndEvent,
    ToolResultEvent,
    TurnEndEvent,
    event_type_of,
    on_session_end,
    on_tool_result,
    on_turn_end,
)

__all__ = [
    "EVENT_NAMES",
    "HookDispatcher",
    "HookError",
    "HookRegistry",
    "HooksConfig",
    "ON_SESSION_END",
    "ON_TOOL_RESULT",
    "ON_TURN_END",
    "OnSessionEnd",
    "OnToolResult",
    "OnTurnEnd",
    "SessionEndEvent",
    "ToolResultEvent",
    "TurnEndEvent",
    "event_type_of",
    "hooks_config_from_dict",
    "on_session_end",
    "on_tool_result",
    "on_turn_end",
]
