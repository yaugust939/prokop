"""Надгробия забытого: что нельзя возвращать в индекс сообщений.

``memory forget`` вычищает совпадения из полнотекстовых индексов ``state.db``,
но индексы производные: любая перестройка из таблицы ``messages`` вернула бы
забытое в поиск. Надгробие фиксирует сам факт забывания — терм, его основы и
границу ``message_cutoff`` (наибольший ``messages.id`` на момент забывания).

Правило простое: надгробие подавляет только сообщения, **существовавшие** на
момент забывания. Сообщение, пришедшее позже, индексируется как обычно —
иначе запрет на слово работал бы вечно. Текст сообщений не меняется
(стирание по корпусу — отдельный уровень W2); надгробия живут только в индексе.

Раскладка::

    forgotten_terms(term_hash TEXT PRIMARY KEY, term TEXT, stems TEXT,
                    message_cutoff INTEGER NOT NULL, created_at, updated_at)

``term_hash`` — ``sha256(fold(term))``; для «всё забыто» — литерал
:data:`ALL_TERMS`. Первичный ключ по хешу не даёт плодить строки при повторном
забывании одного терма. Таблица аддитивная: ``PRAGMA user_version`` ``state.db``
не меняется.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from prokop.timeutil import utcnow

#: Хеш-маркер полного забывания (``memory forget --all``).
ALL_TERMS = "all"

#: Разделитель основ в колонке ``stems``.
STEM_SEPARATOR = "\n"

#: DDL надгробий: только создание таблицы, без индексов и миграций.
TOMBSTONES_DDL = """
CREATE TABLE IF NOT EXISTS forgotten_terms (
    term_hash TEXT PRIMARY KEY,
    term TEXT,
    stems TEXT,
    message_cutoff INTEGER NOT NULL,
    created_at TEXT,
    updated_at TEXT
);
"""

#: Нормализаторы памяти: ``fold``, ``lexeme``, ``tokens_of``.
Normalizers = tuple[
    Callable[[object], str], Callable[[str], str], Callable[..., list[str]]
]

_NORMALIZERS: Optional[Normalizers] = None


def _normalizers() -> Normalizers:
    """Нормализаторы ``prokop.memory.store`` — импорт отложен.

    Импорт на уровне модуля дал бы цикл: ``store.search`` → ``memory.store`` →
    ``memory`` (``__init__``) → ``memory.resolver`` → ``store.search``. Пакет
    памяти импортируется первым не всегда, поэтому функции берутся при вызове.
    """
    global _NORMALIZERS
    if _NORMALIZERS is None:
        from prokop.memory.store import fold, lexeme, tokens_of

        _NORMALIZERS = (fold, lexeme, tokens_of)
    return _NORMALIZERS


@dataclass(frozen=True)
class Tombstone:
    """Одно надгробие: терм, его основы и граница сообщений."""

    term_hash: str
    term: str
    stems: tuple[str, ...]
    message_cutoff: int

    @property
    def is_all(self) -> bool:
        """Полное забывание: подавляются все сообщения до границы."""
        return self.term_hash == ALL_TERMS

    def matches(self, content: str) -> bool:
        """Есть ли в тексте основа забытого терма."""
        if self.is_all:
            return True
        if not self.stems:
            return False
        _, lexeme, tokens_of = _normalizers()
        known = set(self.stems)
        return any(lexeme(token) in known for token in tokens_of(content))


def _term_hash(term: str) -> str:
    """Хеш нормализованного терма — первичный ключ надгробия."""
    fold, _, _ = _normalizers()
    return hashlib.sha256(fold(term).encode("utf-8")).hexdigest()


def _stems_of(term: str) -> tuple[str, ...]:
    """Основы терма без повторов и в исходном порядке."""
    _, lexeme, tokens_of = _normalizers()
    return tuple(dict.fromkeys(lexeme(token) for token in tokens_of(term)))


def ensure_table(conn: sqlite3.Connection) -> None:
    """Создать таблицу надгробий, если её нет.

    Один ``execute``, а не ``executescript``: вызов приходит и из транзакции
    ``add_message``, а ``executescript`` неявно коммитит её.
    """
    conn.execute(TOMBSTONES_DDL)


def record_term(conn: sqlite3.Connection, term: str, cutoff: int) -> Optional[Tombstone]:
    """Записать (или усилить) надгробие терма.

    Повторное забывание того же терма не плодит строк: ``message_cutoff``
    поднимается до максимума из прежнего и нового значения. Пустой терм —
    не ошибка, но и не надгробие: возвращается ``None``.
    """
    fold, _, _ = _normalizers()
    normalized = fold(term).strip()
    if not normalized:
        return None
    stems = _stems_of(term)
    cutoff = int(cutoff or 0)
    ensure_table(conn)
    now = utcnow().isoformat()
    conn.execute(
        """INSERT INTO forgotten_terms
               (term_hash, term, stems, message_cutoff, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?)
           ON CONFLICT(term_hash) DO UPDATE SET
               term = excluded.term,
               stems = excluded.stems,
               message_cutoff = MAX(message_cutoff, excluded.message_cutoff),
               updated_at = excluded.updated_at""",
        (_term_hash(term), normalized, STEM_SEPARATOR.join(stems), cutoff, now, now),
    )
    return load_term(conn, term)


def record_all(conn: sqlite3.Connection, cutoff: int) -> Tombstone:
    """Полное забывание: подавить все сообщения до ``cutoff`` включительно."""
    cutoff = int(cutoff or 0)
    ensure_table(conn)
    now = utcnow().isoformat()
    conn.execute(
        """INSERT INTO forgotten_terms
               (term_hash, term, stems, message_cutoff, created_at, updated_at)
           VALUES (?, '', '', ?, ?, ?)
           ON CONFLICT(term_hash) DO UPDATE SET
               message_cutoff = MAX(message_cutoff, excluded.message_cutoff),
               updated_at = excluded.updated_at""",
        (ALL_TERMS, cutoff, now, now),
    )
    row = conn.execute(
        "SELECT message_cutoff FROM forgotten_terms WHERE term_hash = ?", (ALL_TERMS,)
    ).fetchone()
    stored = int(row[0]) if row is not None else cutoff
    return Tombstone(term_hash=ALL_TERMS, term="", stems=(), message_cutoff=stored)


def load(conn: sqlite3.Connection) -> list[Tombstone]:
    """Прочитать все надгробия. Нет таблицы — пустой список."""
    try:
        rows = conn.execute(
            """SELECT term_hash, term, stems, message_cutoff
               FROM forgotten_terms ORDER BY message_cutoff"""
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        Tombstone(
            term_hash=str(row[0]),
            term=str(row[1] or ""),
            stems=tuple(s for s in str(row[2] or "").split(STEM_SEPARATOR) if s),
            message_cutoff=int(row[3] or 0),
        )
        for row in rows
    ]


def load_term(conn: sqlite3.Connection, term: str) -> Optional[Tombstone]:
    """Прочитать надгробие конкретного терма (``None`` — не забыт)."""
    try:
        row = conn.execute(
            """SELECT term_hash, term, stems, message_cutoff
               FROM forgotten_terms WHERE term_hash = ?""",
            (_term_hash(term),),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return Tombstone(
        term_hash=str(row[0]),
        term=str(row[1] or ""),
        stems=tuple(s for s in str(row[2] or "").split(STEM_SEPARATOR) if s),
        message_cutoff=int(row[3] or 0),
    )


def suppresses(
    message_id: Optional[int],
    content: Optional[str],
    tombstones: Iterable[Tombstone],
) -> bool:
    """Подавлено ли сообщение надгробиями.

    Надгробие действует только на сообщения, существовавшие на момент
    забывания (``message_id <= message_cutoff``). Без ``message_id`` граница
    считается пройденной: лучше не проиндексировать, чем воскресить забытое.
    """
    text = content or ""
    for tombstone in tombstones:
        if message_id is not None and int(message_id) > tombstone.message_cutoff:
            continue
        if tombstone.matches(text):
            return True
    return False
