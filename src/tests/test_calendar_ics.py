"""Тесты ICS: parse_dt/fmt_local, складки, экранирование, сборка и разбор."""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import pytest

from prokop.calendar.config import CalendarUsageError
from prokop.calendar.ics import (
    MSK,
    build_event_ics,
    escape_text,
    fmt_local,
    fold_line,
    next_uid,
    parse_dt,
    parse_ics_events,
    unescape_text,
    update_event_ics,
)


def test_msk_offset():
    assert MSK.utcoffset(None) == timedelta(hours=3)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2026-12-17", "2026-12-17 00:00"),
        ("2026-12-17 10:00", "2026-12-17 10:00"),
        ("2026-12-17T10:00", "2026-12-17 10:00"),
        ("2026-12-17T10:00:30", "2026-12-17 10:00"),
        ("2026-12-17T10:00:00Z", "2026-12-17 13:00"),
        ("2026-12-17T10:00:00+05:00", "2026-12-17 08:00"),
        ("2026-12-17T10:00:00+0300", "2026-12-17 10:00"),
        (datetime(2026, 12, 17, 10, 0), "2026-12-17 10:00"),
        (datetime(2026, 12, 17, 7, 0, tzinfo=timezone.utc), "2026-12-17 10:00"),
        (date(2026, 12, 17), "2026-12-17 00:00"),
    ],
)
def test_parse_dt_and_fmt_local(value, expected):
    dt = parse_dt(value)
    assert dt.tzinfo is not None
    assert fmt_local(dt) == expected


def test_parse_dt_default_time():
    dt = parse_dt("2026-12-17", default_time="09:30")
    assert fmt_local(dt) == "2026-12-17 09:30"
    assert dt.utcoffset() == timedelta(hours=3)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "abc",
        "2026-13-40",
        "2026-12-17 25:00",
        "2026-12-17\n10:00",
        "17.12.2026",
        None,
        123,
        [],
        "2026-02-30",
    ],
)
def test_parse_dt_invalid(bad):
    with pytest.raises(CalendarUsageError):
        parse_dt(bad)


def test_fold_line_short_unchanged():
    assert fold_line("SUMMARY:Привет") == "SUMMARY:Привет"


def test_fold_line_long_ascii():
    line = "DESCRIPTION:" + "x" * 200
    folded = fold_line(line)
    parts = folded.split("\r\n")
    assert len(parts) > 2
    assert all(len(part.encode("utf-8")) <= 75 for part in parts)
    assert parts[0].startswith("DESCRIPTION:")
    assert all(part.startswith(" ") for part in parts[1:])
    unfolded = parts[0] + "".join(part[1:] for part in parts[1:])
    assert unfolded == line


def test_fold_line_cyrillic_utf8_not_split():
    line = "SUMMARY:" + "Привет мир " * 30
    folded = fold_line(line)
    parts = folded.split("\r\n")
    for part in parts:
        assert len(part.encode("utf-8")) <= 75
        part.encode("utf-8")  # не рвёт многобайтные символы
    unfolded = parts[0] + "".join(part[1:] for part in parts[1:])
    assert unfolded == line


def test_escape_unescape_roundtrip():
    original = "a,b;c\\d\ne"
    escaped = escape_text(original)
    assert escaped == "a\\,b\\;c\\\\d\\ne"
    assert unescape_text(escaped) == original
    assert "\\r" not in escape_text("a\r\nb")
    assert unescape_text(escape_text("a\r\nb")) == "a\nb"


def test_build_timed_event_scenario():
    ics = build_event_ics(
        uid="u1@prokop.local",
        summary="Встреча",
        start="2026-12-17 10:00",
        description="План, факт",
        location="Офис",
        url="https://example.test/meet",
        status="confirmed",
    )
    assert ics.endswith("\r\n")
    assert "\n" not in ics.replace("\r\n", "")
    assert "BEGIN:VCALENDAR" in ics
    assert "VERSION:2.0" in ics
    assert "PRODID:-//PROKOP//yandex-calendar//RU" in ics
    assert "CALSCALE:GREGORIAN" in ics
    assert "DTSTART:20261217T070000Z" in ics
    assert "DTEND:20261217T080000Z" in ics
    assert "SUMMARY:Встреча" in ics
    assert "DESCRIPTION:План\\, факт" in ics
    assert "LOCATION:Офис" in ics
    assert "URL:https://example.test/meet" in ics
    assert "STATUS:CONFIRMED" in ics
    events = parse_ics_events(ics)
    assert len(events) == 1
    event = events[0]
    assert event["uid"] == "u1@prokop.local"
    assert event["summary"] == "Встреча"
    assert event["start"] == "2026-12-17 10:00"
    assert event["end"] == "2026-12-17 11:00"
    assert event["all_day"] is False
    assert event["description"] == "План, факт"
    assert event["location"] == "Офис"
    assert event["url"] == "https://example.test/meet"
    assert event["status"] == "CONFIRMED"
    assert event["reminders"] == []
    assert event["recurrence_id"] is None


def test_build_all_day_with_reminders_scenario():
    ics = build_event_ics(
        uid="u2@prokop.local",
        summary="Отпуск",
        start="2026-12-17",
        all_day=True,
        reminders=(0, 15),
    )
    assert "DTSTART;VALUE=DATE:20261217" in ics
    assert "DTEND;VALUE=DATE:20261218" in ics
    assert "X-MICROSOFT-CDO-ALLDAYEVENT:1" in ics
    assert "TRIGGER:PT0S" in ics
    assert "TRIGGER:-PT15M" in ics
    assert ics.count("BEGIN:VALARM") == 2
    assert "ACTION:DISPLAY" in ics
    events = parse_ics_events(ics)
    assert len(events) == 1
    event = events[0]
    assert event["all_day"] is True
    assert event["start"] == "2026-12-17"
    assert event["end"] == "2026-12-18"
    assert event["reminders"] == [15, 0]


def test_build_with_rrule_and_escaped_newline():
    ics = build_event_ics(
        uid="u3@prokop.local",
        summary="Созвон; еженедельно",
        start="2026-12-17 10:00",
        end="2026-12-17 10:30",
        description="строка1\nстрока2",
        rrule="FREQ=WEEKLY;BYDAY=TH",
        status="tentative",
    )
    assert "RRULE:FREQ=WEEKLY;BYDAY=TH" in ics
    assert "SUMMARY:Созвон\\; еженедельно" in ics
    assert "строка1\\nстрока2" in ics
    event = parse_ics_events(ics)[0]
    assert event["rrule"] == "FREQ=WEEKLY;BYDAY=TH"
    assert event["summary"] == "Созвон; еженедельно"
    assert event["description"] == "строка1\nстрока2"
    assert event["status"] == "TENTATIVE"
    assert event["end"] == "2026-12-17 10:30"


@pytest.mark.parametrize(
    "bad",
    [
        "freq=weekly",
        "FREQ=WEEKLY BYDAY=MO",
        "FREQ=DAILY;COUNT=1;X=" + "A" * 220,
        "FREQ=DAILY\nRRULE:X",
        "",
    ],
)
def test_build_rrule_validation(bad):
    if bad == "":
        # пустой rrule допустим и просто не пишется
        ics = build_event_ics(uid="u@x", summary="S", start="2026-12-17", rrule="")
        assert "RRULE" not in ics
        return
    with pytest.raises(CalendarUsageError):
        build_event_ics(uid="u@x", summary="S", start="2026-12-17", rrule=bad)


def test_build_requires_uid_and_valid_reminders():
    with pytest.raises(CalendarUsageError):
        build_event_ics(uid="", summary="S", start="2026-12-17")
    with pytest.raises(CalendarUsageError):
        build_event_ics(uid="u@x", summary="S", start="2026-12-17", reminders=(-1,))
    with pytest.raises(CalendarUsageError):
        build_event_ics(uid="u@x", summary="S", start="2026-12-17", reminders=(True,))
    with pytest.raises(CalendarUsageError):
        build_event_ics(uid="u@x", summary="S", start="2026-12-17", all_day="yes")


def test_build_all_day_custom_end_and_timed_custom_end():
    ics = build_event_ics(
        uid="u4@x", summary="S", start="2026-12-17", end="2026-12-20", all_day=True
    )
    assert "DTSTART;VALUE=DATE:20261217" in ics
    assert "DTEND;VALUE=DATE:20261220" in ics
    ics2 = build_event_ics(
        uid="u5@x", summary="S", start="2026-12-17 10:00", end="2026-12-17 12:30"
    )
    assert "DTSTART:20261217T070000Z" in ics2
    assert "DTEND:20261217T093000Z" in ics2


def test_parse_multiple_events_tzid_and_folds():
    ics = (
        "BEGIN:VCALENDAR\r\n"
        "VERSION:2.0\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:first@x\r\n"
        "DTSTART;TZID=Asia/Vladivostok:20261217T100000\r\n"
        "DTEND;TZID=Asia/Vladivostok:20261217T110000\r\n"
        "SUMMARY:Владивосток\r\n"
        "DESCRIPTION:Длинное описание, которое точно длиннее семидесяти пяти октетов "
        "и будет свёрнуто по правилам ICS\r\n"
        "  с продолжением\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\n"
        "UID:second@x\r\n"
        "DTSTART:20261217T070000Z\r\n"
        "DTEND:20261217T080000Z\r\n"
        "SUMMARY:UTC\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    events = parse_ics_events(ics)
    assert len(events) == 2
    first, second = events
    assert first["uid"] == "first@x"
    # +10 → MSK (+3): 10:00 → 03:00
    assert first["start"] == "2026-12-17 03:00"
    assert first["end"] == "2026-12-17 04:00"
    assert first["summary"] == "Владивосток"
    assert "с продолжением" in first["description"]
    assert "свёрнуто" in first["description"]
    assert second["start"] == "2026-12-17 10:00"


def test_parse_folded_long_line_unfolds():
    long_summary = "Очень длинное название события " * 5
    ics = build_event_ics(uid="fold@x", summary=long_summary, start="2026-12-17 10:00")
    assert "\r\n " in ics
    events = parse_ics_events(ics)
    assert events[0]["summary"].strip() == long_summary.strip()


@pytest.mark.parametrize(
    "tzid,expected_hour",
    [
        ("Europe/Moscow", 10),
        ("Europe/Kaliningrad", 11),
        ("Europe/Samara", 9),
        ("Asia/Yekaterinburg", 8),
        ("Asia/Omsk", 7),
        ("Asia/Krasnoyarsk", 6),
        ("Asia/Irkutsk", 5),
        ("Asia/Yakutsk", 4),
        ("Asia/Vladivostok", 3),
        ("Asia/Magadan", 2),
        ("Asia/Kamchatka", 1),
        ("Unknown/Zone", 10),
    ],
)
def test_parse_tzid_map(tzid, expected_hour):
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
        f"UID:tz@x\r\nDTSTART;TZID={tzid}:20261217T100000\r\n"
        "SUMMARY:TZ\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    event = parse_ics_events(ics)[0]
    assert event["start"] == f"2026-12-17 {expected_hour:02d}:00"


def test_parse_recurrence_id_status_url_and_alarm_hours():
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\n"
        "UID:rec@x\r\n"
        "DTSTART:20261217T070000Z\r\n"
        "DTEND:20261217T080000Z\r\n"
        "RECURRENCE-ID:20261216T070000Z\r\n"
        "SUMMARY:Повтор\r\n"
        "URL:https://example.test/event\r\n"
        "STATUS:CONFIRMED\r\n"
        "RRULE:FREQ=DAILY\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT1H30M\r\n"
        "DESCRIPTION:Повтор\r\nEND:VALARM\r\n"
        "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:PT0S\r\n"
        "DESCRIPTION:Повтор\r\nEND:VALARM\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    event = parse_ics_events(ics)[0]
    assert event["recurrence_id"] == "2026-12-16 10:00"
    assert event["status"] == "CONFIRMED"
    assert event["url"] == "https://example.test/event"
    assert event["rrule"] == "FREQ=DAILY"
    assert event["reminders"] == [90, 0]


def test_parse_all_day_without_dtend():
    ics = (
        "BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:d@x\r\n"
        "DTSTART;VALUE=DATE:20261217\r\nSUMMARY:День\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    event = parse_ics_events(ics)[0]
    assert event["all_day"] is True
    assert event["start"] == "2026-12-17"
    assert event["end"] == "2026-12-18"


@pytest.mark.parametrize("garbage", ["", "   ", None, 123, "<<<>>>", "BEGIN:VEVENT без конца"])
def test_parse_garbage_does_not_raise(garbage):
    assert parse_ics_events(garbage) == []


def test_next_uid():
    uid = next_uid()
    assert re.match(r"^[0-9a-f]{32}@prokop\.local$", uid)
    assert uid != next_uid()


# ── update_event_ics: сохранение полей ─────────────────────────────────────


SAMPLE_ICS = (
    "BEGIN:VCALENDAR\r\n"
    "VERSION:2.0\r\n"
    "BEGIN:VTIMEZONE\r\nTZID:Europe/Moscow\r\n"
    "BEGIN:STANDARD\r\nTZOFFSETFROM:+0300\r\nTZOFFSETTO:+0300\r\n"
    "DTSTART:19700101T000000\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:e@x\r\n"
    "DTSTART:20261217T070000Z\r\n"
    "DTEND:20261217T080000Z\r\n"
    "SUMMARY:Старое\r\n"
    "DESCRIPTION:Описание\r\n"
    "ATTENDEE;CN=Иван:mailto:ivan@example.com\r\n"
    "EXDATE:20261224T070000Z\r\n"
    "RECURRENCE-ID:20261210T070000Z\r\n"
    "CATEGORIES:Работа,Важное\r\n"
    "X-CUSTOM-FIELD:keep-me\r\n"
    "BEGIN:VALARM\r\nACTION:DISPLAY\r\nTRIGGER:-PT15M\r\n"
    "DESCRIPTION:Старое\r\nEND:VALARM\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\n"
    "UID:other@x\r\n"
    "DTSTART:20261218T070000Z\r\n"
    "DTEND:20261218T080000Z\r\n"
    "SUMMARY:Другое событие\r\n"
    "END:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def test_update_ics_preserves_attendee_exdate_custom_and_other_vevent():
    result = update_event_ics(
        SAMPLE_ICS,
        uid="e@x",
        fields={"summary": "Новое, с запятой"},
        recurrence_id="2026-12-10 10:00",
    )
    assert "SUMMARY:Новое\\, с запятой" in result
    assert "SUMMARY:Старое" not in result
    for preserved in (
        "ATTENDEE;CN=Иван:mailto:ivan@example.com",
        "EXDATE:20261224T070000Z",
        "RECURRENCE-ID:20261210T070000Z",
        "CATEGORIES:Работа,Важное",
        "X-CUSTOM-FIELD:keep-me",
        "BEGIN:VTIMEZONE",
        "UID:other@x",
        "SUMMARY:Другое событие",
        "TRIGGER:-PT15M",
        "DESCRIPTION:Старое",  # VALARM не тронут, т.к. reminders не в fields
    ):
        assert preserved in result
    # даты не менялись — TZID/UTC строки сохранены дословно
    assert "DTSTART:20261217T070000Z" in result
    events = parse_ics_events(result)
    assert [e["uid"] for e in events] == ["e@x", "other@x"]
    assert events[0]["summary"] == "Новое, с запятой"
    assert events[1]["summary"] == "Другое событие"


def test_update_ics_rejects_unsupported_field():
    with pytest.raises(CalendarUsageError) as exc_info:
        update_event_ics(SAMPLE_ICS, uid="e@x", fields={"attendee": "x"})
    assert "неизвестное поле" in str(exc_info.value)
    with pytest.raises(CalendarUsageError):
        update_event_ics(SAMPLE_ICS, uid="e@x", fields={"exdate": "x"})


def test_update_ics_supports_optional_fields_and_removal():
    result = update_event_ics(
        SAMPLE_ICS,
        uid="e@x",
        fields={
            "description": "",
            "location": "Офис",
            "url": "https://example.test/e",
            "status": "confirmed",
            "rrule": "FREQ=WEEKLY",
        },
        recurrence_id="2026-12-10 10:00",
    )
    assert "DESCRIPTION:Описание" not in result.replace("DESCRIPTION:Старое", "")
    assert "LOCATION:Офис" in result
    assert "URL:https://example.test/e" in result
    assert "STATUS:CONFIRMED" in result
    assert "RRULE:FREQ=WEEKLY" in result
    # остальные поля и VALARM на месте
    assert "ATTENDEE;CN=Иван:mailto:ivan@example.com" in result


def test_update_ics_dates_all_day_and_timed():
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:d@x\r\nDTSTART:20261217T070000Z\r\nDTEND:20261217T080000Z\r\n"
        "SUMMARY:День\r\nATTENDEE:mailto:a@example.com\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    all_day = update_event_ics(
        ics,
        uid="d@x",
        fields={"start": "2026-12-20", "all_day": True},
    )
    assert "DTSTART;VALUE=DATE:20261220" in all_day
    assert "DTEND;VALUE=DATE:20261221" in all_day
    assert "X-MICROSOFT-CDO-ALLDAYEVENT:1" in all_day
    assert "ATTENDEE:mailto:a@example.com" in all_day
    event = parse_ics_events(all_day)[0]
    assert event["all_day"] is True
    assert event["start"] == "2026-12-20"
    assert event["end"] == "2026-12-21"

    timed = update_event_ics(
        all_day,
        uid="d@x",
        fields={"start": "2026-12-21 10:00", "end": "2026-12-21 12:30", "all_day": False},
    )
    assert "DTSTART:20261221T070000Z" in timed
    assert "DTEND:20261221T093000Z" in timed
    assert "X-MICROSOFT-CDO-ALLDAYEVENT" not in timed
    event2 = parse_ics_events(timed)[0]
    assert event2["start"] == "2026-12-21 10:00"
    assert event2["end"] == "2026-12-21 12:30"


def test_update_ics_reminders_replace_only_target_event():
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:a@x\r\nDTSTART:20261217T070000Z\r\n"
        "SUMMARY:A\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\n"
        "TRIGGER:-PT5M\r\nDESCRIPTION:A\r\nEND:VALARM\r\nEND:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:b@x\r\nDTSTART:20261218T070000Z\r\n"
        "SUMMARY:B\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\n"
        "TRIGGER:-PT7M\r\nDESCRIPTION:B\r\nEND:VALARM\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    result = update_event_ics(
        ics, uid="a@x", fields={"summary": "A2", "reminders": (0, 30)}
    )
    events = parse_ics_events(result)
    assert events[0]["reminders"] == [30, 0]
    assert events[1]["reminders"] == [7]
    assert result.count("BEGIN:VALARM") == 3
    assert "TRIGGER:-PT5M" not in result
    # alarms только в целевом VEVENT
    target_part = result.split("UID:b@x")[0]
    assert target_part.count("BEGIN:VALARM") == 2
    assert "TRIGGER:-PT30M" in target_part


def test_update_ics_folded_and_errors():
    folded = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\n"
        "UID:f@x\r\nDTSTART:20261217T070000Z\r\n"
        "SUMMARY:Длинное название, которое \r\n продолжается на следующей строке\r\n"
        "ATTENDEE:mailto:a@example.com\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )
    result = update_event_ics(folded, uid="f@x", fields={"location": "Зал"})
    assert parse_ics_events(result)[0]["summary"] == (
        "Длинное название, которое продолжается на следующей строке"
    )
    assert "ATTENDEE:mailto:a@example.com" in result

    with pytest.raises(CalendarUsageError):
        update_event_ics("не ICS", uid="f@x", fields={"summary": "S"})
    with pytest.raises(CalendarUsageError):
        update_event_ics(folded, uid="missing@x", fields={"summary": "S"})
    with pytest.raises(CalendarUsageError):
        update_event_ics(SAMPLE_ICS, uid="e@x", fields={"rrule": "freq=bad"})
    with pytest.raises(CalendarUsageError):
        update_event_ics(SAMPLE_ICS, uid="e@x", fields={"all_day": "yes"})
    with pytest.raises(CalendarUsageError):
        update_event_ics(SAMPLE_ICS, uid="e@x", fields={"reminders": (-1,)})


def test_update_ics_all_day_override_with_date_only_recurrence_id():
    ics = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
        "BEGIN:VEVENT\r\nUID:rec@x\r\n"
        "DTSTART;VALUE=DATE:20261201\r\nDTEND;VALUE=DATE:20261202\r\n"
        "SUMMARY:Мастер\r\nATTENDEE;CN=Иван:mailto:ivan@example.com\r\n"
        "RRULE:FREQ=WEEKLY\r\nBEGIN:VALARM\r\nACTION:DISPLAY\r\n"
        "TRIGGER:-PT15M\r\nDESCRIPTION:Мастер\r\nEND:VALARM\r\n"
        "END:VEVENT\r\n"
        "BEGIN:VEVENT\r\nUID:rec@x\r\n"
        "RECURRENCE-ID;VALUE=DATE:20261210\r\n"
        "DTSTART;VALUE=DATE:20261210\r\nDTEND;VALUE=DATE:20261211\r\n"
        "SUMMARY:Старый override\r\nX-OVERRIDE:CUSTOM\r\n"
        "END:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    )
    events = parse_ics_events(ics)
    assert events[1]["recurrence_id"] == "2026-12-10"
    result = update_event_ics(
        ics,
        uid="rec@x",
        recurrence_id="2026-12-10",
        fields={
            "summary": "Новый override",
            "start": "2026-12-12",
            "end": "2026-12-14",
            "all_day": True,
        },
    )
    assert "RECURRENCE-ID;VALUE=DATE:20261210" in result
    assert "SUMMARY:Новый override" in result
    assert "SUMMARY:Мастер" in result
    assert "SUMMARY:Старый override" not in result
    assert "DTSTART;VALUE=DATE:20261212" in result
    assert "DTEND;VALUE=DATE:20261214" in result
    assert "ATTENDEE;CN=Иван:mailto:ivan@example.com" in result
    assert "RRULE:FREQ=WEEKLY" in result
    assert "X-OVERRIDE:CUSTOM" in result
    assert "TRIGGER:-PT15M" in result
    parsed = parse_ics_events(result)
    assert len(parsed) == 2
    assert parsed[0]["summary"] == "Мастер"
    assert parsed[0]["start"] == "2026-12-01"
    assert parsed[1]["summary"] == "Новый override"
    assert parsed[1]["start"] == "2026-12-12"
    assert parsed[1]["end"] == "2026-12-14"
    # явно указанный отсутствующий экземпляр — ошибка, а не порча мастера
    with pytest.raises(CalendarUsageError):
        update_event_ics(
            ics, uid="rec@x", recurrence_id="2026-12-11", fields={"summary": "X"}
        )


def test_update_ics_strips_utf8_bom():
    with_bom = "\ufeff" + SAMPLE_ICS
    result = update_event_ics(
        with_bom,
        uid="e@x",
        recurrence_id="2026-12-10 10:00",
        fields={"summary": "После BOM"},
    )
    assert not result.startswith("\ufeff")
    assert result.startswith("BEGIN:VCALENDAR")
    assert "SUMMARY:После BOM" in result
    assert "ATTENDEE;CN=Иван:mailto:ivan@example.com" in result
    assert parse_ics_events(result)[0]["summary"] == "После BOM"
