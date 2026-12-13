"""Тесты хранилища сессий и поиска."""

from __future__ import annotations

import io
import logging

import pytest

from prokop.store.sessions import (
    LEGACY_DB_FILENAME,
    SCHEMA_VERSION,
    SessionStore,
    migrate_legacy_db,
)
from prokop.store.search import (
    search_messages,
    search_sessions,
    sanitize_query,
)
from prokop.store.portability import export_sessions, import_sessions


@pytest.fixture()
def store(home):
    s = SessionStore(home)
    yield s
    s.close()


def test_session_and_messages(store):
    sid = store.create_session(source="cli", model="m1")
    p0 = store.add_message(sid, "user", "привет")
    p1 = store.add_message(sid, "assistant", "здравствуй", tool_calls=[{"id": "1"}])
    assert (p0, p1) == (0, 1)
    messages = store.get_messages(sid)
    assert [m["role"] for m in messages] == ["user", "assistant"]
    session = store.get_session(sid)
    assert session["message_count"] == 2
    assert session["tool_call_count"] == 1


def test_system_prompt_content_addressed(store):
    store.save_system_prompt("hash-a", "текст промпта")
    store.save_system_prompt("hash-a", "другой текст")  # не перезаписывает
    assert store.get_system_prompt("hash-a") == "текст промпта"


def test_usage_recorded(store):
    sid = store.create_session()
    store.record_usage(sid, "m1", tokens_in=10, tokens_out=5)
    usage = store.get_usage(sid)
    assert usage[0]["calls"] == 1
    session = store.get_session(sid)
    assert session["tokens_in"] == 10


def test_lease_blocks_second_owner(store):
    sid = store.create_session()
    assert store.acquire_lease(sid, "owner-1")
    assert not store.acquire_lease(sid, "owner-2")
    store.release_lease(sid, "owner-1")
    assert store.acquire_lease(sid, "owner-2")


def test_fts5_search_finds_text(store):
    sid = store.create_session()
    store.add_message(sid, "user", "квантовая запутанность в кремнии")
    store.add_message(sid, "assistant", "совершенно другое сообщение")
    results = search_messages(store._conn, "квантовая запутанность")
    assert len(results) == 1
    assert results[0]["session_id"] == sid


def test_search_sessions_bookends(store):
    sid = store.create_session()
    store.add_message(sid, "user", "начало разговора")
    store.add_message(sid, "assistant", "ищем именно это слово маркер")
    store.add_message(sid, "user", "конец разговора")
    hits = search_sessions(store._conn, "маркер")
    assert len(hits) == 1
    bookends = hits[0]["bookends"]
    assert bookends["first"]["content"] == "начало разговора"
    assert bookends["last"]["content"] == "конец разговора"
    assert len(hits[0]["window"]) >= 1


def test_sanitize_query_strips_fts_operators():
    cleaned = sanitize_query('drop * AND "table"')
    assert "*" not in cleaned
    # Каждое слово обёрнуто в литеральную фразу — операторы обезврежены.
    for word in ("drop", "AND", "table"):
        assert f'"{word}"' in cleaned


def test_export_import_roundtrip(store, home):
    sid = store.create_session(model="m1")
    store.add_message(sid, "user", "сообщение")
    buffer = io.StringIO()
    count = export_sessions(store, buffer)
    assert count == 1

    target = SessionStore(home / "second")
    result = import_sessions(target, io.StringIO(buffer.getvalue()))
    assert result.imported == 1
    # Повторный импорт — пропуск существующих.
    again = import_sessions(target, io.StringIO(buffer.getvalue()))
    assert again.skipped_existing == 1
    target.close()


def test_legacy_sessions_db_migrated_once(home, caplog):
    """``sessions.db`` копируется в ``state.db`` один раз; источник остаётся."""
    home.mkdir(parents=True, exist_ok=True)
    legacy = SessionStore(home, db_name=LEGACY_DB_FILENAME)
    sid = legacy.create_session(model="legacy-model")
    legacy.close()
    assert (home / LEGACY_DB_FILENAME).exists()
    assert not (home / "state.db").exists()

    with caplog.at_level(logging.INFO, logger="prokop.store.sessions"):
        migrated = SessionStore(home)
    try:
        assert (home / "state.db").exists()
        assert (home / LEGACY_DB_FILENAME).exists(), "источник миграции не удаляется"
        assert migrated.get_session(sid)["model"] == "legacy-model"
        assert any("копия создана" in record.getMessage() for record in caplog.records)
    finally:
        migrated.close()

    # Источник изменился уже после миграции: state.db не перезаписывается.
    later = SessionStore(home, db_name=LEGACY_DB_FILENAME)
    later_sid = later.create_session(model="later-model")
    later.close()
    assert not migrate_legacy_db(home), "повторный вызов — no-op"

    reopened = SessionStore(home)
    try:
        assert reopened.get_session(sid)["model"] == "legacy-model"
        assert reopened.get_session(later_sid) is None
    finally:
        reopened.close()


def test_state_db_schema_version(home):
    """Схема помечена версией 1; уже большая версия не понижается."""
    first = SessionStore(home)
    version = first._conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == SCHEMA_VERSION == 1
    first._conn.execute("PRAGMA user_version = 2")
    first.close()

    second = SessionStore(home)
    try:
        assert second._conn.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        second.close()


def test_migration_is_atomic_on_copy_failure(home, monkeypatch):
    """Сбой копирования не оставляет частичный ``state.db`` и ``*.tmp``."""
    home.mkdir(parents=True, exist_ok=True)
    legacy = SessionStore(home, db_name=LEGACY_DB_FILENAME)
    legacy.create_session(model="legacy-model")
    legacy.close()

    def broken_copy(*args, **kwargs):
        raise OSError("диск недоступен")

    monkeypatch.setattr("prokop.store.sessions.shutil.copyfile", broken_copy)
    assert migrate_legacy_db(home) is False
    assert not (home / "state.db").exists(), "частичная копия не должна появляться"
    assert list(home.glob("*.tmp")) == []


def test_migration_replaces_empty_or_broken_state_db(home):
    """Пустой или битый ``state.db`` считается отсутствующим и заменяется копией."""
    home.mkdir(parents=True, exist_ok=True)
    legacy = SessionStore(home, db_name=LEGACY_DB_FILENAME)
    sid = legacy.create_session(model="legacy-model")
    legacy.close()

    # Пустой файл — как после прерванного копирования.
    (home / "state.db").write_bytes(b"")
    store = SessionStore(home)
    try:
        assert store.get_session(sid)["model"] == "legacy-model"
    finally:
        store.close()
    assert list(home.glob("*.tmp")) == []

    # Битый файл — тоже не преграда данным пользователя.
    (home / "state.db").unlink()
    (home / "state.db").write_bytes(b"not a sqlite database")
    assert migrate_legacy_db(home) is True
    store = SessionStore(home)
    try:
        assert store.get_session(sid)["model"] == "legacy-model"
    finally:
        store.close()
    assert list(home.glob("*.tmp")) == []


# --- W4: add_message индексирует сразу ------------------------------------


def fts_count(store: SessionStore, table: str) -> int:
    return int(store._conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


def test_add_message_indexes_immediately(store):
    """Сообщение находится поиском сразу после записи, без перестройки."""
    sid = store.create_session()
    store.add_message(sid, "user", "альфа")

    hits = search_messages(store._conn, "альфа")
    assert len(hits) == 1
    assert hits[0]["session_id"] == sid
    assert hits[0]["position"] == 0


def test_second_message_is_searchable_without_rebuild(store, monkeypatch):
    """Инкрементальная запись: вторая строка индексируется без `ensure_fts`."""
    sid = store.create_session()
    store.add_message(sid, "user", "альфа")

    calls: list[str] = []

    def spy(conn):
        calls.append("ensure_fts")

    monkeypatch.setattr("prokop.store.sessions.ensure_fts", spy)
    store.add_message(sid, "assistant", "бета")

    assert calls == [], "ensure_fts не должен вызываться на каждое сообщение"
    assert len(search_messages(store._conn, "альфа")) == 1
    assert len(search_messages(store._conn, "бета")) == 1


def test_each_message_indexed_once_in_both_tables(store):
    sid = store.create_session()
    store.add_message(sid, "user", "альфа")
    store.add_message(sid, "assistant", "бета")

    assert fts_count(store, "messages_fts") == 2
    assert fts_count(store, "messages_fts_tri") == 2


def test_add_message_rolls_back_when_indexing_fails(store, monkeypatch):
    """Сбой индексации откатывает и строку, и счётчики сессии."""
    sid = store.create_session()

    def boom(*args, **kwargs):
        raise RuntimeError("индекс недоступен")

    monkeypatch.setattr("prokop.store.sessions.index_message", boom)
    with pytest.raises(RuntimeError):
        store.add_message(sid, "user", "альфа")

    assert store.get_messages(sid) == []
    assert store.get_session(sid)["message_count"] == 0
    assert store._conn.in_transaction is False, "транзакция не закрыта"
    assert fts_count(store, "messages_fts") == 0


def test_reopened_store_repairs_empty_index(home):
    """Переоткрытие профиля с пустым индексом перестраивает его один раз."""
    store = SessionStore(home)
    try:
        sid = store.create_session()
        store.add_message(sid, "user", "гамма")
        store._conn.execute("DELETE FROM messages_fts")
        store._conn.execute("DELETE FROM messages_fts_tri")
    finally:
        store.close()

    reopened = SessionStore(home)
    try:
        assert len(search_messages(reopened._conn, "гамма")) == 1
        assert fts_count(reopened, "messages_fts") == 1
    finally:
        reopened.close()
