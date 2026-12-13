"""Журнал прогона: JSONL ``runs/<run_id>.jsonl`` и его курсор в ``state.db``.

Прогон — это запись в таблице ``runs`` плюс файл журнала рядом с базой.
Событие пишется одной строкой JSON: ``seq`` (счётчик в рамках прогона),
``ts`` и поля события. Значения маскируются **на записи**
(:func:`prokop.security.redact.mask_payload`), поэтому секреты не попадают
ни в файл, ни в последующие экспорты.

Чтение инкрементальное: ``read_since(run_id, offset)`` отдаёт события от
байтового смещения и новый offset. Неполная хвостовая строка (процесс
оборвался посреди записи) не съедается — offset остаётся до неё, и после
дописывания строка будет прочитана целиком.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any, Optional

from prokop.paths import RUNS_DIR
from prokop.security.redact import mask_payload
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow

#: Допустимые статусы прогона.
STATUSES = ("running", "paused", "completed", "failed", "cancelled")


class RunError(Exception):
    """Ошибка журнала прогона (нет прогона, неверный статус)."""


def log_path_for(home: Path | str, run_id: str) -> Path:
    """Путь журнала прогона в домашнем каталоге профиля."""
    return Path(home) / RUNS_DIR / f"{run_id}.jsonl"


class RunStore:
    """Запись и чтение журналов прогонов."""

    def __init__(self, home: Path | str, store: SessionStore) -> None:
        self.home = Path(home)
        self.store = store

    # --- прогон ---------------------------------------------------------

    def start(self, turn_id: Optional[str], session_id: Optional[str]) -> str:
        """Открыть прогон хода; возвращает ``run_id``."""
        run_id = uuid.uuid4().hex
        now = utcnow().isoformat()
        path = log_path_for(self.home, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        self.store.connection().execute(
            """INSERT INTO runs
               (id, turn_id, session_id, log_path, cursor, events, status,
                created_at, updated_at)
               VALUES (?, ?, ?, ?, 0, 0, 'running', ?, ?)""",
            (run_id, turn_id, session_id, str(path), now, now),
        )
        return run_id

    def get(self, run_id: str) -> Optional[dict[str, Any]]:
        """Запись прогона (``None`` — нет такого)."""
        row = self.store.connection().execute(
            "SELECT * FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        return dict(row) if row else None

    def list(self, status: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        """Последние прогоны; ``status`` сужает выборку."""
        query = "SELECT * FROM runs"
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        return [dict(row) for row in self.store.connection().execute(query, params)]

    def finish(self, run_id: str, status: str = "completed") -> bool:
        """Закрыть прогон; ``False`` — прогона нет или статус недопустим."""
        if status not in STATUSES:
            raise RunError(f"неизвестный статус прогона: {status}")
        cur = self.store.connection().execute(
            "UPDATE runs SET status = ?, updated_at = ? WHERE id = ?",
            (status, utcnow().isoformat(), run_id),
        )
        return cur.rowcount == 1

    def log_path(self, run_id: str) -> Path:
        """Путь журнала прогона (по записи в базе, иначе — вычисленный)."""
        row = self.get(run_id)
        if row and row.get("log_path"):
            return Path(str(row["log_path"]))
        return log_path_for(self.home, run_id)

    # --- события --------------------------------------------------------

    def append(self, run_id: str, type: str, **fields: Any) -> int:
        """Дописать событие; возвращает ``seq``.

        Счётчик и файл меняются в одной транзакции ``BEGIN IMMEDIATE``:
        два писателя не получат одинаковый ``seq``.
        """
        row = self.get(run_id)
        if row is None:
            raise RunError(f"прогон не найден: {run_id}")
        path = Path(str(row["log_path"])) if row.get("log_path") else log_path_for(self.home, run_id)
        path.parent.mkdir(parents=True, exist_ok=True)

        with self.store.transaction() as conn:
            current = conn.execute(
                "SELECT events FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            seq = int(current["events"] if current else row.get("events", 0)) + 1
            event = {
                "seq": seq,
                "ts": utcnow().isoformat(),
                "type": type,
                **mask_payload(fields),
            }
            line = json.dumps(event, ensure_ascii=False, sort_keys=True)
            with open(path, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(line + "\n")
            conn.execute(
                "UPDATE runs SET events = ?, updated_at = ? WHERE id = ?",
                (seq, utcnow().isoformat(), run_id),
            )
        return seq

    def read_since(self, run_id: str, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        """События от байтового ``offset``; неполная хвостовая строка не съедается."""
        offset = max(0, int(offset))
        path = self.log_path(run_id)
        try:
            with open(path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except FileNotFoundError:
            return [], offset
        if not chunk:
            return [], offset

        cut = chunk.rfind(b"\n")
        if cut < 0:
            # Ни одной завершённой строки: offset остаётся до начала хвоста.
            return [], offset

        complete = chunk[: cut + 1]
        events: list[dict[str, Any]] = []
        for line in complete.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                events.append(data)
        return events, offset + len(complete)

    def set_cursor(self, run_id: str, offset: int) -> bool:
        """Поставить курсор чтения; ``False`` — прогона нет."""
        cur = self.store.connection().execute(
            "UPDATE runs SET cursor = ?, updated_at = ? WHERE id = ?",
            (max(0, int(offset)), utcnow().isoformat(), run_id),
        )
        return cur.rowcount == 1


__all__ = [
    "RUNS_DIR",
    "STATUSES",
    "RunError",
    "RunStore",
    "log_path_for",
]
