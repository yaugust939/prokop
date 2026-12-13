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
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from prokop import paths
from prokop.logging_setup import get_logger
from prokop.store.search import ensure_fts, index_message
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
"""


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
    ) -> int:
        """Добавить сообщение; возвращает его позицию.

        Рассуждения сохраняются отдельно и не попадают в ``content``.
        Сообщение, его запись в обоих FTS-индексах и счётчики сессии — одна
        транзакция ``BEGIN IMMEDIATE``: поиск не увидит строку, которой нет в
        таблице, и наоборот. ``executescript`` внутри транзакции не вызывается
        (он неявно коммитит её) — DDL индексов идёт отдельными операторами.
        """
        self._ensure_index_ready()
        position = 0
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
                    utcnow().isoformat(),
                ),
            )
            index_message(
                self._conn,
                session_id,
                position,
                role,
                content or "",
                message_id=int(cur.lastrowid),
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
