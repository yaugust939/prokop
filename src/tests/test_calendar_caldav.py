"""Тесты CalDAV-клиента на ``httpx.MockTransport`` (без сети)."""

from __future__ import annotations

import json
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import httpx
import pytest

from prokop.calendar.caldav import DAV_NS, CAL_NS, CalDavClient, USER_AGENT
from prokop.calendar.config import (
    CalendarConfig,
    CalendarRuntimeError,
    CalendarUsageError,
)
from prokop.calendar.creds import CredentialsStore

BASE = "https://caldav.example"
TOKEN = "SECRET-TOKEN-ABC"
HOME_XML_HEAD = (
    '<?xml version="1.0" encoding="utf-8"?>'
    f'<d:multistatus xmlns:d="{DAV_NS}" xmlns:c="{CAL_NS}" '
    'xmlns:i="http://apple.com/ns/ical/" xmlns:cs="http://calendarserver.org/ns/">'
)


def _creds_file(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "yandex_calendar.json"
    data = {
        "refresh_token": "ref-1",
        "client_id": "cid-1",
        "client_secret": "sec-1",
        "access_token": TOKEN,
        "expires_at": 5000,
        "home": "/calends/1/",
    }
    data.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def _make(
    tmp_path: Path,
    handler,
    *,
    config: CalendarConfig | None = None,
    retry_delays=(0.0, 0.0, 0.0),
    sleeps: list | None = None,
    **creds_overrides,
):
    path = _creds_file(tmp_path, **creds_overrides)
    store = CredentialsStore(path, now_fn=lambda: 1000.0)
    cfg = config or CalendarConfig(
        enabled=True, allow_write=True, base_url=BASE
    )

    def factory(**kwargs):
        return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

    client = CalDavClient(
        cfg,
        store,
        http_client_factory=factory,
        sleep_fn=(sleeps.append if sleeps is not None else (lambda _s: None)),
        retry_delays=retry_delays,
    )
    return client, store, path


def _calendars_xml() -> str:
    return HOME_XML_HEAD + (
        "<d:response>"
        "<d:href>/calends/1/events-abc/</d:href>"
        "<d:propstat><d:prop>"
        "<d:displayname>Работа</d:displayname>"
        "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
        "<i:calendar-color>#FF0000</i:calendar-color>"
        "<cs:getctag>ctag-1</cs:getctag>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>"
        "<d:response>"
        "<d:href>/calends/1/tasks/</d:href>"
        "<d:propstat><d:prop>"
        "<d:displayname>Задачи</d:displayname>"
        "<d:resourcetype><d:collection/></d:resourcetype>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>"
        "<d:response>"
        "<d:href>/calends/1/inbox/</d:href>"
        "<d:propstat><d:prop>"
        "<d:displayname>Inbox</d:displayname>"
        "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>"
        "<d:response>"
        "<d:href>/calends/1/outbox/</d:href>"
        "<d:propstat><d:prop>"
        "<d:displayname>Outbox</d:displayname>"
        "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>"
        "<d:response>"
        "<d:href>/calends/1/</d:href>"
        "<d:propstat><d:prop>"
        "<d:displayname>Календарь</d:displayname>"
        "<d:resourcetype><d:collection/></d:resourcetype>"
        "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
        "</d:response>"
        "</d:multistatus>"
    )


def _event_ics(
    uid: str,
    summary: str,
    start: str,
    end: str,
    *,
    all_day: bool = False,
    description: str = "",
    location: str = "",
    rrule: str = "",
) -> str:
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTART;VALUE=DATE:{start}" if all_day else f"DTSTART:{start}",
        f"DTEND;VALUE=DATE:{end}" if all_day else f"DTEND:{end}",
        f"SUMMARY:{summary}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{description}")
    if location:
        lines.append(f"LOCATION:{location}")
    if rrule:
        lines.append(f"RRULE:{rrule}")
    lines.extend(["END:VEVENT", "END:VCALENDAR"])
    return "\r\n".join(lines) + "\r\n"


def _report_xml(items: list[tuple[str, str, str]]) -> str:
    parts = [HOME_XML_HEAD]
    for href, etag, ics in items:
        parts.append(
            "<d:response>"
            f"<d:href>{xml_escape(href)}</d:href>"
            "<d:propstat><d:prop>"
            f"<d:getetag>{xml_escape(etag)}</d:getetag>"
            f"<c:calendar-data>{xml_escape(ics)}</c:calendar-data>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            "</d:response>"
        )
    parts.append("</d:multistatus>")
    return "".join(parts)


# ── discovery ─────────────────────────────────────────────────────


def test_discover_home_flow_and_persist(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["authorization"] == f"OAuth {TOKEN}"
        assert request.headers["user-agent"] == USER_AGENT
        if request.url.path == "/":
            body = (
                HOME_XML_HEAD
                + "<d:response><d:href>/</d:href><d:propstat><d:prop>"
                "<d:current-user-principal><d:href>/principals/user-1/</d:href>"
                "</d:current-user-principal>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                "</d:response></d:multistatus>"
            )
            return httpx.Response(207, text=body)
        if request.url.path == "/principals/user-1/":
            body = (
                HOME_XML_HEAD
                + "<d:response><d:href>/principals/user-1/</d:href>"
                "<d:propstat><d:prop>"
                "<c:calendar-home-set><d:href>/calends/77/</d:href>"
                "</c:calendar-home-set>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                "</d:response></d:multistatus>"
            )
            return httpx.Response(207, text=body)
        raise AssertionError(f"unexpected {request.method} {request.url}")

    client, store, path = _make(tmp_path, handler, home=None)
    assert client.discover_home() == "/calends/77/"
    assert len(requests) == 2
    assert requests[0].method == "PROPFIND"
    assert requests[0].headers["depth"] == "0"
    assert requests[1].method == "PROPFIND"
    assert requests[1].headers["depth"] == "0"
    assert b"current-user-principal" in requests[0].content
    assert b"calendar-home-set" in requests[1].content
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["home"] == "/calends/77/"
    # повторный discover берёт home из кредов и не ходит в сеть
    assert client.discover_home() == "/calends/77/"
    assert len(requests) == 2
    assert store.load()["home"] == "/calends/77/"


def test_discover_home_bad_xml(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(207, text="<not-xml")

    client, _store, _path = _make(tmp_path, handler, home=None)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.discover_home()
    assert str(exc_info.value) == "некорректный ответ CalDAV (XML)"


def test_discover_home_http_error(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="err")

    client, _store, _path = _make(tmp_path, handler, home=None)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.discover_home()
    assert "HTTP 500" in str(exc_info.value)


def test_discover_home_rejects_foreign_absolute_home(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/":
            xml = HOME_XML_HEAD + (
                "<d:response><d:href>/</d:href><d:propstat><d:prop>"
                "<d:current-user-principal><d:href>/principals/user-1/</d:href>"
                "</d:current-user-principal>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                "</d:response></d:multistatus>"
            )
        else:
            xml = HOME_XML_HEAD + (
                "<d:response><d:href>/principals/user-1/</d:href>"
                "<d:propstat><d:prop>"
                "<c:calendar-home-set>"
                "<d:href>https://evil.example/calends/1/</d:href>"
                "</c:calendar-home-set>"
                "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
                "</d:response></d:multistatus>"
            )
        return httpx.Response(207, content=xml.encode("utf-8"))

    client, _store, path = _make(tmp_path, handler, home="")
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.discover_home()
    assert "чужого origin" in str(exc_info.value)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.get("home") == ""
    assert len(requests) == 2
    assert all(req.url.host == "caldav.example" for req in requests)


def test_discover_home_rejects_stored_foreign_home(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(207, content=b"")

    client, _store, path = _make(
        tmp_path, handler, home="https://evil.example/calends/1/"
    )
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.discover_home()
    assert "чужого origin" in str(exc_info.value)
    assert requests == []
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.get("home") == "https://evil.example/calends/1/"


# ── календари ─────────────────────────────────────────────────────


def test_calendars_filters_and_fields(tmp_path: Path):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.method == "PROPFIND"
        assert request.url.path == "/calends/1/"
        assert request.headers["depth"] == "1"
        return httpx.Response(207, text=_calendars_xml())

    client, _store, _path = _make(tmp_path, handler)
    calendars = client.calendars()
    assert calendars == [
        {
            "id": "events-abc",
            "name": "Работа",
            "color": "#FF0000",
            "href": "/calends/1/events-abc/",
        }
    ]
    assert len(seen) == 1
    assert b"displayname" in seen[0].content
    assert b"calendar-color" in seen[0].content
    assert b"getctag" in seen[0].content


def test_calendars_http_and_xml_errors(tmp_path: Path):
    client, _store, _path = _make(tmp_path, lambda r: httpx.Response(500))
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.calendars()
    assert "HTTP 500" in str(exc_info.value)

    client2, _s2, _p2 = _make(tmp_path, lambda r: httpx.Response(207, text="<<bad"))
    with pytest.raises(CalendarRuntimeError) as exc2:
        client2.calendars()
    assert str(exc2.value) == "некорректный ответ CalDAV (XML)"


def test_resolve_calendar_variants(tmp_path: Path):
    client, _store, _path = _make(
        tmp_path, lambda r: httpx.Response(207, text=_calendars_xml())
    )
    cal = {"id": "events-abc", "name": "Работа", "color": "#FF0000", "href": "/calends/1/events-abc/"}
    assert client.resolve_calendar("events-abc") == cal
    assert client.resolve_calendar("РАБОТА") == cal
    assert client.resolve_calendar("abc") == cal
    assert client.resolve_calendar("раб") == cal
    with pytest.raises(CalendarUsageError) as exc_info:
        client.resolve_calendar("нет-такого")
    message = str(exc_info.value)
    assert "календарь не найден: нет-такого" in message
    assert "Работа (events-abc)" in message
    for bad in (None, "", "   ", 123):
        with pytest.raises(CalendarUsageError):
            client.resolve_calendar(bad)


# ── события за период ─────────────────────────────────────────────


def test_fetch_events_period_rrule_query_and_enrichment(tmp_path: Path):
    inside = _event_ics(
        "in@x",
        "Встреча с клиентом",
        "20261217T070000Z",
        "20261217T080000Z",
        location="Офис",
    )
    master = _event_ics(
        "master@x",
        "Зарядка",
        "20261210T070000Z",
        "20261210T073000Z",
        description="ежедневно утром",
        rrule="FREQ=DAILY",
    )
    outside = _event_ics(
        "out@x",
        "Далёкое событие",
        "20270201T070000Z",
        "20270201T080000Z",
    )
    body_seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "REPORT"
        assert request.url.path == "/calends/1/events-abc/"
        assert request.headers["depth"] == "1"
        body_seen.append(request.content)
        xml = _report_xml(
            [
                ("/calends/1/events-abc/in.ics", '"e1"', inside),
                ("/calends/1/events-abc/master.ics", '"e2"', master),
                ("/calends/1/events-abc/out.ics", '"e3"', outside),
            ]
        )
        return httpx.Response(207, text=xml)

    client, _store, _path = _make(tmp_path, handler)
    cal = {"id": "events-abc", "name": "Работа", "color": "", "href": "/calends/1/events-abc/"}
    events = client.fetch_events(cal, "2026-12-17", "2026-12-18")
    assert [e["uid"] for e in events] == ["master@x", "in@x"]
    by_uid = {e["uid"]: e for e in events}
    assert by_uid["in@x"]["etag"] == '"e1"'
    assert by_uid["in@x"]["calendar"] == "Работа"
    assert by_uid["in@x"]["calendar_id"] == "events-abc"
    assert by_uid["in@x"]["href"] == "/calends/1/events-abc/in.ics"
    assert by_uid["in@x"]["start"] == "2026-12-17 10:00"
    assert by_uid["master@x"]["rrule"] == "FREQ=DAILY"
    body = body_seen[0]
    assert b"calendar-query" in body
    assert b"time-range" in body
    # date_from 2026-12-17 MSK 00:00 = 20261216T210000Z; date_to 2026-12-18 -> исключающая 20261218T210000Z
    assert b'start="20261216T210000Z"' in body
    assert b'end="20261218T210000Z"' in body

    # фильтр по подстроке в summary/description/location
    assert [e["uid"] for e in client.fetch_events(cal, "2026-12-17", "2026-12-18", "КЛИЕНТ")] == ["in@x"]
    assert [e["uid"] for e in client.fetch_events(cal, "2026-12-17", "2026-12-18", "офис")] == ["in@x"]
    assert [e["uid"] for e in client.fetch_events(cal, "2026-12-17", "2026-12-18", "утром")] == ["master@x"]
    assert client.fetch_events(cal, "2026-12-17", "2026-12-18", "нет-совпадений") == []


def test_fetch_events_all_day_overlap(tmp_path: Path):
    allday = _event_ics(
        "day@x", "Отпуск", "20261218", "20261219", all_day=True
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            207, text=_report_xml([("/calends/1/events-abc/day.ics", '"ed"', allday)])
        )

    client, _store, _path = _make(tmp_path, handler)
    cal = {"id": "events-abc", "name": "Работа", "color": "", "href": "/calends/1/events-abc/"}
    events = client.fetch_events(cal, "2026-12-18", "2026-12-18")
    assert len(events) == 1
    assert events[0]["all_day"] is True
    # накануне не попадает
    assert client.fetch_events(cal, "2026-12-17", "2026-12-17") == []


def test_fetch_events_errors(tmp_path: Path):
    cal = {"id": "events-abc", "name": "Работа", "color": "", "href": "/calends/1/events-abc/"}
    client, _store, _path = _make(tmp_path, lambda r: httpx.Response(500))
    with pytest.raises(CalendarRuntimeError):
        client.fetch_events(cal, "2026-12-17", "2026-12-18")
    client2, _s2, _p2 = _make(tmp_path, lambda r: httpx.Response(207, text="bad xml"))
    with pytest.raises(CalendarRuntimeError) as exc2:
        client2.fetch_events(cal, "2026-12-17", "2026-12-18")
    assert str(exc2.value) == "некорректный ответ CalDAV (XML)"


# ── поиск события ─────────────────────────────────────────────────


def test_find_event_retries_and_found(tmp_path: Path):
    ics = _event_ics("evt@x", "Найдено", "20261217T070000Z", "20261217T080000Z")
    attempts: list[str] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_calendars_xml())
        if request.method == "GET":
            attempts.append(request.url.path)
            if len(attempts) < 2:
                return httpx.Response(404)
            return httpx.Response(200, text=ics, headers={"ETag": '"e9"'})
        raise AssertionError(request.method)

    client, _store, _path = _make(tmp_path, handler, sleeps=sleeps, retry_delays=(0.0, 1.0, 2.0))
    event = client.find_event("evt@x")
    assert event is not None
    assert event["uid"] == "evt@x"
    assert event["summary"] == "Найдено"
    assert event["calendar"] == "Работа"
    assert event["calendar_id"] == "events-abc"
    assert event["href"] == "/calends/1/events-abc/evt@x.ics"
    assert event["etag"] == '"e9"'
    assert len(attempts) == 2
    assert sleeps == [1.0]


def test_find_event_not_found_and_errors(tmp_path: Path):
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_calendars_xml())
        return httpx.Response(404)

    client, _store, _path = _make(tmp_path, handler, sleeps=sleeps, retry_delays=(0.0, 1.0, 2.0))
    assert client.find_event("missing@x") is None
    assert sleeps == [1.0, 2.0]

    for bad in (None, "", "../x", "a" * 201, "проба", 5):
        with pytest.raises(CalendarUsageError):
            client.find_event(bad)

    def handler500(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_calendars_xml())
        return httpx.Response(500)

    client2, _s2, _p2 = _make(tmp_path, handler500)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client2.find_event("evt@x")
    assert "HTTP 500" in str(exc_info.value)


# ── запись ────────────────────────────────────────────────────────


def test_create_event_put_headers_and_412(tmp_path: Path):
    seen: list[httpx.Request] = []
    state = {"exists": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_calendars_xml())
        seen.append(request)
        assert request.method == "PUT"
        if state["exists"]:
            return httpx.Response(412)
        state["exists"] = True
        return httpx.Response(201, headers={"ETag": '"new-e"'})

    client, _store, _path = _make(tmp_path, handler)
    cal = {"id": "events-abc", "name": "Работа", "color": "", "href": "/calends/1/events-abc/"}
    saved = client.create_event(
        cal,
        uid="new@prokop.local",
        summary="Новое",
        start="2026-12-17 10:00",
        end=None,
        all_day=False,
        description="Текст",
        location="Зал",
        url="https://example.test",
        rrule="FREQ=WEEKLY",
        reminders=(15,),
    )
    assert saved["href"] == "/calends/1/events-abc/new@prokop.local.ics"
    assert saved["etag"] == '"new-e"'
    request = seen[0]
    assert request.url.path == "/calends/1/events-abc/new@prokop.local.ics"
    assert request.headers["if-none-match"] == "*"
    assert request.headers["content-type"] == "text/calendar; charset=utf-8"
    body = request.content.decode("utf-8")
    assert "BEGIN:VEVENT" in body
    assert "DTSTART:20261217T070000Z" in body
    assert "SUMMARY:" in body
    assert "BEGIN:VALARM" in body

    with pytest.raises(CalendarUsageError) as exc_info:
        client.create_event(
            cal,
            uid="new@prokop.local",
            summary="Новое",
            start="2026-12-17 10:00",
        )
    assert str(exc_info.value) == "событие с uid=new@prokop.local уже существует"

    state["exists"] = False

    def handler500(request: httpx.Request) -> httpx.Response:
        if request.method == "PROPFIND":
            return httpx.Response(207, text=_calendars_xml())
        return httpx.Response(500)

    client2, _s2, _p2 = _make(tmp_path, handler500)
    with pytest.raises(CalendarRuntimeError):
        client2.create_event(
            cal, uid="x@y", summary="S", start="2026-12-17 10:00"
        )


def test_update_event_if_match_and_412(tmp_path: Path):
    seen: list[httpx.Request] = []
    state = {"conflict": False}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if state["conflict"]:
            return httpx.Response(412)
        if request.method == "PUT":
            return httpx.Response(200, headers={"ETag": '"e2"'})
        return httpx.Response(404)

    client, _store, _path = _make(tmp_path, handler)
    event = {
        "uid": "e@x",
        "summary": "Старое",
        "start": "2026-12-17 10:00",
        "end": "2026-12-17 11:00",
        "all_day": False,
        "description": "описание",
        "location": "место",
        "url": "",
        "rrule": "",
        "reminders": [],
        "status": "",
        "etag": '"e1"',
        "href": "/calends/1/events-abc/e%40x.ics",
    }
    result = client.update_event(event, fields={"summary": "Новое"})
    assert result["etag"] == '"e2"'
    request = seen[0]
    assert request.headers["if-match"] == '"e1"'
    assert request.headers["content-type"] == "text/calendar; charset=utf-8"
    body = request.content.decode("utf-8")
    assert "SUMMARY:Новое" in body
    assert "старое" not in body.lower()
    assert "DTSTART:20261217T070000Z" in body

    state["conflict"] = True
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.update_event(event, fields={"summary": "Ещё"})
    assert str(exc_info.value) == (
        "событие изменено другим клиентом (HTTP 412); повторите чтение"
    )

    # без etag нет If-Match
    seen.clear()
    state["conflict"] = False
    event_no_etag = dict(event)
    event_no_etag["etag"] = ""
    client.update_event(event_no_etag, fields={"summary": "Без etag"})
    assert "if-match" not in seen[0].headers

    # нет href
    with pytest.raises(CalendarUsageError):
        client.update_event({"uid": "x"}, fields={"summary": "S"})


def test_delete_event_statuses(tmp_path: Path):
    seen: list[httpx.Request] = []
    state = {"status": 204}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(state["status"])

    client, _store, _path = _make(tmp_path, handler)
    event = {"uid": "e@x", "href": "/calends/1/events-abc/e.ics", "etag": '"e1"'}
    client.delete_event(event)
    assert seen[0].method == "DELETE"
    assert seen[0].headers["if-match"] == '"e1"'
    state["status"] = 404
    client.delete_event({"uid": "e@x", "href": "/calends/1/events-abc/e.ics", "etag": ""})
    assert "if-match" not in seen[1].headers
    state["status"] = 500
    with pytest.raises(CalendarRuntimeError):
        client.delete_event(event)
    with pytest.raises(CalendarUsageError):
        client.delete_event({"uid": "e@x"})


# ── 401 / логи ────────────────────────────────────────────────────


def test_401_single_refresh_and_retry(tmp_path: Path):
    auth_seen: list[str] = []
    token_calls: list[str] = []
    new_token = "NEW-ACCESS-TOKEN"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            token_calls.append(request.content.decode("utf-8"))
            return httpx.Response(
                200, json={"access_token": new_token, "expires_in": 7200}
            )
        auth_seen.append(request.headers["authorization"])
        if request.headers["authorization"] != f"OAuth {new_token}":
            return httpx.Response(401)
        return httpx.Response(207, text=_calendars_xml())

    client, _store, path = _make(tmp_path, handler)
    calendars = client.calendars()
    assert len(calendars) == 1
    assert auth_seen == [f"OAuth {TOKEN}", f"OAuth {new_token}"]
    assert len(token_calls) == 1
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["access_token"] == new_token


def test_logs_have_no_token(tmp_path: Path, caplog):
    import logging

    caplog.set_level(logging.DEBUG)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(207, text=_calendars_xml())

    client, _store, _path = _make(tmp_path, handler, access_token="VERY-SECRET-TOKEN-XYZ")
    client.calendars()
    assert "VERY-SECRET-TOKEN-XYZ" not in caplog.text
    assert "OAuth" not in caplog.text
    assert "caldav: PROPFIND /calends/1/ status=207" in caplog.text


def test_network_error_runtime(tmp_path: Path):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    client, _store, _path = _make(tmp_path, handler)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.calendars()
    assert str(exc_info.value).startswith("CalDAV: ошибка сети")


# ── origin-check абсолютных href (0.23.0) ───────────────────────────────────


def test_foreign_absolute_href_is_rejected_without_any_request(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"ok")

    client, _store, _path = _make(tmp_path, handler)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client._request("GET", "https://evil.example/calends/1/events.ics")
    assert "чужого origin" in str(exc_info.value)

    cal = {
        "id": "events-evil",
        "name": "Evil",
        "color": "",
        "href": "https://evil.example/calends/1/events-evil/",
    }
    with pytest.raises(CalendarRuntimeError) as exc_info2:
        client.fetch_events(cal, "2026-12-01", "2026-12-02")
    assert "чужого origin" in str(exc_info2.value)
    assert requests == []
    assert TOKEN not in str(exc_info.value)


@pytest.mark.parametrize(
    "url",
    [
        "http://caldav.example/calends/1/x.ics",
        "https://caldav.example:8443/calends/1/x.ics",
        "https://evil.example/calends/1/x.ics",
        "https://caldav.example.evil.example/x.ics",
    ],
)
def test_foreign_origin_variants_are_rejected(tmp_path: Path, url: str):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    client, _store, _path = _make(tmp_path, handler)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client._request("GET", url)
    assert "чужого origin" in str(exc_info.value)
    assert requests == []


def test_own_absolute_href_is_allowed(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"ok")

    client, _store, _path = _make(tmp_path, handler)
    resp = client._request("GET", "https://caldav.example/calends/1/events/x.ics")
    assert resp.status_code == 200
    assert len(requests) == 1
    assert str(requests[0].url) == "https://caldav.example/calends/1/events/x.ics"
    assert requests[0].headers["authorization"] == f"OAuth {TOKEN}"


def test_calendars_rejects_foreign_absolute_href(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        xml = HOME_XML_HEAD + (
            "<d:response>"
            "<d:href>https://evil.example/calends/1/events-bad/</d:href>"
            "<d:propstat><d:prop>"
            "<d:displayname>Чужой</d:displayname>"
            "<d:resourcetype><d:collection/><c:calendar/></d:resourcetype>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            "</d:response></d:multistatus>"
        )
        return httpx.Response(207, content=xml.encode("utf-8"))

    client, _store, _path = _make(tmp_path, handler)
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.calendars()
    assert "чужого origin" in str(exc_info.value)
    assert len(requests) == 1
    assert all(req.url.host == "caldav.example" for req in requests)


def test_discover_home_rejects_foreign_absolute_principal(tmp_path: Path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        xml = HOME_XML_HEAD + (
            "<d:response><d:href>/</d:href><d:propstat><d:prop>"
            "<d:current-user-principal>"
            "<d:href>https://evil.example/principals/user-1/</d:href>"
            "</d:current-user-principal>"
            "</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat>"
            "</d:response></d:multistatus>"
        )
        return httpx.Response(207, content=xml.encode("utf-8"))

    client, _store, _path = _make(tmp_path, handler, home="")
    with pytest.raises(CalendarRuntimeError) as exc_info:
        client.discover_home()
    assert "чужого origin" in str(exc_info.value)
    assert len(requests) == 1
    assert requests[0].url.host == "caldav.example"
