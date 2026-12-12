"""Тесты полного забывания: JSONL, индекс памяти и индексы сообщений.

Критерий приёмки — после ``forget`` не остаётся следов ни в одном из трёх
хранилищ профиля, повторный вызов даёт нули, ``all=True`` очищает всё и
оставляет ``.bak``. Текст сообщений (``messages.content``) не меняется:
надгробия — W4.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from prokop.memory.resolver import forget
from prokop.memory.store import MemoryStore
from prokop.store.search import ensure_fts
from prokop.store.sessions import SessionStore

MEMORY_LINES = [
    {
        "at": "2026-12-01T10:00:00",
        "kind": "fact",
        "key": "договор",
        "value": "условия договора согласованы",
        "session": "s1",
    },
    {
        "at": "2026-12-01T11:00:00",
        "kind": "fact",
        "key": "город",
        "value": "Тверь",
        "session": "s1",
    },
    {
        "at": "2026-12-01T12:00:00",
        "kind": "turn",
        "value": "запрос: что с договором | ответ: подписан",
        "session": "s1",
    },
    {
        "at": "2026-12-01T13:00:00",
        "kind": "turn",
        "value": "запрос: погода | ответ: ясно",
        "session": "s1",
    },
]

MESSAGES = [
    ("user", "условия договора на поставку"),
    ("assistant", "договор подписан"),
    ("user", "погода на завтра"),
]


def write_memory(home: Path) -> Path:
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in MEMORY_LINES),
        encoding="utf-8",
    )
    return path


def read_memory(home: Path) -> list[dict]:
    path = home / "memory" / "memory.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def open_index(home: Path) -> MemoryStore:
    return MemoryStore(home / "memory" / "memory.db")


def fts_counts(db_path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    """Счётчики FTS-таблиц в произвольной базе (0 — таблицы нет)."""
    conn = sqlite3.connect(str(db_path))
    try:
        existing = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        return {
            table: (
                int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
                if table in existing
                else 0
            )
            for table in tables
        }
    finally:
        conn.close()


def message_count(db_path: Path) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        return int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    finally:
        conn.close()


def matched_rows(db_path: Path, table: str, phrase: str) -> int:
    """Сколько строк FTS-таблицы совпадает с фразой (0 — таблицы нет)."""
    conn = sqlite3.connect(str(db_path))
    try:
        existing = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        if table not in existing:
            return 0
        return int(
            conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {table} MATCH ?", (f'"{phrase}"',)
            ).fetchone()[0]
        )
    finally:
        conn.close()


@pytest.fixture()
def home_with_stores(home):
    """Профиль с тремя хранилищами: JSONL, индекс памяти, ``state.db`` с FTS."""
    jsonl = write_memory(home)
    index = open_index(home)
    try:
        assert index.migrate_jsonl(jsonl).added == 4
    finally:
        index.close()

    sessions = SessionStore(home)
    try:
        sid = sessions.create_session(model="m1")
        for role, text in MESSAGES:
            sessions.add_message(sid, role, text)
        ensure_fts(sessions._conn)
    finally:
        sessions.close()
    return home


def test_forget_leaves_zero_traces_in_three_stores(home, home_with_stores):
    """Ключ забыт везде: JSONL, индекс памяти, индексы сообщений."""
    home = home_with_stores
    report = forget(home, "договор")

    # JSONL: ушёл факт и дайджест с фразой ключа, остались «город» и «погода».
    assert report.jsonl == 2
    remaining = read_memory(home)
    assert [line.get("key") for line in remaining if line.get("kind") == "fact"] == [
        "город"
    ]
    assert all("договор" not in line["value"].casefold() for line in remaining)

    # Индекс памяти: база и оба FTS без следов ключа.
    index = open_index(home)
    try:
        counts = index.counts()
        assert counts["records"] == 2
        assert counts["fts"] == 2
        assert counts["fts_trigram"] in (0, 2)
        assert index.candidates("договор") == []
        for table in ("memory_fts", "memory_fts_tri"):
            matched = index._conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {table} MATCH ?", ('"договор"',)
            ).fetchone()[0]
            assert matched == 0, f"след в {table}"
    finally:
        index.close()

    # Индексы сообщений: следов ключа нет (в обоих: словоформы тоже).
    assert report.messages == 2
    state_db = home / "state.db"
    for table in ("messages_fts", "messages_fts_tri"):
        assert matched_rows(state_db, table, "договор") == 0, f"след в {table}"
    remaining = fts_counts(state_db, ("messages_fts", "messages_fts_tri"))
    assert remaining["messages_fts"] == 1, "осталось только сообщение о погоде"
    assert remaining["messages_fts_tri"] in (0, 1)
    # Текст сообщений не тронут: надгробия относятся к W4.
    assert message_count(state_db) == len(MESSAGES)

    # Резервная копия JSONL — состояние до забывания.
    backup = home / "memory" / "memory.jsonl.bak"
    assert backup.exists()
    assert "договор" in backup.read_text(encoding="utf-8")


def test_forget_twice_reports_zeros(home_with_stores):
    """Повторное забывание того же ключа — нули и никаких исключений."""
    home = home_with_stores
    forget(home, "договор")
    again = forget(home, "ДОГОВОР")
    assert (again.jsonl, again.index, again.messages, again.total) == (0, 0, 0, 0)


def test_forget_unknown_key_is_noop(home_with_stores):
    home = home_with_stores
    report = forget(home, "нет-такого-ключа")
    assert report.total == 0
    assert len(read_memory(home)) == 4


def test_forget_without_indexes_is_safe(home):
    """Индексов ещё нет — забывание работает по JSONL и не падает."""
    write_memory(home)
    report = forget(home, "договор")
    assert report.jsonl == 2
    assert report.index == 0
    assert report.messages == 0
    assert len(read_memory(home)) == 2


def test_forget_all_clears_everything(home_with_stores):
    """``all=True``: JSONL пуст, оба индекса памяти и индексы сообщений пусты."""
    home = home_with_stores
    report = forget(home, "", all=True)
    assert report.all is True
    assert (report.jsonl, report.index, report.messages) == (4, 4, 3)

    jsonl = home / "memory" / "memory.jsonl"
    assert jsonl.read_text(encoding="utf-8").strip() == ""

    index = open_index(home)
    try:
        counts = index.counts()
        assert (counts["records"], counts["fts"], counts["fts_trigram"]) == (0, 0, 0)
    finally:
        index.close()

    state_db = home / "state.db"
    assert fts_counts(state_db, ("messages_fts", "messages_fts_tri")) == {
        "messages_fts": 0,
        "messages_fts_tri": 0,
    }
    assert message_count(state_db) == len(MESSAGES)

    backup = home / "memory" / "memory.jsonl.bak"
    assert backup.exists()
    assert len([line for line in backup.read_text(encoding="utf-8").splitlines() if line]) == 4

    # Повтор после полной очистки — нули.
    again = forget(home, "", all=True)
    assert (again.jsonl, again.index, again.messages) == (0, 0, 0)


def test_forget_empty_key_without_all_is_noop(home_with_stores):
    home = home_with_stores
    assert forget(home, "   ").total == 0
    assert len(read_memory(home)) == 4
