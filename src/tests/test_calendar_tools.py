"""Тесты инструментов набора ``calendar`` (8 штук) с фейковым сервисом."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from prokop.calendar import tools as cal_tools
from prokop.calendar.config import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.service import CalendarService
from prokop.tools.registry import get_registry

TOOL_NAMES = [
    "cal_calendars",
    "cal_events",
    "cal_event_get",
    "cal_today",
    "cal_week",
    "cal_create",
    "cal_update",
    "cal_delete",
]

EVENTS_RESULT = {
    "date_from": "2026-12-17",
    "date_to": "2026-12-24",
    "events": [
        {
            "uid": "e@x",
            "summary": "Встреча",
            "start": "2026-12-17 10:00",
            "end": "2026-12-17 11:00",
            "all_day": False,
            "location": "Офис",
            "url": "",
            "rrule": "",
            "reminders": [],
            "calendar": "Работа",
            "calendar_id": "events-abc",
        }
    ],
    "count": 1,
    "truncated": False,
    "errors": [],
}

EVENT_RESULT = {
    "event": {
        "uid": "e@x",
        "summary": "Встреча",
        "start": "2026-12-17 10:00",
        "end": "2026-12-17 11:00",
        "all_day": False,
        "location": "Офис",
        "url": "",
        "rrule": "",
        "reminders": [],
        "calendar": "Работа",
        "calendar_id": "events-abc",
        "description": "описание",
        "description_truncated": False,
        "status": "CONFIRMED",
        "recurrence_id": None,
        "href": "/calends/1/events-abc/e@x.ics",
        "etag": '"e1"',
    }
}


class FakeService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None
        self.calendars_result = {
            "calendars": [{"id": "events-abc", "name": "Работа", "color": "#FF0000"}],
            "count": 1,
        }
        self.events_result = json.loads(json.dumps(EVENTS_RESULT))
        self.event_get_result = json.loads(json.dumps(EVENT_RESULT))
        self.create_result = {"ok": True, "event": json.loads(json.dumps(EVENT_RESULT["event"]))}
        self.update_result = {"ok": True, "event": json.loads(json.dumps(EVENT_RESULT["event"]))}
        self.delete_result = {
            "ok": True,
            "deleted": True,
            "uid": "e@x",
            "calendar": "Работа",
        }

    def _enter(self, name: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((name, kwargs))
        if self.error is not None:
            raise self.error

    def calendars(self):
        self._enter("calendars", {})
        return self.calendars_result

    def events(self, **kwargs):
        self._enter("events", kwargs)
        return self.events_result

    def event_get(self, uid=None):
        self._enter("event_get", {"uid": uid})
        return self.event_get_result

    def today(self):
        self._enter("today", {})
        return self.events_result

    def week(self, days=None):
        self._enter("week", {"days": days})
        return self.events_result

    def create(self, **kwargs):
        self._enter("create", kwargs)
        return self.create_result

    def update(self, uid=None, **kwargs):
        self._enter("update", {"uid": uid, **kwargs})
        return self.update_result

    def delete(self, uid=None, confirm=False):
        self._enter("delete", {"uid": uid, "confirm": confirm})
        return self.delete_result


@pytest.fixture(autouse=True)
def _reset_runtime():
    cal_tools.reset_calendar_tools()
    yield
    cal_tools.reset_calendar_tools()


def _run(coro):
    return json.loads(asyncio.run(coro))


def _walk(node: Any):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


# ── регистрация и схемы ───────────────────────────────────────────


def test_registration_idempotent_and_exactly_8_tools():
    registry = get_registry()
    cal_tools.register_tools(registry)
    cal_tools.register_tools(registry)
    tools = registry.by_toolset(cal_tools.TOOLSET)
    assert cal_tools.TOOLSET == "calendar"
    assert sorted(t.name for t in tools) == sorted(TOOL_NAMES)
    assert len(tools) == 8
    for tool in tools:
        assert tool.toolset == "calendar"
        assert tool.handler is not None


def test_schemas_have_no_type_arrays():
    for name, schema, _handler, _limit in cal_tools._TOOLS:
        params = schema["parameters"]
        assert params["type"] == "object"
        assert "properties" in params
        assert "required" in params
        for node in _walk(params):
            assert not isinstance(node.get("type"), list), name


def test_schemas_required_fields():
    def required(schema):
        return schema["parameters"]["required"]

    assert required(cal_tools.CAL_CALENDARS_SCHEMA) == []
    assert required(cal_tools.CAL_EVENTS_SCHEMA) == []
    assert required(cal_tools.CAL_EVENT_GET_SCHEMA) == ["uid"]
    assert required(cal_tools.CAL_TODAY_SCHEMA) == []
    assert required(cal_tools.CAL_WEEK_SCHEMA) == []
    assert required(cal_tools.CAL_CREATE_SCHEMA) == ["calendar", "summary", "start"]
    assert required(cal_tools.CAL_UPDATE_SCHEMA) == ["uid"]
    assert required(cal_tools.CAL_DELETE_SCHEMA) == ["uid"]
    create_props = cal_tools.CAL_CREATE_SCHEMA["parameters"]["properties"]
    assert create_props["reminders"]["items"]["type"] == "integer"
    assert create_props["reminders"]["maxItems"] == 5
    delete_props = cal_tools.CAL_DELETE_SCHEMA["parameters"]["properties"]
    assert delete_props["confirm"]["type"] == "boolean"
    assert delete_props["confirm"]["default"] is False


# ── успешные вызовы ───────────────────────────────────────────────


def test_cal_calendars_success():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(cal_tools.handle_cal_calendars())
    assert payload == fake.calendars_result
    assert fake.calls == [("calendars", {})]


def test_cal_events_success_passes_args():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(
        cal_tools.handle_cal_events(
            calendar="Работа",
            date_from="2026-12-17",
            date_to="2026-12-18",
            query="встреча",
            limit=10,
            full=True,
        )
    )
    assert payload["count"] == 1
    assert payload["events"][0]["uid"] == "e@x"
    assert fake.calls == [
        (
            "events",
            {
                "calendar": "Работа",
                "date_from": "2026-12-17",
                "date_to": "2026-12-18",
                "query": "встреча",
                "limit": 10,
                "full": True,
            },
        )
    ]


def test_cal_events_defaults():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(cal_tools.handle_cal_events())
    assert payload == fake.events_result
    assert fake.calls[0][1] == {
        "calendar": None,
        "date_from": None,
        "date_to": None,
        "query": "",
        "limit": None,
        "full": False,
    }


def test_cal_event_get_success():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(cal_tools.handle_cal_event_get(uid="e@x"))
    assert payload["event"]["uid"] == "e@x"
    assert payload["event"]["etag"] == '"e1"'
    assert fake.calls == [("event_get", {"uid": "e@x"})]


def test_cal_today_and_week_success():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    assert _run(cal_tools.handle_cal_today()) == fake.events_result
    assert _run(cal_tools.handle_cal_week()) == fake.events_result
    assert _run(cal_tools.handle_cal_week(days=14)) == fake.events_result
    assert fake.calls == [
        ("today", {}),
        ("week", {"days": None}),
        ("week", {"days": 14}),
    ]


def test_cal_create_success_all_args():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(
        cal_tools.handle_cal_create(
            calendar="Работа",
            summary="Встреча",
            start="2026-12-17 10:00",
            end="2026-12-17 11:00",
            all_day=False,
            description="Описание",
            location="Офис",
            url="https://example.test",
            rrule="FREQ=WEEKLY",
            reminders=[15, 0],
            uid="e@x",
        )
    )
    assert payload["ok"] is True
    assert payload["event"]["uid"] == "e@x"
    assert fake.calls[0][0] == "create"
    kwargs = fake.calls[0][1]
    assert kwargs["calendar"] == "Работа"
    assert kwargs["summary"] == "Встреча"
    assert kwargs["start"] == "2026-12-17 10:00"
    assert kwargs["end"] == "2026-12-17 11:00"
    assert kwargs["all_day"] is False
    assert kwargs["description"] == "Описание"
    assert kwargs["location"] == "Офис"
    assert kwargs["url"] == "https://example.test"
    assert kwargs["rrule"] == "FREQ=WEEKLY"
    assert kwargs["reminders"] == [15, 0]
    assert kwargs["uid"] == "e@x"


def test_cal_update_and_delete_success():
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(
        cal_tools.handle_cal_update(
            uid="e@x", summary="Новое", all_day=True, reminders=[15]
        )
    )
    assert payload["ok"] is True
    assert fake.calls[0] == (
        "update",
        {"uid": "e@x", "summary": "Новое", "all_day": True, "reminders": [15]},
    )
    deleted = _run(cal_tools.handle_cal_delete(uid="e@x", confirm=True))
    assert deleted == fake.delete_result
    assert fake.calls[1] == ("delete", {"uid": "e@x", "confirm": True})


def test_blocking_work_runs_in_to_thread(monkeypatch):
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    called: list[str] = []

    async def fake_to_thread(func, *args, **kwargs):
        called.append("to_thread")
        return func(*args, **kwargs)

    monkeypatch.setattr(cal_tools.asyncio, "to_thread", fake_to_thread)
    _run(cal_tools.handle_cal_calendars())
    assert called == ["to_thread"]


# ── ошибки ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "handler,args",
    [
        (cal_tools.handle_cal_calendars, {}),
        (cal_tools.handle_cal_events, {}),
        (cal_tools.handle_cal_event_get, {"uid": "e@x"}),
        (cal_tools.handle_cal_today, {}),
        (cal_tools.handle_cal_week, {}),
        (cal_tools.handle_cal_create, {"calendar": "Работа", "summary": "S", "start": "2026-12-17"}),
        (cal_tools.handle_cal_update, {"uid": "e@x", "summary": "S"}),
        (cal_tools.handle_cal_delete, {"uid": "e@x", "confirm": True}),
    ],
)
def test_service_errors_become_json_error(handler, args):
    for exc, needle in (
        (CalendarUsageError("плохой аргумент"), "плохой аргумент"),
        (CalendarRuntimeError("сеть недоступна"), "сеть недоступна"),
    ):
        fake = FakeService()
        fake.error = exc
        cal_tools.configure_calendar_tools(service=fake)
        payload = _run(handler(**args))
        assert set(payload) == {"error"}
        assert payload["error"].startswith(handler.__name__.replace("handle_", "") + ": ")
        assert needle in payload["error"]


def test_unexpected_error_internal_message():
    class Boom:
        def calendars(self):
            raise ValueError("секрет внутри")

    cal_tools.configure_calendar_tools(service=Boom())
    payload = _run(cal_tools.handle_cal_calendars())
    assert payload == {"error": "cal_calendars: внутренняя ошибка (ValueError)"}


def test_read_only_blocks_write_tools():
    service = CalendarService(
        CalendarConfig(enabled=True, allow_write=False),
        Path("unused.json"),
        client=object(),
    )
    cal_tools.configure_calendar_tools(service=service)
    for coro in (
        cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17 10:00"
        ),
        cal_tools.handle_cal_update(uid="e@x", summary="S"),
        cal_tools.handle_cal_delete(uid="e@x", confirm=True),
    ):
        payload = _run(coro)
        assert "error" in payload
        assert "запись выключена (calendar.allow_write: true)" in payload["error"]


def test_delete_requires_confirm():
    service = CalendarService(
        CalendarConfig(enabled=True, allow_write=True),
        Path("unused.json"),
        client=object(),
    )
    cal_tools.configure_calendar_tools(service=service)
    payload = _run(cal_tools.handle_cal_delete(uid="e@x"))
    assert "error" in payload
    assert "нужен confirm=true (удаление необратимо)" in payload["error"]
    payload2 = _run(cal_tools.handle_cal_delete(uid="e@x", confirm=False))
    assert "нужен confirm=true" in payload2["error"]


@pytest.mark.parametrize(
    "call",
    [
        lambda: cal_tools.handle_cal_events(query="x" * 201),
        lambda: cal_tools.handle_cal_events(query=123),
        lambda: cal_tools.handle_cal_events(limit=0),
        lambda: cal_tools.handle_cal_events(limit=501),
        lambda: cal_tools.handle_cal_events(limit=True),
        lambda: cal_tools.handle_cal_events(full="yes"),
        lambda: cal_tools.handle_cal_event_get(uid=None),
        lambda: cal_tools.handle_cal_event_get(uid=""),
        lambda: cal_tools.handle_cal_week(days=0),
        lambda: cal_tools.handle_cal_week(days=61),
        lambda: cal_tools.handle_cal_week(days=True),
        lambda: cal_tools.handle_cal_create(summary="S", start="2026-12-17"),
        lambda: cal_tools.handle_cal_create(calendar="Работа", start="2026-12-17"),
        lambda: cal_tools.handle_cal_create(calendar="Работа", summary="S"),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", all_day="yes"
        ),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", reminders=[1, 2, 3, 4, 5, 6]
        ),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", reminders=[43201]
        ),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", reminders=[-1]
        ),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", reminders=[True]
        ),
        lambda: cal_tools.handle_cal_create(
            calendar="Работа", summary="S", start="2026-12-17", reminders="15"
        ),
        lambda: cal_tools.handle_cal_update(uid="e@x"),
        lambda: cal_tools.handle_cal_update(uid=None, summary="S"),
        lambda: cal_tools.handle_cal_update(uid="e@x", summary=""),
        lambda: cal_tools.handle_cal_update(uid="e@x", all_day="yes"),
        lambda: cal_tools.handle_cal_delete(uid=None, confirm=True),
        lambda: cal_tools.handle_cal_delete(uid="e@x", confirm="true"),
    ],
)
def test_argument_validation_errors(call):
    fake = FakeService()
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(call())
    assert set(payload) == {"error"}
    assert fake.calls == []


def test_disabled_service_returns_error():
    cal_tools.configure_calendar_tools(config=CalendarConfig(enabled=False))
    payload = _run(cal_tools.handle_cal_calendars())
    assert "error" in payload
    assert "календарь выключен (calendar.enabled: true)" in payload["error"]


# ── конфигурация и логи ───────────────────────────────────────────


def test_load_calendar_config_override():
    cfg = CalendarConfig(enabled=True, max_events=5)
    cal_tools.configure_calendar_tools(config=cfg)
    assert cal_tools.load_calendar_config() is cfg

    cal_tools.configure_calendar_tools(config={"enabled": True, "max_events": 7})
    parsed = cal_tools.load_calendar_config()
    assert parsed.enabled is True
    assert parsed.max_events == 7

    cal_tools.configure_calendar_tools(config={"enabled": "yes"})
    with pytest.raises(CalendarUsageError) as exc_info:
        cal_tools.load_calendar_config()
    assert "calendar.enabled:" in str(exc_info.value)


def test_reset_calendar_tools_clears_runtime():
    fake = FakeService()
    cal_tools.configure_calendar_tools(
        config={"enabled": True}, creds_path="x", service=fake, client=object()
    )
    cal_tools.reset_calendar_tools()
    assert all(value is None for value in cal_tools._RUNTIME.values())
    assert cal_tools._RUNTIME["service"] is None


def test_logs_have_no_descriptions_or_secrets(caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    fake = FakeService()
    secret_desc = "СЕКРЕТНОЕ-ОПИСАНИЕ-TOOL-777"
    fake.events_result["events"][0]["description"] = secret_desc
    cal_tools.configure_calendar_tools(service=fake)
    payload = _run(cal_tools.handle_cal_events(full=True))
    assert payload["events"][0]["description"] == secret_desc
    assert secret_desc not in caplog.text
    assert "cal_events ok ms=" in caplog.text
