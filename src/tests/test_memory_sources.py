"""Тесты памяти источников (``sources.db``): T04, 0.19.0.

Проверяется: ключ источника, наблюдение событий (источник/участники,
счётчики, роль ``unknown``), переживание рестарта, ``render_card`` в бюджете
и с редакцией, ``forget_source`` по всем 4 таблицам, отсутствие текста
сообщений в ``sources.db``, ``needs_chat_info``/24 ч/``apply_chat_info``,
заметки, ``prune``, лимиты, ``PRAGMA user_version == 1`` и ленивое создание
файла.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from prokop import paths
from prokop.memory.settings import SourcesConfig
from prokop.memory.sources import (
    SCHEMA_VERSION,
    SourceMemory,
    SourceStore,
    make_source_key,
    parse_source_key,
)


def make_event(
    *,
    platform: str = "max",
    chat_type: str = "group",
    chat_id: str = "-100",
    thread_id: str | None = None,
    user_id: str = "u-1",
    name: str | None = "Иван",
    username: str | None = "ivan",
    text: str = "секретный текст сообщения",
    timestamp: datetime | None = None,
):
    return SimpleNamespace(
        text=text,
        author=SimpleNamespace(user_id=user_id, name=name, username=username),
        source=SimpleNamespace(
            platform=platform,
            chat_type=chat_type,
            chat_id=chat_id,
            thread_id=thread_id,
        ),
        timestamp=timestamp or datetime(2026, 12, 1, 10, 0, 0),
    )


@pytest.fixture()
def db_path(home):
    return paths.sources_database_path(home)


@pytest.fixture()
def store(db_path):
    s = SourceStore(db_path)
    yield s
    s.close()


@pytest.fixture()
def memory(store):
    return SourceMemory(store, config=SourcesConfig(enabled=True))


def make_memory(db_path: Path, **cfg) -> SourceMemory:
    return SourceMemory(SourceStore(db_path), config=SourcesConfig(enabled=True, **cfg))


# --- ключ источника -------------------------------------------------------


def test_source_key_format_and_thread_excluded(memory):
    assert memory.source_key("max", "group", "-100") == "max:group:-100"
    assert make_source_key("telegram", "channel", "@x") == "telegram:channel:@x"
    assert parse_source_key("max:group:-100") == ("max", "group", "-100")
    event = make_event(thread_id="topic-7")
    res = memory.observe_event(event)
    assert res["source_key"] == "max:group:-100"
    assert memory.get_source("max:group:-100") is not None
    assert memory.get_source("max:group:-100:t") is None


# --- observe_event --------------------------------------------------------


def test_observe_event_creates_source_and_participant(memory):
    res = memory.observe_event(make_event())
    assert res["source_key"] == "max:group:-100"
    source = memory.get_source("max:group:-100")
    assert source["platform"] == "max"
    assert source["chat_type"] == "group"
    assert source["chat_id"] == "-100"
    assert source["message_count"] == 1
    assert source["first_seen"] == "2026-12-01T10:00:00"
    assert source["last_seen"] == "2026-12-01T10:00:00"
    participants = memory.participants("max:group:-100")
    assert len(participants) == 1
    p = participants[0]
    assert p["user_id"] == "u-1"
    assert p["name"] == "Иван"
    assert p["username"] == "ivan"
    assert p["role"] == "unknown"
    assert p["message_count"] == 1


def test_two_authors_two_messages(memory):
    t1 = datetime(2026, 12, 1, 10, 0, 0)
    t2 = datetime(2026, 12, 1, 10, 5, 0)
    memory.observe_event(make_event(user_id="u-1", name="Иван", timestamp=t1))
    memory.observe_event(make_event(user_id="u-2", name="Пётр", timestamp=t2))
    source = memory.get_source("max:group:-100")
    assert source["message_count"] == 2
    assert source["first_seen"] == "2026-12-01T10:00:00"
    assert source["last_seen"] == "2026-12-01T10:05:00"
    participants = {p["user_id"]: p for p in memory.participants("max:group:-100")}
    assert set(participants) == {"u-1", "u-2"}
    assert participants["u-1"]["message_count"] == 1
    assert participants["u-2"]["name"] == "Пётр"
    assert all(p["role"] == "unknown" for p in participants.values())


def test_observe_event_updates_existing(memory):
    t1 = datetime(2026, 12, 1, 10, 0, 0)
    t2 = datetime(2026, 12, 1, 11, 0, 0)
    memory.observe_event(make_event(user_id="u-1", name="Иван", timestamp=t1))
    memory.observe_event(make_event(user_id="u-1", name="Иван Иванов", timestamp=t2))
    source = memory.get_source("max:group:-100")
    assert source["message_count"] == 2
    assert source["first_seen"] == "2026-12-01T10:00:00"
    assert source["last_seen"] == "2026-12-01T11:00:00"
    p = memory.participants("max:group:-100")[0]
    assert p["message_count"] == 2
    assert p["name"] == "Иван Иванов"
    assert p["last_seen"] == "2026-12-01T11:00:00"


def test_observe_event_without_username_attribute(memory):
    event = make_event()
    del event.author.username  # старая форма Author без username
    memory.observe_event(event)
    p = memory.participants("max:group:-100")[0]
    assert p["username"] is None
    assert p["name"] == "Иван"


def test_observe_event_without_chat_returns_none(memory):
    event = make_event(platform="", chat_id="")
    assert memory.observe_event(event) is None
    assert memory.list_sources() == []


def test_observe_event_does_not_store_message_text(home, db_path, memory):
    marker = "UNIQUE-MESSAGE-TEXT-МАРКЕР-42"
    memory.observe_event(make_event(text=marker))
    memory.set_note("max:group:-100", "заметка", "token=abc")
    memory.store.close()
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(db_path) + suffix)
        if path.exists():
            assert marker.encode("utf-8") not in path.read_bytes()
    # и в самой таблице sources нет колонки текста
    conn = sqlite3.connect(str(db_path))
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(sources)")]
        assert "text" not in cols and "content" not in cols and "last_message" not in cols
    finally:
        conn.close()


# --- рестарт и схема --------------------------------------------------------


def test_restart_keeps_data(db_path):
    first = make_memory(db_path)
    first.observe_event(make_event(user_id="u-1", name="Иван"))
    first.observe_event(make_event(user_id="u-2", name="Пётр"))
    first.set_note("max:group:-100", "тема", "стройка")
    first.store.close()

    second = make_memory(db_path)
    try:
        source = second.get_source("max:group:-100")
        assert source is not None
        assert source["message_count"] == 2
        participants = {p["user_id"] for p in second.participants("max:group:-100")}
        assert participants == {"u-1", "u-2"}
        notes = second.notes("max:group:-100")
        assert notes[0]["key"] == "тема"
        assert notes[0]["value"] == "стройка"
    finally:
        second.store.close()


def test_schema_version_wal_and_tables(db_path, store, memory):
    memory.observe_event(make_event())
    conn = store._conn
    assert conn is not None
    assert SCHEMA_VERSION == 1
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {
        "source_meta",
        "sources",
        "participants",
        "source_events",
        "source_notes",
    } <= tables
    columns = {r[1] for r in conn.execute("PRAGMA table_info(sources)")}
    assert {
        "source_key",
        "platform",
        "chat_type",
        "chat_id",
        "title",
        "username",
        "member_count",
        "first_seen",
        "last_seen",
        "message_count",
        "bot_added_at",
        "bot_removed_at",
        "chat_info_at",
        "created_at",
        "updated_at",
    } <= columns
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(participants)")}
    assert {"source_key", "user_id", "name", "username", "first_seen", "last_seen", "message_count", "role"} <= pcols


def test_lazy_file_creation_reads_do_not_create_db(db_path):
    mem = make_memory(db_path)
    assert not db_path.exists()
    assert mem.list_sources() == []
    assert mem.get_source("max:group:-100") is None
    assert mem.notes("max:group:-100") == []
    assert mem.forget_source("max:group:-100") == {
        "sources": 0,
        "participants": 0,
        "events": 0,
        "notes": 0,
    }
    assert mem.forget_all() == {"sources": 0, "participants": 0, "events": 0, "notes": 0}
    assert mem.prune("2026-01-01T00:00:00") == {
        "sources": 0,
        "participants": 0,
        "events": 0,
        "notes": 0,
    }
    assert not db_path.exists(), "чтение/забывание не создают sources.db"
    mem.store.close()
    assert not db_path.exists()

    # запись создаёт файл
    mem.observe_event(make_event())
    assert db_path.exists()
    mem.store.close()


def test_for_home_and_for_profile_paths(home):
    assert SourceStore.for_home(home).path == paths.sources_database_path(home)
    assert SourceStore.for_profile("test").path == paths.resolve_sources_path("test")


def test_source_meta_kv(store, db_path):
    store.set_meta("last_prune", "2026-12-17T00:00:00")
    assert store.get_meta("last_prune") == "2026-12-17T00:00:00"
    store.set_meta("last_prune", "2026-12-18T00:00:00")
    assert store.get_meta("last_prune") == "2026-12-18T00:00:00"
    assert store.get_meta("missing") is None


# --- render_card -----------------------------------------------------------


def test_render_card_contains_source_and_participants(memory):
    memory.observe_event(make_event(user_id="u-1", name="Иван", username="ivan"))
    memory.observe_event(make_event(user_id="u-2", name="Пётр", username=None))
    memory.apply_chat_info(
        {"title": "Стройка Велигонты", "member_count": 12},
        platform="max",
        chat_type="group",
        chat_id="-100",
    )
    card = memory.render_card("max:group:-100")
    assert card.startswith("Источник: Стройка Велигонты (max, group, id -100)")
    assert "участников: 12" in card
    assert "сообщений: 2" in card
    assert "Участники:" in card
    assert "Иван" in card and "Пётр" in card
    assert len(card) <= 600


def test_render_card_budget_and_redaction(db_path):
    mem = make_memory(db_path, prompt_budget_chars=150, max_participants_in_prompt=3)
    secret_title = "Чат token=abc " + ("Очень длинное название " * 20)
    mem.observe_event(make_event(user_id="u-1", name="Иван user@mail.ru"))
    mem.apply_chat_info(
        {"title": secret_title, "member_count": 100},
        platform="max",
        chat_type="group",
        chat_id="-100",
    )
    card = mem.render_card("max:group:-100")
    assert len(card) <= 150
    assert "abc" not in card
    assert "user@mail.ru" not in card
    assert card.endswith("…")
    assert "token=***" in card or "***" in card
    mem.store.close()


def test_render_card_top_participants_limit_and_order(db_path):
    mem = make_memory(db_path, max_participants_in_prompt=2, prompt_budget_chars=2000)
    t0 = datetime(2026, 12, 1, 10, 0, 0)
    mem.observe_event(make_event(user_id="u-old", name="Старый", timestamp=t0))
    mem.observe_event(make_event(user_id="u-mid", name="Средний", timestamp=t0 + timedelta(hours=1)))
    mem.observe_event(make_event(user_id="u-new", name="Новый", timestamp=t0 + timedelta(hours=2)))
    card = mem.render_card("max:group:-100")
    assert "Новый" in card and "Средний" in card
    assert "Старый" not in card
    line = [ln for ln in card.splitlines() if ln.startswith("Участники:")][0]
    assert line.index("Новый") < line.index("Средний")


def test_render_card_zero_participants_and_missing_source(db_path):
    mem = make_memory(db_path, max_participants_in_prompt=0)
    mem.observe_event(make_event())
    card = mem.render_card("max:group:-100")
    assert "Участники" not in card
    assert mem.render_card("max:group:missing") == ""
    mem.store.close()


def test_render_card_includes_notes_redacted(memory):
    memory.observe_event(make_event())
    memory.set_note("max:group:-100", "договор", "оплачен token=abc user@mail.ru")
    card = memory.render_card("max:group:-100")
    assert "Заметки:" in card
    assert "договор: оплачен" in card
    assert "abc" not in card and "user@mail.ru" not in card


# --- forget / forget_all / prune -------------------------------------------


def test_forget_source_cleans_all_four_tables(memory, store):
    memory.observe_event(make_event(chat_id="-100", user_id="u-1"))
    memory.observe_event(make_event(chat_id="-200", user_id="u-2"))
    memory.set_note("max:group:-100", "k", "v")
    memory.record_system_event(
        {"event": "bot_added", "platform": "max", "chat_type": "group", "chat_id": "-100"}
    )
    memory.set_note("max:group:-200", "k2", "v2")
    before = store._counts()
    assert before["sources"] == 2
    assert before["participants"] == 2
    assert before["events"] == 1
    assert before["notes"] == 2

    removed = memory.forget_source("max:group:-100")
    assert removed == {"sources": 1, "participants": 1, "events": 1, "notes": 1}
    assert memory.get_source("max:group:-100") is None
    assert memory.participants("max:group:-100") == []
    assert memory.events("max:group:-100") == []
    assert memory.notes("max:group:-100") == []
    # соседний источник не тронут
    assert memory.get_source("max:group:-200") is not None
    assert len(memory.participants("max:group:-200")) == 1
    assert len(memory.notes("max:group:-200")) == 1
    # повтор — нули
    assert memory.forget_source("max:group:-100") == {
        "sources": 0,
        "participants": 0,
        "events": 0,
        "notes": 0,
    }


def test_forget_all_clears_everything(memory, store):
    memory.observe_event(make_event(chat_id="-100", user_id="u-1"))
    memory.observe_event(make_event(chat_id="-200", user_id="u-2"))
    memory.set_note("max:group:-100", "k", "v")
    removed = memory.forget_all()
    assert removed == {"sources": 2, "participants": 2, "events": 0, "notes": 1}
    assert store._counts() == {"sources": 0, "participants": 0, "events": 0, "notes": 0}
    assert memory.forget_all() == {"sources": 0, "participants": 0, "events": 0, "notes": 0}


def test_prune_stale_sources_events_notes(memory, store):
    old = datetime(2026, 1, 1, 10, 0, 0)
    fresh = datetime(2026, 12, 17, 10, 0, 0)
    memory.observe_event(make_event(chat_id="-100", user_id="u-1", timestamp=old))
    memory.observe_event(make_event(chat_id="-200", user_id="u-2", timestamp=fresh))
    memory.set_note("max:group:-100", "old", "value")
    memory.set_note("max:group:-200", "new", "value")
    store.add_event("max:group:-200", "bot_added", at="2026-01-01T00:00:00")
    store.add_event("max:group:-200", "bot_removed", at="2026-12-16T00:00:00")
    # заметку свежего источника состарим отдельно
    store._conn.execute(
        "UPDATE source_notes SET at = '2026-01-01T00:00:00', updated_at = '2026-01-01T00:00:00' "
        "WHERE key = 'new'"
    )
    result = memory.prune("2026-12-01T00:00:00")
    assert memory.get_source("max:group:-100") is None
    assert memory.get_source("max:group:-200") is not None
    assert result["sources"] == 1
    assert result["events"] == 1  # старое событие свежего источника
    assert result["notes"] == 2  # заметка удалённого источника + старая заметка
    assert [e["event"] for e in memory.events("max:group:-200")] == ["bot_removed"]
    assert memory.notes("max:group:-200") == []


# --- chat_info -------------------------------------------------------------


def test_needs_chat_info_once_and_retry_24h(memory):
    memory.observe_event(make_event())
    key = "max:group:-100"
    assert memory.needs_chat_info(key, now="2026-12-17T10:00:00") is True
    memory.apply_chat_info(
        {"title": "Группа", "username": "grp", "member_count": 5},
        platform="max",
        chat_type="group",
        chat_id="-100",
        at="2026-12-17T10:00:00",
    )
    source = memory.get_source(key)
    assert source["title"] == "Группа"
    assert source["username"] == "grp"
    assert source["member_count"] == 5
    assert source["chat_info_at"] == "2026-12-17T10:00:00"
    assert memory.needs_chat_info(key, now="2026-12-17T12:00:00") is False
    # через 24 часа — снова можно
    assert memory.needs_chat_info(key, now="2026-12-18T10:00:00") is False
    assert memory.needs_chat_info(key, now="2026-12-18T10:00:01") is True


def test_mark_chat_info_attempt_blocks_retry(memory):
    memory.observe_event(make_event())
    key = "max:group:-100"
    memory.mark_chat_info_attempt(key, at="2026-12-17T10:00:00")
    assert memory.needs_chat_info(key, now="2026-12-17T23:00:00") is False
    assert memory.needs_chat_info(key, now="2026-12-18T10:00:01") is True


def test_needs_chat_info_dm_skipped_and_unknown_source(memory):
    memory.observe_event(make_event(chat_type="private", chat_id="42", user_id="u-1"))
    assert memory.needs_chat_info("max:private:42", now="2026-12-17T10:00:00") is False
    assert memory.needs_chat_info("max:group:unknown") is False
    assert memory.needs_chat_info("bad-key") is False


def test_needs_chat_info_disabled_by_config(db_path):
    mem = make_memory(db_path, chat_info=False)
    mem.observe_event(make_event())
    assert mem.needs_chat_info("max:group:-100", now="2026-12-17T10:00:00") is False
    mem.store.close()


def test_apply_chat_info_without_key_returns_none(memory):
    assert memory.apply_chat_info({"title": "x"}) is None


# --- системные события ------------------------------------------------------


def test_record_system_event_bot_added_removed(memory):
    added = memory.record_system_event(
        {
            "event": "bot_added",
            "platform": "max",
            "chat_type": "group",
            "chat_id": "-100",
            "title": "Новая группа",
            "member_count": 7,
            "at": "2026-12-01T10:00:00",
        }
    )
    assert added["ok"] == 1
    assert added["source_key"] == "max:group:-100"
    source = memory.get_source("max:group:-100")
    assert source["bot_added_at"] == "2026-12-01T10:00:00"
    assert source["bot_removed_at"] is None
    assert source["title"] == "Новая группа"
    assert source["member_count"] == 7
    assert source["message_count"] == 0

    removed = memory.record_system_event(
        "bot_removed",
        platform="max",
        chat_type="group",
        chat_id="-100",
        at="2026-12-02T10:00:00",
    )
    assert removed["ok"] == 1
    source = memory.get_source("max:group:-100")
    assert source["bot_added_at"] == "2026-12-01T10:00:00"
    assert source["bot_removed_at"] == "2026-12-02T10:00:00"
    events = memory.events("max:group:-100")
    assert [e["event"] for e in events] == ["bot_added", "bot_removed"]
    assert events[0]["at"] == "2026-12-01T10:00:00"


def test_record_system_event_object_duck_typing(memory):
    system_event = SimpleNamespace(
        event="bot_added",
        platform="telegram",
        chat_type="supergroup",
        chat_id="-777",
        title="Чат token=abc",
        member_count=3,
        at=datetime(2026, 12, 3, 9, 0, 0),
        user_id="adder-1",
        detail="добавил token=abc",
    )
    res = memory.record_system_event(system_event)
    assert res["ok"] == 1
    source = memory.get_source("telegram:supergroup:-777")
    assert source["bot_added_at"] == "2026-12-03T09:00:00"
    assert "abc" not in source["title"]
    events = memory.events("telegram:supergroup:-777")
    assert events[0]["event"] == "bot_added"
    assert events[0]["user_id"] == "adder-1"
    assert "abc" not in (events[0]["detail"] or "")


def test_record_system_event_missing_chat(memory):
    res = memory.record_system_event("bot_added", platform="max")
    assert res["ok"] == 0
    assert memory.list_sources() == []


# --- заметки ----------------------------------------------------------------


def test_notes_upsert_redaction_and_delete(memory, store):
    memory.observe_event(make_event())
    key = "max:group:-100"
    assert memory.set_note(key, " ", "value") is None
    assert memory.set_note(key, "k", "") is None
    note = memory.set_note(key, "стек", "Python token=abc user@mail.ru")
    assert note["key"] == "стек"
    assert "abc" not in note["value"]
    assert "user@mail.ru" not in note["value"]
    created_at = note["at"]
    note2 = memory.set_note(key, "стек", "обновлено")
    assert note2["at"] == created_at
    assert note2["value"] == "обновлено"
    notes = memory.notes(key)
    assert len(notes) == 1
    assert notes[0]["value"] == "обновлено"
    assert store.delete_note(key, "стек") is True
    assert store.delete_note(key, "стек") is False
    assert memory.notes(key) == []


# --- лимиты -----------------------------------------------------------------


def test_max_sources_limit_evicts_oldest(db_path):
    mem = make_memory(db_path, max_sources=2)
    t = datetime(2026, 12, 1, 10, 0, 0)
    mem.observe_event(make_event(chat_id="-1", timestamp=t))
    mem.observe_event(make_event(chat_id="-2", timestamp=t + timedelta(minutes=5)))
    mem.observe_event(make_event(chat_id="-3", timestamp=t + timedelta(minutes=10)))
    sources = {s["chat_id"] for s in mem.list_sources()}
    assert sources == {"-2", "-3"}
    assert mem.get_source("max:group:-1") is None
    mem.store.close()


def test_max_participants_limit_evicts_oldest(db_path):
    mem = make_memory(db_path, max_participants=2)
    t = datetime(2026, 12, 1, 10, 0, 0)
    mem.observe_event(make_event(user_id="u-1", name="Первый", timestamp=t))
    mem.observe_event(make_event(user_id="u-2", name="Второй", timestamp=t + timedelta(minutes=1)))
    mem.observe_event(make_event(user_id="u-3", name="Третий", timestamp=t + timedelta(minutes=2)))
    users = {p["user_id"] for p in mem.participants("max:group:-100")}
    assert users == {"u-2", "u-3"}
    mem.store.close()


# --- список и поиск ---------------------------------------------------------


def test_list_sources_and_find_by_chat_id(memory):
    memory.observe_event(make_event(platform="max", chat_id="-100"))
    memory.observe_event(make_event(platform="telegram", chat_type="group", chat_id="-200"))
    all_sources = memory.list_sources()
    assert len(all_sources) == 2
    assert {s["platform"] for s in memory.list_sources(platform="max")} == {"max"}
    assert memory.find_source("-200")["source_key"] == "telegram:group:-200"
    assert memory.find_source("-200", platform="max") is None
    assert len(memory.list_sources(limit=1)) == 1


def test_events_redact_and_list(memory):
    memory.observe_event(make_event())
    memory.store.add_event("max:group:-100", "bot_added", detail="token=abc")
    events = memory.events("max:group:-100")
    assert len(events) == 1
    assert "abc" not in events[0]["detail"]
