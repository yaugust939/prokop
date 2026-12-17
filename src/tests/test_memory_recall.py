"""Тесты recall прошлых сессий (T05, 0.19.0).

Проверяется: ``parse_time_window`` (RU/EN/ISO/пояс), recall по окну находит
сессию 3-дневной давности и не находит сегодняшнюю, scope ALL/LOCAL/source_key,
ленивая сборка саммари по сообщениям окна, FTS без окна, формат блока в
бюджете, редакция секретов. Без сети.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from prokop.memory.recall import (
    ALL,
    LOCAL,
    RECALL_HEADER,
    TimeWindow,
    format_recall_block,
    parse_time_window,
    recall,
)
from prokop.memory.session_summary import update_session_summary
from prokop.store.sessions import SessionStore

UTC = timezone.utc
NOW = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)


@pytest.fixture()
def store(home):
    s = SessionStore(home)
    yield s
    s.close()


def add_turn(store, session_id, *, at, text="обсуждали договор", answer="готово",
             source="cli", channel="cli", chat_type=None, chat_id=None,
             author_id="u1", author_name="Иван"):
    store.ensure_session(session_id, source=source)
    meta = {
        "source": source,
        "channel": channel,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "author_id": author_id,
        "author_name": author_name,
        "created_at": at,
    }
    store.add_message(session_id, "user", text, created_at=at, meta=meta)
    store.add_message(session_id, "assistant", answer, created_at=at, meta=dict(meta))


# --- parse_time_window ------------------------------------------------------


def test_parse_three_days_ago_gives_utc_day():
    window = parse_time_window("что делал 3 дня назад", NOW, "UTC")
    assert window is not None
    assert isinstance(window, TimeWindow)
    assert tuple(window) == (
        "2026-12-07T00:00:00+00:00",
        "2026-12-08T00:00:00+00:00",
    )
    assert window.start == "2026-12-07T00:00:00+00:00"
    assert window.end == "2026-12-08T00:00:00+00:00"


@pytest.mark.parametrize(
    "query,expected_day",
    [
        ("сегодня", "2026-12-10"),
        ("today", "2026-12-10"),
        ("вчера", "2026-12-09"),
        ("yesterday", "2026-12-09"),
        ("позавчера", "2026-12-08"),
        ("что было позавчера", "2026-12-08"),
        ("1 день назад", "2026-12-09"),
        ("3 дня назад", "2026-12-07"),
        ("5 дней назад", "2026-12-05"),
        ("two days ago", "2026-12-08"),
        ("3 days ago", "2026-12-07"),
        ("неделю назад", "2026-12-03"),
        ("2 недели назад", "2026-11-26"),
        ("2 недель назад", "2026-11-26"),
        ("two weeks ago", "2026-11-26"),
        ("2026-12-07", "2026-12-07"),
        ("найди за 2026-11-30", "2026-11-30"),
    ],
)
def test_parse_relative_forms(query, expected_day):
    window = parse_time_window(query, NOW, "UTC")
    assert window is not None
    assert window.start == f"{expected_day}T00:00:00+00:00"
    end_day = (
        datetime.fromisoformat(expected_day) + timedelta(days=1)
    ).strftime("%Y-%m-%d")
    assert window.end == f"{end_day}T00:00:00+00:00"


def test_parse_last_week_is_previous_calendar_week():
    # 2026-12-10 — четверг; эта неделя с 2026-12-07, прошлая 2026-11-30..12-07.
    window = parse_time_window("на прошлой неделе", NOW, "UTC")
    assert window == (
        "2026-11-30T00:00:00+00:00",
        "2026-12-07T00:00:00+00:00",
    )
    assert parse_time_window("last week", NOW, "UTC") == window


def test_parse_uses_timezone_for_local_day():
    # 2026-12-10 23:30 UTC = 2026-12-11 02:30 MSK; «сегодня» — 11 декабря локально.
    now = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)
    window = parse_time_window("сегодня", now, "Europe/Moscow")
    assert window is not None
    assert window.start == "2026-12-10T21:00:00+00:00"
    assert window.end == "2026-12-11T21:00:00+00:00"


def test_parse_unknown_timezone_logs_warning_and_falls_back_to_utc(caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        window = parse_time_window("сегодня", NOW, "Europe/Atlantis")
    assert window is not None
    assert window.start == "2026-12-10T00:00:00+00:00"
    assert window.end == "2026-12-11T00:00:00+00:00"
    assert any(
        "Europe/Atlantis" in record.getMessage() and "UTC" in record.getMessage()
        for record in caplog.records
    )


def test_parse_valid_timezone_no_warning(caplog):
    import logging

    with caplog.at_level(logging.WARNING):
        window = parse_time_window("сегодня", NOW, "Europe/Moscow")
    assert window is not None
    assert window.start == "2026-12-09T21:00:00+00:00"
    assert not any("часовой пояс" in record.getMessage() for record in caplog.records)


def test_parse_without_time_returns_none():
    assert parse_time_window("расскажи про договор", NOW, "UTC") is None
    assert parse_time_window("", NOW, "UTC") is None
    assert parse_time_window("2026-13-45", NOW, "UTC") is None


# --- recall по окну и scope -------------------------------------------------


def test_recall_finds_three_day_old_and_not_today(store):
    old_at = "2026-12-07T10:00:00+00:00"
    today_at = "2026-12-10T10:00:00+00:00"
    add_turn(store, "s-old", at=old_at, text="три дня назад обсуждали смету")
    add_turn(store, "s-today", at=today_at, text="сегодня обсуждали смету")
    update_session_summary(store, "s-old")
    update_session_summary(store, "s-today")

    hits = recall(store, "что делал 3 дня назад", scope=LOCAL, now=NOW, tz_name="UTC")
    assert [hit["session_id"] for hit in hits] == ["s-old"]
    assert hits[0]["date"] == "2026-12-07"
    assert hits[0]["message_count"] == 2
    assert "смет" in hits[0]["topic"] or "смет" in hits[0]["summary"]

    today_hits = recall(store, "что делал сегодня", scope=LOCAL, now=NOW, tz_name="UTC")
    assert [hit["session_id"] for hit in today_hits] == ["s-today"]


def test_recall_lazily_builds_summary_for_window_messages(store):
    add_turn(store, "s-lazy", at="2026-12-09T15:00:00+00:00", text="ленивая сборка")
    assert store.get_summary("s-lazy") is None
    hits = recall(store, "вчера", scope=LOCAL, now=NOW, tz_name="UTC")
    assert [hit["session_id"] for hit in hits] == ["s-lazy"]
    assert store.get_summary("s-lazy") is not None


def test_recall_scope_all_local_and_source_key(store):
    at = "2026-12-07T10:00:00+00:00"
    add_turn(store, "local-1", at=at, text="локальный договор")
    add_turn(
        store,
        "max:group:-100",
        at=at,
        text="@bot групповой договор",
        source="gateway",
        channel="max",
        chat_type="group",
        chat_id="-100",
    )
    update_session_summary(store, "local-1")
    update_session_summary(store, "max:group:-100")

    all_hits = recall(store, "что было 3 дня назад", scope=ALL, now=NOW, tz_name="UTC")
    assert {hit["session_id"] for hit in all_hits} == {"local-1", "max:group:-100"}

    local_hits = recall(store, "что было 3 дня назад", scope=LOCAL, now=NOW, tz_name="UTC")
    assert [hit["session_id"] for hit in local_hits] == ["local-1"]
    assert local_hits[0]["source_key"] is None

    group_hits = recall(
        store, "что было 3 дня назад", scope="max:group:-100", now=NOW, tz_name="UTC"
    )
    assert [hit["session_id"] for hit in group_hits] == ["max:group:-100"]
    assert group_hits[0]["source_key"] == "max:group:-100"

    other_hits = recall(
        store, "что было 3 дня назад", scope="max:group:-200", now=NOW, tz_name="UTC"
    )
    assert other_hits == []


def test_recall_fts_without_window_ranks_and_dedups(store):
    add_turn(store, "s-old", at="2026-12-01T10:00:00+00:00", text="договор аренды")
    add_turn(store, "s-new", at="2026-12-09T10:00:00+00:00", text="новый договор поставки")
    add_turn(store, "s-other", at="2026-12-09T10:00:00+00:00", text="погода и кофе")
    update_session_summary(store, "s-old")
    update_session_summary(store, "s-new")
    update_session_summary(store, "s-other")

    hits = recall(store, "договор", scope=LOCAL, now=NOW, tz_name="UTC")
    ids = [hit["session_id"] for hit in hits]
    assert "s-old" in ids and "s-new" in ids
    assert "s-other" not in ids
    assert len(ids) == len(set(ids))
    assert ids[0] == "s-new"  # свежесть при равном совпадении


def test_recall_fts_respects_scope(store):
    add_turn(store, "local-1", at="2026-12-07T10:00:00+00:00", text="договор локальный")
    add_turn(
        store,
        "max:group:-100",
        at="2026-12-07T10:00:00+00:00",
        text="@bot договор групповой",
        source="gateway",
        channel="max",
        chat_type="group",
        chat_id="-100",
    )
    update_session_summary(store, "local-1")
    update_session_summary(store, "max:group:-100")

    assert [h["session_id"] for h in recall(store, "договор", scope=LOCAL, now=NOW)] == ["local-1"]
    group = recall(store, "договор", scope="max:group:-100", now=NOW)
    assert [h["session_id"] for h in group] == ["max:group:-100"]
    assert {h["session_id"] for h in recall(store, "договор", scope=ALL, now=NOW)} == {
        "local-1",
        "max:group:-100",
    }


def test_recall_lazy_build_from_journal_fts(store):
    add_turn(store, "s-journal", at="2026-12-01T10:00:00+00:00", text="уникальный термин кворум")
    assert store.get_summary("s-journal") is None
    hits = recall(store, "кворум", scope=LOCAL, now=NOW)
    assert [hit["session_id"] for hit in hits] == ["s-journal"]
    assert store.get_summary("s-journal") is not None


# --- format_recall_block ----------------------------------------------------


def make_hit(session_id="s1", **extra):
    base = {
        "session_id": session_id,
        "date": "2026-12-07",
        "source_key": None,
        "message_count": 2,
        "topic": "Проверь договор",
        "done": "инструменты: run_command×1; файлы: src/app.py",
    }
    base.update(extra)
    return base


def test_format_block_structure_and_dedup():
    block = format_recall_block(
        [make_hit("s1"), make_hit("s1"), make_hit("s2", source_key="max:group:-100", message_count=5)],
        max_chars=800,
    )
    lines = block.splitlines()
    assert lines[0] == RECALL_HEADER
    assert len(lines) == 3
    assert lines[1].startswith("- 2026-12-07 (local, 2 сообщ.): Тема: Проверь договор; Что сделано: ")
    assert "(max:group:-100, 5 сообщ.)" in lines[2]


def test_format_block_budget_and_redaction():
    hits = [
        make_hit(
            f"s{i}",
            topic=f"секрет token=sk-canary-1234567890abcdef и длинная тема {i} " + "x" * 80,
            done="сделано " + "y" * 100,
        )
        for i in range(10)
    ]
    block = format_recall_block(hits, max_chars=300)
    assert len(block) <= 300
    assert block.startswith(RECALL_HEADER)
    assert "sk-canary" not in block
    assert "token=***" in block or "***" in block
    small = format_recall_block(hits, max_chars=60)
    assert len(small) <= 60
    assert format_recall_block([], max_chars=800) == ""


def test_format_block_truncates_long_single_line():
    block = format_recall_block(
        [make_hit(topic="длинная тема " + "a" * 500, done="b" * 500)],
        max_chars=120,
    )
    assert len(block) <= 120
    assert block.startswith(RECALL_HEADER)
