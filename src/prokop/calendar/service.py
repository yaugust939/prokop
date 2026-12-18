"""Календарный сервис: календари, события, запись и удаление.

Сервис проверяет ``enabled`` и ``allow_write``, применяет лимиты
``calendar.*``, формирует ответы инструментов/CLI и пишет в лог только
action/count/ms. Токены и описания событий в логи и ошибки не попадают
(тексты очищаются ``mask_text`` + ``scrubber`` кредов).
"""

from __future__ import annotations

import os
import re
import time
from datetime import date, datetime, timedelta
from typing import Any, Callable, Optional

from prokop.calendar.caldav import CalDavClient
from prokop.calendar.config import (
    CalendarConfig,
    CalendarError,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.creds import CredentialsStore
from prokop.calendar.ics import MSK, fmt_local, next_uid, parse_dt
from prokop.logging_setup import get_logger
from prokop.security.redact import mask_text

log = get_logger("calendar.service")

_UID_RE = re.compile(r"^[A-Za-z0-9._@\-]{1,200}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_RRULE_RE = re.compile(r"^[A-Z0-9=;,+\-]{1,200}$")

SUMMARY_MAX = 500
DESCRIPTION_MAX = 20_000
LOCATION_MAX = 500
URL_MAX = 1000
REMINDERS_MAX = 5
REMINDER_MIN = 0
REMINDER_MAX = 43_200

_UPDATE_FIELDS = frozenset(
    {
        "summary",
        "start",
        "end",
        "all_day",
        "description",
        "location",
        "url",
        "rrule",
        "reminders",
    }
)


class CalendarService:
    """Сервис Яндекс.Календаря для инструментов и CLI."""

    def __init__(
        self,
        config: CalendarConfig,
        creds_path: str | os.PathLike[str],
        *,
        client: Optional[Any] = None,
        now_fn: Optional[Callable[[], Any]] = None,
        creds_store: Optional[CredentialsStore] = None,
    ) -> None:
        if not isinstance(config, CalendarConfig):
            raise CalendarUsageError("календарь: неверная конфигурация")
        if not config.enabled:
            raise CalendarUsageError("календарь выключен (calendar.enabled: true)")
        self.config = config
        self.creds_path = creds_path
        self._now_fn = now_fn
        if creds_store is None:
            creds_store = CredentialsStore(creds_path)
        self.creds_store = creds_store
        if client is None:
            client = CalDavClient(config, creds_store)
        self.client = client

    # ── служебное ─────────────────────────────────────────────────

    def _now(self) -> datetime:
        if self._now_fn is None:
            return datetime.now(MSK)
        value = self._now_fn()
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.replace(tzinfo=MSK)
            return value.astimezone(MSK)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(float(value), MSK)
        raise CalendarUsageError("календарь: не удалось определить текущее время")

    def _scrub(self, text: Any) -> str:
        message = mask_text(str(text))
        try:
            scrubber = self.creds_store.scrubber()
        except Exception:  # noqa: BLE001 — нет/битые креды при редакции
            scrubber = None
        if scrubber is not None:
            try:
                message = scrubber(message)
            except Exception:  # noqa: BLE001
                pass
        return message

    def _logged(
        self,
        action: str,
        func: Callable[[], tuple[dict[str, Any], int]],
    ) -> dict[str, Any]:
        started = time.monotonic()
        try:
            result, count = func()
        except CalendarError as exc:
            message = self._scrub(str(exc))
            log.warning("calendar: %s error=%s", action, message)
            if message == str(exc):
                raise
            raise exc.__class__(message) from None
        except Exception as exc:  # noqa: BLE001
            log.warning("calendar: %s error=%s", action, type(exc).__name__)
            raise CalendarRuntimeError(
                f"календарь: операция не удалась ({type(exc).__name__})"
            ) from None
        elapsed_ms = int((time.monotonic() - started) * 1000)
        log.info("calendar: %s count=%d ms=%d", action, count, elapsed_ms)
        return result

    def _require_write(self) -> None:
        if not self.config.allow_write:
            raise CalendarUsageError(
                "календарь: запись выключена (calendar.allow_write: true)"
            )

    @staticmethod
    def _parse_date_arg(value: Any, name: str) -> date:
        if not isinstance(value, str) or not _DATE_RE.match(value.strip()):
            raise CalendarUsageError(f"{name}: ожидается дата YYYY-MM-DD")
        text = value.strip()
        try:
            year, month, day = (int(part) for part in text.split("-"))
            return date(year, month, day)
        except ValueError:
            raise CalendarUsageError(f"{name}: неверная дата {text}") from None

    @staticmethod
    def _validate_uid_arg(uid: Any, *, required: bool = False) -> str:
        if uid is None:
            if required:
                raise CalendarUsageError("uid обязателен")
            return next_uid()
        if not isinstance(uid, str) or not uid.strip():
            raise CalendarUsageError("uid: ожидается непустая строка")
        text = uid.strip()
        if not _UID_RE.match(text):
            raise CalendarUsageError(
                "uid: недопустимое значение (латиница, цифры, . _ @ -, до 200)"
            )
        return text

    @staticmethod
    def _validate_all_day(value: Any) -> bool:
        if value is None:
            return False
        if not isinstance(value, bool):
            raise CalendarUsageError("all_day: ожидается логическое значение")
        return value

    @staticmethod
    def _validate_summary(value: Any) -> str:
        if not isinstance(value, str):
            raise CalendarUsageError("summary: ожидается строка 1..500 символов")
        text = value.strip()
        if not text or len(text) > SUMMARY_MAX:
            raise CalendarUsageError("summary: ожидается строка 1..500 символов")
        return text

    @staticmethod
    def _validate_description(value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise CalendarUsageError("description: ожидается строка")
        if len(value) > DESCRIPTION_MAX:
            raise CalendarUsageError(
                f"description: длиннее {DESCRIPTION_MAX} символов"
            )
        return value

    @staticmethod
    def _validate_location(value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise CalendarUsageError("location: ожидается строка")
        if len(value) > LOCATION_MAX:
            raise CalendarUsageError(f"location: длиннее {LOCATION_MAX} символов")
        return value

    @staticmethod
    def _validate_url(value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise CalendarUsageError("url: ожидается строка")
        text = value.strip()
        if len(text) > URL_MAX:
            raise CalendarUsageError(f"url: длиннее {URL_MAX} символов")
        if any(ch in text for ch in ("\r", "\n", "\x00")):
            raise CalendarUsageError("url: недопустимые символы")
        return text

    @staticmethod
    def _validate_rrule(value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise CalendarUsageError("rrule: ожидается строка")
        text = value.strip()
        if text and not _RRULE_RE.match(text):
            raise CalendarUsageError("rrule: недопустимое правило повторения")
        return text

    @staticmethod
    def _validate_reminders(value: Any) -> list[int]:
        if value is None:
            return []
        if not isinstance(value, (list, tuple)):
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

    def _cap_description(self, description: str) -> tuple[str, bool]:
        limit = self.config.max_description_chars
        if len(description) > limit:
            return description[:limit], True
        return description, False

    def _public_event(self, event: dict[str, Any], *, full: bool) -> dict[str, Any]:
        item: dict[str, Any] = {
            "uid": event.get("uid", ""),
            "summary": event.get("summary", ""),
            "start": event.get("start", ""),
            "end": event.get("end", ""),
            "all_day": bool(event.get("all_day", False)),
            "location": event.get("location", ""),
            "url": event.get("url", ""),
            "rrule": event.get("rrule", ""),
            "reminders": list(event.get("reminders") or []),
            "calendar": event.get("calendar", ""),
            "calendar_id": event.get("calendar_id", ""),
        }
        if full:
            description = str(event.get("description") or "")
            capped, truncated = self._cap_description(description)
            item["description"] = capped
            item["description_truncated"] = truncated
        return item

    def _full_event(self, event: dict[str, Any]) -> dict[str, Any]:
        item = self._public_event(event, full=True)
        item["status"] = event.get("status", "")
        item["recurrence_id"] = event.get("recurrence_id")
        item["href"] = event.get("href", "")
        item["etag"] = event.get("etag", "")
        return item

    # ── чтение ────────────────────────────────────────────────────

    def calendars(self) -> dict[str, Any]:
        """Список календарей событий: ``[{id, name, color}]``."""

        def run() -> tuple[dict[str, Any], int]:
            calendars = self.client.calendars()
            public = [
                {
                    "id": cal.get("id", ""),
                    "name": cal.get("name", ""),
                    "color": cal.get("color", ""),
                }
                for cal in calendars
            ]
            return {"calendars": public, "count": len(public)}, len(public)

        return self._logged("calendars", run)

    def events(
        self,
        calendar: Any = None,
        date_from: Any = None,
        date_to: Any = None,
        query: Any = "",
        limit: Any = None,
        full: Any = False,
    ) -> dict[str, Any]:
        """События за период (по умолчанию сегодня…сегодня+default_days)."""

        def run() -> tuple[dict[str, Any], int]:
            if not isinstance(full, bool):
                raise CalendarUsageError("full: ожидается логическое значение")
            today = self._now().date()
            if date_from is None:
                start_date = today
            else:
                start_date = self._parse_date_arg(date_from, "date_from")
            if date_to is None:
                end_date = today + timedelta(days=self.config.default_days)
            else:
                end_date = self._parse_date_arg(date_to, "date_to")
            if start_date > end_date:
                raise CalendarUsageError(
                    "date_from больше date_to: период пуст"
                )
            if query is None:
                query_text = ""
            elif isinstance(query, str):
                query_text = query.strip()
            else:
                raise CalendarUsageError("query: ожидается строка")

            if limit is None:
                eff_limit = int(self.config.max_events)
            else:
                if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
                    raise CalendarUsageError(
                        f"limit: ожидается целое число 1..{self.config.max_events}"
                    )
                eff_limit = min(int(limit), int(self.config.max_events))

            explicit = calendar is not None
            if explicit:
                if not isinstance(calendar, str) or not calendar.strip():
                    raise CalendarUsageError(
                        "calendar: ожидается непустое имя или id календаря"
                    )
                cal_list = [self.client.resolve_calendar(calendar)]
            else:
                cal_list = list(self.client.calendars())

            collected: list[dict[str, Any]] = []
            errors: list[dict[str, Any]] = []
            first_exc: Optional[CalendarError] = None
            for cal in cal_list:
                try:
                    found = self.client.fetch_events(
                        cal,
                        start_date.isoformat(),
                        end_date.isoformat(),
                        query_text,
                    )
                except CalendarError as exc:
                    if explicit:
                        raise
                    errors.append(
                        {
                            "calendar": cal.get("name", ""),
                            "calendar_id": cal.get("id", ""),
                            "error": self._scrub(str(exc)),
                        }
                    )
                    if first_exc is None:
                        first_exc = exc
                    continue
                collected.extend(found)
            if not explicit and cal_list and len(errors) == len(cal_list):
                if first_exc is not None:
                    raise first_exc

            def sort_key(event: dict[str, Any]) -> datetime:
                try:
                    return parse_dt(event.get("start") or "1970-01-01")
                except CalendarUsageError:
                    return datetime(1970, 1, 1, tzinfo=MSK)

            collected.sort(key=sort_key)
            truncated = len(collected) > eff_limit
            if truncated:
                collected = collected[:eff_limit]
            public = [self._public_event(event, full=full) for event in collected]
            result = {
                "date_from": start_date.isoformat(),
                "date_to": end_date.isoformat(),
                "events": public,
                "count": len(public),
                "truncated": truncated,
                "errors": errors,
            }
            return result, len(public)

        return self._logged("events", run)

    def _find_or_raise(self, uid_text: str) -> dict[str, Any]:
        found = self.client.find_event(uid_text)
        if found is None:
            raise CalendarUsageError(f"событие не найдено: uid={uid_text}")
        return found

    def event_get(self, uid: Any = None) -> dict[str, Any]:
        """Полное событие по uid."""

        def run() -> tuple[dict[str, Any], int]:
            uid_text = self._validate_uid_arg(uid, required=True)
            event = self._find_or_raise(uid_text)
            return {"event": self._full_event(event)}, 1

        return self._logged("event_get", run)

    def today(self) -> dict[str, Any]:
        """События за сегодня (все календари, full=false)."""
        today_text = self._now().date().isoformat()
        return self.events(date_from=today_text, date_to=today_text, full=False)

    def week(self, days: Any = None) -> dict[str, Any]:
        """События от сегодня на ``days`` дней (1..60, default_days)."""
        if days is None:
            span = int(self.config.default_days)
        else:
            if isinstance(days, bool) or not isinstance(days, int):
                raise CalendarUsageError("days: ожидается целое число 1..60")
            if days < 1 or days > 60:
                raise CalendarUsageError("days: ожидается целое число 1..60")
            span = int(days)
        today = self._now().date()
        end_date = today + timedelta(days=span)
        return self.events(
            date_from=today.isoformat(),
            date_to=end_date.isoformat(),
            full=False,
        )

    # ── запись ────────────────────────────────────────────────────

    def create(
        self,
        calendar: Any = None,
        summary: Any = None,
        start: Any = None,
        end: Any = None,
        all_day: Any = False,
        description: Any = "",
        location: Any = "",
        url: Any = "",
        rrule: Any = "",
        reminders: Any = None,
        uid: Any = None,
    ) -> dict[str, Any]:
        """Создать событие (только при ``allow_write: true``)."""

        def run() -> tuple[dict[str, Any], int]:
            self._require_write()
            all_day_val = self._validate_all_day(all_day)
            summary_val = self._validate_summary(summary)
            description_val = self._validate_description(description)
            location_val = self._validate_location(location)
            url_val = self._validate_url(url)
            rrule_val = self._validate_rrule(rrule)
            reminders_val = self._validate_reminders(reminders)
            if start is None or (
                isinstance(start, str) and not start.strip()
            ):
                raise CalendarUsageError(
                    "start обязателен (YYYY-MM-DD или YYYY-MM-DD HH:MM)"
                )
            start_dt = parse_dt(start, default_time="00:00")
            if all_day_val:
                start_date = start_dt.date()
                if end is not None and str(end).strip():
                    end_date = parse_dt(end).date()
                else:
                    end_date = start_date + timedelta(days=1)
                if end_date <= start_date:
                    end_date = start_date + timedelta(days=1)
                build_start: Any = start_date.isoformat()
                build_end: Any = end_date.isoformat()
                out_start = build_start
                out_end = build_end
            else:
                if end is not None and str(end).strip():
                    end_dt = parse_dt(end)
                else:
                    end_dt = start_dt + timedelta(hours=1)
                if end_dt <= start_dt:
                    end_dt = start_dt + timedelta(hours=1)
                build_start = start_dt
                build_end = end_dt
                out_start = fmt_local(start_dt)
                out_end = fmt_local(end_dt)
            if not isinstance(calendar, str) or not calendar.strip():
                raise CalendarUsageError(
                    "calendar обязателен (имя или id календаря)"
                )
            cal = self.client.resolve_calendar(calendar)
            uid_val = self._validate_uid_arg(uid)
            saved = self.client.create_event(
                cal,
                uid=uid_val,
                summary=summary_val,
                start=build_start,
                end=build_end,
                all_day=all_day_val,
                description=description_val,
                location=location_val,
                url=url_val,
                rrule=rrule_val,
                reminders=tuple(reminders_val),
            )
            desc_out, desc_truncated = self._cap_description(description_val)
            event = {
                "uid": uid_val,
                "summary": summary_val,
                "start": out_start,
                "end": out_end,
                "all_day": all_day_val,
                "location": location_val,
                "url": url_val,
                "rrule": rrule_val,
                "reminders": sorted(reminders_val, reverse=True),
                "calendar": cal.get("name", ""),
                "calendar_id": cal.get("id", ""),
                "description": desc_out,
                "description_truncated": desc_truncated,
                "status": "",
                "recurrence_id": None,
                "href": (saved or {}).get("href", ""),
                "etag": (saved or {}).get("etag", ""),
            }
            return {"ok": True, "event": event}, 1

        return self._logged("create", run)

    def update(self, uid: Any = None, **fields: Any) -> dict[str, Any]:
        """Обновить событие (только при ``allow_write: true``)."""

        def run() -> tuple[dict[str, Any], int]:
            self._require_write()
            unknown = sorted(key for key in fields if key not in _UPDATE_FIELDS)
            if unknown:
                raise CalendarUsageError(f"неизвестное поле: {unknown[0]}")
            provided = {
                key: value for key, value in fields.items() if value is not None
            }
            if not provided:
                raise CalendarUsageError(
                    "укажите хотя бы одно поле для изменения"
                )
            uid_text = self._validate_uid_arg(uid, required=True)
            event = self._find_or_raise(uid_text)

            old_all_day = bool(event.get("all_day"))
            new_all_day = old_all_day
            # В клиент уходят только явно запрошенные поля. Иначе
            # update_event_ics перегенерирует VALARM и переписывает
            # неизменённые свойства (например, параметры TRIGGER).
            update_fields: dict[str, Any] = {}
            summary_val = str(event.get("summary") or "")
            if "summary" in provided:
                summary_val = self._validate_summary(provided["summary"])
                update_fields["summary"] = summary_val
            description_val = str(event.get("description") or "")
            if "description" in provided:
                description_val = self._validate_description(provided["description"])
                update_fields["description"] = description_val
            location_val = str(event.get("location") or "")
            if "location" in provided:
                location_val = self._validate_location(provided["location"])
                update_fields["location"] = location_val
            url_val = str(event.get("url") or "")
            if "url" in provided:
                url_val = self._validate_url(provided["url"])
                update_fields["url"] = url_val
            rrule_val = str(event.get("rrule") or "")
            if "rrule" in provided:
                rrule_val = self._validate_rrule(provided["rrule"])
                update_fields["rrule"] = rrule_val
            reminders_val = [int(item) for item in (event.get("reminders") or [])]
            if "reminders" in provided:
                reminders_val = self._validate_reminders(provided["reminders"])
                update_fields["reminders"] = tuple(reminders_val)

            out_start: Any = event.get("start")
            out_end: Any = event.get("end")
            dates_update = any(
                key in provided for key in ("start", "end", "all_day")
            )
            if dates_update:
                if "all_day" in provided:
                    new_all_day = self._validate_all_day(provided["all_day"])
                start_raw = (
                    provided["start"]
                    if "start" in provided
                    else event.get("start")
                )
                if start_raw is None or (
                    isinstance(start_raw, str) and not start_raw.strip()
                ):
                    raise CalendarUsageError("start: не задан")
                start_dt = parse_dt(start_raw, default_time="00:00")

                end_provided = "end" in provided and bool(
                    str(provided.get("end") or "").strip()
                )
                if new_all_day:
                    start_date = start_dt.date()
                    if end_provided:
                        end_date = parse_dt(provided["end"]).date()
                    elif not old_all_day:
                        end_date = start_date + timedelta(days=1)
                    else:
                        old_end = event.get("end")
                        end_date = start_date + timedelta(days=1)
                        if old_end:
                            try:
                                candidate = parse_dt(old_end).date()
                                if candidate > start_date:
                                    end_date = candidate
                            except CalendarUsageError:
                                pass
                    if end_date <= start_date:
                        end_date = start_date + timedelta(days=1)
                    build_start: Any = start_date.isoformat()
                    build_end: Any = end_date.isoformat()
                    out_start = build_start
                    out_end = build_end
                else:
                    if end_provided:
                        end_dt = parse_dt(provided["end"])
                    elif old_all_day:
                        end_dt = start_dt + timedelta(hours=1)
                    else:
                        old_end = event.get("end")
                        end_dt = start_dt + timedelta(hours=1)
                        if old_end:
                            try:
                                candidate_dt = parse_dt(old_end)
                                if candidate_dt > start_dt:
                                    end_dt = candidate_dt
                            except CalendarUsageError:
                                pass
                    if end_dt <= start_dt:
                        end_dt = start_dt + timedelta(hours=1)
                    build_start = start_dt
                    build_end = end_dt
                    out_start = fmt_local(start_dt)
                    out_end = fmt_local(end_dt)
                update_fields["start"] = build_start
                update_fields["end"] = build_end
                if "all_day" in provided:
                    update_fields["all_day"] = new_all_day

            saved = self.client.update_event(event, fields=update_fields) or {}
            desc_out, desc_truncated = self._cap_description(description_val)
            result_event = {
                "uid": event.get("uid", uid_text),
                "summary": summary_val,
                "start": out_start,
                "end": out_end,
                "all_day": new_all_day,
                "location": location_val,
                "url": url_val,
                "rrule": rrule_val,
                "reminders": sorted(reminders_val, reverse=True),
                "calendar": event.get("calendar", ""),
                "calendar_id": event.get("calendar_id", ""),
                "description": desc_out,
                "description_truncated": desc_truncated,
                "status": event.get("status", ""),
                "recurrence_id": event.get("recurrence_id"),
                "href": saved.get("href", event.get("href", "")),
                "etag": saved.get("etag", event.get("etag", "")),
            }
            return {"ok": True, "event": result_event}, 1

        return self._logged("update", run)

    def delete(self, uid: Any = None, confirm: Any = False) -> dict[str, Any]:
        """Удалить событие (только при ``allow_write`` и ``confirm=true``)."""

        def run() -> tuple[dict[str, Any], int]:
            self._require_write()
            if confirm is not True:
                raise CalendarUsageError(
                    "нужен confirm=true (удаление необратимо)"
                )
            uid_text = self._validate_uid_arg(uid, required=True)
            event = self._find_or_raise(uid_text)
            self.client.delete_event(event)
            return (
                {
                    "ok": True,
                    "deleted": True,
                    "uid": uid_text,
                    "calendar": event.get("calendar", ""),
                },
                1,
            )

        return self._logged("delete", run)


__all__ = ["CalendarService"]
