"""Настройки памяти 3.0 (секции ``memory.sessions`` и ``memory.sources``).

Обе секции — opt-in: по умолчанию выключены (``enabled: false``), поэтому
поведение 0.18.1 сохраняется байт-в-байт: журнал сообщений не пишется,
саммари и recall не собираются, источниковая память не ведётся, набор
инструментов памяти не меняется.

Схема секций::

    memory:
      sessions:
        enabled: false
        journal: true
        summaries: true
        summary_max_chars: 1200
        recall_limit: 5
        recall_budget_chars: 800
        tool_summary_chars: 600
        message_max_chars: 20000
        max_messages_per_session: 5000
        retention_days: 0
      sources:
        enabled: false
        inject: true
        inject_dm: false
        prompt_budget_chars: 600
        max_participants_in_prompt: 10
        max_sources: 500
        max_participants: 2000
        chat_info: true
        retention_days: 0

Разбор строгий, как в соседних секциях (``web``/``tasks``): неизвестный ключ
или неверный тип — :class:`prokop.config.ConfigError`. Числовые значения вне
диапазона не отвергаются, а зажимаются в границы (безопасное значение
важнее точного числа из опечатки).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any

from prokop.config import ConfigError
from prokop.security.redact import mask_text

# --- значения по умолчанию ------------------------------------------------

DEFAULT_SESSIONS_ENABLED = False
DEFAULT_JOURNAL = True
DEFAULT_SUMMARIES = True
DEFAULT_SUMMARY_MAX_CHARS = 1200
DEFAULT_RECALL_LIMIT = 5
DEFAULT_RECALL_BUDGET_CHARS = 800
DEFAULT_TOOL_SUMMARY_CHARS = 600
DEFAULT_MESSAGE_MAX_CHARS = 20000
DEFAULT_MAX_MESSAGES_PER_SESSION = 5000
DEFAULT_SESSIONS_RETENTION_DAYS = 0

DEFAULT_SOURCES_ENABLED = False
DEFAULT_INJECT = True
DEFAULT_INJECT_DM = False
DEFAULT_PROMPT_BUDGET_CHARS = 600
DEFAULT_MAX_PARTICIPANTS_IN_PROMPT = 10
DEFAULT_MAX_SOURCES = 500
DEFAULT_MAX_PARTICIPANTS = 2000
DEFAULT_CHAT_INFO = True
DEFAULT_SOURCES_RETENTION_DAYS = 0

# --- диапазоны значений (min, max) ---------------------------------------

SUMMARY_MAX_CHARS_RANGE = (200, 20000)
RECALL_LIMIT_RANGE = (1, 50)
RECALL_BUDGET_CHARS_RANGE = (100, 20000)
TOOL_SUMMARY_CHARS_RANGE = (50, 10000)
MESSAGE_MAX_CHARS_RANGE = (100, 200000)
MAX_MESSAGES_PER_SESSION_RANGE = (1, 1_000_000)
RETENTION_DAYS_RANGE = (0, 3650)
PROMPT_BUDGET_CHARS_RANGE = (100, 20000)
MAX_PARTICIPANTS_IN_PROMPT_RANGE = (0, 100)
MAX_SOURCES_RANGE = (1, 100000)
MAX_PARTICIPANTS_RANGE = (1, 100000)

#: Ключи секции ``memory.sessions``.
SESSIONS_KEYS = frozenset(
    {
        "enabled",
        "journal",
        "summaries",
        "summary_max_chars",
        "recall_limit",
        "recall_budget_chars",
        "tool_summary_chars",
        "message_max_chars",
        "max_messages_per_session",
        "retention_days",
    }
)

#: Ключи секции ``memory.sources``.
SOURCES_KEYS = frozenset(
    {
        "enabled",
        "inject",
        "inject_dm",
        "prompt_budget_chars",
        "max_participants_in_prompt",
        "max_sources",
        "max_participants",
        "chat_info",
        "retention_days",
    }
)


def _shown(value: Any) -> str:
    """Безопасное представление значения в тексте ошибки."""
    return mask_text(repr(value))


def _as_bool(
    value: Any, *, name: str, default: bool, prefix: str
) -> bool:
    """Строгий логический флаг: только ``bool`` (строка/число — ошибка)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    raise ConfigError(
        f"{prefix}.{name}: ожидается логическое значение, получено {_shown(value)}"
    )


def _as_int(
    value: Any,
    *,
    name: str,
    default: int,
    minimum: int,
    maximum: int,
    prefix: str,
) -> int:
    """Строгое целое с зажимом в диапазон ``minimum..maximum``."""
    if value is None:
        return default
    if isinstance(value, bool):
        raise ConfigError(
            f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}"
        )
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ConfigError(
                f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}"
            )
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise ConfigError(
            f"{prefix}.{name}: ожидается целое число, получено {_shown(value)}"
        )
    if number < minimum:
        return minimum
    if number > maximum:
        return maximum
    return number


@dataclass(frozen=True)
class SessionsConfig:
    """Настройки журнала сообщений, саммари и recall (``memory.sessions``)."""

    enabled: bool = DEFAULT_SESSIONS_ENABLED
    journal: bool = DEFAULT_JOURNAL
    summaries: bool = DEFAULT_SUMMARIES
    summary_max_chars: int = DEFAULT_SUMMARY_MAX_CHARS
    recall_limit: int = DEFAULT_RECALL_LIMIT
    recall_budget_chars: int = DEFAULT_RECALL_BUDGET_CHARS
    tool_summary_chars: int = DEFAULT_TOOL_SUMMARY_CHARS
    message_max_chars: int = DEFAULT_MESSAGE_MAX_CHARS
    max_messages_per_session: int = DEFAULT_MAX_MESSAGES_PER_SESSION
    retention_days: int = DEFAULT_SESSIONS_RETENTION_DAYS

    def to_dict(self) -> dict[str, Any]:
        """Представление секции словарём (все ключи, включая умолчания)."""
        return asdict(self)


@dataclass(frozen=True)
class SourcesConfig:
    """Настройки памяти источников (``memory.sources``)."""

    enabled: bool = DEFAULT_SOURCES_ENABLED
    inject: bool = DEFAULT_INJECT
    inject_dm: bool = DEFAULT_INJECT_DM
    prompt_budget_chars: int = DEFAULT_PROMPT_BUDGET_CHARS
    max_participants_in_prompt: int = DEFAULT_MAX_PARTICIPANTS_IN_PROMPT
    max_sources: int = DEFAULT_MAX_SOURCES
    max_participants: int = DEFAULT_MAX_PARTICIPANTS
    chat_info: bool = DEFAULT_CHAT_INFO
    retention_days: int = DEFAULT_SOURCES_RETENTION_DAYS

    def to_dict(self) -> dict[str, Any]:
        """Представление секции словарём (все ключи, включая умолчания)."""
        return asdict(self)


def sessions_config_from_dict(data: Any) -> SessionsConfig:
    """Строго разобрать секцию ``memory.sessions``.

    ``None`` — значения по умолчанию (журнал выключен). Не-словарь,
    неизвестный ключ и неверный тип — :class:`prokop.config.ConfigError`.
    Числовые значения зажимаются в допустимые диапазоны.
    """
    if data is None:
        return SessionsConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "memory.sessions: ожидается словарь, получено "
            f"{type(data).__name__}: задайте memory.sessions: {{enabled: false}}"
        )
    unknown = sorted(str(key) for key in data if key not in SESSIONS_KEYS)
    if unknown:
        raise ConfigError(f"memory.sessions.{unknown[0]}: неизвестный ключ")

    prefix = "memory.sessions"
    return SessionsConfig(
        enabled=_as_bool(
            data.get("enabled"), name="enabled",
            default=DEFAULT_SESSIONS_ENABLED, prefix=prefix,
        ),
        journal=_as_bool(
            data.get("journal"), name="journal",
            default=DEFAULT_JOURNAL, prefix=prefix,
        ),
        summaries=_as_bool(
            data.get("summaries"), name="summaries",
            default=DEFAULT_SUMMARIES, prefix=prefix,
        ),
        summary_max_chars=_as_int(
            data.get("summary_max_chars"), name="summary_max_chars",
            default=DEFAULT_SUMMARY_MAX_CHARS,
            minimum=SUMMARY_MAX_CHARS_RANGE[0], maximum=SUMMARY_MAX_CHARS_RANGE[1],
            prefix=prefix,
        ),
        recall_limit=_as_int(
            data.get("recall_limit"), name="recall_limit",
            default=DEFAULT_RECALL_LIMIT,
            minimum=RECALL_LIMIT_RANGE[0], maximum=RECALL_LIMIT_RANGE[1],
            prefix=prefix,
        ),
        recall_budget_chars=_as_int(
            data.get("recall_budget_chars"), name="recall_budget_chars",
            default=DEFAULT_RECALL_BUDGET_CHARS,
            minimum=RECALL_BUDGET_CHARS_RANGE[0], maximum=RECALL_BUDGET_CHARS_RANGE[1],
            prefix=prefix,
        ),
        tool_summary_chars=_as_int(
            data.get("tool_summary_chars"), name="tool_summary_chars",
            default=DEFAULT_TOOL_SUMMARY_CHARS,
            minimum=TOOL_SUMMARY_CHARS_RANGE[0], maximum=TOOL_SUMMARY_CHARS_RANGE[1],
            prefix=prefix,
        ),
        message_max_chars=_as_int(
            data.get("message_max_chars"), name="message_max_chars",
            default=DEFAULT_MESSAGE_MAX_CHARS,
            minimum=MESSAGE_MAX_CHARS_RANGE[0], maximum=MESSAGE_MAX_CHARS_RANGE[1],
            prefix=prefix,
        ),
        max_messages_per_session=_as_int(
            data.get("max_messages_per_session"), name="max_messages_per_session",
            default=DEFAULT_MAX_MESSAGES_PER_SESSION,
            minimum=MAX_MESSAGES_PER_SESSION_RANGE[0],
            maximum=MAX_MESSAGES_PER_SESSION_RANGE[1],
            prefix=prefix,
        ),
        retention_days=_as_int(
            data.get("retention_days"), name="retention_days",
            default=DEFAULT_SESSIONS_RETENTION_DAYS,
            minimum=RETENTION_DAYS_RANGE[0], maximum=RETENTION_DAYS_RANGE[1],
            prefix=prefix,
        ),
    )


def sources_config_from_dict(data: Any) -> SourcesConfig:
    """Строго разобрать секцию ``memory.sources``.

    ``None`` — значения по умолчанию (память источников выключена). Не-словарь,
    неизвестный ключ и неверный тип — :class:`prokop.config.ConfigError`.
    Числовые значения зажимаются в допустимые диапазоны.
    """
    if data is None:
        return SourcesConfig()
    if not isinstance(data, dict):
        raise ConfigError(
            "memory.sources: ожидается словарь, получено "
            f"{type(data).__name__}: задайте memory.sources: {{enabled: false}}"
        )
    unknown = sorted(str(key) for key in data if key not in SOURCES_KEYS)
    if unknown:
        raise ConfigError(f"memory.sources.{unknown[0]}: неизвестный ключ")

    prefix = "memory.sources"
    return SourcesConfig(
        enabled=_as_bool(
            data.get("enabled"), name="enabled",
            default=DEFAULT_SOURCES_ENABLED, prefix=prefix,
        ),
        inject=_as_bool(
            data.get("inject"), name="inject",
            default=DEFAULT_INJECT, prefix=prefix,
        ),
        inject_dm=_as_bool(
            data.get("inject_dm"), name="inject_dm",
            default=DEFAULT_INJECT_DM, prefix=prefix,
        ),
        prompt_budget_chars=_as_int(
            data.get("prompt_budget_chars"), name="prompt_budget_chars",
            default=DEFAULT_PROMPT_BUDGET_CHARS,
            minimum=PROMPT_BUDGET_CHARS_RANGE[0],
            maximum=PROMPT_BUDGET_CHARS_RANGE[1],
            prefix=prefix,
        ),
        max_participants_in_prompt=_as_int(
            data.get("max_participants_in_prompt"), name="max_participants_in_prompt",
            default=DEFAULT_MAX_PARTICIPANTS_IN_PROMPT,
            minimum=MAX_PARTICIPANTS_IN_PROMPT_RANGE[0],
            maximum=MAX_PARTICIPANTS_IN_PROMPT_RANGE[1],
            prefix=prefix,
        ),
        max_sources=_as_int(
            data.get("max_sources"), name="max_sources",
            default=DEFAULT_MAX_SOURCES,
            minimum=MAX_SOURCES_RANGE[0], maximum=MAX_SOURCES_RANGE[1],
            prefix=prefix,
        ),
        max_participants=_as_int(
            data.get("max_participants"), name="max_participants",
            default=DEFAULT_MAX_PARTICIPANTS,
            minimum=MAX_PARTICIPANTS_RANGE[0], maximum=MAX_PARTICIPANTS_RANGE[1],
            prefix=prefix,
        ),
        chat_info=_as_bool(
            data.get("chat_info"), name="chat_info",
            default=DEFAULT_CHAT_INFO, prefix=prefix,
        ),
        retention_days=_as_int(
            data.get("retention_days"), name="retention_days",
            default=DEFAULT_SOURCES_RETENTION_DAYS,
            minimum=RETENTION_DAYS_RANGE[0], maximum=RETENTION_DAYS_RANGE[1],
            prefix=prefix,
        ),
    )


__all__ = [
    "DEFAULT_CHAT_INFO",
    "DEFAULT_INJECT",
    "DEFAULT_INJECT_DM",
    "DEFAULT_JOURNAL",
    "DEFAULT_MAX_MESSAGES_PER_SESSION",
    "DEFAULT_MAX_PARTICIPANTS",
    "DEFAULT_MAX_PARTICIPANTS_IN_PROMPT",
    "DEFAULT_MAX_SOURCES",
    "DEFAULT_MESSAGE_MAX_CHARS",
    "DEFAULT_PROMPT_BUDGET_CHARS",
    "DEFAULT_RECALL_BUDGET_CHARS",
    "DEFAULT_RECALL_LIMIT",
    "DEFAULT_SESSIONS_ENABLED",
    "DEFAULT_SESSIONS_RETENTION_DAYS",
    "DEFAULT_SOURCES_ENABLED",
    "DEFAULT_SOURCES_RETENTION_DAYS",
    "DEFAULT_SUMMARIES",
    "DEFAULT_SUMMARY_MAX_CHARS",
    "DEFAULT_TOOL_SUMMARY_CHARS",
    "MAX_MESSAGES_PER_SESSION_RANGE",
    "MAX_PARTICIPANTS_IN_PROMPT_RANGE",
    "MAX_PARTICIPANTS_RANGE",
    "MAX_SOURCES_RANGE",
    "MESSAGE_MAX_CHARS_RANGE",
    "PROMPT_BUDGET_CHARS_RANGE",
    "RECALL_BUDGET_CHARS_RANGE",
    "RECALL_LIMIT_RANGE",
    "RETENTION_DAYS_RANGE",
    "SESSIONS_KEYS",
    "SOURCES_KEYS",
    "SUMMARY_MAX_CHARS_RANGE",
    "TOOL_SUMMARY_CHARS_RANGE",
    "SessionsConfig",
    "SourcesConfig",
    "sessions_config_from_dict",
    "sources_config_from_dict",
]
