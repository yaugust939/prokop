"""Гейтвей и абстракция платформ (обвес).

Подсистемы: ключ сессии, нормализованное событие, контракт адаптера,
авторизация отправителя, защита от параллельных ходов, кэш агентов по
сессиям, подготовка ответа, оркестратор гейтвея, адаптеры платформ
(Telegram, MAX, VK), политика адресации, состояние профиля и рантайм
опроса. Реализовано по ``specs/gateway`` и ``specs/messaging`` без
обращения к эталону.
"""

from prokop.gateway.adapters import (
    ChatInfo,
    ErrorCategory,
    PlatformAdapter,
    PollingAdapter,
    SendError,
    SendResult,
    is_retryable,
)
from prokop.gateway.addressing import AddressDecision, AddressingPolicy, is_addressed
from prokop.gateway.auth import AuthDecision, SenderGate, UnauthorizedPolicy
from prokop.gateway.cache import AgentCache, ResponseCache
from prokop.gateway.config import (
    GatewayConfig,
    PlatformConfig,
    build_adapters,
    build_authorizer,
    gateway_config_from_dict,
)
from prokop.gateway.engine import Gateway, HandleOutcome, HandleResult
from prokop.gateway.events import (
    CONTROL_NEW,
    CONTROL_RESET,
    CONTROL_STOP,
    Author,
    InboundEvent,
    MessageType,
    Source,
    SystemEvent,
    parse_control_command,
)
from prokop.gateway.origin import (
    TurnOrigin,
    bind_turn_origin,
    current_turn_origin,
    origin_from_event,
    origin_from_session_key,
    reset_turn_origin,
)
from prokop.gateway.guard import Admit, SessionGuard, TurnMode
from prokop.gateway.hooks import TurnContext, TurnHooks, TurnVerdict
from prokop.gateway.keys import CHANNEL, DM, GROUP, session_key
from prokop.gateway.max import MaxAdapter
from prokop.gateway.response import (
    mask_secrets,
    prepare_response,
    replace_provider_errors,
    sanitize_surrogates,
    truncate,
)
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.gateway.telegram import TelegramAdapter
from prokop.gateway.vk import VkAdapter

__all__ = [
    # keys
    "DM",
    "GROUP",
    "CHANNEL",
    "session_key",
    # events
    "Author",
    "Source",
    "MessageType",
    "InboundEvent",
    "SystemEvent",
    "parse_control_command",
    "CONTROL_STOP",
    "CONTROL_NEW",
    "CONTROL_RESET",
    # origin
    "TurnOrigin",
    "bind_turn_origin",
    "current_turn_origin",
    "reset_turn_origin",
    "origin_from_session_key",
    "origin_from_event",
    # adapters
    "PlatformAdapter",
    "PollingAdapter",
    "SendResult",
    "SendError",
    "ErrorCategory",
    "ChatInfo",
    "is_retryable",
    # адаптеры платформ
    "TelegramAdapter",
    "MaxAdapter",
    "VkAdapter",
    # адресация
    "AddressingPolicy",
    "AddressDecision",
    "is_addressed",
    # config
    "GatewayConfig",
    "PlatformConfig",
    "gateway_config_from_dict",
    "build_adapters",
    "build_authorizer",
    # state / runtime
    "GatewayState",
    "GatewayRuntime",
    # auth
    "SenderGate",
    "AuthDecision",
    "UnauthorizedPolicy",
    # guard
    "SessionGuard",
    "TurnMode",
    "Admit",
    # cache
    "AgentCache",
    "ResponseCache",
    # response
    "sanitize_surrogates",
    "mask_secrets",
    "replace_provider_errors",
    "truncate",
    "prepare_response",
    # hooks
    "TurnContext",
    "TurnVerdict",
    "TurnHooks",
    # engine
    "Gateway",
    "HandleResult",
    "HandleOutcome",
]
