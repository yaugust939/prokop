"""SQLite-хранилище квот: журнал списаний, окна, резервы и бонусы.

Схема повторяет ``04_КВОТЫ.md`` §5: ``quota_events`` — журнал (он же источник
скользящего часа; хранит признак плана для бюджета кампании),
``quota_windows`` — агрегаты календарных окон, ``quota_requests`` — резервы
в полёте и план запроса, ``quota_grants`` — бонусы.

Журнал и агрегаты пишутся в одной транзакции: откат события (ошибка сервиса)
уменьшает окна на ту же величину. Соединение одно на процесс, доступ
сериализован блокировкой, поэтому проверка «увидеть резерв соседа» и списание
не разъезжаются между потоками.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from prokop.logging_setup import get_logger
from prokop_access.quota.policy import (
    CALENDAR_WINDOWS,
    DEFAULT_TIMEZONE,
    calendar_start,
)
from prokop.timeutil import utcnow

log = get_logger("quota.store")

#: Имя файла базы квот в домашнем каталоге профиля.
DB_FILENAME = "quota.db"

#: Окна, которые ведутся агрегатами (час считается по журналу).
WINDOW_TABLE = CALENDAR_WINDOWS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS quota_events (
    id INTEGER PRIMARY KEY,
    user_key TEXT NOT NULL,
    resource TEXT NOT NULL,
    amount REAL NOT NULL DEFAULT 0,
    ts TEXT NOT NULL,
    request_id TEXT,
    reversed INTEGER NOT NULL DEFAULT 0,
    plan TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS ix_qe_user_ts ON quota_events(user_key, ts);
CREATE INDEX IF NOT EXISTS ix_qe_request ON quota_events(request_id);

CREATE TABLE IF NOT EXISTS quota_windows (
    user_key TEXT NOT NULL,
    resource TEXT NOT NULL,
    window TEXT NOT NULL,
    window_start TEXT NOT NULL,
    used REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (user_key, resource, window, window_start)
);

CREATE TABLE IF NOT EXISTS quota_requests (
    request_id TEXT PRIMARY KEY,
    user_key TEXT NOT NULL,
    msg_reserved INTEGER NOT NULL DEFAULT 0,
    cost_reserved REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'open',
    plan TEXT NOT NULL DEFAULT '',
    release_kind TEXT NOT NULL DEFAULT '',
    stale_after REAL,
    touched_at TEXT
);

CREATE TABLE IF NOT EXISTS quota_grants (
    id INTEGER PRIMARY KEY,
    user_key TEXT NOT NULL,
    resource TEXT NOT NULL,
    amount REAL NOT NULL,
    expires_at TEXT,
    reason TEXT,
    created_by TEXT
);

CREATE INDEX IF NOT EXISTS ix_qg_user ON quota_grants(user_key, resource);
"""

#: Колонки, добавленные после первой версии схемы: (таблица, колонка, тип).
#: Досоздаются на существующих базах до создания индексов по ним.
_ADDED_COLUMNS = (
    ("quota_events", "plan", "TEXT NOT NULL DEFAULT ''"),
    ("quota_requests", "plan", "TEXT NOT NULL DEFAULT ''"),
    ("quota_requests", "release_kind", "TEXT NOT NULL DEFAULT ''"),
    ("quota_requests", "stale_after", "REAL"),
    ("quota_requests", "touched_at", "TEXT"),
)

#: Индексы по добавленным колонкам: создаются после миграции.
_POST_MIGRATION_INDEXES = """
CREATE INDEX IF NOT EXISTS ix_qe_plan_ts ON quota_events(plan, ts);
CREATE INDEX IF NOT EXISTS ix_qr_state_created ON quota_requests(state, created_at);
"""


def to_iso(value: Optional[datetime]) -> str:
    """Нормализовать момент к ISO-8601 UTC (единый формат для сравнения)."""
    moment = value or utcnow()
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class QuotaStore:
    """Хранилище квот профиля (``<home>/quota.db``)."""

    def __init__(
        self,
        home: Path,
        *,
        db_name: str = DB_FILENAME,
        tz_name: str = DEFAULT_TIMEZONE,
    ) -> None:
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / db_name
        self.tz_name = tz_name
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._migrate_columns()
        self._conn.executescript(_POST_MIGRATION_INDEXES)

    def _migrate_columns(self) -> None:
        """Досоздать колонки, появившиеся после первой версии схемы."""
        for table, column, decl in _ADDED_COLUMNS:
            existing = {
                row["name"]
                for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in existing:
                self._conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN {column} {decl}"
                )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- транзакции -----------------------------------------------------

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Атомарная секция (``BEGIN IMMEDIATE``) с защитой от вложенности."""
        with self._lock:
            if self._tx_depth:
                # Вложенный вызов уже внутри транзакции — просто выполняем.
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

    # --- журнал ---------------------------------------------------------

    def record_event(
        self,
        user_key: str,
        resource: str,
        amount: float,
        *,
        ts: Optional[datetime] = None,
        request_id: Optional[str] = None,
        plan: str = "",
    ) -> int:
        """Записать списание и увеличить агрегаты календарных окон: атомарно.

        ``plan`` — признак плана (``free``, ``pro_beta``, ``pro``): по нему
        :meth:`campaign_spend` считает бюджет кампании, не смешивая его с
        расходами на других планах. Событие и сдвиг окон пишутся в одной
        транзакции, чтобы сбой посередине не оставил «событие без окна».
        """
        moment = ts or utcnow()
        with self.transaction():
            return self._record_locked(
                user_key, resource, float(amount), moment, request_id, plan
            )

    def _record_locked(
        self,
        user_key: str,
        resource: str,
        amount: float,
        moment: datetime,
        request_id: Optional[str],
        plan: str = "",
    ) -> int:
        iso = to_iso(moment)
        cursor = self._conn.execute(
            """INSERT INTO quota_events
               (user_key, resource, amount, ts, request_id, reversed, plan)
               VALUES (?, ?, ?, ?, ?, 0, ?)""",
            (user_key, resource, amount, iso, request_id, plan or ""),
        )
        self._bump_windows(user_key, resource, amount, moment, sign=1)
        return int(cursor.lastrowid)

    def reverse_request(self, request_id: str) -> int:
        """Пометить все списания запроса возвращёнными и уменьшить окна."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, user_key, resource, amount, ts FROM quota_events "
                "WHERE request_id = ? AND reversed = 0",
                (request_id,),
            ).fetchall()
            for row in rows:
                self._conn.execute(
                    "UPDATE quota_events SET reversed = 1 WHERE id = ?", (row["id"],)
                )
                self._bump_windows(
                    row["user_key"],
                    row["resource"],
                    float(row["amount"]),
                    _parse_iso(row["ts"]),
                    sign=-1,
                )
            return len(rows)

    def adjust_cost(
        self,
        request_id: str,
        actual: float,
        *,
        now: Optional[datetime] = None,
    ) -> None:
        """Скорректировать резерв ``cost`` запроса по факту.

        Если резерва не было (оценка 0 или резерв уже возвращён реапером),
        событие ``cost`` создаётся по факту — с планом запроса, чтобы бюджет
        кампании видел настоящий расход. Время события берётся из ``now``:
        на границе месяца окно должно считаться по переданному моменту, а не
        по часам процесса.
        """
        moment = now or utcnow()
        with self.transaction():
            row = self._conn.execute(
                "SELECT id, user_key, amount, ts FROM quota_events "
                "WHERE request_id = ? AND resource = 'cost' AND reversed = 0 "
                "ORDER BY id LIMIT 1",
                (request_id,),
            ).fetchone()
            if row is None:
                if actual > 0:
                    request = self.get_request(request_id) or {}
                    self._record_locked(
                        str(request.get("user_key") or self._request_user(request_id)),
                        "cost",
                        actual,
                        moment,
                        request_id,
                        str(request.get("plan") or ""),
                    )
                return
            delta = float(actual) - float(row["amount"])
            if abs(delta) < 1e-12:
                return
            self._conn.execute(
                "UPDATE quota_events SET amount = ? WHERE id = ?", (float(actual), row["id"])
            )
            self._bump_windows(
                row["user_key"],
                "cost",
                delta,
                _parse_iso(row["ts"]),
                sign=1,
            )

    def _bump_windows(
        self,
        user_key: str,
        resource: str,
        amount: float,
        moment: datetime,
        *,
        sign: int,
    ) -> None:
        if amount == 0:
            return
        for window in WINDOW_TABLE:
            start = to_iso(calendar_start(window, moment, self.tz_name))
            delta = amount * sign
            self._conn.execute(
                """INSERT INTO quota_windows
                   (user_key, resource, window, window_start, used)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(user_key, resource, window, window_start)
                   DO UPDATE SET used = MAX(0, used + excluded.used)""",
                (user_key, resource, window, start, delta),
            )

    # --- чтение использования -------------------------------------------

    def hour_usage(
        self, user_key: str, resource: str, *, now: Optional[datetime] = None
    ) -> float:
        """Сумма событий ресурса за последние 3 600 секунд."""
        moment = now or utcnow()
        cutoff = to_iso(moment - _ONE_HOUR)
        with self._lock:
            row = self._conn.execute(
                """SELECT COALESCE(SUM(amount), 0) AS used FROM quota_events
                   WHERE user_key = ? AND resource = ? AND reversed = 0 AND ts > ?""",
                (user_key, resource, cutoff),
            ).fetchone()
        return float(row["used"] or 0)

    def hour_oldest_ts(
        self, user_key: str, resource: str, *, now: Optional[datetime] = None
    ) -> Optional[datetime]:
        """Время самого старого события в скользящем часе (для сброса)."""
        moment = now or utcnow()
        cutoff = to_iso(moment - _ONE_HOUR)
        with self._lock:
            row = self._conn.execute(
                """SELECT MIN(ts) AS oldest FROM quota_events
                   WHERE user_key = ? AND resource = ? AND reversed = 0 AND ts > ?""",
                (user_key, resource, cutoff),
            ).fetchone()
        if row is None or row["oldest"] is None:
            return None
        return _parse_iso(row["oldest"])

    def window_usage(
        self,
        user_key: str,
        resource: str,
        window: str,
        window_start: datetime,
    ) -> float:
        """Использовано в календарном окне (по агрегату)."""
        with self._lock:
            row = self._conn.execute(
                """SELECT used FROM quota_windows
                   WHERE user_key = ? AND resource = ? AND window = ? AND window_start = ?""",
                (user_key, resource, window, to_iso(window_start)),
            ).fetchone()
        return float(row["used"] or 0) if row else 0.0

    def list_events(
        self, user_key: Optional[str] = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Последние события журнала (для отчётов и тестов)."""
        query = "SELECT * FROM quota_events"
        params: list[Any] = []
        if user_key is not None:
            query += " WHERE user_key = ?"
            params.append(user_key)
        query += " ORDER BY id DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    # --- резервы в полёте -----------------------------------------------

    def create_request(
        self,
        request_id: str,
        user_key: str,
        *,
        msg_reserved: int = 1,
        cost_reserved: float = 0.0,
        created_at: Optional[datetime] = None,
        plan: str = "",
        stale_after: Optional[float] = None,
        touched_at: Optional[datetime] = None,
    ) -> None:
        """Создать открытый резерв.

        ``stale_after`` — порог реапа именно для этого запроса (секунды):
        тяжёлый разбор живёт дольше обычного хода. ``None`` — порог общий.
        ``touched_at`` — момент последнего подтверждения жизни (heartbeat).
        """
        with self._lock:
            self._conn.execute(
                """INSERT INTO quota_requests
                   (request_id, user_key, msg_reserved, cost_reserved,
                    created_at, state, plan, stale_after, touched_at)
                   VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?)""",
                (
                    request_id,
                    user_key,
                    int(msg_reserved),
                    float(cost_reserved),
                    to_iso(created_at),
                    plan or "",
                    None if stale_after is None else float(stale_after),
                    to_iso(touched_at) if touched_at is not None else None,
                ),
            )

    def get_request(self, request_id: str) -> Optional[dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM quota_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
        return dict(row) if row else None

    def request_state(self, request_id: str) -> Optional[str]:
        row = self.get_request(request_id)
        return str(row["state"]) if row else None

    def set_request_state(
        self,
        request_id: str,
        state: str,
        *,
        kind: Optional[str] = None,
    ) -> None:
        """Сменить состояние резерва.

        ``kind`` различает возврат по ошибке хода (``release``) и возврат
        реапером (``reap``): после реапа факт ``cost`` ещё можно записать, а
        после явного возврата — нельзя.
        """
        with self._lock:
            if kind is None:
                self._conn.execute(
                    "UPDATE quota_requests SET state = ? WHERE request_id = ?",
                    (state, request_id),
                )
                return
            self._conn.execute(
                "UPDATE quota_requests SET state = ?, release_kind = ? "
                "WHERE request_id = ?",
                (state, str(kind), request_id),
            )

    def touch_request(
        self, request_id: str, *, now: Optional[datetime] = None
    ) -> bool:
        """Продлить жизнь открытого резерва (heartbeat); True — если открыт."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE quota_requests SET touched_at = ? "
                "WHERE request_id = ? AND state = 'open'",
                (to_iso(now), request_id),
            )
            return cursor.rowcount == 1

    def _request_user(self, request_id: str) -> str:
        row = self.get_request(request_id)
        return str(row["user_key"]) if row else ""

    def open_requests(self, user_key: Optional[str] = None) -> list[dict[str, Any]]:
        """Открытые резервы (все пользователи, если ``user_key`` не задан)."""
        with self._lock:
            if user_key is None:
                rows = self._conn.execute(
                    "SELECT * FROM quota_requests WHERE state = 'open' "
                    "ORDER BY created_at"
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM quota_requests WHERE user_key = ? AND state = 'open'",
                    (user_key,),
                ).fetchall()
        return [dict(row) for row in rows]

    # --- бонусы ----------------------------------------------------------

    def add_grant(
        self,
        user_key: str,
        resource: str,
        amount: float,
        *,
        expires_at: Optional[datetime] = None,
        reason: str = "",
        created_by: str = "",
    ) -> int:
        with self._lock:
            cursor = self._conn.execute(
                """INSERT INTO quota_grants
                   (user_key, resource, amount, expires_at, reason, created_by)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    user_key,
                    resource,
                    float(amount),
                    to_iso(expires_at) if expires_at is not None else None,
                    reason,
                    created_by,
                ),
            )
            return int(cursor.lastrowid)

    def active_grants(
        self,
        user_key: str,
        resource: str,
        *,
        now: Optional[datetime] = None,
    ) -> float:
        """Сумма действующих бонусов ресурса."""
        moment = to_iso(now)
        with self._lock:
            row = self._conn.execute(
                """SELECT COALESCE(SUM(amount), 0) AS total FROM quota_grants
                   WHERE user_key = ? AND resource = ?
                     AND (expires_at IS NULL OR expires_at > ?)""",
                (user_key, resource, moment),
            ).fetchone()
        return float(row["total"] or 0)

    def list_grants(self, user_key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM quota_grants WHERE user_key = ? ORDER BY id", (user_key,)
            ).fetchall()
        return [dict(row) for row in rows]

    # --- деньги кампании -------------------------------------------------

    def campaign_spend(
        self,
        since: Optional[datetime] = None,
        *,
        plan: Optional[str] = None,
    ) -> float:
        """Сумма ``cost`` за период кампании (без возвратов).

        ``plan`` ограничивает сумму одним планом: бюджет кампании — это
        расходы ``pro_beta``, а не всех планов вместе. Без ``plan`` сумма
        считается по всему журналу (для диагностики).
        """
        query = (
            "SELECT COALESCE(SUM(amount), 0) AS total FROM quota_events "
            "WHERE resource = 'cost' AND reversed = 0"
        )
        params: list[Any] = []
        if plan is not None:
            query += " AND plan = ?"
            params.append(str(plan))
        if since is not None:
            query += " AND ts >= ?"
            params.append(to_iso(since))
        with self._lock:
            row = self._conn.execute(query, params).fetchone()
        return float(row["total"] or 0)


_ONE_HOUR = timedelta(hours=1)
