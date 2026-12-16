"""Память источников (``sources.db``) — память 3.0, 0.19.0.

Отдельный файл профиля ``sources.db`` (``paths.SOURCES_DB_NAME``,
``user_version = 1``, WAL, ``busy_timeout = 5000``) хранит только метаданные
общения: источник (чат/канал), участников (id, имя, username, счётчики),
события и заметки. **Текст сообщений в ``sources.db`` не хранится.**

Состав:

- :class:`SourceStore` — низкоуровневое SQLite-хранилище: ленивое создание
  файла (только при записи; чтение и забывание при отсутствии файла не
  создают базу), CRUD источников/участников/событий/заметок, ``forget`` и
  ``prune``.
- :class:`SourceMemory` — высокоуровневая обёртка для обвязки: ключ источника
  ``<platform>:<chat_type>:<chat_id>`` (тред в ключ не входит),
  ``observe_event`` (upsert источника/участника по нормализованному событию,
  duck-typing без импорта ``prokop.gateway``), ``record_system_event``
  (``bot_added``/``bot_removed``), ``apply_chat_info``/``needs_chat_info``
  (один раз на источник, повтор не чаще 24 ч), заметки, карточка источника
  :meth:`SourceMemory.render_card` в пределах ``prompt_budget_chars``.

Значения (имя, username, заголовок, заметки, detail) проходят редакцию
:func:`prokop.memory.redact.redact_for_storage`; секреты и ПДн не пишутся.
"""

from __future__ import annotations

import contextlib
import sqlite3
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop import paths
from prokop.logging_setup import get_logger
from prokop.memory.redact import redact_for_storage
from prokop.memory.settings import SourcesConfig
from prokop.timeutil import utcnow

log = get_logger("memory.sources")

#: Версия схемы ``sources.db`` (``PRAGMA user_version``).
SCHEMA_VERSION = 1

#: Таймаут блокировки SQLite при конкурентной записи (мс).
BUSY_TIMEOUT_MS = 5000

#: Повтор запроса ``chat_info`` для источника — не чаще раза в 24 часа.
CHAT_INFO_RETRY_HOURS = 24

#: Типы чатов-личных переписок: ``chat_info`` для них не запрашивается.
DM_CHAT_TYPES = frozenset({"private", "dm", "personal", "user", "direct"})

#: Имена событий бота из ``observe_update`` адаптеров.
EVENT_BOT_ADDED = "bot_added"
EVENT_BOT_REMOVED = "bot_removed"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS source_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS sources (
    source_key TEXT PRIMARY KEY,
    platform TEXT,
    chat_type TEXT,
    chat_id TEXT,
    title TEXT,
    username TEXT,
    member_count INTEGER,
    first_seen TEXT,
    last_seen TEXT,
    message_count INTEGER DEFAULT 0,
    bot_added_at TEXT,
    bot_removed_at TEXT,
    chat_info_at TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_sources_chat ON sources(platform, chat_id);

CREATE TABLE IF NOT EXISTS participants (
    source_key TEXT,
    user_id TEXT,
    name TEXT,
    username TEXT,
    first_seen TEXT,
    last_seen TEXT,
    message_count INTEGER DEFAULT 0,
    role TEXT DEFAULT 'unknown',
    PRIMARY KEY(source_key, user_id)
);

CREATE INDEX IF NOT EXISTS idx_participants_last ON participants(source_key, last_seen);

CREATE TABLE IF NOT EXISTS source_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT,
    event TEXT,
    user_id TEXT,
    detail TEXT,
    at TEXT
);

CREATE INDEX IF NOT EXISTS idx_source_events_key ON source_events(source_key);

CREATE TABLE IF NOT EXISTS source_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key TEXT,
    key TEXT,
    value TEXT,
    at TEXT,
    updated_at TEXT,
    UNIQUE(source_key, key)
);
"""

_TABLES = ("sources", "participants", "source_events", "source_notes")

#: Короткие имена счётчиков для внешних результатов (таблица → ключ).
_TABLE_KEYS = {
    "sources": "sources",
    "participants": "participants",
    "source_events": "events",
    "source_notes": "notes",
}


# --- утилиты ---------------------------------------------------------------


def make_source_key(platform: Any, chat_type: Any, chat_id: Any) -> str:
    """Ключ источника ``<platform>:<chat_type>:<chat_id>`` (без треда)."""
    return f"{platform}:{chat_type}:{chat_id}"


def parse_source_key(source_key: str) -> tuple[str, str, str]:
    """Разобрать ``<platform>:<chat_type>:<chat_id>`` на три части."""
    text = str(source_key or "")
    parts = text.split(":", 2)
    if len(parts) != 3 or not parts[0] or not parts[2]:
        raise ValueError(f"некорректный source_key: {text!r}")
    return parts[0], parts[1], parts[2]


def is_local_key(source_key: Optional[str]) -> bool:
    """Ключ локального (не gateway) источника: ``None`` или с префиксом local."""
    return not source_key


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле объекта/словаря (duck-typing без импорта обвязки)."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_iso(value: Any, default: Optional[str] = None) -> Optional[str]:
    """Привести отметку времени к ISO-строке (``None`` — default/utcnow)."""
    if value is None:
        return default
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "isoformat"):
        try:
            return str(value.isoformat())
        except Exception:  # noqa: BLE001 — нестандартная отметка
            return str(value)
    return str(value)


def _utcnow_iso() -> str:
    return utcnow().isoformat()


def _max_iso(left: Optional[str], right: Optional[str]) -> Optional[str]:
    """Большая из двух ISO-строк (``None`` не участвует)."""
    if not left:
        return right
    if not right:
        return left
    return left if str(left) >= str(right) else str(right)


def _clean(value: Any, *, max_chars: Optional[int] = None) -> Optional[str]:
    """Отредактированная строка или ``None`` (пустое значение не пишется)."""
    if value is None:
        return None
    text = str(value)
    if not text.strip():
        return None
    return redact_for_storage(text, max_chars=max_chars)


def _parse_iso(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


# --- низкоуровневое хранилище -----------------------------------------------


class SourceStore:
    """SQLite-хранилище памяти источников (``sources.db``).

    Файл создаётся лениво — при первой записи. Чтение и ``forget_*`` при
    отсутствии файла возвращают пустые результаты/нули и не создают базу.
    """

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._conn: Optional[sqlite3.Connection] = None

    @classmethod
    def for_home(cls, home: str | Path) -> "SourceStore":
        """Хранилище в домашнем каталоге профиля (``sources_database_path``)."""
        return cls(paths.sources_database_path(home))

    @classmethod
    def for_profile(cls, profile: Optional[str] = None) -> "SourceStore":
        """Хранилище профиля (``resolve_sources_path``)."""
        return cls(paths.resolve_sources_path(profile))

    # --- соединение -----------------------------------------------------

    def close(self) -> None:
        if self._conn is not None:
            with contextlib.suppress(sqlite3.Error):
                self._conn.close()
            self._conn = None

    def __enter__(self) -> "SourceStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _file_ready(self) -> bool:
        try:
            return self.path.exists() and self.path.stat().st_size > 0
        except OSError:
            return False

    def _open(self, *, write: bool) -> Optional[sqlite3.Connection]:
        if self._conn is not None:
            return self._conn
        if not write and not self._file_ready():
            return None
        if write:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.executescript(_SCHEMA)
            version = int(conn.execute("PRAGMA user_version").fetchone()[0])
            if version < SCHEMA_VERSION:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self._conn = conn
        return conn

    def _writer(self) -> sqlite3.Connection:
        conn = self._open(write=True)
        assert conn is not None
        return conn

    def _reader(self) -> Optional[sqlite3.Connection]:
        conn = self._open(write=False)
        if conn is None:
            return None
        # Таблицы могут отсутствовать в чужом/пустом файле — деградируем в пусто.
        return conn

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        conn = self._writer()
        own = not conn.in_transaction
        if own:
            conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            if own:
                conn.execute("COMMIT")
        except BaseException:
            if own:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            raise

    def _read_rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._reader()
        if conn is None:
            return []
        try:
            return [dict(r) for r in conn.execute(sql, params).fetchall()]
        except sqlite3.OperationalError:
            return []

    def _read_one(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[dict[str, Any]]:
        rows = self._read_rows(sql, params)
        return rows[0] if rows else None

    # --- источник -------------------------------------------------------

    def get_source(self, source_key: str) -> Optional[dict[str, Any]]:
        return self._read_one(
            "SELECT * FROM sources WHERE source_key = ?", (str(source_key),)
        )

    def find_source(
        self, chat_id: str, *, platform: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        """Найти источник по ``chat_id`` (опционально с платформой)."""
        chat_id = str(chat_id)
        if platform:
            return self._read_one(
                "SELECT * FROM sources WHERE chat_id = ? AND platform = ? "
                "ORDER BY last_seen DESC LIMIT 1",
                (chat_id, str(platform)),
            )
        return self._read_one(
            "SELECT * FROM sources WHERE chat_id = ? ORDER BY last_seen DESC LIMIT 1",
            (chat_id,),
        )

    def list_sources(
        self,
        *,
        platform: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM sources"
        params: list[Any] = []
        if platform:
            sql += " WHERE platform = ?"
            params.append(str(platform))
        sql += " ORDER BY COALESCE(last_seen, updated_at, created_at) DESC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return self._read_rows(sql, tuple(params))

    def count_sources(self) -> int:
        row = self._read_one("SELECT COUNT(*) AS c FROM sources")
        return int(row["c"]) if row else 0

    def upsert_source(
        self,
        source_key: str,
        *,
        platform: str,
        chat_type: str,
        chat_id: str,
        ts: str,
        title: Optional[str] = None,
        username: Optional[str] = None,
        member_count: Optional[int] = None,
        bot_added_at: Optional[str] = None,
        bot_removed_at: Optional[str] = None,
        chat_info_at: Optional[str] = None,
        message_delta: int = 0,
    ) -> None:
        """Вставить/обновить источник (first_seen сохраняется, счётчики растут)."""
        clean_title = _clean(title)
        clean_username = _clean(username)
        sql = """
            INSERT INTO sources (
                source_key, platform, chat_type, chat_id, title, username,
                member_count, first_seen, last_seen, message_count,
                bot_added_at, bot_removed_at, chat_info_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_key) DO UPDATE SET
                platform = COALESCE(excluded.platform, sources.platform),
                chat_type = COALESCE(excluded.chat_type, sources.chat_type),
                chat_id = COALESCE(excluded.chat_id, sources.chat_id),
                title = COALESCE(excluded.title, sources.title),
                username = COALESCE(excluded.username, sources.username),
                member_count = COALESCE(excluded.member_count, sources.member_count),
                last_seen = CASE
                    WHEN excluded.last_seen IS NULL THEN sources.last_seen
                    WHEN sources.last_seen IS NULL THEN excluded.last_seen
                    WHEN excluded.last_seen > sources.last_seen THEN excluded.last_seen
                    ELSE sources.last_seen END,
                message_count = COALESCE(sources.message_count, 0) + ?,
                bot_added_at = COALESCE(excluded.bot_added_at, sources.bot_added_at),
                bot_removed_at = COALESCE(excluded.bot_removed_at, sources.bot_removed_at),
                chat_info_at = COALESCE(excluded.chat_info_at, sources.chat_info_at),
                updated_at = excluded.updated_at
        """
        with self._transaction() as conn:
            conn.execute(
                sql,
                (
                    str(source_key),
                    str(platform),
                    str(chat_type),
                    str(chat_id),
                    clean_title,
                    clean_username,
                    member_count,
                    ts,
                    ts,
                    int(message_delta),
                    bot_added_at,
                    bot_removed_at,
                    chat_info_at,
                    ts,
                    ts,
                    int(message_delta),
                ),
            )

    def evict_oldest_source(self) -> Optional[str]:
        """Удалить наименее свежий источник (лимит ``max_sources``)."""
        row = self._read_one(
            "SELECT source_key FROM sources "
            "ORDER BY COALESCE(last_seen, updated_at, created_at) ASC, source_key ASC LIMIT 1"
        )
        if not row:
            return None
        key = str(row["source_key"])
        self.forget_source(key)
        return key

    # --- участники ------------------------------------------------------

    def get_participant(self, source_key: str, user_id: str) -> Optional[dict[str, Any]]:
        return self._read_one(
            "SELECT * FROM participants WHERE source_key = ? AND user_id = ?",
            (str(source_key), str(user_id)),
        )

    def list_participants(self, source_key: str) -> list[dict[str, Any]]:
        return self._read_rows(
            "SELECT * FROM participants WHERE source_key = ?", (str(source_key),)
        )

    def count_participants(self, source_key: str) -> int:
        row = self._read_one(
            "SELECT COUNT(*) AS c FROM participants WHERE source_key = ?",
            (str(source_key),),
        )
        return int(row["c"]) if row else 0

    def upsert_participant(
        self,
        source_key: str,
        user_id: str,
        *,
        name: Optional[str] = None,
        username: Optional[str] = None,
        ts: str,
    ) -> None:
        """Вставить/обновить участника (роль ``unknown``, счётчик сообщений +1)."""
        sql = """
            INSERT INTO participants (
                source_key, user_id, name, username, first_seen, last_seen,
                message_count, role
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 'unknown')
            ON CONFLICT(source_key, user_id) DO UPDATE SET
                name = COALESCE(excluded.name, participants.name),
                username = COALESCE(excluded.username, participants.username),
                last_seen = CASE
                    WHEN excluded.last_seen IS NULL THEN participants.last_seen
                    WHEN participants.last_seen IS NULL THEN excluded.last_seen
                    WHEN excluded.last_seen > participants.last_seen THEN excluded.last_seen
                    ELSE participants.last_seen END,
                message_count = COALESCE(participants.message_count, 0) + 1
        """
        with self._transaction() as conn:
            conn.execute(
                sql,
                (
                    str(source_key),
                    str(user_id),
                    _clean(name),
                    _clean(username),
                    ts,
                    ts,
                ),
            )

    def evict_oldest_participant(self, source_key: str) -> Optional[str]:
        """Удалить наименее активного участника источника."""
        row = self._read_one(
            "SELECT user_id FROM participants WHERE source_key = ? "
            "ORDER BY COALESCE(last_seen, first_seen) ASC, message_count ASC, user_id ASC LIMIT 1",
            (str(source_key),),
        )
        if not row:
            return None
        user_id = str(row["user_id"])
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM participants WHERE source_key = ? AND user_id = ?",
                (str(source_key), user_id),
            )
        return user_id

    # --- события --------------------------------------------------------

    def add_event(
        self,
        source_key: str,
        event: str,
        *,
        user_id: Optional[str] = None,
        detail: Optional[str] = None,
        at: Optional[str] = None,
    ) -> int:
        ts = at or _utcnow_iso()
        with self._transaction() as conn:
            cur = conn.execute(
                """INSERT INTO source_events (source_key, event, user_id, detail, at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    str(source_key),
                    str(event),
                    str(user_id) if user_id is not None else None,
                    _clean(detail, max_chars=500),
                    ts,
                ),
            )
            return int(cur.lastrowid)

    def list_events(
        self, source_key: str, *, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM source_events WHERE source_key = ? ORDER BY id"
        params: list[Any] = [str(source_key)]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return self._read_rows(sql, tuple(params))

    def count_events(self, source_key: str) -> int:
        row = self._read_one(
            "SELECT COUNT(*) AS c FROM source_events WHERE source_key = ?",
            (str(source_key),),
        )
        return int(row["c"]) if row else 0

    # --- заметки --------------------------------------------------------

    def set_note(self, source_key: str, key: str, value: Any) -> Optional[dict[str, Any]]:
        """Вставить/обновить заметку источника (значения редакциируются)."""
        clean_key = _clean(key)
        clean_value = _clean(value)
        if not clean_key or clean_value is None:
            return None
        now = _utcnow_iso()
        with self._transaction() as conn:
            conn.execute(
                """INSERT INTO source_notes (source_key, key, value, at, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(source_key, key) DO UPDATE SET
                       value = excluded.value, updated_at = excluded.updated_at""",
                (str(source_key), clean_key, clean_value, now, now),
            )
        return self.get_note(source_key, clean_key)

    def get_note(self, source_key: str, key: str) -> Optional[dict[str, Any]]:
        return self._read_one(
            "SELECT * FROM source_notes WHERE source_key = ? AND key = ?",
            (str(source_key), str(key)),
        )

    def list_notes(self, source_key: str) -> list[dict[str, Any]]:
        return self._read_rows(
            "SELECT * FROM source_notes WHERE source_key = ? ORDER BY key",
            (str(source_key),),
        )

    def delete_note(self, source_key: str, key: str) -> bool:
        with self._transaction() as conn:
            cur = conn.execute(
                "DELETE FROM source_notes WHERE source_key = ? AND key = ?",
                (str(source_key), str(key)),
            )
            return bool(cur.rowcount)

    # --- служебная мета -------------------------------------------------

    def set_meta(self, key: str, value: str) -> None:
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO source_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(key), str(value)),
            )

    def get_meta(self, key: str) -> Optional[str]:
        row = self._read_one("SELECT value FROM source_meta WHERE key = ?", (str(key),))
        return str(row["value"]) if row else None

    # --- очистка и ретенция ---------------------------------------------

    def _counts(self) -> dict[str, int]:
        """Счётчики строк всех 4 таблиц: ``sources/participants/events/notes``."""
        result: dict[str, int] = {}
        for table in _TABLES:
            row = self._read_one(f"SELECT COUNT(*) AS c FROM {table}")
            result[_TABLE_KEYS[table]] = int(row["c"]) if row else 0
        return result

    def forget_source(self, source_key: str) -> dict[str, int]:
        """Удалить источник из всех 4 таблиц (без создания файла).

        Возвращает счётчики удалённого: ``{"sources", "participants",
        "events", "notes"}``.
        """
        key = str(source_key)
        if not self._file_ready() and self._conn is None:
            return {"sources": 0, "participants": 0, "events": 0, "notes": 0}
        removed = {"sources": 0, "participants": 0, "events": 0, "notes": 0}
        if self._reader() is None:
            return removed
        with self._transaction() as conn:
            for table, param in (
                ("sources", "source_key"),
                ("participants", "source_key"),
                ("source_events", "source_key"),
                ("source_notes", "source_key"),
            ):
                try:
                    cur = conn.execute(
                        f"DELETE FROM {table} WHERE {param} = ?", (key,)
                    )
                    removed[_TABLE_KEYS[table]] = int(cur.rowcount or 0)
                except sqlite3.OperationalError:
                    removed[_TABLE_KEYS[table]] = 0
        return removed

    def forget_all(self) -> dict[str, int]:
        """Очистить все таблицы ``sources.db`` (без создания файла)."""
        removed = {"sources": 0, "participants": 0, "events": 0, "notes": 0}
        if not self._file_ready() and self._conn is None:
            return removed
        conn = self._reader()
        if conn is None:
            return removed
        try:
            existing = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
        except sqlite3.OperationalError:
            return removed
        with self._transaction() as tx:
            for table in _TABLES:
                if table in existing:
                    cur = tx.execute(f"DELETE FROM {table}")
                    removed[_TABLE_KEYS[table]] = int(cur.rowcount or 0)
            if "source_meta" in existing:
                tx.execute("DELETE FROM source_meta")
        return removed

    def prune(self, cutoff_iso: str) -> dict[str, int]:
        """Ретенция: удалить устаревшие источники и старые события/заметки.

        Источник старше ``cutoff_iso`` (по ``last_seen``, иначе
        ``updated_at``/``created_at``) удаляется целиком со всеми участниками,
        событиями и заметками. У оставшихся источников удаляются события и
        заметки старше cutoff. Без файла — нули, файл не создаётся.
        """
        cutoff = str(cutoff_iso)
        totals = {"sources": 0, "participants": 0, "events": 0, "notes": 0}
        if not self._file_ready() and self._conn is None:
            return totals
        if self._reader() is None:
            return totals
        try:
            with self._transaction() as conn:
                stale = conn.execute(
                    """SELECT source_key FROM sources
                       WHERE COALESCE(last_seen, updated_at, created_at, '') != ''
                         AND COALESCE(last_seen, updated_at, created_at) < ?""",
                    (cutoff,),
                ).fetchall()
                for row in stale:
                    key = str(row["source_key"])
                    for table in _TABLES:
                        cur = conn.execute(
                            f"DELETE FROM {table} WHERE source_key = ?", (key,)
                        )
                        totals[_TABLE_KEYS[table]] += int(cur.rowcount or 0)
                cur = conn.execute(
                    "DELETE FROM source_events WHERE COALESCE(at, '') != '' AND at < ?",
                    (cutoff,),
                )
                totals["events"] += int(cur.rowcount or 0)
                cur = conn.execute(
                    "DELETE FROM source_notes WHERE COALESCE(updated_at, at, '') != '' "
                    "AND COALESCE(updated_at, at) < ?",
                    (cutoff,),
                )
                totals["notes"] += int(cur.rowcount or 0)
        except sqlite3.OperationalError:
            return totals
        return totals


# --- высокоуровневая обёртка ------------------------------------------------


class SourceMemory:
    """Память источников для обвязки (gateway/CLI/инструменты).

    Все методы best-effort по отношению к отсутствующей базе: чтение и
    забывание в пустом профиле возвращают пустые значения и не создают файл.
    Текст входящих сообщений нигде не сохраняется.
    """

    def __init__(
        self,
        store: SourceStore,
        *,
        config: Optional[SourcesConfig] = None,
    ) -> None:
        self.store = store
        self.config = config or SourcesConfig()

    # --- ключи ----------------------------------------------------------

    @staticmethod
    def source_key(platform: Any, chat_type: Any, chat_id: Any) -> str:
        """``<platform>:<chat_type>:<chat_id>`` — тред в ключ не входит."""
        return make_source_key(platform, chat_type, chat_id)

    # --- наблюдение событий ---------------------------------------------

    def observe_event(self, event: Any, *, now: Optional[str] = None) -> Optional[dict[str, Any]]:
        """Учесть нормализованное входящее событие (``InboundEvent`` duck-typed).

        Обновляет источник (``first_seen``/``last_seen``/``message_count``) и
        участника (``user_id``/``name``/``username``, ``role="unknown"``).
        Текст сообщения не читается и не хранится. Соблюдает лимиты
        ``max_sources`` и ``max_participants`` (вытесняется самый старый).
        Возвращает ``{"source_key", "user_id", "at"}`` или ``None``, если
        событие без чата/платформы.
        """
        source = _field(event, "source", None)
        platform = _field(source, "platform", None)
        chat_type = _field(source, "chat_type", None)
        chat_id = _field(source, "chat_id", None)
        if not platform or chat_type is None or not chat_id:
            return None
        ts = _as_iso(_field(event, "timestamp", None), now or _utcnow_iso())
        key = self.source_key(platform, chat_type, chat_id)
        author = _field(event, "author", None)
        user_id = _field(author, "user_id", None)
        name = _field(author, "name", None)
        username = _field(author, "username", None)

        max_sources = int(self.config.max_sources or 0)
        if max_sources > 0 and self.store.get_source(key) is None:
            while self.store.count_sources() >= max_sources:
                evicted = self.store.evict_oldest_source()
                if evicted is None or evicted == key:
                    break
        self.store.upsert_source(
            key,
            platform=str(platform),
            chat_type=str(chat_type),
            chat_id=str(chat_id),
            ts=ts,
            message_delta=1,
        )

        if user_id:
            max_participants = int(self.config.max_participants or 0)
            if (
                max_participants > 0
                and self.store.get_participant(key, str(user_id)) is None
            ):
                while self.store.count_participants(key) >= max_participants:
                    evicted_user = self.store.evict_oldest_participant(key)
                    if evicted_user is None or evicted_user == str(user_id):
                        break
            self.store.upsert_participant(
                key,
                str(user_id),
                name=name,
                username=username,
                ts=ts,
            )
        return {
            "source_key": key,
            "user_id": str(user_id) if user_id else None,
            "at": ts,
        }

    def record_system_event(
        self,
        event: Any = None,
        *,
        platform: Optional[str] = None,
        chat_type: Optional[str] = None,
        chat_id: Optional[str] = None,
        title: Optional[str] = None,
        member_count: Optional[int] = None,
        at: Optional[str] = None,
        user_id: Optional[str] = None,
        detail: Optional[str] = None,
    ) -> dict[str, Any]:
        """Записать системное событие чата (``bot_added``/``bot_removed``).

        Принимает объект/словарь ``SystemEvent`` (атрибуты ``event``,
        ``platform``, ``chat_type``, ``chat_id``, ``title``, ``member_count``,
        ``at``, ``user_id``, ``detail``) либо строку-имя события с явными
        аргументами. ``bot_added`` пишет ``bot_added_at``, ``bot_removed`` —
        ``bot_removed_at``; в ``source_events`` пишется строка события.
        """
        if isinstance(event, str):
            name = event
        else:
            name = (
                _field(event, "event", None)
                or _field(event, "kind", None)
                or _field(event, "name", None)
            )
            platform = platform if platform is not None else _field(event, "platform", None)
            chat_type = chat_type if chat_type is not None else _field(event, "chat_type", None)
            chat_id = chat_id if chat_id is not None else _field(event, "chat_id", None)
            title = title if title is not None else _field(event, "title", None)
            member_count = (
                member_count if member_count is not None else _field(event, "member_count", None)
            )
            at = at if at is not None else _field(event, "at", None)
            user_id = user_id if user_id is not None else _field(event, "user_id", None)
            detail = detail if detail is not None else _field(event, "detail", None)
        name = str(name or "").strip().lower()
        if not platform or chat_type is None or not chat_id:
            return {"ok": 0, "reason": "нет platform/chat_type/chat_id"}
        ts = _as_iso(at, _utcnow_iso())
        key = self.source_key(platform, chat_type, chat_id)
        bot_added_at = ts if name == EVENT_BOT_ADDED else None
        bot_removed_at = ts if name == EVENT_BOT_REMOVED else None
        self.store.upsert_source(
            key,
            platform=str(platform),
            chat_type=str(chat_type),
            chat_id=str(chat_id),
            ts=ts,
            title=title,
            member_count=int(member_count) if member_count is not None else None,
            bot_added_at=bot_added_at,
            bot_removed_at=bot_removed_at,
        )
        self.store.add_event(
            key,
            name,
            user_id=str(user_id) if user_id is not None else None,
            detail=detail,
            at=ts,
        )
        return {"ok": 1, "source_key": key, "event": name, "at": ts}

    # --- chat_info ------------------------------------------------------

    def apply_chat_info(
        self,
        chat_info: Any = None,
        *,
        platform: Optional[str] = None,
        chat_type: Optional[str] = None,
        chat_id: Optional[str] = None,
        at: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Применить ответ ``chat_info`` (title/username/member_count).

        Принимает объект/словарь с полями ``title``, ``username``,
        ``member_count`` (и опционально ``platform``/``chat_type``/``chat_id``)
        либо явные аргументы. Ставит ``chat_info_at``. Возвращает обновлённый
        источник или ``None``, если ключ не определить.
        """
        platform = platform if platform is not None else _field(chat_info, "platform", None)
        chat_type = chat_type if chat_type is not None else _field(chat_info, "chat_type", None)
        chat_id = chat_id if chat_id is not None else _field(chat_info, "chat_id", None)
        title = _field(chat_info, "title", None)
        username = _field(chat_info, "username", None)
        member_count = _field(chat_info, "member_count", None)
        if not platform and chat_id:
            existing = self.store.find_source(str(chat_id))
            if existing:
                platform = existing.get("platform")
                chat_type = chat_type or existing.get("chat_type")
        if not platform or chat_type is None or not chat_id:
            return None
        ts = _as_iso(at, _utcnow_iso())
        key = self.source_key(platform, chat_type, chat_id)
        self.store.upsert_source(
            key,
            platform=str(platform),
            chat_type=str(chat_type),
            chat_id=str(chat_id),
            ts=ts,
            title=title,
            username=username,
            member_count=int(member_count) if member_count is not None else None,
            chat_info_at=ts,
        )
        return self.store.get_source(key)

    def mark_chat_info_attempt(
        self, source_key: str, *, at: Optional[str] = None
    ) -> None:
        """Отметить попытку запроса ``chat_info`` (повтор не чаще 24 ч)."""
        ts = _as_iso(at, _utcnow_iso())
        existing = self.store.get_source(source_key)
        if existing is None:
            return
        self.store.upsert_source(
            source_key,
            platform=str(existing.get("platform") or ""),
            chat_type=str(existing.get("chat_type") or ""),
            chat_id=str(existing.get("chat_id") or ""),
            ts=ts,
            chat_info_at=ts,
        )

    def needs_chat_info(self, source_key: str, *, now: Optional[str] = None) -> bool:
        """Нужно ли запросить ``chat_info`` для источника.

        ``False``, если ``chat_info`` выключен, чат — личка, источника нет в
        базе или попытка была менее 24 часов назад.
        """
        if not self.config.chat_info:
            return False
        try:
            _, chat_type, _ = parse_source_key(source_key)
        except ValueError:
            return False
        if str(chat_type).lower() in DM_CHAT_TYPES:
            return False
        source = self.store.get_source(source_key)
        if source is None:
            return False
        last = _parse_iso(source.get("chat_info_at"))
        if last is None:
            return True
        current = _parse_iso(now) if now else utcnow()
        if current is None:
            return True
        if last.tzinfo is not None and current.tzinfo is None:
            current = current.replace(tzinfo=last.tzinfo)
        if last.tzinfo is None and current.tzinfo is not None:
            last = last.replace(tzinfo=current.tzinfo)
        return current - last > timedelta(hours=CHAT_INFO_RETRY_HOURS)

    # --- заметки, чтение ------------------------------------------------

    def set_note(self, source_key: str, key: str, value: Any) -> Optional[dict[str, Any]]:
        """Заметка об источнике (редакция значения); ``None`` для пустых."""
        return self.store.set_note(source_key, key, value)

    def notes(self, source_key: str) -> list[dict[str, Any]]:
        return self.store.list_notes(source_key)

    def participants(self, source_key: str) -> list[dict[str, Any]]:
        return self.store.list_participants(source_key)

    def get_source(self, source_key: str) -> Optional[dict[str, Any]]:
        return self.store.get_source(source_key)

    def find_source(
        self, chat_id: str, *, platform: Optional[str] = None
    ) -> Optional[dict[str, Any]]:
        return self.store.find_source(str(chat_id), platform=platform)

    def list_sources(
        self, *, platform: Optional[str] = None, limit: Optional[int] = None
    ) -> list[dict[str, Any]]:
        return self.store.list_sources(platform=platform, limit=limit)

    def events(self, source_key: str) -> list[dict[str, Any]]:
        return self.store.list_events(source_key)

    # --- забывание и ретенция -------------------------------------------

    def forget_source(self, source_key: str) -> dict[str, int]:
        """Удалить источник из всех 4 таблиц; без файла — нули."""
        return self.store.forget_source(source_key)

    def forget_all(self) -> dict[str, int]:
        """Очистить ``sources.db`` целиком; без файла — нули."""
        return self.store.forget_all()

    def prune(self, cutoff_iso: str) -> dict[str, int]:
        """Ретенция источников/событий/заметок старше ``cutoff_iso``."""
        return self.store.prune(cutoff_iso)

    # --- карточка источника ---------------------------------------------

    def _top_participants(self, source_key: str) -> list[dict[str, Any]]:
        limit = int(self.config.max_participants_in_prompt or 0)
        if limit <= 0:
            return []
        rows = self.store.list_participants(source_key)
        rows.sort(
            key=lambda r: (
                str(r.get("last_seen") or ""),
                int(r.get("message_count") or 0),
            ),
            reverse=True,
        )
        return rows[:limit]

    def render_card(
        self, source_key: str, *, max_chars: Optional[int] = None
    ) -> str:
        """Карточка источника «Источник: … Участники: …» в бюджете.

        Топ участников — не более ``max_participants_in_prompt`` по
        ``last_seen``/``message_count``; весь текст проходит редакцию
        ``redact_for_storage`` и обрезается до ``prompt_budget_chars``
        (или ``max_chars``).
        """
        source = self.store.get_source(source_key)
        if source is None:
            return ""
        budget = int(max_chars if max_chars is not None else self.config.prompt_budget_chars)
        if budget <= 0:
            return ""
        title = str(source.get("title") or source.get("username") or source_key)
        details = [str(source.get("platform") or "")]
        if source.get("chat_type"):
            details.append(str(source["chat_type"]))
        if source.get("chat_id"):
            details.append(f"id {source['chat_id']}")
        tail = ", ".join(part for part in details if part)
        line = f"Источник: {title}"
        if tail:
            line += f" ({tail})"
        counters: list[str] = []
        if source.get("member_count") is not None:
            counters.append(f"участников: {source['member_count']}")
        if source.get("message_count") is not None:
            counters.append(f"сообщений: {source['message_count']}")
        if counters:
            line += "; " + ", ".join(counters)

        lines = [line]
        top = self._top_participants(source_key)
        if int(self.config.max_participants_in_prompt or 0) > 0:
            if top:
                parts: list[str] = []
                for row in top:
                    user_id = row.get("user_id") or "?"
                    username = row.get("username")
                    name = row.get("name")
                    label = str(name or (f"@{username}" if username else user_id))
                    if name and username:
                        label += f" @{username}"
                    count = int(row.get("message_count") or 0)
                    parts.append(f"{label} ({user_id}; сообщений {count})")
                lines.append("Участники: " + ", ".join(parts))
            else:
                lines.append("Участники: —")
        notes = self.store.list_notes(source_key)
        if notes:
            note_parts = [f"{n.get('key')}: {n.get('value')}" for n in notes[:5]]
            lines.append("Заметки: " + "; ".join(note_parts))
        card = "\n".join(lines)
        return redact_for_storage(card, max_chars=budget)


__all__ = [
    "BUSY_TIMEOUT_MS",
    "CHAT_INFO_RETRY_HOURS",
    "DM_CHAT_TYPES",
    "EVENT_BOT_ADDED",
    "EVENT_BOT_REMOVED",
    "SCHEMA_VERSION",
    "SourceMemory",
    "SourceStore",
    "is_local_key",
    "make_source_key",
    "parse_source_key",
]
