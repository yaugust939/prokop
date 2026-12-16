"""SQLite-хранилище сессий.

Единая база ``state.db`` в домашнем каталоге профиля: таблицы сессий,
сообщений, снапшотов системных промптов (по хэшу), учёта использования
модели и мета-ключей. Схема v2 добавляет устойчивые таблицы M2:
``turns`` (ходы с паузой), ``gates`` (подтверждения) и ``runs`` (прогоны).
Запись — в транзакции (атомарна на уровне БД); аренда хода не даёт двум
процессам писать в один разговор одновременно.

Прежняя база профиля называлась ``sessions.db``. При первом открытии
``state.db`` отсутствующий файл копируется из неё (:func:`migrate_legacy_db`);
источник не удаляется, повторный вызов ничего не делает.

Файл схемы v1 открывается как есть: недостающие таблицы создаются
``CREATE TABLE IF NOT EXISTS``, версия поднимается до :data:`SCHEMA_VERSION`,
данные не переписываются.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import uuid
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from prokop import paths
from prokop.logging_setup import get_logger
from prokop.store.search import (
    ANY,
    clear_summary_index,
    ensure_fts,
    ensure_summary_fts,
    index_message,
    index_summary,
    rebuild_fts,
    rebuild_summary_fts,
    remove_summary_index,
)
from prokop.timeutil import utcnow

log = get_logger("store.sessions")

DB_FILENAME = paths.DATABASE_NAME

#: Имя прежней базы профиля (источник разовой миграции, не удаляется).
LEGACY_DB_FILENAME = "sessions.db"

#: Версия схемы ``state.db`` (хранится в ``PRAGMA user_version``).
SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    source TEXT,
    user_id TEXT,
    title TEXT,
    model TEXT,
    model_config TEXT,
    system_prompt_hash TEXT,
    parent_session_id TEXT,
    started_at TEXT,
    ended_at TEXT,
    end_reason TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0,
    hidden INTEGER NOT NULL DEFAULT 0,
    message_count INTEGER NOT NULL DEFAULT 0,
    tool_call_count INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    tokens_cache INTEGER NOT NULL DEFAULT 0,
    last_activity TEXT
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    position INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_calls TEXT,
    tool_name TEXT,
    tool_call_id TEXT,
    reasoning TEXT,
    finish_reason TEXT,
    token_count INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    compacted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, position);

CREATE TABLE IF NOT EXISTS system_prompts (
    hash TEXT PRIMARY KEY,
    content TEXT NOT NULL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS session_model_usage (
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    task TEXT,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    calls INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS state_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS leases (
    session_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    session_id TEXT,
    run_id TEXT,
    status TEXT NOT NULL DEFAULT 'running'
        CHECK (status IN ('running', 'paused', 'resuming', 'completed', 'failed', 'cancelled')),
    gate_id TEXT,
    messages TEXT,
    state TEXT,
    created_at TEXT,
    updated_at TEXT,
    ended_at TEXT,
    end_reason TEXT
);

CREATE TABLE IF NOT EXISTS gates (
    id TEXT PRIMARY KEY,
    turn_id TEXT,
    session_id TEXT,
    tool_name TEXT,
    tool_call_id TEXT,
    subject TEXT,
    reason TEXT,
    label TEXT,
    "trigger" TEXT,
    dedupe_key TEXT UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')),
    answer TEXT,
    answered_by TEXT,
    answered_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS runs (
    id TEXT PRIMARY KEY,
    turn_id TEXT,
    session_id TEXT,
    log_path TEXT,
    cursor INTEGER NOT NULL DEFAULT 0,
    events INTEGER NOT NULL DEFAULT 0,
    status TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_turns_status ON turns(status);

CREATE INDEX IF NOT EXISTS idx_gates_status ON gates(status);

CREATE TABLE IF NOT EXISTS message_meta (
    message_id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    source TEXT NOT NULL,
    channel TEXT,
    chat_type TEXT,
    chat_id TEXT,
    thread_id TEXT,
    author_id TEXT,
    author_name TEXT,
    created_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_message_meta_session ON message_meta(session_id);
CREATE INDEX IF NOT EXISTS idx_message_meta_chat ON message_meta(channel, chat_id);

CREATE TABLE IF NOT EXISTS session_summaries (
    session_id TEXT PRIMARY KEY,
    source TEXT,
    source_key TEXT,
    platform TEXT,
    chat_type TEXT,
    chat_id TEXT,
    thread_id TEXT,
    summary TEXT NOT NULL,
    topics TEXT,
    participants TEXT,
    tools TEXT,
    files TEXT,
    links TEXT,
    open_questions TEXT,
    facts TEXT,
    first_at TEXT,
    last_at TEXT,
    message_count INTEGER,
    last_message_id INTEGER,
    created_at TEXT,
    updated_at TEXT
);
"""

#: Колонки саммари сессии в порядке схемы ``session_summaries``.
SUMMARY_COLUMNS = (
    "source",
    "source_key",
    "platform",
    "chat_type",
    "chat_id",
    "thread_id",
    "summary",
    "topics",
    "participants",
    "tools",
    "files",
    "links",
    "open_questions",
    "facts",
    "first_at",
    "last_at",
    "message_count",
    "last_message_id",
    "created_at",
    "updated_at",
)

#: Поля саммари, сериализуемые в JSON (список/словарь → строка).
SUMMARY_JSON_FIELDS = (
    "topics",
    "participants",
    "tools",
    "files",
    "links",
    "open_questions",
    "facts",
)


def parse_source_key(source_key: str) -> tuple[str, str, str]:
    """Разобрать ``<platform>:<chat_type>:<chat_id>`` на три части."""
    text = str(source_key or "")
    parts = text.split(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[2]:
        raise ValueError(f"некорректный source_key: {text!r}")
    return parts[0], parts[1], parts[2]


def _is_usable_db(path: Path) -> bool:
    """Есть ли по пути читаемая база SQLite (пустой/битый файл — не база)."""
    try:
        if not path.exists() or path.stat().st_size == 0:
            return False
        conn = sqlite3.connect(str(path))
        try:
            conn.execute("PRAGMA schema_version").fetchone()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return False
    return True


def migrate_legacy_db(home: Path, db_name: str = DB_FILENAME) -> bool:
    """Скопировать ``sessions.db`` профиля в ``state.db``, один раз.

    Миграция неразрушающая и атомарная:

    - выполняется только когда нового файла нет (или он пустой/битый), а
      прежний есть — иначе недописанный ``state.db`` навсегда закрыл бы путь
      к данным пользователя;
    - копия кладётся в ``state.db.tmp`` и подменяет цель ``os.replace``:
      падение на любом шаге не оставляет частичный ``state.db``;
    - источник остаётся на месте (откат — удалить ``state.db``);
    - повторный вызов ничего не делает.

    Возвращает ``True``, если копия создана этим вызовом.
    """
    home = Path(home)
    target = home / db_name
    legacy = home / LEGACY_DB_FILENAME
    if target == legacy or not legacy.exists() or _is_usable_db(target):
        return False
    wal = legacy.with_name(legacy.name + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        log.warning(
            "%s содержит незафиксированный WAL: копия может не включать последние записи",
            legacy.name,
        )
    tmp = target.with_name(target.name + ".tmp")
    try:
        home.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(legacy, tmp)
        paths.replace_file(tmp, target)
    except OSError as exc:
        log.warning("Миграция %s не удалась: %s", legacy.name, exc)
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()
        return False
    log.info("%s → %s: копия создана, источник сохранён", legacy, target)
    return True


class SessionStore:
    """Хранилище сессий и сообщений."""

    def __init__(self, home: Path, db_name: str = DB_FILENAME) -> None:
        self.path = Path(home) / db_name
        Path(home).mkdir(parents=True, exist_ok=True)
        migrate_legacy_db(home, db_name)
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(_SCHEMA)
        self._ensure_schema_version()
        # Индексы сообщений готовятся один раз: `ensure_fts` считает COUNT(*)
        # по обоим индексам и не должен вызываться на каждое сообщение.
        self._fts_ready = False
        self._ensure_index_ready()
        # Аддитивные таблицы памяти 3.0: FTS саммари создаётся/чинится при
        # открытии; DDL виртуальных таблиц не входит в _SCHEMA (trigram
        # может быть недоступен — деградация до обычного FTS5).
        ensure_summary_fts(self._conn)

    def close(self) -> None:
        self._conn.close()

    # --- соединение и транзакции ---------------------------------------

    def connection(self) -> sqlite3.Connection:
        """Публичный дескриптор соединения (для модулей гейтов и прогонов)."""
        return self._conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Транзакция записи: ``BEGIN IMMEDIATE`` / ``COMMIT`` / ``ROLLBACK``.

        ``BEGIN IMMEDIATE`` сразу берёт блокировку записи: второй процесс,
        начавший транзакцию, ждёт, а не падает на ``COMMIT``. Исключение
        внутри блока откатывает всё и пробрасывается наружу; откат не
        подменяет исходную ошибку.
        """
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            self._conn.execute("COMMIT")
        except BaseException:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise

    # --- схема ---------------------------------------------------------

    def _ensure_index_ready(self) -> None:
        """Создать/починить FTS-индексы один раз на открытие хранилища."""
        if self._fts_ready:
            return
        ensure_fts(self._conn)
        self._fts_ready = True

    def _ensure_schema_version(self) -> None:
        """Проставить ``user_version``; уже большая версия не понижается."""
        version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    # --- сессии ------------------------------------------------------

    def create_session(
        self,
        *,
        source: str = "cli",
        user_id: Optional[str] = None,
        model: Optional[str] = None,
        session_id: Optional[str] = None,
        model_config: Optional[dict[str, Any]] = None,
        parent_session_id: Optional[str] = None,
    ) -> str:
        sid = session_id or uuid.uuid4().hex
        now = utcnow().isoformat()
        self._conn.execute(
            """INSERT INTO sessions
               (id, source, user_id, model, model_config, parent_session_id, started_at, last_activity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                sid,
                source,
                user_id,
                model,
                json.dumps(model_config or {}, ensure_ascii=False),
                parent_session_id,
                now,
                now,
            ),
        )
        return sid

    def get_session(self, session_id: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_sessions(self, include_archived: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM sessions"
        if not include_archived:
            query += " WHERE archived = 0"
        query += " ORDER BY last_activity DESC"
        return [dict(r) for r in self._conn.execute(query)]

    def ensure_session(
        self,
        session_id: str,
        *,
        source: str = "cli",
        model: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> str:
        """Идемпотентно создать сессию: существующая строка не меняется."""
        now = utcnow().isoformat()
        self._conn.execute(
            """INSERT OR IGNORE INTO sessions
               (id, source, user_id, model, model_config, started_at, last_activity)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (session_id, source, user_id, model, "{}", now, now),
        )
        return session_id

    def end_session(self, session_id: str, end_reason: str = "finished") -> None:
        self._conn.execute(
            "UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
            (utcnow().isoformat(), end_reason, session_id),
        )

    def touch(self, session_id: str) -> None:
        self._conn.execute(
            "UPDATE sessions SET last_activity = ? WHERE id = ?",
            (utcnow().isoformat(), session_id),
        )

    # --- сообщения ----------------------------------------------------

    def add_message(
        self,
        session_id: str,
        role: str,
        content: Optional[str],
        *,
        tool_calls: Optional[list[dict[str, Any]]] = None,
        tool_name: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        reasoning: Optional[str] = None,
        finish_reason: Optional[str] = None,
        token_count: Optional[int] = None,
        created_at: Optional[str] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> int:
        """Добавить сообщение; возвращает его позицию.

        Рассуждения сохраняются отдельно и не попадают в ``content``.
        Сообщение, его запись в обоих FTS-индексах, метаданные источника
        (``meta`` → ``message_meta``) и счётчики сессии — одна транзакция
        ``BEGIN IMMEDIATE``: поиск не увидит строку, которой нет в таблице,
        и наоборот. ``executescript`` внутри транзакции не вызывается
        (он неявно коммитит её) — DDL индексов идёт отдельными операторами.

        ``created_at`` — отметка времени сообщения (по умолчанию ``utcnow``).
        ``meta`` — словарь ``message_meta``: ``source`` (обязателен),
        ``channel``, ``chat_type``, ``chat_id``, ``thread_id``, ``author_id``,
        ``author_name``, ``created_at``.
        """
        self._ensure_index_ready()
        position = 0
        now = created_at or utcnow().isoformat()
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) AS p FROM messages WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            position = int(row["p"]) + 1
            cur = self._conn.execute(
                """INSERT INTO messages
                   (session_id, position, role, content, tool_calls, tool_name, tool_call_id,
                    reasoning, finish_reason, token_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    session_id,
                    position,
                    role,
                    content,
                    json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
                    tool_name,
                    tool_call_id,
                    reasoning,
                    finish_reason,
                    token_count,
                    now,
                ),
            )
            message_id = int(cur.lastrowid)
            if meta is not None:
                self._conn.execute(
                    """INSERT INTO message_meta
                       (message_id, session_id, source, channel, chat_type, chat_id,
                        thread_id, author_id, author_name, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        message_id,
                        session_id,
                        str(meta.get("source") or "unknown"),
                        meta.get("channel"),
                        meta.get("chat_type"),
                        meta.get("chat_id"),
                        meta.get("thread_id"),
                        meta.get("author_id"),
                        meta.get("author_name"),
                        meta.get("created_at") or now,
                    ),
                )
            index_message(
                self._conn,
                session_id,
                position,
                role,
                content or "",
                message_id=message_id,
            )
            self._conn.execute(
                "UPDATE sessions SET message_count = message_count + 1, last_activity = ? "
                "WHERE id = ?",
                (utcnow().isoformat(), session_id),
            )
            if role == "assistant" and tool_calls:
                self._conn.execute(
                    "UPDATE sessions SET tool_call_count = tool_call_count + ? WHERE id = ?",
                    (len(tool_calls), session_id),
                )
            self._conn.execute("COMMIT")
        except BaseException:
            # Ошибка могла уже откатить транзакцию неявно — свой откат не должен
            # подменять исходное исключение.
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise
        return position

    def get_messages(self, session_id: str, active_only: bool = True) -> list[dict[str, Any]]:
        query = "SELECT * FROM messages WHERE session_id = ?"
        if active_only:
            query += " AND active = 1"
        query += " ORDER BY position"
        return [dict(r) for r in self._conn.execute(query, (session_id,))]

    def mark_compacted(self, session_id: str, positions: Iterable[int]) -> None:
        positions = list(positions)
        if not positions:
            return
        self._conn.executemany(
            "UPDATE messages SET compacted = 1, active = 0 WHERE session_id = ? AND position = ?",
            [(session_id, p) for p in positions],
        )

    # --- метаданные журнала (message_meta) ----------------------------

    def get_message_meta(self, message_id: int) -> Optional[dict[str, Any]]:
        """Метаданные одного сообщения журнала или ``None``."""
        row = self._conn.execute(
            "SELECT * FROM message_meta WHERE message_id = ?", (int(message_id),)
        ).fetchone()
        return dict(row) if row else None

    def get_session_meta(self, session_id: str) -> list[dict[str, Any]]:
        """Метаданные всех сообщений сессии в порядке позиций."""
        rows = self._conn.execute(
            """SELECT mm.*, m.role AS role, m.position AS position
               FROM message_meta mm JOIN messages m ON m.id = mm.message_id
               WHERE mm.session_id = ? ORDER BY m.position""",
            (session_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def count_session_meta(self, session_id: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS c FROM message_meta WHERE session_id = ?", (session_id,)
        ).fetchone()
        return int(row["c"])

    # --- саммари сессий (session_summaries + FTS) ---------------------

    @contextlib.contextmanager
    def _write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Транзакция записи для аддитивных методов (вложенная — без BEGIN)."""
        own = not self._conn.in_transaction
        if own:
            self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
            if own:
                self._conn.execute("COMMIT")
        except BaseException:
            if own:
                with contextlib.suppress(sqlite3.Error):
                    self._conn.execute("ROLLBACK")
            raise

    def upsert_summary(
        self,
        session_id: str,
        data: Optional[dict[str, Any]] = None,
        **fields: Any,
    ) -> None:
        """Вставить/обновить саммари сессии и обновить FTS (идемпотентно).

        ``data``/``fields`` — колонки ``session_summaries``; ``summary``
        обязателен. Списки/словари в JSON-полях сериализуются в JSON.
        ``created_at`` существующей строки сохраняется, ``updated_at``
        обновляется.
        """
        merged: dict[str, Any] = {}
        if data:
            merged.update(data)
        merged.update(fields)
        summary = merged.get("summary")
        if summary is None:
            raise ValueError("session_summaries.summary обязателен")
        now = utcnow().isoformat()
        provided = {column for column in SUMMARY_COLUMNS if column in merged}
        values: dict[str, Any] = {column: None for column in SUMMARY_COLUMNS}
        for column in SUMMARY_COLUMNS:
            if column in merged:
                values[column] = merged[column]
        for column in SUMMARY_JSON_FIELDS:
            value = values.get(column)
            if value is not None and not isinstance(value, str):
                values[column] = json.dumps(value, ensure_ascii=False, default=str)
        values["summary"] = str(summary)
        values["updated_at"] = values.get("updated_at") or now
        values["created_at"] = values.get("created_at") or now
        columns = list(SUMMARY_COLUMNS)
        placeholders = ", ".join("?" for _ in columns)
        update_columns = [column for column in columns if column in provided]
        if "updated_at" not in update_columns:
            update_columns.append("updated_at")
        updates = ", ".join(f"{column} = excluded.{column}" for column in update_columns)
        sql = (
            f"INSERT INTO session_summaries (session_id, {', '.join(columns)}) "
            f"VALUES (?, {placeholders}) "
            f"ON CONFLICT(session_id) DO UPDATE SET {updates}, "
            "created_at = COALESCE(session_summaries.created_at, excluded.created_at)"
        )
        with self._write_transaction():
            self._conn.execute(sql, [session_id, *[values[c] for c in columns]])
            row = self._conn.execute(
                "SELECT source_key, summary FROM session_summaries WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            index_summary(
                self._conn,
                session_id,
                row["source_key"] if row is not None else values.get("source_key"),
                row["summary"] if row is not None else values["summary"],
            )

    def get_summary(self, session_id: str) -> Optional[dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM session_summaries WHERE session_id = ?", (session_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_summaries(
        self,
        *,
        limit: Optional[int] = None,
        source_key: Any = ANY,
        since: Optional[str] = None,
        until: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Список саммари.

        ``source_key``: :data:`prokop.store.search.ANY` — все; ``None`` —
        только локальные (``source_key IS NULL``); строка — точное совпадение.
        ``since``/``until`` — пересечение интервала саммари
        ``[first_at, last_at]`` с окном (ISO-строки).
        """
        sql = "SELECT * FROM session_summaries WHERE 1 = 1"
        params: list[Any] = []
        if source_key is not ANY:
            if source_key is None:
                sql += " AND source_key IS NULL"
            else:
                sql += " AND source_key = ?"
                params.append(str(source_key))
        if since:
            sql += " AND COALESCE(last_at, updated_at, created_at) >= ?"
            params.append(str(since))
        if until:
            sql += " AND COALESCE(first_at, created_at, updated_at) <= ?"
            params.append(str(until))
        sql += " ORDER BY COALESCE(last_at, updated_at, created_at) DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(r) for r in self._conn.execute(sql, params)]

    def delete_summary(self, session_id: str) -> bool:
        """Удалить саммари сессии и его запись в FTS."""
        with self._write_transaction():
            cur = self._conn.execute(
                "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
            )
            remove_summary_index(self._conn, session_id)
            return bool(cur.rowcount)

    def delete_summaries_by_source_key(self, source_key: str) -> int:
        """Удалить саммари источника (и FTS-записи); вернуть число удалённых."""
        rows = self._conn.execute(
            "SELECT session_id FROM session_summaries WHERE source_key = ?",
            (str(source_key),),
        ).fetchall()
        ids = [str(r["session_id"]) for r in rows]
        if not ids:
            return 0
        with self._write_transaction():
            for session_id in ids:
                self._conn.execute(
                    "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
                )
                remove_summary_index(self._conn, session_id)
        return len(ids)

    def clear_summaries(self) -> int:
        """Очистить все саммари и оба FTS-индекса; вернуть число удалённых."""
        total = int(
            self._conn.execute("SELECT COUNT(*) AS c FROM session_summaries").fetchone()["c"]
        )
        with self._write_transaction():
            self._conn.execute("DELETE FROM session_summaries")
            clear_summary_index(self._conn)
        return total

    # --- очистка журнала ------------------------------------------------

    def trim_journal_session(self, session_id: str, max_messages: int) -> int:
        """Мягкий cap: оставить в сессии не больше ``max_messages`` журнальных
        сообщений (самые старые удаляются). Возвращает число удалённых."""
        limit = int(max_messages)
        if limit <= 0:
            return 0
        rows = self._conn.execute(
            """SELECT m.id FROM messages m JOIN message_meta mm ON mm.message_id = m.id
               WHERE m.session_id = ? ORDER BY m.position""",
            (session_id,),
        ).fetchall()
        excess = len(rows) - limit
        if excess <= 0:
            return 0
        drop = [int(r["id"]) for r in rows[:excess]]
        with self._write_transaction():
            for message_id in drop:
                self._conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
            self._conn.execute(
                "UPDATE sessions SET message_count = MAX(0, message_count - ?) WHERE id = ?",
                (len(drop), session_id),
            )
        rebuild_fts(self._conn)
        return len(drop)

    def _delete_journal_messages(self, rows: list[sqlite3.Row]) -> int:
        """Удалить сообщения журнала (мета уходит каскадом), поправить счётчики."""
        per_session = Counter(str(r["session_id"]) for r in rows)
        for row in rows:
            self._conn.execute("DELETE FROM messages WHERE id = ?", (int(row["id"]),))
        for session_id, count in per_session.items():
            self._conn.execute(
                "UPDATE sessions SET message_count = MAX(0, message_count - ?) WHERE id = ?",
                (count, session_id),
            )
        return len(rows)

    def prune_journal(self, cutoff_iso: str) -> dict[str, int]:
        """Удалить журнальные сообщения и саммари старше ``cutoff_iso``.

        Удаляются только сообщения, у которых есть ``message_meta`` (журнал
        памяти 3.0); обычные сообщения сессий не трогаются. Саммари старше
        cutoff определяются по ``last_at`` (или ``updated_at``/``created_at``).
        Оба FTS-индекса перестраиваются, если что-то удалено.
        Возвращает счётчики ``{"messages", "summaries"}``.
        """
        cutoff = str(cutoff_iso)
        with self._write_transaction():
            rows = self._conn.execute(
                """SELECT m.id, m.session_id FROM messages m
                   JOIN message_meta mm ON mm.message_id = m.id
                   WHERE COALESCE(mm.created_at, m.created_at, '') != ''
                     AND COALESCE(mm.created_at, m.created_at) < ?""",
                (cutoff,),
            ).fetchall()
            deleted_messages = self._delete_journal_messages(rows)
            summary_rows = self._conn.execute(
                """SELECT session_id FROM session_summaries
                   WHERE COALESCE(last_at, updated_at, created_at, '') != ''
                     AND COALESCE(last_at, updated_at, created_at) < ?""",
                (cutoff,),
            ).fetchall()
            summary_ids = [str(r["session_id"]) for r in summary_rows]
            for session_id in summary_ids:
                self._conn.execute(
                    "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
                )
            if summary_ids:
                clear_summary_index(self._conn)
        if deleted_messages:
            rebuild_fts(self._conn)
        if summary_ids:
            rebuild_summary_fts(self._conn)
        return {"messages": deleted_messages, "summaries": len(summary_ids)}

    def delete_journal_source(self, source_key: str) -> dict[str, int]:
        """Удалить журнал, метаданные и саммари одного источника (gateway-чат).

        Соответствие источник→сообщение — по ``message_meta``:
        ``channel=platform AND chat_id=...`` (и ``chat_type``). Саммари — по
        ``session_summaries.source_key``. Возвращает счётчики
        ``{"messages", "meta", "summaries"}``.
        """
        platform, chat_type, chat_id = parse_source_key(source_key)
        with self._write_transaction():
            rows = self._conn.execute(
                """SELECT m.id, m.session_id FROM messages m
                   JOIN message_meta mm ON mm.message_id = m.id
                   WHERE mm.channel = ? AND mm.chat_id = ?
                     AND (mm.chat_type = ? OR mm.chat_type IS NULL)""",
                (platform, chat_id, chat_type),
            ).fetchall()
            meta_count = int(
                self._conn.execute(
                    """SELECT COUNT(*) AS c FROM message_meta
                       WHERE channel = ? AND chat_id = ?
                         AND (chat_type = ? OR chat_type IS NULL)""",
                    (platform, chat_id, chat_type),
                ).fetchone()["c"]
            )
            deleted_messages = self._delete_journal_messages(rows)
            summary_ids = [
                str(r["session_id"])
                for r in self._conn.execute(
                    "SELECT session_id FROM session_summaries WHERE source_key = ?",
                    (str(source_key),),
                ).fetchall()
            ]
            for session_id in summary_ids:
                self._conn.execute(
                    "DELETE FROM session_summaries WHERE session_id = ?", (session_id,)
                )
            if summary_ids:
                clear_summary_index(self._conn)
        if deleted_messages:
            rebuild_fts(self._conn)
        if summary_ids:
            rebuild_summary_fts(self._conn)
        return {
            "messages": deleted_messages,
            "meta": meta_count,
            "summaries": len(summary_ids),
        }

    def delete_all_journal(self, *, purge: bool = False) -> dict[str, int]:
        """Очистить новые таблицы журнала (``forget --all``).

        Без ``purge``: ``messages`` не трогаются (W2-семантика — только
        ``message_meta``, саммари и FTS-саммари очищаются).
        С ``purge``: физически удаляются журнальные сообщения (имеющие
        ``message_meta``), их мета и саммари; обычные сообщения остаются.
        Возвращает ``{"messages", "meta", "summaries"}``.
        """
        with self._write_transaction():
            meta_count = int(
                self._conn.execute("SELECT COUNT(*) AS c FROM message_meta").fetchone()["c"]
            )
            summary_count = int(
                self._conn.execute("SELECT COUNT(*) AS c FROM session_summaries").fetchone()["c"]
            )
            deleted_messages = 0
            if purge:
                rows = self._conn.execute(
                    """SELECT m.id, m.session_id FROM messages m
                       JOIN message_meta mm ON mm.message_id = m.id"""
                ).fetchall()
                deleted_messages = self._delete_journal_messages(rows)
            else:
                self._conn.execute("DELETE FROM message_meta")
            self._conn.execute("DELETE FROM session_summaries")
            clear_summary_index(self._conn)
        if deleted_messages:
            rebuild_fts(self._conn)
        return {
            "messages": deleted_messages,
            "meta": meta_count,
            "summaries": summary_count,
        }

    # --- системные промпты (по хэшу) ---------------------------------

    def save_system_prompt(self, prompt_hash: str, content: str) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO system_prompts (hash, content, created_at) VALUES (?, ?, ?)",
            (prompt_hash, content, utcnow().isoformat()),
        )

    def get_system_prompt(self, prompt_hash: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT content FROM system_prompts WHERE hash = ?", (prompt_hash,)
        ).fetchone()
        return row["content"] if row else None

    # --- учёт использования моделей ----------------------------------

    def record_usage(
        self,
        session_id: str,
        model: str,
        *,
        tokens_in: int = 0,
        tokens_out: int = 0,
        task: Optional[str] = None,
    ) -> None:
        self._conn.execute(
            """INSERT INTO session_model_usage (session_id, model, task, tokens_in, tokens_out, calls)
               VALUES (?, ?, ?, ?, ?, 1)""",
            (session_id, model, task, tokens_in, tokens_out),
        )
        self._conn.execute(
            """UPDATE sessions SET tokens_in = tokens_in + ?, tokens_out = tokens_out + ?
               WHERE id = ?""",
            (tokens_in, tokens_out, session_id),
        )

    def get_usage(self, session_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM session_model_usage WHERE session_id = ?", (session_id,)
            )
        ]

    # --- мета ---------------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO state_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM state_meta WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    # --- аренда хода ----------------------------------------------------

    def acquire_lease(
        self, session_id: str, owner: str, ttl_seconds: int = 60
    ) -> bool:
        """Взять аренду на сессию; чужая живая аренда блокирует запись."""
        now = utcnow()
        row = self._conn.execute(
            "SELECT owner, expires_at FROM leases WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row and row["owner"] != owner:
            if datetime.fromisoformat(row["expires_at"]) > now:
                return False
        expires = (now + timedelta(seconds=ttl_seconds)).isoformat()
        self._conn.execute(
            """INSERT INTO leases (session_id, owner, expires_at) VALUES (?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET owner = excluded.owner,
               expires_at = excluded.expires_at""",
            (session_id, owner, expires),
        )
        return True

    def refresh_lease(self, session_id: str, owner: str, ttl_seconds: int = 60) -> bool:
        """Продлить аренду, если она всё ещё наша."""
        row = self._conn.execute(
            "SELECT owner FROM leases WHERE session_id = ?", (session_id,)
        ).fetchone()
        if not row or row["owner"] != owner:
            return False
        expires = (utcnow() + timedelta(seconds=ttl_seconds)).isoformat()
        self._conn.execute(
            "UPDATE leases SET expires_at = ? WHERE session_id = ? AND owner = ?",
            (expires, session_id, owner),
        )
        return True

    def release_lease(self, session_id: str, owner: str) -> None:
        """Освободить аренду (только свою)."""
        self._conn.execute(
            "DELETE FROM leases WHERE session_id = ? AND owner = ?", (session_id, owner)
        )
