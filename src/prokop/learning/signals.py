"""Признаки «сложного хода» — вход learning loop (M-3).

Шесть независимых признаков; ход считается значимым (кандидат в навык), если
сработало не меньше :data:`SIGNAL_THRESHOLD`:

============ =====================================================
``api_calls``      ≥ 5 ответов модели за ход;
``tool_calls``     ≥ 8 вызовов инструментов;
``unique_tools``   ≥ 3 разных инструмента;
``recovered_error``ошибка инструмента → успешный повтор того же;
``repeats``        ≥ 3 вызова одного инструмента;
``agent_marked``   успешный ``skill_manage`` (агент сам пометил знание).
============ =====================================================

Признаки считаются по истории сообщений, а не по счётчикам ``TurnResult``:
хук конца хода получает только сообщения, а CLI может передать фактическое
число вызовов модели отдельно.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from prokop.learning.nudge import is_nudge_message

#: Сколько признаков должно сработать, чтобы ход стал кандидатом в навык.
SIGNAL_THRESHOLD = 2

API_CALLS_MIN = 5
TOOL_CALLS_MIN = 8
UNIQUE_TOOLS_MIN = 3
REPEATS_MIN = 3

#: Инструмент, которым агент сам помечает знание как навык.
AGENT_MARK_TOOL = "skill_manage"

#: Маркер ошибки инструмента (см. ``prokop.tools.dispatcher``).
TOOL_ERROR_MARKER = "[TOOL_ERROR]"

#: Порядок признаков в отчёте и в ключе дедупликации.
FEATURES = (
    "api_calls",
    "tool_calls",
    "unique_tools",
    "recovered_error",
    "repeats",
    "agent_marked",
)


def _field(message: Any, name: str, default: Any = None) -> Any:
    """Поле сообщения: поддержка ``Message`` и сырого словаря."""
    if isinstance(message, dict):
        return message.get(name, default)
    return getattr(message, name, default)


def _content(message: Any) -> str:
    value = _field(message, "content")
    return value if isinstance(value, str) else ""


def is_tool_error(message: Any) -> bool:
    """Ошибка ли это инструмента (маркер диспетчера или ``{"error": ...}``)."""
    text = _content(message).strip()
    if not text:
        return False
    if TOOL_ERROR_MARKER in text:
        return True
    if not text.startswith("{"):
        return False
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and bool(data.get("error"))


def tool_messages(messages: Iterable[Any]) -> list[Any]:
    """Tool-сообщения хода без nudge-сообщений."""
    return [
        message
        for message in messages
        if _field(message, "role") == "tool" and not is_nudge_message(message)
    ]


def tool_sequence(messages: Iterable[Any]) -> list[str]:
    """Последовательность имён инструментов в порядке вызовов."""
    return [str(_field(message, "tool_name") or "") for message in tool_messages(messages)]


def normalize_sequence(sequence: Iterable[str]) -> list[str]:
    """Нормализовать последовательность инструментов для дедупликации.

    Имена приводятся к нижнему регистру, пустые отбрасываются, подряд идущие
    повторы схлопываются: ``read, read, edit`` и ``read, edit`` — один и тот
    же «маршрут работы» для целей дедупликации.
    """
    normalized: list[str] = []
    for name in sequence:
        value = str(name or "").strip().lower()
        if not value:
            continue
        if normalized and normalized[-1] == value:
            continue
        normalized.append(value)
    return normalized


@dataclass(frozen=True)
class Signals:
    """Снимок признаков одного хода."""

    api_calls: int = 0
    tool_calls: int = 0
    unique_tools: int = 0
    recovered_error: bool = False
    repeats: int = 0
    agent_marked: bool = False
    tools: tuple[str, ...] = ()

    @property
    def hits(self) -> dict[str, bool]:
        return {
            "api_calls": self.api_calls >= API_CALLS_MIN,
            "tool_calls": self.tool_calls >= TOOL_CALLS_MIN,
            "unique_tools": self.unique_tools >= UNIQUE_TOOLS_MIN,
            "recovered_error": self.recovered_error,
            "repeats": self.repeats >= REPEATS_MIN,
            "agent_marked": self.agent_marked,
        }

    @property
    def features(self) -> tuple[str, ...]:
        """Сработавшие признаки в стабильном порядке."""
        hits = self.hits
        return tuple(name for name in FEATURES if hits[name])

    @property
    def score(self) -> int:
        return len(self.features)

    @property
    def significant(self) -> bool:
        """Ход достоин кандидата в навык."""
        return self.score >= SIGNAL_THRESHOLD

    @property
    def reason(self) -> str:
        """Причина кандидата: сработавшие признаки через ``+``."""
        return "+".join(self.features)

    def as_dict(self) -> dict[str, Any]:
        return {
            "api_calls": self.api_calls,
            "tool_calls": self.tool_calls,
            "unique_tools": self.unique_tools,
            "recovered_error": self.recovered_error,
            "repeats": self.repeats,
            "agent_marked": self.agent_marked,
            "score": self.score,
            "features": list(self.features),
            "tools": list(self.tools),
        }


def analyze_messages(messages: Iterable[Any], *, api_calls: Optional[int] = None) -> Signals:
    """Посчитать признаки хода по истории сообщений.

    ``api_calls`` — фактическое число вызовов модели из ``TurnResult``; если не
    передано, берётся число ассистентских сообщений (по одному на ответ).
    """
    messages = list(messages or [])

    assistant_calls = sum(1 for message in messages if _field(message, "role") == "assistant")
    calls = int(api_calls) if api_calls is not None else assistant_calls
    calls = max(0, calls)

    tools = tool_messages(messages)
    names = [str(_field(message, "tool_name") or "") for message in tools]
    present = [name for name in names if name]

    counts: dict[str, int] = {}
    for name in present:
        counts[name] = counts.get(name, 0) + 1

    errored: set[str] = set()
    recovered = False
    for message, name in zip(tools, names):
        if not name:
            continue
        if is_tool_error(message):
            errored.add(name)
        elif name in errored:
            # Ошибка была, теперь тот же инструмент отработал успешно.
            recovered = True

    agent_marked = any(
        name == AGENT_MARK_TOOL and not is_tool_error(message)
        for message, name in zip(tools, names)
        if name
    )

    return Signals(
        api_calls=calls,
        tool_calls=len(present),
        unique_tools=len(counts),
        recovered_error=recovered,
        repeats=max(counts.values(), default=0),
        agent_marked=agent_marked,
        tools=tuple(normalize_sequence(present)),
    )
