"""Тесты CLI календаря: ``prokop calendar list|events|today|week|create|update|delete``.

Сеть не используется: сервис подменяется фейком через
``prokop.cli.calendar_cmd.build_calendar_service`` (monkeypatch); для
проверки кредов/путей используется реальный ``CalendarService`` с
временным профилем и фейковым CalDAV-клиентом.
"""

from __future__ import annotations

import io
import json
import logging
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.calendar import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarService,
    CalendarUsageError,
)
from prokop.cli import calendar_cmd
from prokop.cli.commands import EXIT_RUNTIME, EXIT_USAGE, Context
from prokop.cli.main import EXIT_OK, build_parser, main
from prokop.config import Config

CALENDARS_DATA: dict[str, Any] = {
    "calendars": [
        {"id": "events-abc", "name": "Работа", "color": "#FF0000"},
    ],
    "count": 1,
}

EVENT: dict[str, Any] = {
    "uid": "e1@prokop.local",
    "summary": "Встреча",
    "start": "2026-12-17 10:00",
    "end": "2026-12-17 11:00",
    "all_day": False,
    "location": "Офис",
    "url": "",
    "rrule": "",
    "reminders": [15],
    "calendar": "Работа",
    "calendar_id": "events-abc",
}

EVENTS_DATA: dict[str, Any] = {
    "date_from": "2026-12-17",
    "date_to": "2026-12-24",
    "events": [EVENT],
    "count": 1,
    "truncated": False,
    "errors": [],
}


class FakeCalendarService:
    def __init__(self) -> None:
        self.errors: dict[str, Exception] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.summary_by_uid: dict[str, str] = {"e1@prokop.local": "Встреча"}

    def _maybe_raise(self, name: str) -> None:
        exc = self.errors.get(name)
        if exc is not None:
            raise exc

    def calendars(self) -> dict[str, Any]:
        self.calls.append(("calendars", {}))
        self._maybe_raise("calendars")
        return dict(CALENDARS_DATA)

    def events(
        self,
        calendar: Any = None,
        date_from: Any = None,
        date_to: Any = None,
        query: Any = "",
        limit: Any = None,
        full: Any = False,
    ) -> dict[str, Any]:
        self.calls.append(
            (
                "events",
                {
                    "calendar": calendar,
                    "date_from": date_from,
                    "date_to": date_to,
                    "query": query,
                    "limit": limit,
                    "full": full,
                },
            )
        )
        self._maybe_raise("events")
        return dict(EVENTS_DATA)

    def today(self) -> dict[str, Any]:
        self.calls.append(("today", {}))
        self._maybe_raise("today")
        return dict(EVENTS_DATA)

    def week(self, days: Any = None) -> dict[str, Any]:
        self.calls.append(("week", {"days": days}))
        self._maybe_raise("week")
        return dict(EVENTS_DATA)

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
        self.calls.append(
            (
                "create",
                {
                    "calendar": calendar,
                    "summary": summary,
                    "start": start,
                    "end": end,
                    "all_day": all_day,
                    "description": description,
                    "location": location,
                    "url": url,
                    "rrule": rrule,
                    "reminders": list(reminders)
                    if reminders is not None
                    else None,
                    "uid": uid,
                },
            )
        )
        self._maybe_raise("create")
        event = dict(EVENT)
        event.update(
            {
                "uid": uid or "e1@prokop.local",
                "summary": summary,
                "start": start,
                "end": end or start,
                "all_day": bool(all_day),
                "location": location or "",
                "url": url or "",
                "rrule": rrule or "",
                "reminders": list(reminders) if reminders is not None else [],
                "calendar": calendar or "Работа",
                "description": description or "",
                "description_truncated": False,
            }
        )
        return {"ok": True, "event": event}

    def update(self, uid: Any = None, **fields: Any) -> dict[str, Any]:
        self.calls.append(("update", {"uid": uid, **fields}))
        self._maybe_raise("update")
        event = dict(EVENT)
        event.update({"uid": uid or EVENT["uid"]})
        event.update(fields)
        event.setdefault("description", "")
        event.setdefault("description_truncated", False)
        return {"ok": True, "event": event}

    def event_get(self, uid: Any = None) -> dict[str, Any]:
        self.calls.append(("event_get", {"uid": uid}))
        self._maybe_raise("event_get")
        return {
            "event": {
                "uid": uid,
                "summary": self.summary_by_uid.get(str(uid), ""),
            }
        }

    def delete(self, uid: Any = None, confirm: Any = False) -> dict[str, Any]:
        self.calls.append(("delete", {"uid": uid, "confirm": confirm}))
        self._maybe_raise("delete")
        return {
            "ok": True,
            "deleted": True,
            "uid": uid,
            "calendar": "Работа",
        }


def context_loader(calendar: Any = None):
    def loader(home: Path) -> Config:
        config = Config()
        if calendar is not None:
            config.calendar = calendar
        return config

    return loader


def make_ctx(
    tmp_path: Path,
    *,
    calendar: Any = None,
    env: Optional[dict[str, str]] = None,
) -> Context:
    return Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=context_loader(calendar if calendar is not None else {}),
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def patch_calendar(
    monkeypatch: pytest.MonkeyPatch,
    fake: FakeCalendarService,
    calls: Optional[list] = None,
) -> None:
    def factory(ctx: Context, cfg: CalendarConfig) -> FakeCalendarService:
        if calls is not None:
            calls.append((ctx, cfg))
        return fake

    monkeypatch.setattr(calendar_cmd, "build_calendar_service", factory)


# --- парсер ----------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["calendar", "list"],
        [
            "calendar",
            "events",
            "--calendar",
            "Работа",
            "--from",
            "2026-12-01",
            "--to",
            "2026-12-31",
            "--query",
            "встреча",
            "--limit",
            "10",
            "--full",
        ],
        ["calendar", "today"],
        ["calendar", "week", "--days", "5"],
        [
            "calendar",
            "create",
            "--calendar",
            "Работа",
            "--summary",
            "Встреча",
            "--start",
            "2026-12-17 10:00",
            "--end",
            "2026-12-17 11:00",
            "--all-day",
            "--description",
            "d",
            "--location",
            "l",
            "--url",
            "https://example.com",
            "--rrule",
            "FREQ=WEEKLY",
            "--remind",
            "15",
            "--remind",
            "0",
            "--uid",
            "u1@x",
        ],
        [
            "calendar",
            "update",
            "e1@prokop.local",
            "--summary",
            "Новое",
            "--start",
            "2026-12-17 10:00",
            "--no-all-day",
            "--remind",
            "5",
        ],
        ["calendar", "delete", "e1@prokop.local", "--confirm"],
    ],
)
def test_parser_knows_calendar_subcommands(argv):
    args = build_parser().parse_args(argv)
    assert args.command == "calendar"
    assert args.calendar_command == argv[1]


def test_calendar_missing_and_unknown_subcommand_is_code_1(tmp_path):
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar"], context=ctx) == EXIT_USAGE
    assert "укажите подкоманду" in err(ctx)

    ctx2 = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "move", "e1"], context=ctx2) == EXIT_USAGE
    assert "ошибка" in err(ctx2)


# --- выключено / конфигурация ---------------------------------------------


def test_calendar_disabled_is_usage_error(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    calls: list = []
    patch_calendar(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, calendar={"enabled": False})
    assert main(["calendar", "list"], context=ctx) == EXIT_USAGE
    assert "календарь выключен" in err(ctx)
    assert calls == [] and fake.calls == []


def test_calendar_default_section_disabled(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    calls: list = []
    patch_calendar(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path)
    assert main(["calendar", "today"], context=ctx) == EXIT_USAGE
    assert "календарь выключен" in err(ctx)
    assert calls == []


def test_calendar_broken_section_is_config_error(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    calls: list = []
    patch_calendar(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "refresh_token": "x"})
    assert main(["calendar", "list"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert "calendar.refresh_token" in err(ctx)
    assert calls == []


def test_calendar_non_dict_section_is_config_error(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    calls: list = []
    patch_calendar(monkeypatch, fake, calls)
    ctx = make_ctx(tmp_path, calendar="bad")
    assert main(["calendar", "list"], context=ctx) == EXIT_USAGE
    assert "ошибка конфигурации" in err(ctx)
    assert calls == []


def test_calendar_factory_receives_ctx_and_cfg(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    calls: list = []
    patch_calendar(monkeypatch, fake, calls)
    ctx = make_ctx(
        tmp_path, calendar={"enabled": True, "allow_write": True}
    )
    assert main(["calendar", "list"], context=ctx) == EXIT_OK
    assert len(calls) == 1
    seen_ctx, cfg = calls[0]
    assert seen_ctx is ctx
    assert isinstance(cfg, CalendarConfig)
    assert cfg.enabled is True
    assert cfg.allow_write is True


def test_build_calendar_service_uses_creds_path(tmp_path):
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    service = calendar_cmd.build_calendar_service(ctx, CalendarConfig(enabled=True))
    assert Path(service.creds_path) == (
        ctx.home / "secrets" / "yandex_calendar.json"
    )

    override = tmp_path / "custom_cal.json"
    ctx2 = make_ctx(
        tmp_path,
        calendar={"enabled": True},
        env={"YANDEX_CALENDAR_CREDS": str(override)},
    )
    service2 = calendar_cmd.build_calendar_service(
        ctx2, CalendarConfig(enabled=True)
    )
    assert Path(service2.creds_path) == override


# --- креды и реальный сервис ----------------------------------------------


def test_calendar_no_creds_is_usage_error(tmp_path):
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "list"], context=ctx) == EXIT_USAGE
    assert "ошибка:" in err(ctx)
    assert "yandex_calendar.json" in err(ctx)


class FakeCalDavClient:
    def calendars(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "events-abc",
                "name": "Работа",
                "color": "#FF0000",
                "href": "/calends/1/events-abc/",
            }
        ]


def test_calendar_creds_file_secrets_not_leaked(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    creds_path = tmp_path / "home" / "secrets" / "yandex_calendar.json"
    creds_path.parent.mkdir(parents=True)
    secrets = [
        "refresh-secret-abc",
        "client-secret-abc",
        "access-secret-abc",
    ]
    creds_path.write_text(
        json.dumps(
            {
                "refresh_token": secrets[0],
                "client_id": "cid",
                "client_secret": secrets[1],
                "access_token": secrets[2],
                "expires_at": 0,
            }
        ),
        encoding="utf-8",
    )
    cfg = CalendarConfig(enabled=True)
    real_service = CalendarService(cfg, creds_path, client=FakeCalDavClient())
    monkeypatch.setattr(
        calendar_cmd,
        "build_calendar_service",
        lambda ctx, cfg: real_service,
    )
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "list", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 1
    assert payload["calendars"][0]["name"] == "Работа"
    for secret in secrets:
        assert secret not in out(ctx)
        assert secret not in err(ctx)
        assert secret not in caplog.text


# --- чтение через фейк -----------------------------------------------------


def test_calendar_list_json_and_text(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "list", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload == CALENDARS_DATA
    assert fake.calls == [("calendars", {})]

    ctx_text = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "list"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "events-abc" in text
    assert "Работа" in text
    assert "#FF0000" in text


def test_calendar_events_json_contract_and_text(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    argv = [
        "calendar",
        "events",
        "--calendar",
        "Работа",
        "--from",
        "2026-12-17",
        "--to",
        "2026-12-24",
        "--query",
        "Встреча",
        "--limit",
        "5",
        "--full",
        "--json",
    ]
    assert main(argv, context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert set(payload) == {
        "date_from",
        "date_to",
        "events",
        "count",
        "truncated",
        "errors",
    }
    assert payload["events"][0]["uid"] == EVENT["uid"]
    assert fake.calls[0][1] == {
        "calendar": "Работа",
        "date_from": "2026-12-17",
        "date_to": "2026-12-24",
        "query": "Встреча",
        "limit": 5,
        "full": True,
    }

    ctx_text = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "events"], context=ctx_text) == EXIT_OK
    line = "2026-12-17 10:00–2026-12-17 11:00 · Встреча · [Работа]"
    assert line in out(ctx_text)


def test_calendar_today_and_week(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "today", "--json"], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["count"] == 1
    assert fake.calls[-1] == ("today", {})

    ctx_week = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "week", "--days", "5", "--json"], context=ctx_week) == EXIT_OK
    assert json.loads(out(ctx_week))["events"][0]["summary"] == "Встреча"
    assert fake.calls[-1] == ("week", {"days": 5})

    ctx_week_text = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "week"], context=ctx_week_text) == EXIT_OK
    assert "Встреча" in out(ctx_week_text)


# --- запись ----------------------------------------------------------------


def test_calendar_create_json_human_and_args(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    argv = [
        "calendar",
        "create",
        "--calendar",
        "Работа",
        "--summary",
        "Встреча",
        "--start",
        "2026-12-17 10:00",
        "--end",
        "2026-12-17 11:00",
        "--all-day",
        "--description",
        "Описание",
        "--location",
        "Офис",
        "--url",
        "https://example.com/e",
        "--rrule",
        "FREQ=WEEKLY",
        "--remind",
        "15",
        "--remind",
        "0",
        "--uid",
        "e1@prokop.local",
        "--json",
    ]
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert main(argv, context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["ok"] is True
    assert payload["event"]["uid"] == "e1@prokop.local"
    assert payload["event"]["summary"] == "Встреча"
    call = fake.calls[-1][1]
    assert call == {
        "calendar": "Работа",
        "summary": "Встреча",
        "start": "2026-12-17 10:00",
        "end": "2026-12-17 11:00",
        "all_day": True,
        "description": "Описание",
        "location": "Офис",
        "url": "https://example.com/e",
        "rrule": "FREQ=WEEKLY",
        "reminders": [15, 0],
        "uid": "e1@prokop.local",
    }

    ctx_text = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "calendar",
                "create",
                "--calendar",
                "Работа",
                "--summary",
                "Встреча",
                "--start",
                "2026-12-17 10:00",
            ],
            context=ctx_text,
        )
        == EXIT_OK
    )
    text = out(ctx_text)
    assert text.startswith("OK · создано · ")
    assert "Встреча" in text
    assert "[Работа]" in text
    assert "uid=e1@prokop.local" in text


def test_calendar_update_all_day_and_no_all_day(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "calendar",
                "update",
                "e1@prokop.local",
                "--summary",
                "Новое",
                "--all-day",
            ],
            context=ctx,
        )
        == EXIT_OK
    )
    call = fake.calls[-1][1]
    assert call["summary"] == "Новое"
    assert call["all_day"] is True
    assert out(ctx).startswith("OK · обновлено · ")

    ctx2 = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(
            ["calendar", "update", "e1@prokop.local", "--no-all-day", "--json"],
            context=ctx2,
        )
        == EXIT_OK
    )
    assert fake.calls[-1][1]["all_day"] is False
    payload = json.loads(out(ctx2))
    assert payload["ok"] is True
    assert payload["event"]["all_day"] is False

    ctx3 = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "calendar",
                "update",
                "e1@prokop.local",
                "--description",
                "d",
                "--location",
                "l",
                "--url",
                "https://example.com",
                "--rrule",
                "FREQ=DAILY",
                "--remind",
                "10",
                "--remind",
                "5",
            ],
            context=ctx3,
        )
        == EXIT_OK
    )
    call3 = fake.calls[-1][1]
    assert call3["description"] == "d"
    assert call3["location"] == "l"
    assert call3["url"] == "https://example.com"
    assert call3["rrule"] == "FREQ=DAILY"
    assert call3["reminders"] == [10, 5]
    assert "all_day" not in call3


def test_calendar_update_requires_at_least_one_field(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert main(["calendar", "update", "e1@prokop.local"], context=ctx) == EXIT_USAGE
    assert "хотя бы одно поле" in err(ctx)
    assert fake.calls == []


def test_calendar_delete_requires_confirm_and_write(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    patch_calendar(monkeypatch, fake)

    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert main(["calendar", "delete", "e1@prokop.local"], context=ctx) == EXIT_USAGE
    assert "confirm" in err(ctx)
    assert fake.calls == []

    ctx_ro = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": False})
    assert (
        main(["calendar", "delete", "e1@prokop.local", "--confirm"], context=ctx_ro)
        == EXIT_USAGE
    )
    assert "запись выключена" in err(ctx_ro)
    assert fake.calls == []

    ctx_ok = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(["calendar", "delete", "e1@prokop.local", "--confirm", "--json"], context=ctx_ok)
        == EXIT_OK
    )
    payload = json.loads(out(ctx_ok))
    assert payload == {
        "ok": True,
        "deleted": True,
        "uid": "e1@prokop.local",
        "calendar": "Работа",
    }
    delete_call = [c for c in fake.calls if c[0] == "delete"][-1]
    assert delete_call[1] == {"uid": "e1@prokop.local", "confirm": True}

    ctx_text = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(["calendar", "delete", "e1@prokop.local", "--confirm"], context=ctx_text)
        == EXIT_OK
    )
    assert out(ctx_text).strip() == "OK · удалено · Встреча (Работа)"


# --- коды ошибок -----------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            CalendarUsageError(
                "календарь не найден: Нет; есть: Работа (events-abc)"
            ),
            EXIT_USAGE,
        ),
        (CalendarRuntimeError("CalDAV: список календарей: HTTP 503"), EXIT_RUNTIME),
        (ValueError("неверная дата"), EXIT_USAGE),
    ],
)
def test_calendar_errors_map_to_exit_codes(tmp_path, monkeypatch, exc, expected):
    fake = FakeCalendarService()
    fake.errors["events"] = exc
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True})
    assert main(["calendar", "events"], context=ctx) == expected
    assert f"ошибка: {exc}" in err(ctx)
    assert out(ctx) == ""


def test_calendar_unknown_event_on_delete_is_usage_error(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    fake.errors["delete"] = CalendarUsageError("событие не найдено: uid=missing")
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(["calendar", "delete", "missing", "--confirm"], context=ctx)
        == EXIT_USAGE
    )
    assert "не найдено" in err(ctx)


def test_calendar_runtime_error_on_create_is_code_2(tmp_path, monkeypatch):
    fake = FakeCalendarService()
    fake.errors["create"] = CalendarRuntimeError(
        "CalDAV: создание события: HTTP 500"
    )
    patch_calendar(monkeypatch, fake)
    ctx = make_ctx(tmp_path, calendar={"enabled": True, "allow_write": True})
    assert (
        main(
            [
                "calendar",
                "create",
                "--calendar",
                "Работа",
                "--summary",
                "Встреча",
                "--start",
                "2026-12-17 10:00",
            ],
            context=ctx,
        )
        == EXIT_RUNTIME
    )
    assert "HTTP 500" in err(ctx)
