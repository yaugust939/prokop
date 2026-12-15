"""Схема событий трассы хода (версия 1).

Каждая строка JSONL-трассы — словарь с общими полями
``v, ts, session_id, turn_id, parent_turn_id, depth, seq, type`` и полезной
нагрузкой, зависящей от типа события. Неизвестная версия схемы (``v != 1``)
не интерпретируется молча: читатель/валидатор поднимает
:class:`TraceVersionError`.
"""

from __future__ import annotations

from typing import Any, Mapping

#: Версия схемы трассы.
TRACE_VERSION = 1

#: Допустимые типы событий.
EVENT_TYPES: tuple[str, ...] = (
    "turn_start",
    "model_call",
    "retry",
    "provider_switch",
    "tool_call",
    "compression",
    "hook_error",
    "turn_end",
)

#: Общие поля каждого события.
COMMON_FIELDS: tuple[str, ...] = (
    "v",
    "ts",
    "session_id",
    "turn_id",
    "parent_turn_id",
    "depth",
    "seq",
    "type",
)

#: Обязательные поля полезной нагрузки по типу события. Значения могут быть
#: ``None`` (например, ``key_id`` или токены, если провайдер не вернул usage),
#: но ключ обязан присутствовать.
REQUIRED_FIELDS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "turn_start": ("source", "provider", "model"),
    "model_call": (
        "provider",
        "model",
        "key_id",
        "attempt",
        "latency_ms",
        "tokens_in",
        "tokens_out",
        "finish_reason",
        "error_category",
    ),
    "retry": ("category", "delay_s", "attempt"),
    "provider_switch": ("from_provider", "to_provider", "reason"),
    "tool_call": (
        "tool",
        "decision",
        "duration_ms",
        "outcome",
        "result_size",
        "result_sha256",
        "message_id",
    ),
    "compression": ("messages_before", "messages_after", "tokens"),
    "hook_error": ("hook", "event", "error"),
    "turn_end": (
        "status",
        "iterations",
        "wall_s",
        "tokens_in",
        "tokens_out",
        "tool_calls",
        "retries",
        "provider_switches",
    ),
}

#: Псевдонимы для внешнего кода/документации.
EVENT_REQUIRED_FIELDS = REQUIRED_FIELDS_BY_TYPE
REQUIRED_FIELDS = REQUIRED_FIELDS_BY_TYPE


class TraceVersionError(ValueError):
    """Версия схемы трассы не поддерживается (``v != 1``)."""

    def __init__(self, version: Any, message: str | None = None) -> None:
        self.version = version
        super().__init__(
            message
            or f"неподдерживаемая версия трассы v={version!r}; ожидается v={TRACE_VERSION}"
        )


class TraceValidationError(ValueError):
    """Событие трассы не соответствует схеме (нет обязательного поля и т.п.)."""


def validate_event(event: Any) -> dict[str, Any]:
    """Проверить событие трассы и вернуть его без изменений.

    Проверяются: версия ``v == 1`` (:class:`TraceVersionError`), известный
    ``type``, наличие общих полей, тип ``seq``/``depth`` и обязательные поля
    нагрузки конкретного типа (:class:`TraceValidationError`).
    """
    if not isinstance(event, Mapping):
        raise TraceValidationError(
            f"событие трассы должно быть словарём, получено {type(event).__name__}"
        )
    version = event.get("v")
    if version != TRACE_VERSION:
        raise TraceVersionError(version)

    event_type = event.get("type")
    if event_type not in EVENT_TYPES:
        raise TraceValidationError(
            f"неизвестный тип события трассы {event_type!r}; "
            f"допустимы {', '.join(EVENT_TYPES)}"
        )

    missing_common = [
        field
        for field in COMMON_FIELDS
        if field not in event and field not in {"v", "type"}
    ]
    if missing_common:
        raise TraceValidationError(
            f"событие {event_type!r}: отсутствуют общие поля {', '.join(missing_common)}"
        )
    seq = event.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise TraceValidationError(
            f"событие {event_type!r}: seq должен быть целым >= 0, получено {seq!r}"
        )
    depth = event.get("depth")
    if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
        raise TraceValidationError(
            f"событие {event_type!r}: depth должен быть целым >= 0, получено {depth!r}"
        )

    required = REQUIRED_FIELDS_BY_TYPE.get(event_type, ())
    missing = [field for field in required if field not in event]
    if missing:
        raise TraceValidationError(
            f"событие {event_type!r}: отсутствуют обязательные поля {', '.join(missing)}"
        )
    return dict(event)


def make_event(
    event_type: str,
    *,
    session_id: str | None,
    turn_id: str | None,
    parent_turn_id: str | None = None,
    depth: int = 0,
    seq: int = 0,
    ts: str | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """Собрать и провалидировать событие трассы (удобно для тестов и встраивания)."""
    from datetime import datetime, timezone

    record: dict[str, Any] = {
        "v": TRACE_VERSION,
        "ts": ts or datetime.now(timezone.utc).isoformat(),
        "session_id": session_id,
        "turn_id": turn_id,
        "parent_turn_id": parent_turn_id,
        "depth": depth,
        "seq": seq,
        "type": event_type,
    }
    record.update(fields)
    return validate_event(record)


#: Псевдоним валидатора события.
validate_trace_event = validate_event


__all__ = [
    "COMMON_FIELDS",
    "EVENT_REQUIRED_FIELDS",
    "EVENT_TYPES",
    "REQUIRED_FIELDS",
    "REQUIRED_FIELDS_BY_TYPE",
    "TRACE_VERSION",
    "TraceValidationError",
    "TraceVersionError",
    "make_event",
    "validate_event",
    "validate_trace_event",
]
