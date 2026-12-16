"""Полнотекстовый поиск по сообщениям сессий.

Два индекса: стандартный токенизатор и триграммный (для подстрочного
поиска по любым письменностям). Запросы санитизируются от спецсимволов
FTS5. Поиск по сессиям возвращает сниппеты, якорное окно вокруг находки
и «букенды» — первое и последнее сообщения разговора.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any, Optional

from prokop.store import tombstones

#: Максимальная длина запроса.
MAX_QUERY_LENGTH = 200

#: Размер якорного окна вокруг найденного сообщения.
ANCHOR_WINDOW = 3

#: Индексы сообщений: обычный токенизатор и триграммы.
_FTS_TABLES = ("messages_fts", "messages_fts_tri")

#: DDL индексов по одному оператору: ``executescript`` неявно коммитит
#: текущую транзакцию, а создание таблиц вызывается и из ``add_message``.
_FTS_STATEMENTS = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
        content, session_id UNINDEXED, position UNINDEXED, role UNINDEXED
    )""",
    """CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts_tri USING fts5(
        content, session_id UNINDEXED, position UNINDEXED, role UNINDEXED,
        tokenize='trigram'
    )""",
)

_TRIGRAM_SPECIALS = re.compile(r"[*^()\[\]{}:\"\\]")

#: Пометка «любой источник» для фильтров по ``source_key`` (None — локальные).
ANY = object()

#: DDL полнотекстовых индексов саммари сессий (стандартный и триграммный).
_SUMMARY_FTS_STANDARD = """CREATE VIRTUAL TABLE IF NOT EXISTS session_summaries_fts USING fts5(
    summary, session_id UNINDEXED, source_key UNINDEXED
)"""
_SUMMARY_FTS_TRIGRAM = """CREATE VIRTUAL TABLE IF NOT EXISTS session_summaries_fts_tri USING fts5(
    summary, session_id UNINDEXED, source_key UNINDEXED, tokenize='trigram'
)"""

#: Платформенные каналы gateway (для вычисления source_key из метаданных).
_GATEWAY_CHANNELS = ("max", "telegram", "vk")


def create_fts_tables(conn: sqlite3.Connection) -> None:
    """Создать таблицы индексов и надгробий. Только DDL, без сканирования."""
    for statement in _FTS_STATEMENTS:
        conn.execute(statement)
    tombstones.ensure_table(conn)


def ensure_fts(conn: sqlite3.Connection) -> None:
    """Создать индексы и перестроить их при отсутствии."""
    create_fts_tables(conn)
    count = conn.execute("SELECT COUNT(*) AS c FROM messages_fts").fetchone()[0]
    total = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()[0]
    if count == 0 and total > 0:
        rebuild_fts(conn)


def rebuild_fts(conn: sqlite3.Connection) -> None:
    """Полная перестройка обоих индексов с учётом надгробий.

    Оба индекса пишутся в одной транзакции: ``executescript`` внутри неё не
    используется (он неявно коммитит и рвёт атомарность). Забытое надгробием в
    индекс не попадает — перестройка не воскрешает то, что удалил ``forget``.
    """
    create_fts_tables(conn)
    marks = tombstones.load(conn)
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        for table in _FTS_TABLES:
            conn.execute(f"DELETE FROM {table}")
        rows = conn.execute(
            """SELECT id, session_id, position, role, COALESCE(content, '')
               FROM messages ORDER BY id"""
        ).fetchall()
        for message_id, session_id, position, role, content in rows:
            if tombstones.suppresses(message_id, content, marks):
                continue
            for table in _FTS_TABLES:
                conn.execute(
                    f"INSERT INTO {table} (content, session_id, position, role) "
                    "VALUES (?, ?, ?, ?)",
                    (content, session_id, position, role),
                )
        if own_transaction:
            conn.commit()
    except Exception:
        if own_transaction:
            conn.rollback()
        raise


def index_message(
    conn: sqlite3.Connection,
    session_id: str,
    position: int,
    role: str,
    content: str,
    *,
    message_id: Optional[int] = None,
) -> None:
    """Индексировать одно сообщение: заменить запись по адресу, если не подавлено.

    Идемпотентность держится на ``DELETE`` по ``(session_id, position)`` перед
    вставкой: повторный вызов не растит число строк. Полная починка индекса
    здесь не вызывается — инкрементальная запись не должна сканировать базу.
    ``message_id`` нужен, чтобы применить границу надгробия (``message_cutoff``).
    """
    create_fts_tables(conn)
    marks = tombstones.load(conn)
    for table in _FTS_TABLES:
        conn.execute(
            f"DELETE FROM {table} WHERE session_id = ? AND position = ?",
            (session_id, position),
        )
    if tombstones.suppresses(message_id, content, marks):
        return
    for table in _FTS_TABLES:
        conn.execute(
            f"INSERT INTO {table} (content, session_id, position, role) VALUES (?, ?, ?, ?)",
            (content or "", session_id, position, role),
        )


def sanitize_query(query: str) -> str:
    """Очистить запрос от спецсимволов FTS5 и ограничить длину."""
    query = (query or "").strip()[:MAX_QUERY_LENGTH]
    cleaned = _TRIGRAM_SPECIALS.sub(" ", query)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned:
        return ""
    # Каждое слово — как фраза: защита от оставшихся операторов.
    return " ".join(f'"{word}"' for word in cleaned.split())


def _fts_query(table: str, conn: sqlite3.Connection, fts: str, limit: int) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            f"""SELECT session_id, position, role,
                       snippet({table}, 0, '<b>', '</b>', '…', 10) AS snippet
                FROM {table} WHERE {table} MATCH ? ORDER BY rank LIMIT ?""",
            (fts, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


def search_messages(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Найти сообщения по тексту.

    Стандартный индекс пробует первым; если он не дал результата или
    запрос подстрочный/не-латинский — используется триграммный индекс.
    """
    fts = sanitize_query(query)
    if not fts:
        return []
    ensure_fts(conn)
    results = _fts_query("messages_fts", conn, fts, limit)
    if not results:
        results = _fts_query("messages_fts_tri", conn, fts, limit)
    return results


# --- саммари сессий: FTS и поиск ------------------------------------------


def create_summary_fts(conn: sqlite3.Connection) -> bool:
    """Создать FTS-индексы саммари; вернуть True, если триграммы доступны.

    Триграммный индекс — необязательный: сборка SQLite без ``trigram``
    деградирует до обычного FTS5 без падения (``OperationalError``).
    """
    conn.execute(_SUMMARY_FTS_STANDARD)
    try:
        conn.execute(_SUMMARY_FTS_TRIGRAM)
        return True
    except sqlite3.OperationalError:
        return False


def _summary_tables(conn: sqlite3.Connection) -> list[str]:
    """Какие FTS-таблицы саммари реально существуют в базе."""
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        "AND name IN ('session_summaries_fts', 'session_summaries_fts_tri')"
    ).fetchall()
    return [str(row[0]) for row in rows]


def ensure_summary_fts(conn: sqlite3.Connection) -> None:
    """Создать FTS саммари и перестроить его, если индекс пуст, а строки есть."""
    create_summary_fts(conn)
    tables = _summary_tables(conn)
    if not tables:
        return
    try:
        count = int(conn.execute("SELECT COUNT(*) FROM session_summaries_fts").fetchone()[0])
        total = int(conn.execute("SELECT COUNT(*) FROM session_summaries").fetchone()[0])
    except sqlite3.OperationalError:
        return
    if count == 0 and total > 0:
        rebuild_summary_fts(conn)


def rebuild_summary_fts(conn: sqlite3.Connection) -> None:
    """Полная перестройка FTS саммари из таблицы ``session_summaries``."""
    create_summary_fts(conn)
    tables = _summary_tables(conn)
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        for table in tables:
            conn.execute(f"DELETE FROM {table}")
        rows = conn.execute(
            "SELECT session_id, source_key, COALESCE(summary, '') FROM session_summaries"
        ).fetchall()
        for session_id, source_key, summary in rows:
            for table in tables:
                conn.execute(
                    f"INSERT INTO {table} (summary, session_id, source_key) "
                    "VALUES (?, ?, ?)",
                    (summary, session_id, source_key),
                )
        if own_transaction:
            conn.commit()
    except Exception:
        if own_transaction:
            conn.rollback()
        raise


def remove_summary_index(conn: sqlite3.Connection, session_id: str) -> None:
    """Убрать саммари из FTS-индексов по ``session_id``."""
    create_summary_fts(conn)
    for table in _summary_tables(conn):
        conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))


def clear_summary_index(conn: sqlite3.Connection) -> None:
    """Очистить оба FTS-индекса саммари."""
    create_summary_fts(conn)
    for table in _summary_tables(conn):
        conn.execute(f"DELETE FROM {table}")


def index_summary(
    conn: sqlite3.Connection,
    session_id: str,
    source_key: Optional[str],
    summary: str,
) -> None:
    """Идемпотентно проиндексировать саммари сессии в обоих FTS-индексах."""
    create_summary_fts(conn)
    for table in _summary_tables(conn):
        conn.execute(f"DELETE FROM {table} WHERE session_id = ?", (session_id,))
        conn.execute(
            f"INSERT INTO {table} (summary, session_id, source_key) VALUES (?, ?, ?)",
            (summary or "", session_id, source_key),
        )


def _summary_match(
    conn: sqlite3.Connection,
    table: str,
    fts: str,
    limit: int,
    source_key: Any,
) -> list[dict[str, Any]]:
    sql = (
        f"SELECT session_id, source_key, "
        f"snippet({table}, 0, '<b>', '</b>', '…', 12) AS snippet "
        f"FROM {table} WHERE {table} MATCH ?"
    )
    params: list[Any] = [fts]
    if source_key is not ANY:
        if source_key is None:
            sql += " AND source_key IS NULL"
        else:
            sql += " AND source_key = ?"
            params.append(str(source_key))
    sql += " ORDER BY rank LIMIT ?"
    params.append(int(limit))
    try:
        rows = conn.execute(sql, params).fetchall()
    except sqlite3.OperationalError:
        return []
    return [dict(r) for r in rows]


def search_summaries(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 10,
    *,
    source_key: Any = ANY,
) -> list[dict[str, Any]]:
    """Найти саммари сессий по FTS (стандартный индекс, затем триграммы).

    ``source_key``: :data:`ANY` — без фильтра; ``None`` — только локальные
    (``source_key IS NULL``); строка — точное совпадение ключа источника.
    """
    fts = sanitize_query(query)
    if not fts:
        return []
    ensure_summary_fts(conn)
    results = _summary_match(conn, "session_summaries_fts", fts, limit, source_key)
    if not results:
        results = _summary_match(conn, "session_summaries_fts_tri", fts, limit, source_key)
    return results


def meta_source_key(meta: Optional[dict[str, Any]]) -> Optional[str]:
    """Ключ источника из строки ``message_meta`` (``None`` — локальный ход)."""
    if not meta:
        return None
    channel = str(meta.get("channel") or "")
    chat_type = str(meta.get("chat_type") or "")
    chat_id = meta.get("chat_id")
    if chat_id and channel in _GATEWAY_CHANNELS:
        return f"{channel}:{chat_type}:{chat_id}"
    return None


def search_journal(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    *,
    source_key: Any = ANY,
) -> list[dict[str, Any]]:
    """Найти сообщения журнала с метаданными ``message_meta``.

    Поиск идёт существующим ``search_messages`` (``messages_fts`` и
    триграммы); результат обогащается источником/каналом/автором из
    ``message_meta`` и фильтруется по ``source_key`` (``ANY`` — без фильтра,
    ``None`` — локальные ходы, строка — gateway-чат).
    """
    fts = sanitize_query(query)
    if not fts:
        return []
    ensure_fts(conn)
    fetch_limit = limit if source_key is ANY else max(limit * 4, 50)
    hits = _fts_query("messages_fts", conn, fts, fetch_limit)
    if not hits:
        hits = _fts_query("messages_fts_tri", conn, fts, fetch_limit)
    results: list[dict[str, Any]] = []
    for hit in hits:
        session_id = hit["session_id"]
        position = int(hit["position"])
        row = conn.execute(
            """SELECT m.id AS message_id, m.created_at,
                      mm.source, mm.channel, mm.chat_type, mm.chat_id,
                      mm.thread_id, mm.author_id, mm.author_name,
                      mm.created_at AS meta_created_at
               FROM messages m
               LEFT JOIN message_meta mm ON mm.message_id = m.id
               WHERE m.session_id = ? AND m.position = ? LIMIT 1""",
            (session_id, position),
        ).fetchone()
        if row is None:
            continue
        item = dict(row)
        if source_key is not ANY and meta_source_key(item) != source_key:
            continue
        item.update(
            {
                "session_id": session_id,
                "position": position,
                "role": hit["role"],
                "snippet": hit["snippet"],
            }
        )
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _bookends(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Первое и последнее сообщения разговора."""
    first = conn.execute(
        "SELECT role, content, position FROM messages WHERE session_id = ? AND active = 1 "
        "ORDER BY position LIMIT 1",
        (session_id,),
    ).fetchone()
    last = conn.execute(
        "SELECT role, content, position FROM messages WHERE session_id = ? AND active = 1 "
        "ORDER BY position DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    return {
        "first": dict(first) if first else None,
        "last": dict(last) if last else None,
    }


def search_sessions(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 20,
    window: int = ANCHOR_WINDOW,
) -> list[dict[str, Any]]:
    """Поиск по сессиям: сниппет + якорное окно + букенды.

    Для каждой находки возвращается окружающее окно сообщений и первое/
    последнее сообщения разговора — так одним вызовом видно и цель, и
    развязку длинного разговора.
    """
    hits = search_messages(conn, query, limit=limit)
    results: list[dict[str, Any]] = []
    for hit in hits:
        session_id = hit["session_id"]
        position = int(hit["position"])
        rows = conn.execute(
            "SELECT role, content, position FROM messages WHERE session_id = ? AND active = 1 "
            "AND position BETWEEN ? AND ? ORDER BY position",
            (session_id, position - window, position + window),
        ).fetchall()
        results.append(
            {
                "session_id": session_id,
                "snippet": hit["snippet"],
                "role": hit["role"],
                "position": position,
                "window": [dict(r) for r in rows],
                "bookends": _bookends(conn, session_id),
            }
        )
    return results
