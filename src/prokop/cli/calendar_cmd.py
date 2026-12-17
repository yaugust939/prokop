"""CLI календаря: подкоманды ``prokop calendar list|events|today|week|create|update|delete``.

- ``calendar list`` — календари событий ``id/name/color``;
- ``calendar events|today|week`` — чтение событий за период (MSK);
- ``calendar create|update|delete`` — запись только при ``calendar.allow_write:
  true``; удаление требует ``--confirm``.

Коды возврата: ``0`` — успех, ``1`` — выключенный календарь, ошибки
аргументов/конфигурации/кредов/неизвестный календарь или событие/read-only/
нет подтверждения (``CalendarUsageError``/``ValueError``/``ConfigError``),
``2`` — сеть/HTTP/CalDAV/OAuth (``CalendarRuntimeError``). Ошибки — в stderr
как ``ошибка: …`` без секретов.
"""

from __future__ import annotations

from typing import Any, Optional

from prokop.calendar import (
    CalendarConfig,
    CalendarError,
    CalendarRuntimeError,
    CalendarUsageError,
    CalendarService,
    calendar_config_from_dict,
    calendar_creds_path,
)
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, CliError, Context, Result
from prokop.security.redact import mask_text


def load_calendar_config(ctx: Context) -> CalendarConfig:
    """Прочитать и строго разобрать секцию ``calendar`` конфигурации профиля."""
    config = ctx.config_loader(ctx.home)
    return calendar_config_from_dict(getattr(config, "calendar", None))


def build_calendar_service(ctx: Context, cfg: CalendarConfig) -> CalendarService:
    """Собрать :class:`CalendarService` по конфигурации и пути кредов профиля."""
    creds_path = calendar_creds_path(ctx.home, cfg, ctx.env)
    return CalendarService(cfg, creds_path)


def _calendar_service(ctx: Context) -> tuple[CalendarConfig, Any]:
    cfg = load_calendar_config(ctx)
    if not cfg.enabled:
        raise CliError("календарь выключен (calendar.enabled: true)", EXIT_USAGE)
    return cfg, build_calendar_service(ctx, cfg)


def _call(func: Any, *args: Any, **kwargs: Any) -> Any:
    """Вызвать метод сервиса, переводя ошибки домена в коды CLI."""
    try:
        return func(*args, **kwargs)
    except CalendarUsageError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None
    except CalendarRuntimeError as exc:
        raise CliError(mask_text(str(exc)), EXIT_RUNTIME) from None
    except CalendarError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None
    except ValueError as exc:
        raise CliError(mask_text(str(exc)), EXIT_USAGE) from None


def _event_line(event: dict[str, Any]) -> str:
    start = str(event.get("start", ""))
    end = str(event.get("end", ""))
    summary = str(event.get("summary", ""))
    calendar_name = str(event.get("calendar", ""))
    return f"{start}–{end} · {summary} · [{calendar_name}]"


def _events_text(data: dict[str, Any]) -> str:
    lines = [
        _event_line(item)
        for item in data.get("events") or []
        if isinstance(item, dict)
    ]
    if not lines:
        lines.append("Событий нет.")
    if data.get("truncated"):
        lines.append("… список усечён (--limit)")
    for err in data.get("errors") or []:
        if isinstance(err, dict):
            lines.append(
                f"предупреждение: {err.get('calendar', '')}: {err.get('error', '')}"
            )
    return "\n".join(lines)


def _saved_text(data: dict[str, Any], action: str) -> str:
    event = data.get("event") if isinstance(data.get("event"), dict) else {}
    when = str(event.get("start", ""))
    summary = str(event.get("summary", ""))
    calendar_name = str(event.get("calendar", ""))
    uid = str(event.get("uid", ""))
    return f"OK · {action} · {when} · {summary} · [{calendar_name}] · uid={uid}"


def _delete_summary(service: Any, uid: str) -> str:
    """Подсказка для человеческого вывода; ошибку всё равно даст ``delete``."""
    getter = getattr(service, "event_get", None)
    if not callable(getter):
        return ""
    try:
        info = getter(uid)
    except Exception:  # noqa: BLE001 — подсказка не должна ломать удаление
        return ""
    if isinstance(info, dict):
        event = info.get("event")
        if isinstance(event, dict):
            return str(event.get("summary") or "")
    return ""


# --- команды ---------------------------------------------------------------


def calendar_list(ctx: Context) -> Result:
    """Показать календари событий (``prokop calendar list``)."""
    _cfg, service = _calendar_service(ctx)
    data = _call(service.calendars)
    lines = [
        "\t".join(
            [
                str(item.get("id", "")),
                str(item.get("name", "")),
                str(item.get("color", "")),
            ]
        )
        for item in data.get("calendars") or []
        if isinstance(item, dict)
    ]
    text = "\n".join(lines) if lines else "Календари не найдены."
    return Result(data=data, text=text)


def calendar_events(
    ctx: Context,
    *,
    calendar: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    query: str = "",
    limit: Optional[int] = None,
    full: bool = False,
) -> Result:
    """Показать события за период (``prokop calendar events``)."""
    _cfg, service = _calendar_service(ctx)
    data = _call(
        service.events,
        calendar=calendar,
        date_from=date_from,
        date_to=date_to,
        query=query or "",
        limit=limit,
        full=bool(full),
    )
    return Result(data=data, text=_events_text(data))


def calendar_today(ctx: Context) -> Result:
    """Показать события на сегодня (``prokop calendar today``)."""
    _cfg, service = _calendar_service(ctx)
    data = _call(service.today)
    return Result(data=data, text=_events_text(data))


def calendar_week(ctx: Context, *, days: Optional[int] = None) -> Result:
    """Показать события ближайших дней (``prokop calendar week``)."""
    _cfg, service = _calendar_service(ctx)
    data = _call(service.week, days=days)
    return Result(data=data, text=_events_text(data))


def calendar_create(
    ctx: Context,
    *,
    calendar: str,
    summary: str,
    start: str,
    end: Optional[str] = None,
    all_day: bool = False,
    description: str = "",
    location: str = "",
    url: str = "",
    rrule: str = "",
    reminders: Optional[list[int]] = None,
    uid: Optional[str] = None,
) -> Result:
    """Создать событие (``prokop calendar create``); нужен ``allow_write: true``."""
    _cfg, service = _calendar_service(ctx)
    data = _call(
        service.create,
        calendar=calendar,
        summary=summary,
        start=start,
        end=end,
        all_day=bool(all_day),
        description=description or "",
        location=location or "",
        url=url or "",
        rrule=rrule or "",
        reminders=list(reminders) if reminders is not None else None,
        uid=uid,
    )
    return Result(data=data, text=_saved_text(data, "создано"))


def calendar_update(
    ctx: Context,
    uid: str,
    *,
    summary: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    all_day: Optional[bool] = None,
    description: Optional[str] = None,
    location: Optional[str] = None,
    url: Optional[str] = None,
    rrule: Optional[str] = None,
    reminders: Optional[list[int]] = None,
) -> Result:
    """Обновить событие (``prokop calendar update UID``)."""
    _cfg, service = _calendar_service(ctx)
    fields: dict[str, Any] = {}
    if summary is not None:
        fields["summary"] = summary
    if start is not None:
        fields["start"] = start
    if end is not None:
        fields["end"] = end
    if all_day is not None:
        fields["all_day"] = bool(all_day)
    if description is not None:
        fields["description"] = description
    if location is not None:
        fields["location"] = location
    if url is not None:
        fields["url"] = url
    if rrule is not None:
        fields["rrule"] = rrule
    if reminders is not None:
        fields["reminders"] = list(reminders)
    if not fields:
        raise CliError("укажите хотя бы одно поле для изменения", EXIT_USAGE)
    data = _call(service.update, uid, **fields)
    return Result(data=data, text=_saved_text(data, "обновлено"))


def calendar_delete(
    ctx: Context,
    uid: str,
    *,
    confirm: bool = False,
) -> Result:
    """Удалить событие (``prokop calendar delete UID --confirm``)."""
    cfg, service = _calendar_service(ctx)
    if not getattr(cfg, "allow_write", False):
        raise CliError(
            "календарь: запись выключена (calendar.allow_write: true)",
            EXIT_USAGE,
        )
    if not confirm:
        raise CliError("нужен confirm=true (удаление необратимо)", EXIT_USAGE)
    summary = _delete_summary(service, uid)
    data = _call(service.delete, uid, confirm=True)
    calendar_name = str(data.get("calendar", ""))
    label = summary or str(data.get("uid", uid))
    text = f"OK · удалено · {label} ({calendar_name})"
    return Result(data=data, text=text)


__all__ = [
    "build_calendar_service",
    "calendar_create",
    "calendar_delete",
    "calendar_events",
    "calendar_list",
    "calendar_today",
    "calendar_update",
    "calendar_week",
    "load_calendar_config",
]
