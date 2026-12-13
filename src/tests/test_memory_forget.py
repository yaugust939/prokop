"""Тесты полного забывания: JSONL, индекс памяти и индексы сообщений.

Критерий приёмки — после ``forget`` не остаётся следов ни в одном из трёх
хранилищ профиля, повторный вызов даёт нули, ``all=True`` очищает всё и
оставляет ``.bak``. Текст сообщений (``messages.content``) не меняется:
забытое уходит из индексов, а надгробие не даёт перестройке вернуть его.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path

import pytest

from prokop.memory.resolver import forget
from prokop.memory.store import MemoryStore
from prokop.store import tombstones
from prokop.store.search import ensure_fts, rebuild_fts, search_messages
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


def write_memory(home: Path, records: list[dict] | None = None) -> Path:
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = MEMORY_LINES if records is None else records
    path.write_text(
        "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines),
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
    assert not backup.exists(), "полное забывание не оставляет копию открытым текстом"

    # Повтор после полной очистки — нули.
    again = forget(home, "", all=True)
    assert (again.jsonl, again.index, again.messages) == (0, 0, 0)


def test_forget_empty_key_without_all_is_noop(home_with_stores):
    home = home_with_stores
    assert forget(home, "   ").total == 0
    assert len(read_memory(home)) == 4


def test_forget_short_key_does_not_remove_unrelated_words(home):
    """Короткий ключ не цепляет слова, где он только подстрока."""
    write_memory(
        home,
        [
            {
                "at": "2026-12-01T10:00:00",
                "kind": "fact",
                "key": "дом",
                "value": "адрес дома",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:01:00",
                "kind": "fact",
                "key": "окно",
                "value": "окно на кухне",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:02:00",
                "kind": "turn",
                "value": "запрос: домашка | ответ: проверена",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:03:00",
                "kind": "turn",
                "value": "запрос: потолок | ответ: покрашен",
                "session": "s1",
            },
        ]
    )

    assert forget(home, "ок").total == 0, "«ок» не должен трогать «потолок»"
    assert forget(home, "дом").jsonl == 1, "уходит только факт с ключом «дом»"

    values = [line["value"] for line in read_memory(home)]
    assert "запрос: домашка | ответ: проверена" in values
    assert "запрос: потолок | ответ: покрашен" in values


def test_forget_matches_word_forms_but_not_other_words(home):
    """Дайджест с другой словоформой того же слова удаляется, соседние — нет."""
    write_memory(
        home,
        [
            {
                "at": "2026-12-01T10:00:00",
                "kind": "turn",
                "value": "запрос: что с договором | ответ: подписан",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:01:00",
                "kind": "turn",
                "value": "запрос: город | ответ: Тверь",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:02:00",
                "kind": "turn",
                "value": "запрос: городская свалка | ответ: закрыта",
                "session": "s1",
            },
        ]
    )

    assert forget(home, "договор").jsonl == 1
    assert forget(home, "город").jsonl == 1, "«город» не трогает «городская»"

    values = [line["value"] for line in read_memory(home)]
    assert values == ["запрос: городская свалка | ответ: закрыта"]


def test_forget_ignores_yo_vs_e(home):
    """``ё`` и ``е`` не различаются: forget("елка") удаляет запись про «ёлку»."""
    write_memory(
        home,
        [
            {
                "at": "2026-12-01T10:00:00",
                "kind": "fact",
                "key": "ёлка",
                "value": "нарядили",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:01:00",
                "kind": "turn",
                "value": "запрос: ёлки | ответ: стоят",
                "session": "s1",
            },
        ]
    )

    report = forget(home, "елка")
    assert report.jsonl == 2
    assert read_memory(home) == []


def test_forget_matches_yo_in_messages(home):
    """``forget("елка")`` чистит и «ёлку» в индексах сообщений, и «елку»."""
    from prokop.store.search import ensure_fts
    from prokop.store.sessions import SessionStore

    sessions = SessionStore(home)
    try:
        sid = sessions.create_session(model="m1")
        sessions.add_message(sid, "user", "ёлка стоит в комнате")
        sessions.add_message(sid, "assistant", "елка наряжена вчера")
        ensure_fts(sessions._conn)
    finally:
        sessions.close()

    report = forget(home, "елка")

    assert report.messages == 2, "найдены оба написания"
    state_db = home / "state.db"
    for table in ("messages_fts", "messages_fts_tri"):
        for phrase in ("ёлка", "елка"):
            assert matched_rows(state_db, table, phrase) == 0, f"след в {table}: {phrase}"
    assert message_count(state_db) == 2, "текст сообщений не тронут"


def test_forget_yo_key_finds_plain_form(home):
    """Обратный случай: ``forget("ёлка")`` находит «елку» без «ё»."""
    from prokop.store.search import ensure_fts
    from prokop.store.sessions import SessionStore

    sessions = SessionStore(home)
    try:
        sid = sessions.create_session(model="m1")
        sessions.add_message(sid, "user", "елка наряжена вчера")
        ensure_fts(sessions._conn)
    finally:
        sessions.close()

    report = forget(home, "ёлка")

    assert report.messages == 1
    state_db = home / "state.db"
    for table in ("messages_fts", "messages_fts_tri"):
        for phrase in ("елка", "ёлка"):
            assert matched_rows(state_db, table, phrase) == 0, f"след в {table}: {phrase}"


def test_forget_keeps_other_facts_that_mention_the_word(home):
    """Уровень следов: удаляются записи с ключом, а не вхождения в других фактах."""
    write_memory(
        home,
        [
            {
                "at": "2026-12-01T10:00:00",
                "kind": "fact",
                "key": "город",
                "value": "Тверь",
                "session": "s1",
            },
            {
                "at": "2026-12-01T10:01:00",
                "kind": "fact",
                "key": "маршрут",
                "value": "через город Тверь",
                "session": "s1",
            },
        ]
    )

    assert forget(home, "город").jsonl == 1
    values = [line["value"] for line in read_memory(home)]
    assert values == ["через город Тверь"], "другой факт не переписывается"


def test_forget_preserves_broken_lines_in_backup(home, caplog):
    """Нечитаемые строки JSONL не теряются молча: копия обновлена, в логе WARNING."""
    path = write_memory(
        home,
        [
            {
                "at": "2026-12-01T10:00:00",
                "kind": "fact",
                "key": "город",
                "value": "Тверь",
                "session": "s1",
            }
        ],
    )
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("{битая строка\n")

    with caplog.at_level(logging.WARNING, logger="prokop.memory.resolver"):
        report = forget(home, "город")

    assert report.jsonl == 1
    backup = path.with_name(path.name + ".bak")
    assert backup.exists(), "копия с нечитаемой строкой должна остаться"
    assert "битая строка" in backup.read_text(encoding="utf-8")
    assert "нечитаемых" in caplog.text


def test_forget_uses_given_paths_and_index(home):
    """Нестандартные пути JSONL/индекса учитываются, а не угадываются."""
    from prokop.memory.store import MemoryStore

    jsonl = home / "memory" / "custom.jsonl"
    index_db = home / "memory" / "custom-index.db"
    jsonl.parent.mkdir(parents=True)
    jsonl.write_text(
        json.dumps(
            {"at": "2026-12-01T10:00:00", "kind": "fact", "key": "город", "value": "Тверь"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    with MemoryStore(index_db) as store:
        store.migrate_jsonl(jsonl)
        assert store.counts()["records"] == 1

    report = forget(home, "город", jsonl=jsonl, index_db=index_db)
    assert (report.jsonl, report.index) == (1, 1)
    assert jsonl.read_text(encoding="utf-8").strip() == ""
    with MemoryStore(index_db) as store:
        assert store.counts()["records"] == 0


# --- W4: надгробия забытого ------------------------------------------------


def seed_sessions(home: Path, messages: list[tuple[str, str]]) -> str:
    """Профиль с сообщениями в ``state.db``; возвращает id сессии."""
    sessions = SessionStore(home)
    try:
        sid = sessions.create_session(model="m1")
        for role, text in messages:
            sessions.add_message(sid, role, text)
    finally:
        sessions.close()
    return sid


def open_state(home: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(home / "state.db"))
    conn.row_factory = sqlite3.Row
    return conn


def test_forget_stays_forgotten_after_index_repair(home):
    """Публичный поиск: после ``forget`` и перестройки индекса следов нет."""
    seed_sessions(
        home,
        [
            ("user", "условия договора на поставку"),
            ("assistant", "договор подписан"),
        ],
    )
    report = forget(home, "договор")
    assert report.messages == 2

    conn = open_state(home)
    try:
        # Индекс после forget пуст, а сообщения на месте: первый же поиск
        # перестраивает индекс — надгробие не даёт воскресить забытое.
        assert search_messages(conn, "договор") == []
        ensure_fts(conn)
        assert search_messages(conn, "договор") == []
        assert conn.execute("SELECT COUNT(*) FROM messages_fts").fetchone()[0] == 0
    finally:
        conn.close()

    assert message_count(home / "state.db") == 2, "текст сообщений не тронут"


def test_forget_twice_keeps_single_tombstone(home_with_stores):
    """Повторное забывание — нули, а надгробие терма одно."""
    home = home_with_stores
    forget(home, "договор")
    again = forget(home, "ДОГОВОР")

    assert (again.jsonl, again.index, again.messages, again.total) == (0, 0, 0, 0)

    conn = open_state(home)
    try:
        rows = tombstones.load(conn)
    finally:
        conn.close()
    assert [row.term for row in rows] == ["договор"]
    assert rows[0].stems, "основы терма сохранены"


def test_forget_all_hides_snapshot_but_not_new_messages(home):
    """``--all``: старт-снимок не находится, сообщение после забывания — находится."""
    write_memory(home)
    seed_sessions(home, [("user", "старый договор на поставку")])

    report = forget(home, "", all=True)
    assert report.messages == 1

    conn = open_state(home)
    try:
        assert search_messages(conn, "договор") == []
        ensure_fts(conn)
        assert search_messages(conn, "договор") == [], "снимок воскрес после перестройки"
        assert any(row.is_all for row in tombstones.load(conn))
    finally:
        conn.close()

    seed_sessions(home, [("user", "новый договор подписан")])

    conn = open_state(home)
    try:
        assert search_messages(conn, "договор"), "новое сообщение обязано находиться"
    finally:
        conn.close()


def test_forget_term_does_not_suppress_other_words(home):
    """Надгробие одного терма не глушит другие слова и чужие словоформы."""
    seed_sessions(
        home,
        [
            ("user", "город Тверь"),
            ("assistant", "погода на завтра ясная"),
            ("user", "городская свалка закрыта"),
        ],
    )
    forget(home, "город")

    conn = open_state(home)
    try:
        rebuild_fts(conn)  # проверяем именно надгробие, а не удаление строк forget'ом
        assert search_messages(conn, "Тверь") == [], "сообщение с забытым термом вернулось"
        assert search_messages(conn, "погода"), "постороннее слово заглушено"
        # Другая основа («городская») под надгробие «город» не подпадает.
        assert search_messages(conn, "свалка"), "другая основа заглушена"
        kept = conn.execute(
            "SELECT COUNT(*) FROM messages_fts WHERE content LIKE '%городская%'"
        ).fetchone()[0]
        assert kept == 1, "сообщение с другой основой не переиндексировано"
    finally:
        conn.close()


def test_forget_skips_tombstone_without_state_db(home):
    """Нет ``state.db`` — забывание не создаёт её побочно."""
    write_memory(home)
    report = forget(home, "договор")

    assert report.jsonl == 2
    assert not (home / "state.db").exists(), "forget не должен создавать state.db"
