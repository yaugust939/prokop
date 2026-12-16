"""Тесты scoped-памяти фактов (T07, 0.19.0).

Проверяется: nullable ``source`` в ``memory_records`` (новые и старые базы,
идемпотентный ``ALTER TABLE``), ``schema_version == 2``, запись с источником
не видна при ``allowed_sources=[None, ""]`` и видна при своём фильтре/без
фильтра, старые записи без ``source`` работают как раньше, ``fingerprint_of``
не ломает старые отпечатки, ``Record.source``/``as_mapping`` и проброс
``allowed_sources`` в ретривал.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from prokop.memory.retrieval import RetrievalConfig, select_parts
from prokop.memory.resolver import Record
from prokop.memory.store import (
    SCHEMA_VERSION,
    MemoryStore,
    fingerprint_of,
)

SCOPED = "max:group:-100"


def fact(
    key: str,
    value: str,
    at: str = "2026-12-01T10:00:00",
    *,
    source: str | None = None,
) -> dict:
    record = {
        "at": at,
        "kind": "fact",
        "key": key,
        "value": value,
        "session": None,
    }
    if source:
        record["source"] = source
    return record


def write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records),
        encoding="utf-8",
    )
    return path


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "memory" / "memory.db"


@pytest.fixture()
def index(db_path):
    store = MemoryStore(db_path)
    yield store
    store.close()


def keys(rows: list[dict]) -> set[str]:
    return {str(row.get("key_display") or row.get("key")) for row in rows}


# --- схема и миграция старой базы ----------------------------------------


def test_schema_version_stays_2_and_source_column_exists(index):
    assert index.schema_version() == SCHEMA_VERSION == 2
    columns = {
        row[1]
        for row in index._conn.execute("PRAGMA table_info(memory_records)")
    }
    assert "source" in columns


def test_old_db_without_source_column_is_migrated_idempotently(db_path):
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(
            """
            CREATE TABLE memory_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_line INTEGER,
                fingerprint TEXT UNIQUE,
                kind TEXT,
                key TEXT,
                key_display TEXT,
                value TEXT,
                session TEXT,
                at TEXT,
                superseded_by INTEGER,
                expires_at TEXT
            );
            CREATE TABLE memory_meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO memory_records
                (source_line, fingerprint, kind, key, key_display, value, at)
            VALUES
                (1, 'old-fp', 'fact', 'город', 'город', 'Москва',
                 '2026-12-01T10:00:00');
            PRAGMA user_version = 2;
            """
        )
        conn.commit()
    finally:
        conn.close()

    with MemoryStore(db_path) as store:
        columns = {
            row[1]
            for row in store._conn.execute("PRAGMA table_info(memory_records)")
        }
        assert "source" in columns
        assert store.schema_version() == 2
        rows = store.iter_active()
        assert len(rows) == 1
        assert rows[0]["key"] == "город"
        assert rows[0]["source"] is None

    # Повторное открытие ничего не ломает: ALTER не повторяется с ошибкой.
    with MemoryStore(db_path) as reopened:
        assert reopened.schema_version() == 2
        assert reopened.counts()["records"] == 1


# --- fingerprints ---------------------------------------------------------


def test_fingerprint_old_unchanged_and_source_changes_it():
    old = fingerprint_of("fact", "город", "Москва", "2026-12-01T10:00:00")
    empty = fingerprint_of("fact", "город", "Москва", "2026-12-01T10:00:00", source="")
    scoped = fingerprint_of(
        "fact", "город", "Москва", "2026-12-01T10:00:00", source=SCOPED
    )
    assert old == empty
    assert scoped != old
    # Тот же ключ/значение в другом источнике — другой отпечаток.
    other = fingerprint_of(
        "fact", "город", "Москва", "2026-12-01T10:00:00", source="max:group:-200"
    )
    assert other != scoped


# --- видимость и фильтр ---------------------------------------------------


def test_scoped_record_visibility(index):
    index.insert_record(fact("город", "Москва"))
    index.insert_record(fact("город", "Тверь", source=SCOPED))

    assert keys(index.iter_active(allowed_sources=[None, ""])) == {"город"}
    values = [r["value"] for r in index.iter_active(allowed_sources=[None, ""])]
    assert values == ["Москва"]

    allowed = index.iter_active(allowed_sources=[None, "", SCOPED])
    assert {r["value"] for r in allowed} == {"Москва", "Тверь"}

    everything = index.iter_active()
    assert {r["value"] for r in everything} == {"Москва", "Тверь"}

    # Поиск по индексу уважает фильтр.
    found_global = index.candidates("город", allowed_sources=[None, ""])
    assert [r["value"] for r in found_global] == ["Москва"]
    found_all = index.candidates("город")
    assert {r["value"] for r in found_all} == {"Москва", "Тверь"}
    found_scoped = index.candidates("город", allowed_sources=[None, "", SCOPED])
    assert {r["value"] for r in found_scoped} == {"Москва", "Тверь"}
    assert index.candidates("город", allowed_sources=["max:group:-999"]) == []


def test_scoped_record_invisible_in_empty_query_and_string_allowed(index):
    index.insert_record(fact("склад", "Псков", source=SCOPED))
    index.insert_record(fact("склад", "Тверь"))

    assert keys(index.iter_active(allowed_sources=["max:group:-999"])) == set()
    # Строка — один источник, а не последовательность символов.
    assert keys(index.iter_active(allowed_sources=SCOPED)) == {"склад"}
    assert keys(index.candidates("", allowed_sources=SCOPED)) == {"склад"}


def test_old_records_without_source_work_as_before(db_path, tmp_path):
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [fact("проект", "Прокоп"), fact("город", "Москва")],
    )
    with MemoryStore(db_path) as store:
        report = store.migrate_jsonl(path)
        assert report.added == 2
        assert keys(store.iter_active()) == {"проект", "город"}
        assert keys(store.iter_active(allowed_sources=[None, ""])) == {"проект", "город"}
        assert all(row["source"] is None for row in store.iter_active())
        # Старый отпечаток совпадает с fingerprint_of без source.
        row = next(r for r in store.iter_active() if r["key"] == "проект")
        assert row["fingerprint"] == fingerprint_of(
            "fact", "проект", "Прокоп", "2026-12-01T10:00:00"
        )
        # Повторная миграция остаётся идемпотентной.
        assert store.migrate_jsonl(path).added == 0


def test_migrate_jsonl_mixed_sources_and_idempotent(db_path, tmp_path):
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("общий", "глобальный"),
            fact("общий", "групповой", source=SCOPED),
        ],
    )
    with MemoryStore(db_path) as store:
        report = store.migrate_jsonl(path)
        assert report.added == 2
        assert keys(store.iter_active(allowed_sources=[None, ""])) == {"общий"}
        assert {
            r["value"] for r in store.iter_active(allowed_sources=[None, "", SCOPED])
        } == {"глобальный", "групповой"}
        assert store.migrate_jsonl(path).added == 0
        # Счётчики с фильтром и добавленный sourced.
        assert store.counts()["sourced"] == 1
        assert store.counts(allowed_sources=[None, ""])["records"] == 1
        assert store.counts(allowed_sources=[SCOPED])["records"] == 1


def test_insert_record_accepts_explicit_source_kw(index):
    record = {"kind": "fact", "key": "ключ", "value": "значение", "at": "2026-12-01T10:00:00"}
    assert index.insert_record(record, source=SCOPED) is True
    rows = index.iter_active()
    assert len(rows) == 1
    assert rows[0]["source"] == SCOPED
    assert index.iter_active(allowed_sources=[None, ""]) == []
    # Дубликат по отпечатку в том же источнике не создаёт копию.
    assert index.insert_record(record, source=SCOPED) is False
    # Тот же факт глобально — отдельная запись.
    assert index.insert_record(record) is True
    assert len(index.iter_active()) == 2


# --- resolver / retrieval ------------------------------------------------


def test_record_source_roundtrip_and_old_compatibility():
    scoped = Record.from_mapping(fact("город", "Тверь", source=SCOPED))
    assert scoped.source == SCOPED
    mapping = scoped.as_mapping()
    assert mapping["source"] == SCOPED
    assert Record.from_mapping(mapping).source == SCOPED

    old = Record.from_mapping(fact("город", "Москва"))
    assert old.source is None
    assert "source" not in old.as_mapping()


def test_retrieval_forwards_allowed_sources():
    records = [
        fact("город", "Москва"),
        fact("область", "Тверь", source=SCOPED),
    ]
    cfg = RetrievalConfig(prefetch_limit=5, min_score=0.0)
    global_parts = select_parts(records, "город", cfg, allowed_sources=[None, ""])
    assert [p["text"] for p in global_parts] == ["Москва"]

    both = select_parts(records, "город", cfg, allowed_sources=[None, "", SCOPED])
    assert {p["text"] for p in both} == {"Москва", "Тверь"}

    # Без фильтра ранжирование прежнее: оба варианта в выдаче.
    unfiltered = select_parts(records, "город", cfg)
    assert {p["text"] for p in unfiltered} == {"Москва", "Тверь"}
    # Чужой источник отсекает scoped-запись.
    foreign = select_parts(
        records, "город", cfg, allowed_sources=[None, "", "max:group:-200"]
    )
    assert [p["text"] for p in foreign] == ["Москва"]
