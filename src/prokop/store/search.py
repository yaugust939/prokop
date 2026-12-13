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
