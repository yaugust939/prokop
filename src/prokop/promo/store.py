"""SQLite-хранилище промокодов и активаций.

Две таблицы из ``03_ПРОМОКОДЫ.md`` §5: ``promo_codes`` (партия, канал, срок
активации, отзыв) и ``promo_redemptions`` (кто и когда активировал, до какой
даты, отзыв). Активация выполняется в транзакции: проверка «код свободен» и
запись активации не разъезжаются между двумя одновременными попытками.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.timeutil import utcnow

#: Имя файла базы промокодов в домашнем каталоге профиля.
DB_FILENAME = "promo.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS promo_codes (
    code TEXT PRIMARY KEY,
    batch TEXT,
    source TEXT,
    plan TEXT,
    days INTEGER,
    max_uses INTEGER DEFAULT 1,
    used INTEGER DEFAULT 0,
    activate_until TEXT,
    revoked INTEGER DEFAULT 0,
    created_at TEXT,
    created_by TEXT
);

CREATE TABLE IF NOT EXISTS promo_redemptions (
    id INTEGER PRIMARY KEY,
    code TEXT NOT NULL,
    user_key TEXT NOT NULL,
    platform TEXT,
    redeemed_at TEXT,
    pro_until TEXT,
    revoked_at TEXT,
    revoke_reason TEXT
);

CREATE INDEX IF NOT EXISTS ix_pr_user ON promo_redemptions(user_key);
CREATE INDEX IF NOT EXISTS ix_pr_code ON promo_redemptions(code);
"""


def to_iso(value: Optional[datetime]) -> Optional[str]:
    """Нормализовать момент к ISO-8601 UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


class PromoStore:
    """Хранилище кодов и активаций профиля (``<home>/promo.db``)."""

    def __init__(self, home: Path, *, db_name: str = DB_FILENAME) -> None:
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / db_name
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Атомарная секция с защитой от вложенности."""
        with self._lock:
            if self._tx_depth:
                self._tx_depth += 1
                try:
                    yield
                finally:
                    self._tx_depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield
            except BaseException:
                self._tx_depth = 0
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._tx_depth = 0
                self._conn.execute("COMMIT")

    # --- коды -------------------------------------------------------------

    def add_code(
        self,
        code: str,
        *,
        batch: str,
        source: str,
        plan: str,
        days: int,
        max_uses: int,
        activate_until: datetime,
        created_at: Optional[datetime] = None,
        created_by: str = "",
    ) -> bool:
        """Добавить код; ``False``, если такой уже есть."""
        with self._lock:
            try:
                self._conn.execute(
                    """INSERT INTO promo_codes
                       (code, batch, source, plan, days, max_uses, used,
                        activate_until, revoked, created_at, created_by)
                       VALUES (?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?)""",
                    (
                        code,
                        batch,
                        source,
                        plan,
                        int(days),
                        int(max_uses),
                        to_iso(activate_until),
                        to_iso(created_at or utcnow()),
                        created_by,
                    ),
                )
            except sqlite3.IntegrityError:
                return False
            return True

    def get_code(self, code: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM promo_codes WHERE code = ?", (code,)
            ).fetchone()
        return dict(row) if row else None

    def mark_used(self, code: str) -> bool:
        """Увеличить счётчик активаций, если лимит не исчерпан."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE promo_codes SET used = used + 1 "
                "WHERE code = ? AND revoked = 0 AND used < max_uses",
                (code,),
            )
            return cursor.rowcount > 0

    def revoke_code(self, code: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE promo_codes SET revoked = 1 WHERE code = ? AND revoked = 0",
                (code,),
            )
            return cursor.rowcount > 0

    def revoke_batch(
        self, batch: str, *, reason: str = "", at: Optional[datetime] = None
    ) -> dict[str, int]:
        """Отозвать партию: коды и уже выданные активации."""
        moment = to_iso(at or utcnow())
        with self.transaction():
            codes = self._conn.execute(
                "SELECT code FROM promo_codes WHERE batch = ? AND revoked = 0", (batch,)
            ).fetchall()
            names = [row["code"] for row in codes]
            if not names:
                return {"codes": 0, "redemptions": 0}
            placeholders = ",".join("?" for _ in names)
            self._conn.execute(
                f"UPDATE promo_codes SET revoked = 1 WHERE code IN ({placeholders})",
                names,
            )
            cursor = self._conn.execute(
                f"""UPDATE promo_redemptions SET revoked_at = ?, revoke_reason = ?
                    WHERE code IN ({placeholders}) AND revoked_at IS NULL""",
                [moment, reason, *names],
            )
            return {"codes": len(names), "redemptions": cursor.rowcount}

    def list_codes(self, *, batch: Optional[str] = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM promo_codes"
        params: list[Any] = []
        if batch is not None:
            query += " WHERE batch = ?"
            params.append(batch)
        query += " ORDER BY code"
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def batch_report(self) -> list[dict[str, Any]]:
        """Отчёт по партиям: сколько выдано, активировано, отозвано."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT
                       COALESCE(batch, '') AS batch,
                       COALESCE(source, '') AS source,
                       COUNT(*) AS issued,
                       SUM(used) AS used,
                       SUM(CASE WHEN revoked = 1 THEN 1 ELSE 0 END) AS revoked
                   FROM promo_codes
                   GROUP BY batch, source
                   ORDER BY batch"""
            ).fetchall()
        return [dict(row) for row in rows]

    # --- активации --------------------------------------------------------

    def add_redemption(
        self,
        code: str,
        user_key: str,
        platform: str,
        *,
        redeemed_at: datetime,
        pro_until: datetime,
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """INSERT INTO promo_redemptions
                   (code, user_key, platform, redeemed_at, pro_until)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    code,
                    user_key,
                    platform,
                    to_iso(redeemed_at),
                    to_iso(pro_until),
                ),
            )
            return int(cursor.lastrowid)

    def latest_redemption(self, user_key: str) -> Optional[dict[str, Any]]:
        """Последняя неотозванная активация пользователя (с данными кода)."""
        with self._lock:
            row = self._conn.execute(
                """SELECT r.*, c.source AS source, c.batch AS batch,
                          c.plan AS code_plan
                   FROM promo_redemptions r
                   JOIN promo_codes c ON c.code = r.code
                   WHERE r.user_key = ? AND r.revoked_at IS NULL
                   ORDER BY r.id DESC LIMIT 1""",
                (user_key,),
            ).fetchone()
        return dict(row) if row else None

    def has_redemption(self, user_key: str) -> bool:
        """Была ли у пользователя хоть одна активация (включая отозванные)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM promo_redemptions WHERE user_key = ? LIMIT 1",
                (user_key,),
            ).fetchone()
        return row is not None

    def redemptions(
        self, *, active_only: bool = True
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM promo_redemptions"
        if active_only:
            query += " WHERE revoked_at IS NULL"
        query += " ORDER BY id"
        with self._lock:
            rows = self._conn.execute(query).fetchall()
        return [dict(row) for row in rows]

    def due_for_expiry(self, now: datetime) -> list[dict[str, Any]]:
        """Активации, у которых ``pro_until`` уже прошёл."""
        with self._lock:
            rows = self._conn.execute(
                """SELECT * FROM promo_redemptions
                   WHERE revoked_at IS NULL AND pro_until <= ?
                   ORDER BY pro_until""",
                (to_iso(now),),
            ).fetchall()
        return [dict(row) for row in rows]
