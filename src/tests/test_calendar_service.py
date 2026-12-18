"""Тесты CalendarService с фейковым CalDAV-клиентом (без сети)."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from prokop.calendar.config import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.ics import MSK, fmt_local
from prokop.calendar.service import CalendarService

NOW = datetime(2026, 12, 17, 9, 0, tzinfo=MSK)
CAL = {
    "id": "events-abc",
    "name": "Работа",
    "color": "#FF0000",
    "href": "/calends/1/events-abc/",
}
CAL2 = {
    "id": "events-home",
    "name": "Дом",
    "color": "#00FF00",
    "href": "/calends/1/events-home/",
}


def _event(
    uid: str,
    summary: str,
    start: str,
    end: str,
    *,
    all_day: bool = False,
    description: str = "",
    location: str = "",
    url: str = "",
    rrule: str = "",
    reminders=None,
    calendar: str = "Работа",
    calendar_id: str = "events-abc",
    etag: str = '"e1"',
    href: str | None = None,
    status: str = "",
) -> dict[str, Any]:
    return {
        "uid": uid,
        "summary": summary,
        "start": start,
        "end": end,
        "all_day": all_day,
        "description": description,
        "location": location,
        "url": url,
        "rrule": rrule,
        "reminders": list(reminders or []),
        "status": status,
        "recurrence_id": None,
        "calendar": calendar,
        "calendar_id": calendar_id,
        "etag": etag,
        "href": href or f"/calends/1/{calendar_id}/{uid}.ics",
    }


class FakeClient:
    def __init__(self) -> None:
        self.calendars_list: list[dict[str, Any]] = [dict(CAL)]
        self.events_by_cal: dict[str, Any] = {}
        self.event_store: dict[str, dict[str, Any]] = {}
        self.calendars_error: Exception | None = None
        self.resolve_error: Exception | None = None
        self.create_error: Exception | None = None
        self.update_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.fetch_calls: list[tuple] = []
        self.created: list[tuple] = []
        self.updated: list[tuple] = []
        self.deleted: list[dict[str, Any]] = []

    def calendars(self):
        if self.calendars_error is not None:
            raise self.calendars_error
        return [dict(c) for c in self.calendars_list]

    def resolve_calendar(self, key):
        if self.resolve_error is not None:
            raise self.resolve_error
        needle = str(key).strip().casefold()
        for cal in self.calendars_list:
            if (
                needle == cal["id"].casefold()
                or needle == cal["name"].casefold()
                or needle in cal["id"].casefold()
                or needle in cal["name"].casefold()
            ):
                return dict(cal)
        raise CalendarUsageError(f"календарь не найден: {key}")

    def fetch_events(self, cal, date_from, date_to, query=""):
        self.fetch_calls.append(
            (cal["id"], str(date_from), str(date_to), query)
        )
        value = self.events_by_cal.get(cal["id"], [])
        if isinstance(value, Exception):
            raise value
        return [dict(e) for e in value]

    def find_event(self, uid):
        event = self.event_store.get(uid)
        return dict(event) if event is not None else None

    def create_event(self, cal, **kwargs):
        self.created.append((dict(cal), dict(kwargs)))
        if self.create_error is not None:
            raise self.create_error
        uid = kwargs["uid"]
        return {
            "uid": uid,
            "href": f"{cal['href']}{uid}.ics",
            "etag": '"new"',
            "calendar": cal["name"],
            "calendar_id": cal["id"],
        }

    def update_event(self, event, *, fields):
        self.updated.append((dict(event), dict(fields)))
        if self.update_error is not None:
            raise self.update_error
        merged = dict(event)
        merged.update(fields)
        self.event_store[event["uid"]] = merged
        return {"etag": '"e2"', "href": event.get("href", "")}

    def delete_event(self, event):
        self.deleted.append(dict(event))
        if self.delete_error is not None:
            raise self.delete_error


def _make(
    fake: FakeClient | None = None,
    *,
    allow_write: bool = False,
    enabled: bool = True,
    **config_overrides,
):
    cfg_kwargs = {"enabled": enabled, "allow_write": allow_write}
    cfg_kwargs.update(config_overrides)
    cfg = CalendarConfig(**cfg_kwargs)
    fake = fake or FakeClient()
    service = CalendarService(
        cfg,
        Path("unused-yandex_calendar.json"),
        client=fake,
        now_fn=lambda: NOW,
    )
    return service, fake


# ── выключенный календарь ─────────────────────────────────────────


def test_disabled_raises_usage_without_network():
    with pytest.raises(CalendarUsageError) as exc_info:
        CalendarService(
            CalendarConfig(enabled=False),
            Path("x.json"),
            client=FakeClient(),
        )
    assert str(exc_info.value) == "календарь выключен (calendar.enabled: true)"


def test_invalid_config_type():
    with pytest.raises(CalendarUsageError):
        CalendarService({"enabled": True}, Path("x.json"), client=FakeClient())


# ── календари ─────────────────────────────────────────────────────


def test_calendars_public_shape():
    service, fake = _make()
    fake.calendars_list = [dict(CAL), dict(CAL2)]
    result = service.calendars()
    assert result == {
        "calendars": [
            {"id": "events-abc", "name": "Работа", "color": "#FF0000"},
            {"id": "events-home", "name": "Дом", "color": "#00FF00"},
        ],
        "count": 2,
    }


# ── события за период ─────────────────────────────────────────────


def test_events_default_period_and_limit_truncated():
    service, fake = _make(max_events=2)
    fake.events_by_cal["events-abc"] = [
        _event(f"e{i}", f"Событие {i}", f"2026-12-{17 + i} 10:00", f"2026-12-{17 + i} 11:00")
        for i in range(5)
    ]
    result = service.events()
    assert result["date_from"] == "2026-12-17"
    assert result["date_to"] == "2026-12-24"
    assert result["count"] == 2
    assert result["truncated"] is True
    assert [e["uid"] for e in result["events"]] == ["e0", "e1"]
    assert result["errors"] == []
    assert fake.fetch_calls == [
        ("events-abc", "2026-12-17", "2026-12-24", "")
    ]


def test_events_not_truncated_and_description_modes():
    service, fake = _make(max_events=10, max_description_chars=200)
    long_desc = "д" * 250
    fake.events_by_cal["events-abc"] = [
        _event(
            "long@x",
            "Длинное",
            "2026-12-17 10:00",
            "2026-12-17 11:00",
            description=long_desc,
            location="Офис",
            reminders=[15, 0],
        ),
        _event(
            "short@x",
            "Короткое",
            "2026-12-18 10:00",
            "2026-12-18 11:00",
            description="кратко",
        ),
    ]
    short_mode = service.events()
    assert short_mode["truncated"] is False
    assert all("description" not in e for e in short_mode["events"])
    first_short = short_mode["events"][0]
    assert set(first_short) == {
        "uid",
        "summary",
        "start",
        "end",
        "all_day",
        "location",
        "url",
        "rrule",
        "reminders",
        "calendar",
        "calendar_id",
    }

    full_mode = service.events(full=True)
    first, second = full_mode["events"]
    assert len(first["description"]) == 200
    assert first["description_truncated"] is True
    assert second["description"] == "кратко"
    assert second["description_truncated"] is False


def test_events_explicit_calendar_and_query():
    service, fake = _make()
    fake.calendars_list = [dict(CAL), dict(CAL2)]
    fake.events_by_cal["events-home"] = [
        _event("h1", "Дом", "2026-12-17 10:00", "2026-12-17 11:00", calendar="Дом", calendar_id="events-home")
    ]
    result = service.events(
        calendar="Дом", date_from="2026-12-17", date_to="2026-12-17", query="  дом  "
    )
    assert result["date_from"] == "2026-12-17"
    assert result["date_to"] == "2026-12-17"
    assert result["count"] == 1
    assert result["events"][0]["calendar"] == "Дом"
    assert fake.fetch_calls == [
        ("events-home", "2026-12-17", "2026-12-17", "дом")
    ]


def test_events_errors_collected_for_some_and_raised_for_all():
    service, fake = _make()
    fake.calendars_list = [dict(CAL), dict(CAL2)]
    fake.events_by_cal["events-abc"] = [
        _event("ok@x", "Ок", "2026-12-17 10:00", "2026-12-17 11:00")
    ]
    fake.events_by_cal["events-home"] = CalendarRuntimeError("сбой дома")
    result = service.events()
    assert result["count"] == 1
    assert result["events"][0]["uid"] == "ok@x"
    assert len(result["errors"]) == 1
    assert result["errors"][0]["calendar"] == "Дом"
    assert result["errors"][0]["calendar_id"] == "events-home"
    assert "сбой дома" in result["errors"][0]["error"]

    # все упали → ошибка
    fake.events_by_cal["events-abc"] = CalendarRuntimeError("сбой работы")
    with pytest.raises(CalendarRuntimeError) as exc_info:
        service.events()
    assert "сбой" in str(exc_info.value)

    # явный календарь → проброс
    with pytest.raises(CalendarRuntimeError):
        service.events(calendar="Работа")


def test_events_argument_validation():
    service, _fake = _make()
    with pytest.raises(CalendarUsageError):
        service.events(date_from="2026-12-18", date_to="2026-12-17")
    for bad in ("17.12.2026", "2026-13-01", 123, ""):
        with pytest.raises(CalendarUsageError):
            service.events(date_from=bad)
    for bad in (0, -1, True, "5"):
        with pytest.raises(CalendarUsageError):
            service.events(limit=bad)
    with pytest.raises(CalendarUsageError):
        service.events(full="yes")
    with pytest.raises(CalendarUsageError):
        service.events(query=123)
    with pytest.raises(CalendarUsageError):
        service.events(calendar="")


def test_events_limit_capped_by_max_events():
    service, fake = _make(max_events=3)
    fake.events_by_cal["events-abc"] = [
        _event(f"e{i}", f"С{i}", f"2026-12-{17} 10:0{i}", f"2026-12-17 11:0{i}")
        for i in range(5)
    ]
    result = service.events(limit=10)
    assert result["count"] == 3
    assert result["truncated"] is True


def test_today_and_week_periods():
    service, fake = _make(default_days=7)
    fake.events_by_cal["events-abc"] = []
    today = service.today()
    assert today["date_from"] == "2026-12-17"
    assert today["date_to"] == "2026-12-17"
    week = service.week()
    assert week["date_from"] == "2026-12-17"
    assert week["date_to"] == "2026-12-24"
    week3 = service.week(days=3)
    assert week3["date_to"] == "2026-12-20"
    for bad in (0, 61, True, "7", 1.5):
        with pytest.raises(CalendarUsageError):
            service.week(days=bad)


# ── одно событие ──────────────────────────────────────────────────


def test_event_get_found_and_not_found():
    service, fake = _make()
    fake.event_store["e@x"] = _event(
        "e@x",
        "Встреча",
        "2026-12-17 10:00",
        "2026-12-17 11:00",
        description="описание",
        status="CONFIRMED",
        etag='"e1"',
        href="/calends/1/events-abc/e@x.ics",
    )
    result = service.event_get("e@x")
    event = result["event"]
    assert event["uid"] == "e@x"
    assert event["description"] == "описание"
    assert event["status"] == "CONFIRMED"
    assert event["etag"] == '"e1"'
    assert event["href"] == "/calends/1/events-abc/e@x.ics"
    assert event["recurrence_id"] is None
    assert event["calendar"] == "Работа"

    with pytest.raises(CalendarUsageError) as exc_info:
        service.event_get("missing@x")
    assert str(exc_info.value) == "событие не найдено: uid=missing@x"
    for bad in (None, "", "../x", "плохой"):
        with pytest.raises(CalendarUsageError):
            service.event_get(bad)


# ── создание ──────────────────────────────────────────────────────


def test_create_requires_allow_write():
    service, fake = _make(allow_write=False)
    with pytest.raises(CalendarUsageError) as exc_info:
        service.create(calendar="Работа", summary="S", start="2026-12-17 10:00")
    assert str(exc_info.value) == (
        "календарь: запись выключена (calendar.allow_write: true)"
    )
    assert fake.created == []


def test_create_timed_defaults_and_result():
    service, fake = _make(allow_write=True)
    result = service.create(
        calendar="Работа",
        summary="  Встреча  ",
        start="2026-12-17 10:00",
        description="Описание",
        location="Офис",
        url="https://example.test/meet",
        rrule="FREQ=WEEKLY",
        reminders=[0, 15],
    )
    assert result["ok"] is True
    event = result["event"]
    assert event["summary"] == "Встреча"
    assert event["start"] == "2026-12-17 10:00"
    assert event["end"] == "2026-12-17 11:00"
    assert event["all_day"] is False
    assert event["reminders"] == [15, 0]
    assert event["calendar"] == "Работа"
    assert event["calendar_id"] == "events-abc"
    assert event["href"].endswith(".ics")
    assert event["etag"] == '"new"'
    assert event["uid"].endswith("@prokop.local")
    assert len(fake.created) == 1
    cal, kwargs = fake.created[0]
    assert cal["id"] == "events-abc"
    assert kwargs["uid"] == event["uid"]
    assert fmt_local(kwargs["start"]) == "2026-12-17 10:00"
    assert fmt_local(kwargs["end"]) == "2026-12-17 11:00"
    assert kwargs["all_day"] is False
    assert kwargs["reminders"] == (0, 15)


def test_create_all_day_defaults():
    service, fake = _make(allow_write=True)
    result = service.create(
        calendar="events-abc",
        summary="Отпуск",
        start="2026-12-17",
        all_day=True,
    )
    event = result["event"]
    assert event["all_day"] is True
    assert event["start"] == "2026-12-17"
    assert event["end"] == "2026-12-18"
    assert event["reminders"] == []
    _cal, kwargs = fake.created[0]
    assert kwargs["start"] == "2026-12-17"
    assert kwargs["end"] == "2026-12-18"
    assert kwargs["all_day"] is True


def test_create_with_explicit_uid_and_end():
    service, fake = _make(allow_write=True)
    result = service.create(
        calendar="Работа",
        summary="Событие",
        start="2026-12-17 10:00",
        end="2026-12-17 12:30",
        uid="custom-uid@example.test",
    )
    assert result["event"]["uid"] == "custom-uid@example.test"
    assert result["event"]["end"] == "2026-12-17 12:30"
    assert fake.created[0][1]["uid"] == "custom-uid@example.test"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"calendar": "Работа", "summary": "", "start": "2026-12-17 10:00"},
        {"calendar": "Работа", "summary": "S" * 501, "start": "2026-12-17 10:00"},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "description": "d" * 20001},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "location": "l" * 501},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "url": "u" * 1001},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "url": "http://a\nb"},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "rrule": "freq=daily"},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "reminders": [1, 2, 3, 4, 5, 6]},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "reminders": [-1]},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "reminders": [43201]},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "reminders": [True]},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "reminders": "15"},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "all_day": "yes"},
        {"calendar": "Работа", "summary": "S", "start": ""},
        {"calendar": "Работа", "summary": "S", "start": "не дата"},
        {"calendar": "", "summary": "S", "start": "2026-12-17 10:00"},
        {"calendar": "Работа", "summary": "S", "start": "2026-12-17 10:00", "uid": "плохой uid"},
    ],
)
def test_create_validation_errors(kwargs):
    service, fake = _make(allow_write=True)
    with pytest.raises(CalendarUsageError):
        service.create(**kwargs)
    assert fake.created == []


# ── обновление ────────────────────────────────────────────────────


def _seed(fake: FakeClient) -> dict[str, Any]:
    event = _event(
        "e@x",
        "Встреча",
        "2026-12-17 10:00",
        "2026-12-17 11:00",
        description="старое описание",
        location="Офис",
        reminders=[15],
        etag='"e1"',
    )
    fake.event_store["e@x"] = event
    return event


def test_update_requires_allow_write():
    service, fake = _make(allow_write=False)
    _seed(fake)
    with pytest.raises(CalendarUsageError) as exc_info:
        service.update("e@x", summary="Новое")
    assert str(exc_info.value) == (
        "календарь: запись выключена (calendar.allow_write: true)"
    )


def test_update_summary_only_preserves_fields():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.update("e@x", summary="Новое название")
    event = result["event"]
    assert result["ok"] is True
    assert event["summary"] == "Новое название"
    assert event["start"] == "2026-12-17 10:00"
    assert event["end"] == "2026-12-17 11:00"
    assert event["description"] == "старое описание"
    assert event["location"] == "Офис"
    assert event["reminders"] == [15]
    assert event["etag"] == '"e2"'
    _old, fields = fake.updated[0]
    assert fields == {"summary": "Новое название"}


def test_update_sends_reminders_only_when_explicit():
    service, fake = _make(allow_write=True)
    _seed(fake)
    service.update("e@x", location="Дом")
    _old, fields = fake.updated[-1]
    assert fields == {"location": "Дом"}
    assert "reminders" not in fields

    service.update("e@x", reminders=[30])
    _old, fields = fake.updated[-1]
    assert fields == {"reminders": (30,)}


def test_update_time_only_sends_dates_without_touching_reminders():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.update("e@x", start="2026-12-17 12:00")
    _old, fields = fake.updated[-1]
    assert set(fields) == {"start", "end"}
    assert "reminders" not in fields
    assert "all_day" not in fields
    assert "summary" not in fields
    assert fmt_local(fields["start"]) == "2026-12-17 12:00"
    assert fmt_local(fields["end"]) == "2026-12-17 13:00"
    assert result["event"]["reminders"] == [15]
    assert result["event"]["summary"] == "Встреча"


def test_update_switches_timed_to_all_day_per_spec():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.update("e@x", all_day=True, start="2026-12-17")
    event = result["event"]
    assert event["all_day"] is True
    assert event["start"] == "2026-12-17"
    assert event["end"] == "2026-12-18"
    assert event["summary"] == "Встреча"
    assert event["description"] == "старое описание"
    assert event["location"] == "Офис"
    _old, fields = fake.updated[0]
    assert fields["all_day"] is True
    assert fields["start"] == "2026-12-17"
    assert fields["end"] == "2026-12-18"


def test_update_switches_all_day_to_timed():
    service, fake = _make(allow_write=True)
    fake.event_store["d@x"] = _event(
        "d@x",
        "День",
        "2026-12-17",
        "2026-12-18",
        all_day=True,
    )
    result = service.update("d@x", all_day=False)
    event = result["event"]
    assert event["all_day"] is False
    assert event["start"] == "2026-12-17 00:00"
    assert event["end"] == "2026-12-17 01:00"
    _old, fields = fake.updated[0]
    assert fmt_local(fields["start"]) == "2026-12-17 00:00"
    assert fmt_local(fields["end"]) == "2026-12-17 01:00"


def test_update_timed_start_after_old_end_moves_end():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.update("e@x", start="2026-12-17 12:00")
    event = result["event"]
    assert event["start"] == "2026-12-17 12:00"
    assert event["end"] == "2026-12-17 13:00"


def test_update_explicit_end_and_all_day_end():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.update("e@x", end="2026-12-17 15:00")
    assert result["event"]["end"] == "2026-12-17 15:00"
    result2 = service.update("e@x", all_day=True, end="2026-12-20")
    assert result2["event"]["start"] == "2026-12-17"
    assert result2["event"]["end"] == "2026-12-20"


def test_update_validation_and_not_found():
    service, fake = _make(allow_write=True)
    _seed(fake)
    with pytest.raises(CalendarUsageError) as exc_info:
        service.update("e@x")
    assert "хотя бы одно поле" in str(exc_info.value)
    with pytest.raises(CalendarUsageError):
        service.update("e@x", summary=None)
    with pytest.raises(CalendarUsageError) as exc_unknown:
        service.update("e@x", unknown="x")
    assert "неизвестное поле" in str(exc_unknown.value)
    with pytest.raises(CalendarUsageError) as exc_not_found:
        service.update("missing@x", summary="S")
    assert str(exc_not_found.value) == "событие не найдено: uid=missing@x"
    with pytest.raises(CalendarUsageError):
        service.update("e@x", summary="")
    with pytest.raises(CalendarUsageError):
        service.update("e@x", reminders=[-5])
    with pytest.raises(CalendarUsageError):
        service.update(None, summary="S")


# ── удаление ──────────────────────────────────────────────────────


def test_delete_requires_allow_write_and_confirm():
    service, fake = _make(allow_write=False)
    _seed(fake)
    with pytest.raises(CalendarUsageError) as exc_info:
        service.delete("e@x", confirm=True)
    assert str(exc_info.value) == (
        "календарь: запись выключена (calendar.allow_write: true)"
    )

    service2, fake2 = _make(allow_write=True)
    _seed(fake2)
    for bad in (False, None, 1, "true"):
        with pytest.raises(CalendarUsageError) as exc_confirm:
            service2.delete("e@x", confirm=bad)
        assert str(exc_confirm.value) == (
            "нужен confirm=true (удаление необратимо)"
        )
    assert fake2.deleted == []


def test_delete_success_and_not_found():
    service, fake = _make(allow_write=True)
    _seed(fake)
    result = service.delete("e@x", confirm=True)
    assert result == {
        "ok": True,
        "deleted": True,
        "uid": "e@x",
        "calendar": "Работа",
    }
    assert len(fake.deleted) == 1
    assert fake.deleted[0]["href"] == "/calends/1/events-abc/e@x.ics"

    with pytest.raises(CalendarUsageError) as exc_info:
        service.delete("missing@x", confirm=True)
    assert str(exc_info.value) == "событие не найдено: uid=missing@x"
    with pytest.raises(CalendarUsageError):
        service.delete(None, confirm=True)


# ── логи ──────────────────────────────────────────────────────────


def test_logs_have_no_descriptions_or_secrets(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    secret_desc = "СЕКРЕТНОЕ-ОПИСАНИЕ-СОБЫТИЯ-777"
    secret_title = "СЕКРЕТНЫЙ-ЗАГОЛОВОК-888"
    service, fake = _make(allow_write=True)
    fake.events_by_cal["events-abc"] = [
        _event(
            "e@x",
            secret_title,
            "2026-12-17 10:00",
            "2026-12-17 11:00",
            description=secret_desc,
        )
    ]
    service.events(full=True)
    service.create(calendar="Работа", summary=secret_title, start="2026-12-17 10:00", description=secret_desc)
    log_text = caplog.text
    assert secret_desc not in log_text
    assert secret_title not in log_text
    assert "calendar: events count=1 ms=" in log_text
    assert "calendar: create count=1 ms=" in log_text
