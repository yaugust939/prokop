"""Инкрементальная индексация сообщений и надгробия забытого (W4, T1).

Критерии: повторная индексация не растит число строк, а полная перестройка
индексов не воскрешает то, что вычистил ``memory forget``.
"""

from __future__ import annotations

import pytest

from prokop.store import tombstones
from prokop.store.search import (
    create_fts_tables,
    index_message,
    rebuild_fts,
    search_messages,
)
from prokop.store.sessions import SessionStore


@pytest.fixture()
def store(home):
    session_store = SessionStore(home)
    yield session_store
    session_store.close()


def _count(conn, table: str) -> int:
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def _message_id(conn, session_id: str, position: int) -> int:
    row = conn.execute(
        "SELECT id FROM messages WHERE session_id = ? AND position = ?",
        (session_id, position),
    ).fetchone()
    return int(row[0])


def _max_message_id(conn) -> int:
    return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()[0])


def _seed(store: SessionStore, *texts: str) -> str:
    session_id = store.create_session()
    for text in texts:
        store.add_message(session_id, "user", text)
    return session_id


# --- DDL ------------------------------------------------------------------


def test_create_fts_tables_is_pure_ddl(store):
    conn = store._conn
    create_fts_tables(conn)

    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
        )
    }
    assert {"messages_fts", "messages_fts_tri", "forgotten_terms"} <= tables
    # DDL не индексирует: содержимое появляется только при явной записи.
    assert _count(conn, "messages_fts") == 0
    assert _count(conn, "messages_fts_tri") == 0


# --- идемпотентность ------------------------------------------------------


def test_index_message_is_idempotent(store):
    session_id = _seed(store, "первое сообщение", "второе сообщение")
    conn = store._conn

    for _ in range(3):
        index_message(conn, session_id, 0, "user", "первое сообщение")
        index_message(conn, session_id, 1, "user", "второе сообщение")

    assert _count(conn, "messages_fts") == 2
    assert _count(conn, "messages_fts_tri") == 2


def test_reindex_replaces_content_at_same_position(store):
    session_id = _seed(store, "старый текст")
    conn = store._conn

    index_message(conn, session_id, 0, "user", "старый текст")
    index_message(conn, session_id, 0, "user", "новый текст")

    assert _count(conn, "messages_fts") == 1
    assert _count(conn, "messages_fts_tri") == 1
    assert search_messages(conn, "новый")
    assert search_messages(conn, "старый") == []


def test_index_message_does_not_rebuild_whole_index(store, monkeypatch):
    """Инкрементальная запись не дёргает полную перестройку."""
    session_id = _seed(store, "строка в базе")
    conn = store._conn

    calls: list[str] = []

    def spy(*args, **kwargs):
        calls.append("rebuild")

    monkeypatch.setattr("prokop.store.search.rebuild_fts", spy)
    index_message(conn, session_id, 0, "user", "строка в базе")
    assert calls == []
    assert _count(conn, "messages_fts") == 1


# --- надгробия ------------------------------------------------------------


def test_tombstones_table_shape(store):
    conn = store._conn
    create_fts_tables(conn)
    columns = {
        row[1]: row[2]
        for row in conn.execute("PRAGMA table_info(forgotten_terms)").fetchall()
    }
    assert columns == {
        "term_hash": "TEXT",
        "term": "TEXT",
        "stems": "TEXT",
        "message_cutoff": "INTEGER",
        "created_at": "TEXT",
        "updated_at": "TEXT",
    }
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_record_term_normalizes_and_keeps_single_row(store):
    conn = store._conn
    tombstones.record_term(conn, "Договор", 5)
    tombstones.record_term(conn, "договор", 9)

    rows = tombstones.load(conn)
    assert len(rows) == 1
    assert rows[0].term == "договор"
    assert rows[0].message_cutoff == 9
    assert "договор" in rows[0].stems


def test_record_term_keeps_max_cutoff(store):
    conn = store._conn
    tombstones.record_term(conn, "договор", 9)
    tombstones.record_term(conn, "договор", 4)
    assert tombstones.load(conn)[0].message_cutoff == 9


def test_rebuild_does_not_resurrect_forgotten_term(store):
    """Ключевая приёмка: перестройка после forget не возвращает «условия договора»."""
    _seed(store, "условия договора согласованы", "погода завтра ясная")
    conn = store._conn

    rebuild_fts(conn)
    assert search_messages(conn, "договор"), "подготовка: терм должен находиться"

    tombstones.record_term(conn, "договор", _max_message_id(conn))
    rebuild_fts(conn)

    assert search_messages(conn, "договор") == []
    assert search_messages(conn, "погода"), "постороннее сообщение обязано остаться"
    # Текст сообщения не меняется: забывание живёт в индексе.
    content = conn.execute(
        "SELECT content FROM messages WHERE content LIKE '%договора%'"
    ).fetchone()[0]
    assert content == "условия договора согласованы"


def test_empty_index_repair_does_not_resurrect(store):
    """Починка пустого индекса (путь `search_messages`) уважает надгробия."""
    _seed(store, "условия договора согласованы")
    conn = store._conn
    tombstones.record_term(conn, "договор", _max_message_id(conn))
    # Так выглядит индекс после `forget`: строки удалены, сообщения остались.
    for table in ("messages_fts", "messages_fts_tri"):
        conn.execute(f"DELETE FROM {table}")

    assert search_messages(conn, "договор") == []
    assert _count(conn, "messages_fts") == 0


def test_message_after_cutoff_is_indexed(store):
    session_id = _seed(store, "условия договора согласованы")
    conn = store._conn
    tombstones.record_term(conn, "договор", _max_message_id(conn))
    # Индекс после `forget`: строки старого сообщения вычищены.
    for table in ("messages_fts", "messages_fts_tri"):
        conn.execute(f"DELETE FROM {table}")

    store.add_message(session_id, "user", "новый договор подписан")

    assert _count(conn, "messages_fts") == 1, "новое сообщение индексируется сразу"
    rebuild_fts(conn)
    hits = search_messages(conn, "подписан")
    assert hits and hits[0]["position"] == 1


def test_index_message_suppresses_old_message(store):
    session_id = _seed(store, "условия договора согласованы")
    conn = store._conn
    index_message(conn, session_id, 0, "user", "условия договора согласованы")
    assert _count(conn, "messages_fts") == 1

    tombstones.record_term(conn, "договор", _max_message_id(conn))
    old_id = _message_id(conn, session_id, 0)
    index_message(conn, session_id, 0, "user", "условия договора согласованы", message_id=old_id)

    assert _count(conn, "messages_fts") == 0
    assert _count(conn, "messages_fts_tri") == 0


def test_record_all_suppresses_everything_before_cutoff(store):
    session_id = _seed(store, "погода", "договор")
    conn = store._conn
    rebuild_fts(conn)
    assert _count(conn, "messages_fts") == 2

    tombstones.record_all(conn, _max_message_id(conn))
    rebuild_fts(conn)
    assert _count(conn, "messages_fts") == 0

    store.add_message(session_id, "user", "свежее сообщение")
    fresh_id = _message_id(conn, session_id, 2)
    index_message(conn, session_id, 2, "user", "свежее сообщение", message_id=fresh_id)
    assert _count(conn, "messages_fts") == 1


def test_suppresses_matches_word_forms_not_substrings():
    stems = tombstones.Tombstone(
        term_hash="h", term="ок", stems=("ок",), message_cutoff=10
    )
    assert tombstones.suppresses(1, "ок, всё готово", [stems])
    assert not tombstones.suppresses(1, "потолок покрашен", [stems])


def test_suppresses_ignores_messages_after_cutoff():
    mark = tombstones.Tombstone(term_hash="h", term="дом", stems=("дом",), message_cutoff=10)
    assert tombstones.suppresses(10, "дом сдан", [mark])
    assert not tombstones.suppresses(11, "дом сдан", [mark])
