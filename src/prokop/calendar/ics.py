"""ICS (iCalendar, RFC 5545): разбор и сборка событий.

Модуль только на stdlib. Внутри пакета stdlib ``calendar`` не
импортируется (чтобы не путать с пакетом ``prokop.calendar``).

Времена событий представляются в московском времени (MSK, UTC+3):

- timed-события — строка ``YYYY-MM-DD HH:MM`` (локальное MSK);
- события на весь день — строка ``YYYY-MM-DD`` (``DTEND`` — исключающая
  дата, как в ICS);
- в самом ICS timed-события пишутся в UTC (``...Z``), all-day — с
  ``VALUE=DATE``.

``parse_ics_events`` никогда не бросает исключение: битый ICS даёт пустой
список (или столько событий, сколько удалось разобрать).
"""

from __future__ import annotations

import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from prokop.calendar.config import CalendarUsageError

#: Московское время (UTC+3, без перехода на летнее время).
MSK = timezone(timedelta(hours=3), "MSK")

PRODID = "-//PROKOP//yandex-calendar//RU"

#: Смещения известных TZID (часы от UTC). Неизвестный TZID → MSK.
TZID_OFFSETS: dict[str, int] = {
    "europe/moscow": 3,
    "europe/kaliningrad": 2,
    "europe/samara": 4,
    "asia/yekaterinburg": 5,
    "asia/omsk": 6,
    "asia/krasnoyarsk": 7,
    "asia/irkutsk": 8,
    "asia/yakutsk": 9,
    "asia/vladivostok": 10,
    "asia/magadan": 11,
    "asia/kamchatka": 12,
}

_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_DATETIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})"
    r"(?::(\d{2}))?(?:\.(\d{1,6}))?(Z|[+-]\d{2}:?\d{2})?$"
)
_DEFAULT_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")
_ICS_DT_RE = re.compile(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2})(\d{2})?(Z)?)?$")
_ICS_DATE_RE = re.compile(r"^\d{8}$")
_RRULE_RE = re.compile(r"^[A-Z0-9=;,+\-]{1,200}$")
_TRIGGER_RE = re.compile(
    r"^([+-])?P(?:(\d+)W)?(?:(\d+)D)?"
    r"(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$"
)


# ── даты и время ──────────────────────────────────────────────────


def _parse_default_time(default_time: str) -> tuple[int, int]:
    match = _DEFAULT_TIME_RE.match(str(default_time or "").strip())
    if not match:
        raise CalendarUsageError("default_time: ожидается HH:MM")
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        raise CalendarUsageError("default_time: ожидается HH:MM")
    return hour, minute


def parse_dt(value: Any, default_time: str = "00:00") -> datetime:
    """Разобрать дату/время в aware ``datetime`` в MSK.

    Принимает ``YYYY-MM-DD`` (время берётся из ``default_time``),
    ``YYYY-MM-DD HH:MM[:SS]``, ISO с ``T``/``Z``/смещением, а также готовые
    ``datetime``/``date``. Naive-значения считаются московским временем.
    Ошибка → :class:`CalendarUsageError`.
    """
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            return dt.replace(tzinfo=MSK)
        return dt.astimezone(MSK)
    if isinstance(value, date):
        hour, minute = _parse_default_time(default_time)
        return datetime(value.year, value.month, value.day, hour, minute, tzinfo=MSK)
    if not isinstance(value, str):
        raise CalendarUsageError(
            "неверная дата/время: ожидается YYYY-MM-DD или YYYY-MM-DD HH:MM"
        )
    text = value.strip()
    if not text or any(ch in text for ch in ("\x00", "\r", "\n")):
        raise CalendarUsageError(
            "неверная дата/время: ожидается YYYY-MM-DD или YYYY-MM-DD HH:MM"
        )
    date_match = _DATE_RE.match(text)
    if date_match:
        hour, minute = _parse_default_time(default_time)
        try:
            return datetime(
                int(date_match.group(1)),
                int(date_match.group(2)),
                int(date_match.group(3)),
                hour,
                minute,
                tzinfo=MSK,
            )
        except ValueError:
            raise CalendarUsageError(
                f"неверная дата/время: {text[:80]}"
            ) from None
    dt_match = _DATETIME_RE.match(text)
    if not dt_match:
        raise CalendarUsageError(
            "неверная дата/время: ожидается YYYY-MM-DD или YYYY-MM-DD HH:MM"
        )
    try:
        year = int(dt_match.group(1))
        month = int(dt_match.group(2))
        day = int(dt_match.group(3))
        hour = int(dt_match.group(4))
        minute = int(dt_match.group(5))
        second = int(dt_match.group(6) or 0)
        micro = int((dt_match.group(7) or "0").ljust(6, "0")[:6])
        tz_text = dt_match.group(8)
        if tz_text is None:
            tz: timezone = MSK
        elif tz_text == "Z":
            tz = timezone.utc
        else:
            sign = 1 if tz_text[0] == "+" else -1
            digits = tz_text[1:].replace(":", "")
            tz_hour = int(digits[:2])
            tz_minute = int(digits[2:4] or 0)
            if tz_hour > 23 or tz_minute > 59:
                raise ValueError("bad offset")
            tz = timezone(sign * timedelta(hours=tz_hour, minutes=tz_minute))
        dt = datetime(year, month, day, hour, minute, second, micro, tzinfo=tz)
    except ValueError:
        raise CalendarUsageError(f"неверная дата/время: {text[:80]}") from None
    return dt.astimezone(MSK)


def fmt_local(dt: datetime) -> str:
    """Отформатировать ``datetime`` в MSK как ``YYYY-MM-DD HH:MM``."""
    if dt.tzinfo is None:
        local = dt.replace(tzinfo=MSK)
    else:
        local = dt.astimezone(MSK)
    return local.strftime("%Y-%m-%d %H:%M")


# ── экранирование и складки ───────────────────────────────────────


def fold_line(line: str) -> str:
    """Свернуть строку ICS: не длиннее 75 октетов UTF-8 на строку.

    Продолжение начинается с одного пробела после ``\\r\\n``; многобайтные
    символы UTF-8 не разрываются.
    """
    text = line or ""
    if len(text.encode("utf-8")) <= 75:
        return text
    chunks: list[str] = []
    current: list[str] = []
    current_bytes = 0
    limit = 75
    for ch in text:
        ch_bytes = len(ch.encode("utf-8"))
        if current and current_bytes + ch_bytes > limit:
            chunks.append("".join(current))
            current = [ch]
            current_bytes = ch_bytes
            limit = 74  # ведущий пробел продолжения тоже октет
        else:
            current.append(ch)
            current_bytes += ch_bytes
    if current:
        chunks.append("".join(current))
    if not chunks:
        return ""
    result = chunks[0]
    for chunk in chunks[1:]:
        result += "\r\n " + chunk
    return result


def escape_text(text: Any) -> str:
    """Экранировать текст ICS: ``\\``, ``,``, ``;``, переводы строк."""
    value = "" if text is None else str(text)
    value = value.replace("\\", "\\\\")
    value = value.replace(",", "\\,")
    value = value.replace(";", "\\;")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("\n", "\\n")
    return value


def unescape_text(text: Any) -> str:
    """Снять экранирование текста ICS."""
    value = "" if text is None else str(text)
    result: list[str] = []
    index = 0
    length = len(value)
    while index < length:
        ch = value[index]
        if ch == "\\" and index + 1 < length:
            nxt = value[index + 1]
            if nxt in ("n", "N"):
                result.append("\n")
            elif nxt in ("\\", ",", ";"):
                result.append(nxt)
            else:
                result.append(nxt)
            index += 2
            continue
        result.append(ch)
        index += 1
    return "".join(result)


# ── сборка ICS ────────────────────────────────────────────────────


def _escaped_prop_value(text: Any, *, name: str) -> str:
    value = "" if text is None else str(text)
    if any(ch in value for ch in ("\r", "\n")) and name in ("URL", "STATUS", "RRULE"):
        value = value.replace("\r", " ").replace("\n", " ")
    return value.strip()


def build_event_ics(
    *,
    uid: str,
    summary: str,
    start: Any,
    end: Any = None,
    all_day: bool = False,
    description: str = "",
    location: str = "",
    url: str = "",
    rrule: str = "",
    reminders: Iterable[int] = (),
    status: str = "",
) -> str:
    """Собрать ICS одного события (``VCALENDAR``/``VEVENT``) с CRLF.

    Timed-события пишутся в UTC (``...Z``), конец по умолчанию — +1 час.
    События на весь день — ``VALUE=DATE`` (конец — исключающая дата,
    по умолчанию +1 день) и ``X-MICROSOFT-CDO-ALLDAYEVENT:1``.
    """
    if not isinstance(uid, str) or not uid.strip():
        raise CalendarUsageError("uid: не задан")
    uid_text = uid.strip()
    if any(ch in uid_text for ch in ("\r", "\n", "\x00")):
        raise CalendarUsageError("uid: недопустимые символы")
    if not isinstance(all_day, bool):
        raise CalendarUsageError("all_day: ожидается логическое значение")
    summary_text = "" if summary is None else str(summary)
    description_text = "" if description is None else str(description)
    location_text = "" if location is None else str(location)
    url_text = _escaped_prop_value(url, name="URL")
    status_text = _escaped_prop_value(status, name="STATUS").upper()
    rrule_text = ("" if rrule is None else str(rrule)).strip()
    if rrule_text and not _RRULE_RE.match(rrule_text):
        raise CalendarUsageError("rrule: недопустимое правило повторения")

    lines: list[str] = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        f"PRODID:{PRODID}",
        "CALSCALE:GREGORIAN",
        "BEGIN:VEVENT",
        f"UID:{uid_text}",
        f"DTSTAMP:{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}",
    ]

    if all_day:
        start_dt = parse_dt(start)
        start_date = start_dt.date()
        if end is not None:
            end_dt = parse_dt(end)
            end_date = end_dt.date()
        else:
            end_date = start_date + timedelta(days=1)
        if end_date <= start_date:
            end_date = start_date + timedelta(days=1)
        lines.append(f"DTSTART;VALUE=DATE:{start_date.strftime('%Y%m%d')}")
        lines.append(f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}")
        lines.append("X-MICROSOFT-CDO-ALLDAYEVENT:1")
    else:
        start_dt = parse_dt(start)
        if end is not None:
            end_dt = parse_dt(end)
        else:
            end_dt = start_dt + timedelta(hours=1)
        if end_dt <= start_dt:
            end_dt = start_dt + timedelta(hours=1)
        start_utc = start_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        end_utc = end_dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        lines.append(f"DTSTART:{start_utc}")
        lines.append(f"DTEND:{end_utc}")

    lines.append(f"SUMMARY:{escape_text(summary_text)}")
    if description_text:
        lines.append(f"DESCRIPTION:{escape_text(description_text)}")
    if location_text:
        lines.append(f"LOCATION:{escape_text(location_text)}")
    if url_text:
        lines.append(f"URL:{url_text}")
    if status_text:
        lines.append(f"STATUS:{status_text}")
    if rrule_text:
        lines.append(f"RRULE:{rrule_text}")

    reminder_values: list[int] = []
    for item in list(reminders or ()):
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise CalendarUsageError(
                "reminders: ожидаются целые минуты 0..43200"
            )
        reminder_values.append(item)
    for minutes in reminder_values:
        trigger = "PT0S" if minutes == 0 else f"-PT{minutes}M"
        lines.extend(
            [
                "BEGIN:VALARM",
                "ACTION:DISPLAY",
                f"TRIGGER:{trigger}",
                f"DESCRIPTION:{escape_text(summary_text)}",
                "END:VALARM",
            ]
        )

    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(fold_line(line) for line in lines) + "\r\n"


# ── разбор ICS ────────────────────────────────────────────────────


def _unfold(text: str) -> list[str]:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\n[ \t]", "", normalized)
    return normalized.split("\n")


def _split_property(line: str) -> tuple[str, dict[str, str], str] | None:
    """Разобрать ``NAME;PARAMS:VALUE``; ``None`` — не свойство."""
    in_quotes = False
    colon_index = -1
    for index, ch in enumerate(line):
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == ":" and not in_quotes:
            colon_index = index
            break
    if colon_index <= 0:
        return None
    head = line[:colon_index]
    value = line[colon_index + 1 :]
    parts: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in head:
        if ch == '"':
            in_quotes = not in_quotes
            current.append(ch)
        elif ch == ";" and not in_quotes:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    name = parts[0].strip().upper()
    if not name:
        return None
    params: dict[str, str] = {}
    for part in parts[1:]:
        if "=" not in part:
            continue
        key, _, raw_value = part.partition("=")
        key = key.strip().upper()
        val = raw_value.strip()
        if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
            val = val[1:-1]
        if key:
            params[key] = val
    return name, params, value


def _parse_ics_dt(value: str, params: dict[str, str]) -> tuple[str, bool]:
    """Вернуть ``(строка в MSK, all_day)``; при ошибке — ``("", False)``."""
    raw = (value or "").strip()
    if not raw:
        return "", False
    value_type = (params.get("VALUE") or "").strip().upper()
    is_date = value_type == "DATE" or (value_type == "" and bool(_ICS_DATE_RE.match(raw)))
    if is_date:
        raw_date = raw[:8]
        if not _ICS_DATE_RE.match(raw_date):
            return "", False
        try:
            parsed = date(int(raw_date[0:4]), int(raw_date[4:6]), int(raw_date[6:8]))
        except ValueError:
            return "", False
        return parsed.isoformat(), True
    match = _ICS_DT_RE.match(raw)
    if not match or not match.group(4):
        # строка только из даты без T и без VALUE=DATE
        if _ICS_DATE_RE.match(raw):
            try:
                parsed = date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
            except ValueError:
                return "", False
            return parsed.isoformat(), True
        return "", False
    try:
        year = int(match.group(1))
        month = int(match.group(2))
        day = int(match.group(3))
        hour = int(match.group(4))
        minute = int(match.group(5))
        second = int(match.group(6) or 0)
        naive = datetime(year, month, day, hour, minute, second)
    except ValueError:
        return "", False
    if match.group(7):  # Z → UTC
        tz: timezone = timezone.utc
    else:
        tzid = (params.get("TZID") or "").strip()
        if tzid:
            offset_hours = TZID_OFFSETS.get(tzid.lower(), 3)
            tz = timezone(timedelta(hours=offset_hours))
        else:
            tz = MSK
    dt = naive.replace(tzinfo=tz).astimezone(MSK)
    return fmt_local(dt), False


def _trigger_to_minutes(value: str) -> int | None:
    """Преобразовать ``TRIGGER`` в минуты до начала (до начала — плюс)."""
    raw = (value or "").strip().upper()
    if not raw:
        return None
    match = _TRIGGER_RE.match(raw)
    if not match:
        return None
    sign, weeks, days, hours, minutes, seconds = match.groups()
    if not any((weeks, days, hours, minutes, seconds)) and raw in ("P", "PT"):
        return None
    total_seconds = 0
    if weeks:
        total_seconds += int(weeks) * 7 * 86400
    if days:
        total_seconds += int(days) * 86400
    if hours:
        total_seconds += int(hours) * 3600
    if minutes:
        total_seconds += int(minutes) * 60
    if seconds:
        total_seconds += int(seconds)
    total_minutes = int(round(total_seconds / 60.0))
    if sign == "-":
        return total_minutes
    if sign == "+":
        return -total_minutes
    return -total_minutes if total_minutes else 0


def parse_ics_events(text: Any) -> list[dict[str, Any]]:
    """Разобрать ICS и вернуть список событий (никогда не бросает).

    Поля события: ``uid``, ``summary``, ``start``, ``end``, ``all_day``,
    ``location``, ``description``, ``status``, ``url``, ``rrule``,
    ``reminders`` (минуты до начала, по убыванию), ``recurrence_id``.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    try:
        return _parse_ics_events_inner(text)
    except Exception:  # noqa: BLE001 — битый ICS не должен ронять вызывающего
        return []


def _parse_ics_events_inner(text: str) -> list[dict[str, Any]]:
    lines = _unfold(text)
    events: list[dict[str, Any]] = []
    current_props: dict[str, list[tuple[dict[str, str], str]]] | None = None
    in_event = False
    in_alarm = False
    alarm_props: list[tuple[str, dict[str, str], str]] = []
    event_alarm_triggers: list[str] = []

    def store(props: dict[str, list[tuple[dict[str, str], str]]], name: str, params: dict[str, str], value: str) -> None:
        props.setdefault(name, []).append((params, value))

    def finalize() -> None:
        nonlocal current_props
        if current_props is None:
            return
        props = current_props
        start_raw = props.get("DTSTART", [])
        start_str, all_day = ("", False)
        if start_raw:
            start_str, all_day = _parse_ics_dt(start_raw[0][1], start_raw[0][0])
        end_raw = props.get("DTEND", [])
        end_str = ""
        if end_raw:
            end_str, _end_all_day = _parse_ics_dt(end_raw[0][1], end_raw[0][0])
        if not end_str and start_str:
            if all_day:
                try:
                    start_date = date.fromisoformat(start_str)
                    end_str = (start_date + timedelta(days=1)).isoformat()
                except ValueError:
                    end_str = start_str
            else:
                end_str = start_str

        def first(name: str, default: str = "") -> str:
            values = props.get(name) or []
            if not values:
                return default
            return values[0][1]

        recurrence_str = ""
        rec_raw = props.get("RECURRENCE-ID", [])
        if rec_raw:
            recurrence_str, _ = _parse_ics_dt(rec_raw[0][1], rec_raw[0][0])
            if not recurrence_str:
                recurrence_str = rec_raw[0][1].strip()

        reminders: list[int] = []
        for trigger in event_alarm_triggers:
            minutes = _trigger_to_minutes(trigger)
            if minutes is not None:
                reminders.append(minutes)
        reminders.sort(reverse=True)

        events.append(
            {
                "uid": first("UID").strip(),
                "summary": unescape_text(first("SUMMARY")),
                "start": start_str,
                "end": end_str,
                "all_day": bool(all_day),
                "location": unescape_text(first("LOCATION")),
                "description": unescape_text(first("DESCRIPTION")),
                "status": first("STATUS").strip().upper(),
                "url": first("URL").strip(),
                "rrule": first("RRULE").strip(),
                "reminders": reminders,
                "recurrence_id": recurrence_str or None,
            }
        )
        current_props = None

    for raw_line in lines:
        line = raw_line.strip("\ufeff")
        if not line.strip():
            continue
        if line.strip().upper() == "BEGIN:VEVENT":
            if in_event:
                finalize()
            in_event = True
            current_props = {}
            event_alarm_triggers = []
            continue
        if line.strip().upper() == "END:VEVENT":
            if in_alarm:
                in_alarm = False
                alarm_props = []
            if in_event:
                finalize()
            in_event = False
            continue
        if not in_event or current_props is None:
            continue
        if line.strip().upper() == "BEGIN:VALARM":
            in_alarm = True
            alarm_props = []
            continue
        if line.strip().upper() == "END:VALARM":
            if in_alarm:
                for prop_name, _params, value in alarm_props:
                    if prop_name == "TRIGGER":
                        event_alarm_triggers.append(value)
            in_alarm = False
            alarm_props = []
            continue
        parsed = _split_property(line)
        if parsed is None:
            continue
        name, params, value = parsed
        if in_alarm:
            alarm_props.append((name, params, value))
            continue
        store(current_props, name, params, value)
    if in_event:
        finalize()
    return events


def next_uid() -> str:
    """Новый UID события: ``<uuid4 hex>@prokop.local``."""
    return f"{uuid.uuid4().hex}@prokop.local"


__all__ = [
    "MSK",
    "PRODID",
    "TZID_OFFSETS",
    "build_event_ics",
    "escape_text",
    "fmt_local",
    "fold_line",
    "next_uid",
    "parse_dt",
    "parse_ics_events",
    "unescape_text",
]
