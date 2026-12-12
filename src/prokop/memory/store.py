"""SQLite-индекс памяти профиля: FTS5 + триграммы, миграция ``memory.jsonl``.

Индекс — производное хранилище: источником истины остаётся JSONL профиля
(``<профиль>/memory/memory.jsonl``), а ``memory.db`` ускоряет поиск и даёт
структуру для дедупликации (``superseded_by``), срока жизни (``expires_at``)
и удаления. Формат JSONL и рендер предзагрузки не меняются: индекс только
читает файл.

Модуль не знает о профиле: путь к базе передаётся параметром, поэтому
``paths`` и ``config`` здесь не импортируются напрямую — индекс открывается
в тестах и в CLI без конфигурации.

Раскладка (``rowid`` FTS равен ``memory_records.id``)::

    memory_records(id, source_line, fingerprint UNIQUE, kind, key, key_display,
                   value, session, at, superseded_by, expires_at)
    memory_fts(key_display, value)                        -- обычный токенизатор
    memory_fts_tri(key_display, value, tokenize='trigram')-- словоформы/подстроки
    memory_meta(key, value)

``key`` хранится нормализованным (:func:`prokop.memory.provider.normalize_key`) —
по нему идёт дедупликация и удаление; ``key_display`` — как в файле, он попадает
в индекс и в выдачу. Если триграммный токенизатор недоступен, индекс живёт без
``memory_fts_tri``: это деградация, а не ошибка.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from prokop.logging_setup import get_logger
from prokop.memory.provider import normalize_key, one_line
from prokop.timeutil import utcnow

log = get_logger("memory.store")

#: Версия схемы индекса (``PRAGMA user_version`` и ``memory_meta``).
SCHEMA_VERSION = 1

#: Имя файла индекса; каталог задаёт вызывающий (``<профиль>/memory``).
DB_FILENAME = "memory.db"

#: Вид записи по умолчанию: legacy-записи без ``kind`` — факты.
DEFAULT_KIND = "fact"

#: Вид факта: только факты дедуплицируются по ключу.
FACT_KIND = "fact"

#: Сколько кандидатов возвращать по умолчанию.
DEFAULT_CANDIDATES = 20

#: Минимальная длина терма в широком OR-запросе (короче — предлоги и шум).
MIN_TERM_LENGTH = 3

#: Сколько термов запроса попадает в OR-запрос (ограничение стоимости).
MAX_QUERY_TERMS = 12

#: Ключ метаданных с отпечатком JSONL: ``(размер, mtime_ns)``.
JSONL_WATERMARK_KEY = "jsonl_watermark"

_FTS_TERM_RE = re.compile(r"[^\W_]+", re.UNICODE)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_records (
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

CREATE INDEX IF NOT EXISTS idx_memory_records_kind_key ON memory_records(kind, key);
CREATE INDEX IF NOT EXISTS idx_memory_records_superseded ON memory_records(superseded_by);

CREATE TABLE IF NOT EXISTS memory_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

_FTS_SCHEMA = "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(key_display, value)"

_FTS_TRI_SCHEMA = (
    "CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts_tri "
    "USING fts5(key_display, value, tokenize='trigram')"
)


@dataclass(frozen=True)
class MigrationReport:
    """Итог миграции JSONL → индекс.

    ``total`` — непустые строки файла, ``added`` — вставленные записи,
    ``skipped`` — дубликаты и неразобранные строки (``total - added``).
    """

    added: int
    skipped: int
    total: int


def fingerprint_of(kind: str, key: str, value: str, at: Any) -> str:
    """Отпечаток записи: ``sha256(kind|key|value|at)``.

    Ключ передаётся уже нормализованным: ``Проект`` и ``проект`` — один факт.
    """
    payload = "|".join([kind or "", key or "", value or "", str(at or "")])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _parse_line(text: str) -> Optional[dict[str, Any]]:
    """Разобрать строку JSONL; ``None`` — строка битая или пустая по смыслу."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if not str(data.get("value") or "") and not str(data.get("key") or ""):
        return None
    return data


def or_query(text: str) -> str:
    """Широкий запрос FTS5: любой терм (OR), каждое слово — литеральная фраза.

    Неявный AND (:func:`prokop.store.search.sanitize_query`) годится для
    короткого запроса, но естественная фраза («какие условия договора») под
    него не подходит: в одной записи памяти редко есть все слова сразу, и
    кандидатов не остаётся. Поэтому память ищет по любому терму, а точность
    обеспечивает ранжирование (:mod:`prokop.memory.retrieval`).
    """
    terms = [
        term
        for term in _FTS_TERM_RE.findall(str(text or "").lower())
        if len(term) >= MIN_TERM_LENGTH
    ]
    unique = list(dict.fromkeys(terms))[:MAX_QUERY_TERMS]
    return " OR ".join(f'"{term}"' for term in unique)


class MemoryStore:
    """Индекс памяти: записи, два FTS5-индекса, мета и версия схемы."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self.fts_enabled = False
        self.fts_trigram = False
        self.ensure_schema()

    # ── схема ─────────────────────────────────────────────────────

    def ensure_schema(self) -> int:
        """Создать схему и индексы; повторный вызов ничего не меняет."""
        self._conn.executescript(_SCHEMA)
        self._ensure_fts()
        version = self._read_user_version()
        if version < SCHEMA_VERSION:
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            version = SCHEMA_VERSION
        self._conn.execute(
            "INSERT INTO memory_meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(version),),
        )
        self._sync_fts()
        return version

    def schema_version(self) -> int:
        """Версия схемы индекса: ``PRAGMA user_version``, иначе мета."""
        version = self._read_user_version()
        if version:
            return version
        row = self._conn.execute(
            "SELECT value FROM memory_meta WHERE key = 'schema_version'"
        ).fetchone()
        try:
            return int(row[0]) if row else 0
        except (TypeError, ValueError):
            return 0

    def _read_user_version(self) -> int:
        row = self._conn.execute("PRAGMA user_version").fetchone()
        return int(row[0]) if row else 0

    def _ensure_fts(self) -> None:
        """Создать FTS5-индексы; недоступность триграмм — деградация."""
        self.fts_enabled = self._create_fts(
            "memory_fts",
            _FTS_SCHEMA,
            "поиск по индексу отключён, память читается из JSONL",
        )
        if not self.fts_enabled:
            self.fts_trigram = False
            return
        self.fts_trigram = self._create_fts(
            "memory_fts_tri",
            _FTS_TRI_SCHEMA,
            "поиск по словоформам отключён (деградация)",
        )

    def _create_fts(self, name: str, statement: str, consequence: str) -> bool:
        try:
            self._conn.execute(statement)
            return True
        except sqlite3.OperationalError as exc:
            log.warning(
                "Индекс %s не создан (%s): %s; SQLite %s",
                name,
                exc,
                consequence,
                sqlite3.sqlite_version,
            )
            return False

    def _sync_fts(self) -> None:
        """Перестроить индексы, если их содержимое разошлось с записями."""
        if not self.fts_enabled:
            return
        total = self._count("memory_records")
        if self._count("memory_fts") != total or (
            self.fts_trigram and self._count("memory_fts_tri") != total
        ):
            self.rebuild_fts()

    def rebuild_fts(self) -> int:
        """Полностью перестроить индексы из ``memory_records``."""
        if not self.fts_enabled:
            return 0
        rows = self._conn.execute(
            "SELECT id, COALESCE(key_display, ''), COALESCE(value, '') FROM memory_records"
        ).fetchall()
        self._begin()
        try:
            self._conn.execute("DELETE FROM memory_fts")
            if self.fts_trigram:
                self._conn.execute("DELETE FROM memory_fts_tri")
            for row in rows:
                self._index_record(int(row[0]), str(row[1]), str(row[2]))
            self._commit()
        except Exception:
            self._rollback()
            raise
        return len(rows)

    # ── миграция из JSONL ────────────────────────────────────────

    def migrate_jsonl(self, path: Path | str) -> MigrationReport:
        """Перенести записи JSONL в индекс; повторный прогон даёт ``added == 0``.

        Дубликат определяется отпечатком (``INSERT OR IGNORE``), поэтому
        повторная миграция не создаёт копий. Битые строки пропускаются: файл
        остаётся источником истины, индекс лишь догоняет его.
        """
        path = Path(path)
        if not path.exists():
            return MigrationReport(added=0, skipped=0, total=0)
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            log.warning("Миграция памяти невозможна, файл не прочитан: %s", exc)
            return MigrationReport(added=0, skipped=0, total=0)

        added = 0
        total = 0
        self._begin()
        try:
            for number, line in enumerate(lines, 1):
                text = line.strip()
                if not text:
                    continue
                total += 1
                record = _parse_line(text)
                if record is None:
                    log.warning("Строка %s памяти пропущена: не разобрана", number)
                    continue
                if self._insert(record, source_line=number):
                    added += 1
            self._commit()
        except Exception:
            self._rollback()
            raise

        report = MigrationReport(added=added, skipped=total - added, total=total)
        log.info(
            "Индекс памяти: добавлено %s, пропущено %s, строк %s",
            report.added,
            report.skipped,
            report.total,
        )
        return report

    def _insert(self, record: Mapping[str, Any], *, source_line: Optional[int]) -> bool:
        """Вставить запись; ``False`` — дубликат по отпечатку."""
        kind = str(record.get("kind") or DEFAULT_KIND)
        key_display = one_line(record.get("key"))
        key = normalize_key(record.get("key"))
        value = str(record.get("value") or "")
        session = record.get("session")
        at = record.get("at")
        expires_at = record.get("expires_at")
        fingerprint = fingerprint_of(kind, key, value, at)
        cursor = self._conn.execute(
            """INSERT OR IGNORE INTO memory_records
               (source_line, fingerprint, kind, key, key_display, value, session, at,
                expires_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                source_line,
                fingerprint,
                kind,
                key,
                key_display,
                value,
                None if session is None else str(session),
                None if at is None else str(at),
                None if expires_at is None else str(expires_at),
            ),
        )
        if not cursor.rowcount:
            return False
        record_id = int(cursor.lastrowid)
        self._index_record(record_id, key_display, value)
        return True

    def insert_record(
        self, record: Mapping[str, Any], *, source_line: Optional[int] = None
    ) -> bool:
        """Добавить одну запись в индекс, не читая JSONL (``False`` — дубликат).

        Половина upsert-а для провайдера: файл уже дописан, индекс догоняет
        его одной строкой. Актуальность значения факта обеспечивает
        :meth:`rebuild_superseded`.
        """
        return self._insert(record, source_line=source_line)

    def _index_record(self, record_id: int, key_display: str, value: str) -> None:
        """Записать строку в FTS-индексы с ``rowid == memory_records.id``."""
        if self.fts_enabled:
            self._conn.execute(
                "INSERT INTO memory_fts(rowid, key_display, value) VALUES (?, ?, ?)",
                (record_id, key_display, value),
            )
        if self.fts_trigram:
            self._conn.execute(
                "INSERT INTO memory_fts_tri(rowid, key_display, value) VALUES (?, ?, ?)",
                (record_id, key_display, value),
            )

    # ── дедупликация ─────────────────────────────────────────────

    def rebuild_superseded(self) -> int:
        """Пометить устаревшие значения фактов: всё, кроме ``max(id)`` по ключу.

        Возвращает число изменённых записей; повторный вызов даёт ``0``.
        """
        latest = self._conn.execute(
            "SELECT key, MAX(id) AS newest FROM memory_records "
            "WHERE kind = ? AND key IS NOT NULL AND key != '' GROUP BY key",
            (FACT_KIND,),
        ).fetchall()
        updated = 0
        self._begin()
        try:
            for row in latest:
                cursor = self._conn.execute(
                    "UPDATE memory_records SET superseded_by = ? "
                    "WHERE kind = ? AND key = ? AND id < ? "
                    "AND (superseded_by IS NULL OR superseded_by != ?)",
                    (row["newest"], FACT_KIND, row["key"], row["newest"], row["newest"]),
                )
                updated += max(cursor.rowcount, 0)
            self._commit()
        except Exception:
            self._rollback()
            raise
        return updated

    # ── чтение ───────────────────────────────────────────────────

    def candidates(
        self, query: str, *, limit: int = DEFAULT_CANDIDATES
    ) -> list[dict[str, Any]]:
        """Записи, совпавшие с запросом по FTS (обычный + триграммный индекс).

        Отбор широкий — по любому терму запроса (:func:`or_query`), иначе
        естественная фраза пользователя не давала бы кандидатов. Возвращаются и
        устаревшие значения (``superseded_by``) — отбор актуальных оставлен
        вызывающему (:meth:`iter_active`). Пустой запрос — свежие актуальные
        записи.
        """
        text = (query or "").strip()
        if not text:
            return self.iter_active(limit=limit)
        fts = or_query(text)
        wanted = max(int(limit), 0)
        if not fts or not wanted:
            return []
        ids = self._fts_ids("memory_fts", fts, wanted)
        for extra in self._fts_ids("memory_fts_tri", fts, wanted):
            if extra not in ids:
                ids.append(extra)
        return self._fetch(ids[:wanted])

    def iter_active(self, *, limit: Optional[int] = None) -> list[dict[str, Any]]:
        """Актуальные записи (без устаревших и истёкших), свежие первыми."""
        query = (
            "SELECT * FROM memory_records WHERE superseded_by IS NULL "
            "AND (expires_at IS NULL OR expires_at = '' OR expires_at > ?) "
            "ORDER BY id DESC"
        )
        params: list[Any] = [utcnow().isoformat()]
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._conn.execute(query, params)]

    def _fts_ids(self, table: str, fts: str, limit: int) -> list[int]:
        """Идентификаторы записей по ``MATCH`` в указанном индексе."""
        if table == "memory_fts_tri" and not self.fts_trigram:
            return []
        if table == "memory_fts" and not self.fts_enabled:
            return []
        try:
            rows = self._conn.execute(
                f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY rank LIMIT ?",
                (fts, limit),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            log.warning("Поиск в %s не удался: %s", table, exc)
            return []
        return [int(row[0]) for row in rows]

    def _fetch(self, ids: list[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        rows = self._conn.execute(
            f"SELECT * FROM memory_records WHERE id IN ({placeholders})", ids
        ).fetchall()
        by_id = {int(row["id"]): dict(row) for row in rows}
        return [by_id[record_id] for record_id in ids if record_id in by_id]

    # ── удаление ─────────────────────────────────────────────────

    def delete_by_key(self, key: str) -> int:
        """Удалить факты по ключу из базы и обоих FTS-индексов."""
        wanted = normalize_key(key)
        if not wanted:
            return 0
        rows = self._conn.execute(
            "SELECT id FROM memory_records WHERE kind = ? AND key = ?",
            (FACT_KIND, wanted),
        ).fetchall()
        ids = [int(row[0]) for row in rows]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        self._begin()
        try:
            if self.fts_enabled:
                self._conn.execute(
                    f"DELETE FROM memory_fts WHERE rowid IN ({placeholders})", ids
                )
            if self.fts_trigram:
                self._conn.execute(
                    f"DELETE FROM memory_fts_tri WHERE rowid IN ({placeholders})", ids
                )
            self._conn.execute(
                f"DELETE FROM memory_records WHERE id IN ({placeholders})", ids
            )
            self._commit()
        except Exception:
            self._rollback()
            raise
        return len(ids)

    def delete_all(self) -> int:
        """Очистить базу и оба индекса; возвращает число удалённых записей."""
        count = self._count("memory_records")
        self._begin()
        try:
            self._conn.execute("DELETE FROM memory_records")
            if self.fts_enabled:
                self._conn.execute("DELETE FROM memory_fts")
            if self.fts_trigram:
                self._conn.execute("DELETE FROM memory_fts_tri")
            self._commit()
        except Exception:
            self._rollback()
            raise
        return count

    # ── счётчики и ресурсы ───────────────────────────────────────

    def counts(self) -> dict[str, int]:
        """Счётчики базы и индексов — для проверок и ``prokop doctor``."""
        records = self._count("memory_records")
        superseded = self._count("memory_records", "superseded_by IS NOT NULL")
        facts = self._count("memory_records", "kind = 'fact'")
        return {
            "records": records,
            "active": records - superseded,
            "superseded": superseded,
            "facts": facts,
            "digests": records - facts,
            "fts": self._count("memory_fts") if self.fts_enabled else 0,
            "fts_trigram": self._count("memory_fts_tri") if self.fts_trigram else 0,
            "schema_version": self.schema_version(),
        }

    def _count(self, table: str, where: Optional[str] = None) -> int:
        query = f"SELECT COUNT(*) FROM {table}"
        if where:
            query += f" WHERE {where}"
        return int(self._conn.execute(query).fetchone()[0])

    # ── мета ─────────────────────────────────────────────────────

    def set_meta(self, key: str, value: str) -> None:
        """Записать значение в ``memory_meta`` (перезапись)."""
        self._conn.execute(
            "INSERT INTO memory_meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str) -> Optional[str]:
        """Прочитать значение из ``memory_meta`` (``None`` — нет ключа)."""
        row = self._conn.execute(
            "SELECT value FROM memory_meta WHERE key = ?", (key,)
        ).fetchone()
        return None if row is None else str(row[0])

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> "MemoryStore":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    # ── транзакции ───────────────────────────────────────────────

    def _begin(self) -> None:
        if not self._conn.in_transaction:
            self._conn.execute("BEGIN")

    def _commit(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("COMMIT")

    def _rollback(self) -> None:
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")
