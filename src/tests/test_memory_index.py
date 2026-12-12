"""Тесты индекса памяти: миграция JSONL, FTS5, триграммы, дедупликация.

Проверяется контракт ``prokop.memory.store``: миграция идемпотентна, битые
строки не роняют прогон, дубли схлопываются, ``superseded_by`` проставляется,
поиск находит словоформы (триграммы) и удаление чистит и базу, и оба индекса.
"""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

import pytest

from prokop.memory import store as store_module
from prokop.memory.store import SCHEMA_VERSION, MemoryStore


def fact(
    key: str,
    value: str,
    at: str = "2026-12-01T10:00:00",
    session: str | None = None,
) -> dict:
    """Запись факта в формате ``memory.jsonl``."""
    return {"at": at, "kind": "fact", "key": key, "value": value, "session": session}


def digest(value: str, at: str = "2026-12-01T10:00:00") -> dict:
    """Дайджест хода в формате ``memory.jsonl``."""
    return {"at": at, "kind": "turn", "value": value, "session": "s1"}


def write_jsonl(path: Path, records: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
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


def rows(index: MemoryStore) -> list[dict]:
    return [dict(row) for row in index._conn.execute("SELECT * FROM memory_records ORDER BY id")]


def test_sqlite_version_reported():
    """Версия SQLite печатается: от неё зависит доступность триграмм."""
    print(f"SQLite {sqlite3.sqlite_version}")
    assert sqlite3.sqlite_version_info >= (3, 9, 0), "FTS5 появился в SQLite 3.9"


def test_schema_created_and_idempotent(db_path):
    """``ensure_schema`` идемпотентен, версия схемы — 2, повторное открытие тоже."""
    with MemoryStore(db_path) as store:
        assert store.schema_version() == SCHEMA_VERSION == 2
        assert store.ensure_schema() == SCHEMA_VERSION
        assert store.ensure_schema() == SCHEMA_VERSION
        assert store.counts()["records"] == 0
        assert store.fts_enabled is True, "FTS5 обязателен на целевых платформах"

    with MemoryStore(db_path) as reopened:
        assert reopened.schema_version() == SCHEMA_VERSION


def test_schema_upgrade_rebuilds_fts_folded(db_path, tmp_path):
    """Индекс v1 (без ``fold``) при открытии пересобирается: «елка» находит «ёлку»."""
    path = write_jsonl(
        tmp_path / "memory.jsonl", [fact("ёлка", "ёлка стоит в комнате")]
    )
    store = MemoryStore(db_path)
    try:
        store.migrate_jsonl(path)
        # Имитируем старый индекс: в FTS исходное написание (с «ё»), версия 1.
        store._conn.execute("DELETE FROM memory_fts")
        if store.fts_trigram:
            store._conn.execute("DELETE FROM memory_fts_tri")
        row = store._conn.execute(
            "SELECT id, key_display, value FROM memory_records"
        ).fetchone()
        for table in ("memory_fts", "memory_fts_tri"):
            if table == "memory_fts_tri" and not store.fts_trigram:
                continue
            store._conn.execute(
                f"INSERT INTO {table}(rowid, key_display, value) VALUES (?, ?, ?)",
                (row[0], row[1], row[2]),
            )
        store._conn.execute("PRAGMA user_version = 1")
        store.set_meta(store_module.JSONL_WATERMARK_KEY, "stale")
    finally:
        store.close()

    with MemoryStore(db_path) as reopened:
        assert reopened.schema_version() == SCHEMA_VERSION
        hits = reopened.candidates("елка")
        assert [hit["key_display"] for hit in hits] == ["ёлка"], (
            "старые строки должны быть переиндексированы в е-форме"
        )


def test_migrate_twice_is_idempotent(index, tmp_path):
    """Повторная миграция не добавляет строк: ``added2 == 0``, COUNT не растёт."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("проект", "Прокоп"),
            fact("проект", "Прокоп 2"),
            digest("запрос: привет | ответ: здравствуй"),
        ],
    )
    first = index.migrate_jsonl(path)
    assert (first.added, first.skipped, first.total) == (3, 0, 3)
    before = index.counts()
    assert before["records"] == before["fts"] == 3

    second = index.migrate_jsonl(path)
    assert second.added == 0
    assert second.skipped == second.total == 3
    after = index.counts()
    assert after["records"] == before["records"] == 3
    assert after["fts"] == 3


def test_broken_lines_skipped(index, tmp_path):
    """Битые и не-объектные строки пропускаются, остальное переносится."""
    path = tmp_path / "memory.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps(fact("ключ", "значение"), ensure_ascii=False),
                "{не json",
                json.dumps(["не объект"], ensure_ascii=False),
                "",
                json.dumps(digest("дайджест хода"), ensure_ascii=False),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    report = index.migrate_jsonl(path)
    assert report.total == 4
    assert report.added == 2
    assert report.skipped == 2
    assert [row["value"] for row in rows(index)] == ["значение", "дайджест хода"]


def test_missing_file_migrates_nothing(index, tmp_path):
    report = index.migrate_jsonl(tmp_path / "нет-такого.jsonl")
    assert (report.added, report.skipped, report.total) == (0, 0, 0)
    assert index.counts()["records"] == 0


def test_duplicates_collapsed(index, tmp_path):
    """Дубли (в том числе с другим регистром ключа) дают одну запись."""
    duplicate = fact("Проект", "Прокоп")
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [duplicate, fact("проект", "Прокоп"), duplicate],
    )
    report = index.migrate_jsonl(path)
    assert report.added == 1
    assert report.skipped == 2
    assert index.counts()["records"] == 1


def test_superseded_by_projected(index, tmp_path):
    """Старые значения факта получают ``superseded_by``; повтор — 0 изменений."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("город", "Москва", at="2026-12-01T10:00:00"),
            fact("город", "Тверь", at="2026-12-01T11:00:00"),
            fact("роль", "кодер"),
        ],
    )
    index.migrate_jsonl(path)
    assert index.rebuild_superseded() == 1

    by_value = {row["value"]: row for row in rows(index)}
    newest = by_value["Тверь"]["id"]
    assert by_value["Москва"]["superseded_by"] == newest
    assert by_value["Тверь"]["superseded_by"] is None
    assert by_value["кодер"]["superseded_by"] is None

    assert index.rebuild_superseded() == 0, "повторный прогон идемпотентен"
    assert {row["value"] for row in index.iter_active()} == {"Тверь", "кодер"}
    assert index.counts()["superseded"] == 1


def test_trigram_matches_word_forms(index, tmp_path):
    """Триграммный индекс находит словоформы запроса (деградация — skip)."""
    print(f"SQLite {sqlite3.sqlite_version}")
    if not index.fts_trigram:
        pytest.skip(f"триграммный FTS5 недоступен (SQLite {sqlite3.sqlite_version})")

    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("условия договора", "оплата по договору поставки"),
            fact("погода", "сегодня ясно"),
        ],
    )
    index.migrate_jsonl(path)

    hits = index.candidates("договор")
    assert len(hits) == 1, hits
    assert hits[0]["key_display"] == "условия договора"
    assert index.candidates("электрика") == [], "слова вне записи не находятся"


def test_candidates_find_longer_word_forms(index, tmp_path):
    """Слово запроса длиннее слова в записи: основа + префикс находят запись."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("логистика", "график поставки на неделю"),
            fact("деньги", "оплату подтвердил заказчик"),
            fact("проект-см", "сметой занимается инженер"),
            fact("тепло", "отопления схема готова"),
        ],
    )
    index.migrate_jsonl(path)

    for query, expected in (
        ("поставка", "логистика"),
        ("оплата", "деньги"),
        ("смета", "проект-см"),
        ("отопление", "тепло"),
    ):
        hits = index.candidates(query)
        assert [hit["key"] for hit in hits] == [expected], f"{query}: {hits}"


def test_candidates_mark_fts_hit(index, tmp_path):
    """Признак FTS ставит источник: кандидаты — True, iter_active — нет."""
    path = write_jsonl(tmp_path / "memory.jsonl", [fact("город", "Тверь")])
    index.migrate_jsonl(path)

    assert index.candidates("город")[0]["fts_hit"] is True
    assert index.iter_active()[0].get("fts_hit") is None


def test_candidates_accept_natural_phrase(index, tmp_path):
    """Естественная фраза даёт кандидатов: широкий OR по термам, не неявный AND."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("договор", "условия договора согласованы"),
            fact("город", "Тверь"),
        ],
    )
    index.migrate_jsonl(path)

    hits = index.candidates("какие условия договора")
    assert [hit["key"] for hit in hits] == ["договор"]
    assert index.candidates("совершенно посторонняя фраза") == []
    assert index.candidates("и на по") == [], "предлоги термами не считаются"


def test_candidates_empty_query_returns_recent_active(index, tmp_path):
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [fact("первый", "один"), fact("второй", "два"), fact("третий", "три")],
    )
    index.migrate_jsonl(path)

    hits = index.candidates("", limit=2)
    assert [hit["value"] for hit in hits] == ["три", "два"]


def test_expired_record_not_active(index, tmp_path):
    """Запись с истёкшим ``expires_at`` не попадает в актуальные."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [
            fact("старое", "значение"),
            {
                "at": "2026-12-01T10:00:00",
                "kind": "turn",
                "value": "просроченный дайджест",
                "session": "s1",
                "expires_at": "2000-01-01T00:00:00+00:00",
            },
        ],
    )
    index.migrate_jsonl(path)

    assert [row["value"] for row in index.iter_active()] == ["значение"]
    assert index.counts()["records"] == 2


def test_delete_by_key_clears_both_fts(index, tmp_path):
    """Удаление по ключу (в любом регистре) чистит базу и оба индекса."""
    path = write_jsonl(
        tmp_path / "memory.jsonl",
        [fact("Проект", "Прокоп"), fact("проект", "Прокоп 2"), fact("город", "Тверь")],
    )
    index.migrate_jsonl(path)

    assert index.delete_by_key("ПРОЕКТ") == 2
    counts = index.counts()
    assert counts["records"] == 1
    assert counts["fts"] == 1
    assert counts["fts_trigram"] == (1 if index.fts_trigram else 0)
    assert index.candidates("Прокоп") == [], "остатков в индексах нет"
    assert [row["value"] for row in index.iter_active()] == ["Тверь"]


def test_delete_all_clears_index(index, tmp_path):
    path = write_jsonl(tmp_path / "memory.jsonl", [fact("а", "1"), digest("ход")])
    index.migrate_jsonl(path)

    assert index.delete_all() == 2
    counts = index.counts()
    assert (counts["records"], counts["fts"], counts["fts_trigram"]) == (0, 0, 0)


def test_trigram_unavailable_degrades_to_fts(db_path, monkeypatch):
    """Без триграммного токенизатора индекс работает на обычном FTS."""
    monkeypatch.setattr(
        store_module,
        "_FTS_TRI_SCHEMA",
        "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_tri "
        "USING fts5(key_display, value, tokenize='нет-такого-токенизатора')",
    )
    with MemoryStore(db_path) as store:
        assert store.fts_enabled is True
        assert store.fts_trigram is False
        store.migrate_jsonl(
            write_jsonl(db_path.parent / "memory.jsonl", [fact("город", "Тверь")])
        )
        assert [hit["value"] for hit in store.candidates("Тверь")] == ["Тверь"]
        assert store.counts()["fts_trigram"] == 0


def test_module_does_not_import_paths_or_config():
    """Путь к индексу — параметр: модуль не тянет раскладку профиля напрямую."""
    source = Path(store_module.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
    forbidden = {name for name in imported if name in {"prokop.paths", "prokop.config"}}
    assert not forbidden, f"запрещённые импорты: {sorted(forbidden)}"
