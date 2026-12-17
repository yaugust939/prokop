"""Инструменты набора ``calendar`` (8 инструментов) для модели.

Инструменты: ``cal_calendars``, ``cal_events``, ``cal_event_get``,
``cal_today``, ``cal_week``, ``cal_create``, ``cal_update``, ``cal_delete``.
Схемы — объекты без массивов в ``type`` (GigaChat-совместимость);
обработчики ``async``, блокирующая работа — в ``asyncio.to_thread``; любая
ошибка → JSON ``{"error": "<имя инструмента>: ..."}`` без исключений наружу
и без секретов. Регистрация идемпотентна и выполняется на импорте.
Зависимости для тестов подменяются ``configure_calendar_tools`` /
``reset_calendar_tools``.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Optional

from prokop.calendar.config import (
    CalendarConfig,
    CalendarError,
    CalendarUsageError,
    calendar_config_from_dict,
    calendar_creds_path,
)
from prokop.calendar.service import CalendarService
from prokop.config import ConfigError
from prokop.logging_setup import get_logger
from prokop.security.redact import mask_text
from prokop.tools.registry import ToolRegistry, get_registry, register

log = get_logger("calendar.tools")

#: Имя набора инструментов.
TOOLSET = "calendar"

#: Имена инструментов.
CAL_CALENDARS = "cal_calendars"
CAL_EVENTS = "cal_events"
CAL_EVENT_GET = "cal_event_get"
CAL_TODAY = "cal_today"
CAL_WEEK = "cal_week"
CAL_CREATE = "cal_create"
CAL_UPDATE = "cal_update"
CAL_DELETE = "cal_delete"

#: Лимиты аргументов.
QUERY_MAX_LENGTH = 200
LIMIT_MIN = 1
LIMIT_MAX = 500
DAYS_MIN = 1
DAYS_MAX = 60
REMINDERS_MAX = 5
REMINDER_MIN = 0
REMINDER_MAX = 43_200
UID_PATTERN = r"^[A-Za-z0-9._@\-]{1,200}$"

#: Лимиты результата инструментов (символы).
RESULT_LIMIT_CALENDARS = 20_000
RESULT_LIMIT_EVENTS = 100_000
RESULT_LIMIT_EVENT = 50_000
RESULT_LIMIT_SHORT = 20_000

_REMINDERS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "integer", "minimum": REMINDER_MIN, "maximum": REMINDER_MAX},
    "maxItems": REMINDERS_MAX,
    "description": "Напоминания в минутах до начала (0..43200, не более 5).",
}

_CALENDAR_PROPERTY = {
    "type": "string",
    "description": "Имя или id календаря (например events-abc).",
}
_UID_PROPERTY = {
    "type": "string",
    "pattern": UID_PATTERN,
    "description": "UID события.",
}

CAL_CALENDARS_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать календари событий Яндекс.Календаря (id, имя, цвет). "
        "Требует calendar.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

CAL_EVENTS_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать события за период (по умолчанию сегодня…сегодня+7 дней, "
        "время MSK): uid, summary, start, end, место, напоминания. Требует "
        "calendar.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "calendar": _CALENDAR_PROPERTY,
            "date_from": {
                "type": "string",
                "description": "Начало периода YYYY-MM-DD (по умолчанию сегодня).",
            },
            "date_to": {
                "type": "string",
                "description": "Конец периода YYYY-MM-DD.",
            },
            "query": {
                "type": "string",
                "maxLength": QUERY_MAX_LENGTH,
                "description": "Подстрока в названии, описании или месте (до 200 символов).",
            },
            "limit": {
                "type": "integer",
                "minimum": LIMIT_MIN,
                "maximum": LIMIT_MAX,
                "description": "Сколько событий вернуть (1..500).",
            },
            "full": {
                "type": "boolean",
                "default": False,
                "description": "Показывать полное описание события.",
            },
        },
        "required": [],
    },
}

CAL_EVENT_GET_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать одно событие по uid со всеми полями (описание, статус, "
        "ссылка, etag). Требует calendar.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {"uid": _UID_PROPERTY},
        "required": ["uid"],
    },
}

CAL_TODAY_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать события на сегодня (все календари). Требует "
        "calendar.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {},
        "required": [],
    },
}

CAL_WEEK_SCHEMA: dict[str, Any] = {
    "description": (
        "Показать события от сегодня на несколько дней вперёд (1..60, по "
        "умолчанию 7). Требует calendar.enabled: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "days": {
                "type": "integer",
                "minimum": DAYS_MIN,
                "maximum": DAYS_MAX,
                "description": "Сколько дней вперёд показать (1..60).",
            }
        },
        "required": [],
    },
}

CAL_CREATE_SCHEMA: dict[str, Any] = {
    "description": (
        "Создать событие в календаре. Требует calendar.enabled: true и "
        "calendar.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "calendar": _CALENDAR_PROPERTY,
            "summary": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Название события (1..500 символов).",
            },
            "start": {
                "type": "string",
                "description": "Начало: YYYY-MM-DD или YYYY-MM-DD HH:MM (MSK).",
            },
            "end": {
                "type": "string",
                "description": "Конец: YYYY-MM-DD или YYYY-MM-DD HH:MM (MSK).",
            },
            "all_day": {
                "type": "boolean",
                "default": False,
                "description": "Событие на весь день (даты без времени).",
            },
            "description": {
                "type": "string",
                "maxLength": 20000,
                "description": "Описание события (до 20000 символов).",
            },
            "location": {
                "type": "string",
                "maxLength": 500,
                "description": "Место (до 500 символов).",
            },
            "url": {
                "type": "string",
                "maxLength": 1000,
                "description": "Ссылка, связанная с событием.",
            },
            "rrule": {
                "type": "string",
                "maxLength": 200,
                "description": "Правило повторения RRULE (например FREQ=WEEKLY;BYDAY=MO).",
            },
            "reminders": _REMINDERS_SCHEMA,
            "uid": _UID_PROPERTY,
        },
        "required": ["calendar", "summary", "start"],
    },
}

CAL_UPDATE_SCHEMA: dict[str, Any] = {
    "description": (
        "Изменить событие по uid (нужно хотя бы одно поле). Требует "
        "calendar.enabled: true и calendar.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "summary": {
                "type": "string",
                "minLength": 1,
                "maxLength": 500,
                "description": "Новое название события.",
            },
            "start": {
                "type": "string",
                "description": "Новое начало: YYYY-MM-DD или YYYY-MM-DD HH:MM (MSK).",
            },
            "end": {
                "type": "string",
                "description": "Новый конец: YYYY-MM-DD или YYYY-MM-DD HH:MM (MSK).",
            },
            "all_day": {
                "type": "boolean",
                "description": "Перевести событие в формат всего дня или обратно.",
            },
            "description": {
                "type": "string",
                "maxLength": 20000,
                "description": "Новое описание (пустая строка очищает).",
            },
            "location": {
                "type": "string",
                "maxLength": 500,
                "description": "Новое место.",
            },
            "url": {
                "type": "string",
                "maxLength": 1000,
                "description": "Новая ссылка.",
            },
            "rrule": {
                "type": "string",
                "maxLength": 200,
                "description": "Новое правило повторения (пустая строка убирает).",
            },
            "reminders": _REMINDERS_SCHEMA,
        },
        "required": ["uid"],
    },
}

CAL_DELETE_SCHEMA: dict[str, Any] = {
    "description": (
        "Удалить событие по uid (необратимо; нужен confirm=true). Требует "
        "calendar.enabled: true и calendar.allow_write: true."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "uid": _UID_PROPERTY,
            "confirm": {
                "type": "boolean",
                "default": False,
                "description": "Подтверждение необратимого удаления (true).",
            },
        },
        "required": ["uid"],
    },
}

#: Переопределения зависимостей для тестов/интеграции.
_RUNTIME: dict[str, Any] = {
    "config": None,
    "creds_path": None,
    "service": None,
    "client": None,
}


def configure_calendar_tools(
    config: Any = None,
    creds_path: Any = None,
    service: Any = None,
    client: Any = None,
) -> None:
    """Подменить зависимости календарных инструментов (для тестов)."""
    _RUNTIME["config"] = config
    _RUNTIME["creds_path"] = creds_path
    _RUNTIME["service"] = service
    _RUNTIME["client"] = client


def reset_calendar_tools() -> None:
    """Сбросить переопределения календарных инструментов."""
    for key in _RUNTIME:
        _RUNTIME[key] = None


def load_calendar_config() -> CalendarConfig:
    """Прочитать секцию ``calendar``: override → YAML профиля → дефолты."""
    override = _RUNTIME.get("config")
    if isinstance(override, CalendarConfig):
        return override
    if isinstance(override, dict):
        try:
            return calendar_config_from_dict(override)
        except ConfigError as exc:
            raise CalendarUsageError(mask_text(str(exc))) from None
    try:
        import yaml

        from prokop.config import config_path
        from prokop.home import home_dir

        path = config_path(home_dir())
        if not path.exists():
            return CalendarConfig()
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 — конфигурация недоступна
        raise CalendarUsageError(
            f"не удалось прочитать конфигурацию профиля: {mask_text(str(exc))}"
        ) from None
    section = data.get("calendar") if isinstance(data, dict) else None
    try:
        return calendar_config_from_dict(section)
    except Exception as exc:  # noqa: BLE001 — ConfigError → ошибка инструмента
        raise CalendarUsageError(mask_text(str(exc))) from None


def _get_service(config: Optional[CalendarConfig] = None) -> CalendarService:
    service = _RUNTIME.get("service")
    if service is not None:
        return service
    cfg = config if isinstance(config, CalendarConfig) else load_calendar_config()
    creds_path = _RUNTIME.get("creds_path")
    if creds_path is None:
        from prokop.home import home_dir

        creds_path = calendar_creds_path(home_dir(), cfg, os.environ)
    return CalendarService(cfg, creds_path, client=_RUNTIME.get("client"))


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


async def _execute(tool_name: str, work: Any) -> str:
    started = time.monotonic()
    try:
        result = await asyncio.to_thread(work)
    except CalendarError as exc:
        message = mask_text(str(exc))
        log.warning("%s error=%s", tool_name, message)
        return _error(f"{tool_name}: {message}")
    except Exception as exc:  # noqa: BLE001 — исключение не выходит в цикл хода
        log.warning("%s error=%s", tool_name, type(exc).__name__)
        return _error(f"{tool_name}: внутренняя ошибка ({type(exc).__name__})")
    elapsed_ms = int((time.monotonic() - started) * 1000)
    log.info("%s ok ms=%d", tool_name, elapsed_ms)
    return json.dumps(result, ensure_ascii=False)


def _opt_str(
    value: Any, name: str, *, max_length: int = 500
) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CalendarUsageError(f"{name}: ожидается строка")
    text = value.strip()
    if not text:
        return None
    if len(text) > max_length:
        raise CalendarUsageError(f"{name}: строка длиннее {max_length} символов")
    return text


def _required_str(value: Any, name: str, *, max_length: int = 500) -> str:
    text = _opt_str(value, name, max_length=max_length)
    if text is None:
        raise CalendarUsageError(f"{name} обязателен")
    return text


def _limit_arg(
    value: Any, *, minimum: int, maximum: int, name: str = "limit"
) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise CalendarUsageError(
            f"{name}: ожидается целое число {minimum}..{maximum}"
        )
    if value < minimum or value > maximum:
        raise CalendarUsageError(
            f"{name}: ожидается целое число {minimum}..{maximum}"
        )
    return value


def _bool_arg(value: Any, name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise CalendarUsageError(f"{name}: ожидается логическое значение")
    return value


def _reminders_arg(value: Any) -> Optional[list[int]]:
    if value is None:
        return None
    if not isinstance(value, list):
        raise CalendarUsageError(
            "reminders: ожидается массив целых минут 0..43200"
        )
    if len(value) > REMINDERS_MAX:
        raise CalendarUsageError(
            f"reminders: не более {REMINDERS_MAX} значений"
        )
    result: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            raise CalendarUsageError(
                "reminders: ожидаются целые минуты 0..43200"
            )
        if item < REMINDER_MIN or item > REMINDER_MAX:
            raise CalendarUsageError(
                "reminders: ожидаются целые минуты 0..43200"
            )
        result.append(item)
    return result


async def handle_cal_calendars(**_: Any) -> str:
    """Обработчик ``cal_calendars``."""
    return await _execute(CAL_CALENDARS, lambda: _get_service().calendars())


async def handle_cal_events(
    calendar: Any = None,
    date_from: Any = None,
    date_to: Any = None,
    query: Any = None,
    limit: Any = None,
    full: Any = False,
    **_: Any,
) -> str:
    """Обработчик ``cal_events``."""

    def work() -> dict[str, Any]:
        cal = _opt_str(calendar, "calendar", max_length=200)
        df = _opt_str(date_from, "date_from", max_length=40)
        dt = _opt_str(date_to, "date_to", max_length=40)
        q = _opt_str(query, "query", max_length=QUERY_MAX_LENGTH)
        lim = _limit_arg(limit, minimum=LIMIT_MIN, maximum=LIMIT_MAX)
        full_value = _bool_arg(full, "full")
        return _get_service().events(
            calendar=cal,
            date_from=df,
            date_to=dt,
            query=q or "",
            limit=lim,
            full=full_value,
        )

    return await _execute(CAL_EVENTS, work)


async def handle_cal_event_get(uid: Any = None, **_: Any) -> str:
    """Обработчик ``cal_event_get``."""

    def work() -> dict[str, Any]:
        uid_text = _required_str(uid, "uid", max_length=200)
        return _get_service().event_get(uid_text)

    return await _execute(CAL_EVENT_GET, work)


async def handle_cal_today(**_: Any) -> str:
    """Обработчик ``cal_today``."""
    return await _execute(CAL_TODAY, lambda: _get_service().today())


async def handle_cal_week(days: Any = None, **_: Any) -> str:
    """Обработчик ``cal_week``."""

    def work() -> dict[str, Any]:
        days_value = _limit_arg(
            days, minimum=DAYS_MIN, maximum=DAYS_MAX, name="days"
        )
        return _get_service().week(days=days_value)

    return await _execute(CAL_WEEK, work)


async def handle_cal_create(
    calendar: Any = None,
    summary: Any = None,
    start: Any = None,
    end: Any = None,
    all_day: Any = False,
    description: Any = None,
    location: Any = None,
    url: Any = None,
    rrule: Any = None,
    reminders: Any = None,
    uid: Any = None,
    **_: Any,
) -> str:
    """Обработчик ``cal_create``."""

    def work() -> dict[str, Any]:
        cal = _required_str(calendar, "calendar", max_length=200)
        summary_text = _required_str(summary, "summary", max_length=500)
        start_text = _required_str(start, "start", max_length=80)
        end_text = _opt_str(end, "end", max_length=80)
        all_day_value = _bool_arg(all_day, "all_day")
        description_text = "" if description is None else _opt_str_strict(
            description, "description", max_length=20_000
        )
        location_text = "" if location is None else _opt_str_strict(
            location, "location", max_length=500
        )
        url_text = "" if url is None else _opt_str_strict(
            url, "url", max_length=1000
        )
        rrule_text = "" if rrule is None else _opt_str_strict(
            rrule, "rrule", max_length=200
        )
        reminders_value = _reminders_arg(reminders)
        uid_text = _opt_str(uid, "uid", max_length=200)
        return _get_service().create(
            calendar=cal,
            summary=summary_text,
            start=start_text,
            end=end_text,
            all_day=all_day_value,
            description=description_text,
            location=location_text,
            url=url_text,
            rrule=rrule_text,
            reminders=reminders_value,
            uid=uid_text,
        )

    return await _execute(CAL_CREATE, work)


def _opt_str_strict(value: Any, name: str, *, max_length: int) -> str:
    """Строка без обрезки (пустая допустима)."""
    if not isinstance(value, str):
        raise CalendarUsageError(f"{name}: ожидается строка")
    if len(value) > max_length:
        raise CalendarUsageError(f"{name}: строка длиннее {max_length} символов")
    return value


async def handle_cal_update(uid: Any = None, **kwargs: Any) -> str:
    """Обработчик ``cal_update`` (нужно хотя бы одно поле)."""

    def work() -> dict[str, Any]:
        uid_text = _required_str(uid, "uid", max_length=200)
        fields: dict[str, Any] = {}
        if kwargs.get("summary") is not None:
            fields["summary"] = _required_str(
                kwargs.get("summary"), "summary", max_length=500
            )
        if kwargs.get("start") is not None:
            fields["start"] = _required_str(
                kwargs.get("start"), "start", max_length=80
            )
        if kwargs.get("end") is not None:
            fields["end"] = _required_str(
                kwargs.get("end"), "end", max_length=80
            )
        if kwargs.get("all_day") is not None:
            fields["all_day"] = _bool_arg(kwargs.get("all_day"), "all_day")
        for name, max_length in (
            ("description", 20_000),
            ("location", 500),
            ("url", 1000),
            ("rrule", 200),
        ):
            if kwargs.get(name) is not None:
                fields[name] = _opt_str_strict(
                    kwargs.get(name), name, max_length=max_length
                )
        if kwargs.get("reminders") is not None:
            fields["reminders"] = _reminders_arg(kwargs.get("reminders"))
        if not fields:
            raise CalendarUsageError(
                "укажите хотя бы одно поле для изменения"
            )
        return _get_service().update(uid_text, **fields)

    return await _execute(CAL_UPDATE, work)


async def handle_cal_delete(
    uid: Any = None, confirm: Any = False, **_: Any
) -> str:
    """Обработчик ``cal_delete``."""

    def work() -> dict[str, Any]:
        uid_text = _required_str(uid, "uid", max_length=200)
        confirm_value = _bool_arg(confirm, "confirm")
        return _get_service().delete(uid_text, confirm=confirm_value)

    return await _execute(CAL_DELETE, work)


_TOOLS: tuple[tuple[str, dict[str, Any], Any, int], ...] = (
    (CAL_CALENDARS, CAL_CALENDARS_SCHEMA, handle_cal_calendars, RESULT_LIMIT_CALENDARS),
    (CAL_EVENTS, CAL_EVENTS_SCHEMA, handle_cal_events, RESULT_LIMIT_EVENTS),
    (CAL_EVENT_GET, CAL_EVENT_GET_SCHEMA, handle_cal_event_get, RESULT_LIMIT_EVENT),
    (CAL_TODAY, CAL_TODAY_SCHEMA, handle_cal_today, RESULT_LIMIT_EVENTS),
    (CAL_WEEK, CAL_WEEK_SCHEMA, handle_cal_week, RESULT_LIMIT_EVENTS),
    (CAL_CREATE, CAL_CREATE_SCHEMA, handle_cal_create, RESULT_LIMIT_SHORT),
    (CAL_UPDATE, CAL_UPDATE_SCHEMA, handle_cal_update, RESULT_LIMIT_SHORT),
    (CAL_DELETE, CAL_DELETE_SCHEMA, handle_cal_delete, RESULT_LIMIT_SHORT),
)


def register_tools(registry: Optional[ToolRegistry] = None) -> None:
    """Зарегистрировать 8 инструментов ``calendar`` (идемпотентно)."""
    reg = registry or get_registry()
    for name, schema, handler, result_limit in _TOOLS:
        if reg.get(name) is None:
            register(
                name,
                TOOLSET,
                schema,
                handler,
                result_limit=result_limit,
                registry=reg,
            )


register_tools()


__all__ = [
    "CAL_CALENDARS",
    "CAL_CALENDARS_SCHEMA",
    "CAL_CREATE",
    "CAL_CREATE_SCHEMA",
    "CAL_DELETE",
    "CAL_DELETE_SCHEMA",
    "CAL_EVENTS",
    "CAL_EVENTS_SCHEMA",
    "CAL_EVENT_GET",
    "CAL_EVENT_GET_SCHEMA",
    "CAL_TODAY",
    "CAL_TODAY_SCHEMA",
    "CAL_UPDATE",
    "CAL_UPDATE_SCHEMA",
    "CAL_WEEK",
    "CAL_WEEK_SCHEMA",
    "TOOLSET",
    "configure_calendar_tools",
    "handle_cal_calendars",
    "handle_cal_create",
    "handle_cal_delete",
    "handle_cal_event_get",
    "handle_cal_events",
    "handle_cal_today",
    "handle_cal_update",
    "handle_cal_week",
    "load_calendar_config",
    "register_tools",
    "reset_calendar_tools",
]
