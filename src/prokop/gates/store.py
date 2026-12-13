"""Хранилище гейтов подтверждения поверх ``state.db``.

Гейт создаётся один раз на вызов инструмента: ключ дедупликации —
``sha256(session_id|turn_id|tool_call_id)``. Повторное создание с тем же
ключом возвращает существующий ``id`` (идемпотентность), а ``UNIQUE``
на ``gates.dedupe_key`` закрывает гонку двух процессов.

Ответ — условный переход ``pending → approved|denied|cancelled``: ``UPDATE``
с фильтром по статусу, поэтому второй ответ на тот же гейт не перезаписывает
первый и возвращает ``changed=False``. Значения предмета и причины маскируются
(:func:`prokop.security.redact.mask_text`): гейты попадают в журнал прогона и
``handoff``, секретам там места нет.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import asdict, dataclass
from typing import Any, Optional

from prokop.security.redact import mask_text
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow

#: Допустимые статусы гейта.
STATUSES = ("pending", "approved", "denied", "expired", "cancelled")

#: Статус, из которого возможен ответ.
PENDING = "pending"

#: Предел длины предмета (команда или JSON аргументов).
MAX_SUBJECT = 500


def dedupe_key(session_id: Optional[str], turn_id: Optional[str], tool_call_id: Optional[str]) -> str:
    """Ключ дедупликации гейта: ``sha256(session|turn|call_id)``."""
    material = "|".join(
        "" if part is None else str(part)
        for part in (session_id, turn_id, tool_call_id)
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass
class Gate:
    """Один гейт: предмет, причина, статус и ответ."""

    id: str
    turn_id: Optional[str] = None
    session_id: Optional[str] = None
    tool_name: Optional[str] = None
    tool_call_id: Optional[str] = None
    subject: str = ""
    reason: str = ""
    label: str = ""
    trigger: str = ""
    dedupe_key: str = ""
    status: str = PENDING
    answer: Optional[str] = None
    answered_by: Optional[str] = None
    answered_at: Optional[str] = None
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: sqlite3.Row | dict[str, Any]) -> "Gate":
        data = dict(row)
        return cls(
            id=str(data.get("id", "")),
            turn_id=data.get("turn_id"),
            session_id=data.get("session_id"),
            tool_name=data.get("tool_name"),
            tool_call_id=data.get("tool_call_id"),
            subject=data.get("subject") or "",
            reason=data.get("reason") or "",
            label=data.get("label") or "",
            trigger=data.get("trigger") or "",
            dedupe_key=data.get("dedupe_key") or "",
            status=data.get("status") or PENDING,
            answer=data.get("answer"),
            answered_by=data.get("answered_by"),
            answered_at=data.get("answered_at"),
            created_at=data.get("created_at") or "",
            updated_at=data.get("updated_at") or "",
        )


@dataclass
class GateAnswer:
    """Итог ответа на гейт: запись и признак перехода."""

    gate: Optional[dict[str, Any]] = None
    changed: bool = False

    def __iter__(self):
        """Распаковка ``gate, changed = store.answer(...)``."""
        return iter((self.gate, self.changed))

    def to_dict(self) -> dict[str, Any]:
        return {"changed": self.changed, "gate": dict(self.gate) if self.gate else None}


class GateStore:
    """Чтение и запись гейтов в базе профиля."""

    def __init__(self, store: SessionStore) -> None:
        self.store = store

    # --- чтение ---------------------------------------------------------

    def get(self, gate_id: str) -> Optional[dict[str, Any]]:
        """Гейт по идентификатору (``None`` — нет такого)."""
        row = self.store.connection().execute(
            "SELECT * FROM gates WHERE id = ?", (gate_id,)
        ).fetchone()
        return dict(row) if row else None

    def by_dedupe(self, key: str) -> Optional[dict[str, Any]]:
        """Гейт по ключу дедупликации."""
        row = self.store.connection().execute(
            "SELECT * FROM gates WHERE dedupe_key = ?", (key,)
        ).fetchone()
        return dict(row) if row else None

    def list(self, status: Optional[str] = None, limit: int = 50) -> list[dict[str, Any]]:
        """Последние гейты; ``status`` сужает выборку."""
        query = "SELECT * FROM gates"
        params: list[Any] = []
        if status:
            query += " WHERE status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC, rowid DESC LIMIT ?"
        params.append(max(0, int(limit)))
        return [dict(row) for row in self.store.connection().execute(query, params)]

    def pending_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        """Ожидающие ответа гейты хода (в порядке создания)."""
        rows = self.store.connection().execute(
            "SELECT * FROM gates WHERE turn_id = ? AND status = ? "
            "ORDER BY created_at, rowid",
            (turn_id, PENDING),
        )
        return [dict(row) for row in rows]

    def find(self, turn_id: str, tool_call_id: str) -> Optional[dict[str, Any]]:
        """Гейт конкретного вызова хода (для решения на продолжении).

        Ключ ``session|turn|call_id`` уникален, поэтому строка одна; ``ORDER BY``
        оставлен страховкой от старых данных без ограничения уникальности.
        """
        row = self.store.connection().execute(
            "SELECT * FROM gates WHERE turn_id = ? AND tool_call_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (turn_id, tool_call_id),
        ).fetchone()
        return dict(row) if row else None

    # --- запись ---------------------------------------------------------

    def create(
        self,
        turn_id: Optional[str],
        session_id: Optional[str],
        tool_name: str,
        tool_call_id: Optional[str] = None,
        subject: str = "",
        reason: str = "",
        label: str = "",
        trigger: str = "",
    ) -> str:
        """Создать гейт; повтор с тем же ``dedupe_key`` вернёт его же ``id``.

        Ключ строится из ``session_id|turn_id|tool_call_id``. Без
        ``tool_call_id`` все вызовы одного хода делят один гейт — передавайте
        идентификатор вызова, когда он есть.
        """
        key = dedupe_key(session_id, turn_id, tool_call_id)
        existing = self.by_dedupe(key)
        if existing:
            return str(existing["id"])

        gate_id = uuid.uuid4().hex
        now = utcnow().isoformat()
        try:
            self.store.connection().execute(
                """INSERT INTO gates
                   (id, turn_id, session_id, tool_name, tool_call_id, subject, reason,
                    label, "trigger", dedupe_key, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    gate_id,
                    turn_id,
                    session_id,
                    tool_name,
                    tool_call_id,
                    mask_text(subject)[:MAX_SUBJECT],
                    mask_text(reason),
                    mask_text(label),
                    trigger,
                    key,
                    PENDING,
                    now,
                    now,
                ),
            )
        except sqlite3.IntegrityError:
            # Гонка: тот же ключ успел записать другой процесс — отдаём его id.
            row = self.by_dedupe(key)
            if row is not None:
                return str(row["id"])
            raise
        return gate_id

    def answer(
        self,
        gate_id: str,
        approved: bool,
        by: str = "",
        note: str = "",
    ) -> GateAnswer:
        """Ответить на гейт: переход только из ``pending``."""
        status = "approved" if approved else "denied"
        answer = note or ("одобрено" if approved else "отклонено")
        changed = self._transition(
            gate_id,
            status,
            answer=answer,
            answered_by=by,
        )
        return GateAnswer(gate=self.get(gate_id), changed=changed)

    def cancel(self, gate_id: str, by: str = "", note: str = "") -> GateAnswer:
        """Отменить ожидающий гейт (ход отменён, ответа не будет)."""
        changed = self._transition(
            gate_id,
            "cancelled",
            answer=note or "отменено",
            answered_by=by,
        )
        return GateAnswer(gate=self.get(gate_id), changed=changed)

    def _transition(
        self,
        gate_id: str,
        status: str,
        *,
        answer: str = "",
        answered_by: str = "",
    ) -> bool:
        """Условный переход ``pending → status``; ``True`` — переход состоялся."""
        if status not in STATUSES:
            raise ValueError(f"неизвестный статус гейта: {status}")
        now = utcnow().isoformat()
        cur = self.store.connection().execute(
            """UPDATE gates
                  SET status = ?, answer = ?, answered_by = ?, answered_at = ?, updated_at = ?
                WHERE id = ? AND status = ?""",
            (status, mask_text(answer), answered_by, now, now, gate_id, PENDING),
        )
        return cur.rowcount == 1


__all__ = [
    "MAX_SUBJECT",
    "PENDING",
    "STATUSES",
    "Gate",
    "GateAnswer",
    "GateStore",
    "dedupe_key",
]
