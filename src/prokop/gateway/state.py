"""Состояние гейтвея профиля: курсоры опроса, события, сессии, статистика.

Состояние лежит в ``<дом профиля>/gateway/state.json`` и переживает рестарт
процесса: по курсорам опрос продолжается с того же места, по списку
ожидающих сессий запускается автопродолжение.

Три правила, зашитые в модуль:

- **Запись атомарна** (временный файл + ``paths.replace_file``): читатель
  видит либо прежнюю версию, либо новую, но не половину; после записи в
  каталоге не остаётся ``*.tmp``.
- **Битый файл — это пустое состояние**, а не исключение: гейтвей обязан
  подниматься после сбоя питания, а не падать на чтении своего же состояния.
- **Секретов здесь нет.** Курсор платформы может содержать ключ сессии
  опроса (VK отдаёт ``key``), поэтому при записи курсора такие поля
  вычищаются: они перезапрашиваются у платформы, а в файле им делать нечего.
"""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from prokop import paths
from prokop.timeutil import utcnow

#: Версия схемы файла состояния.
STATE_VERSION = 1

#: Имя файла состояния гейтвея.
STATE_FILENAME = "state.json"

#: Имя lock-файла единственного писателя состояния.
LOCK_FILENAME = "gateway.lock"

#: Сколько последних идентификаторов событий помнить (кольцо дедупликации).
MAX_SEEN = 200

#: Статус сессии: ход выполняется.
STATUS_RUNNING = "running"

#: Статус сессии: ход завершён, сессия свободна.
STATUS_IDLE = "idle"

#: Статус сессии: ход прерван, ждёт автопродолжения.
STATUS_PENDING = "pending"

#: Поля курсора, которые считаются секретами и не сохраняются.
SECRET_KEYS = frozenset({"token", "access_token", "api_key", "key", "secret", "password"})


def state_path(profile: str | None = None) -> Path:
    """Путь к файлу состояния гейтвея профиля."""
    return paths.resolve_gateway_path(profile) / STATE_FILENAME


def lock_path(profile: str | None = None) -> Path:
    """Путь к lock-файлу гейтвея профиля."""
    return paths.resolve_gateway_path(profile) / LOCK_FILENAME


def _scrub(value: Any) -> Any:
    """Убрать из значения поля-секреты (рекурсивно, по именам ключей)."""
    if isinstance(value, dict):
        return {
            key: _scrub(item)
            for key, item in value.items()
            if str(key).lower() not in SECRET_KEYS
        }
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    return value


@dataclass
class GatewayState:
    """Состояние гейтвея профиля."""

    profile: str = "default"
    pid: int | None = None
    started_at: str | None = None
    version: int = STATE_VERSION
    #: Курсоры опроса по платформам (без секретов).
    cursors: dict[str, Any] = field(default_factory=dict)
    #: Кольцо идентификаторов обработанных событий (≤ :data:`MAX_SEEN`).
    seen: list[str] = field(default_factory=list)
    #: Статусы сессий: ключ сессии → ``{"status", "since", "reason"}``.
    sessions: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Счётчики (события, ходы, ошибки) — для ``gateway status``.
    stats: dict[str, int] = field(default_factory=dict)

    # --- сериализация -------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Представление для записи в файл."""
        return {
            "version": self.version,
            "profile": self.profile,
            "pid": self.pid,
            "started_at": self.started_at,
            "cursors": _scrub(self.cursors),
            "seen": list(self.seen)[-MAX_SEEN:],
            "sessions": {key: dict(value) for key, value in self.sessions.items()},
            "stats": dict(self.stats),
        }

    @classmethod
    def from_dict(cls, data: Any) -> GatewayState:
        """Собрать состояние из разобранного JSON (мусор — значения по умолчанию)."""
        if not isinstance(data, dict):
            return cls()
        cursors = data.get("cursors")
        seen = data.get("seen")
        sessions = data.get("sessions")
        stats = data.get("stats")
        return cls(
            profile=str(data.get("profile") or "default"),
            pid=data.get("pid") if isinstance(data.get("pid"), int) else None,
            started_at=str(data["started_at"]) if data.get("started_at") else None,
            version=data.get("version") if isinstance(data.get("version"), int) else STATE_VERSION,
            cursors=dict(_scrub(cursors)) if isinstance(cursors, dict) else {},
            seen=[str(item) for item in seen][-MAX_SEEN:] if isinstance(seen, list) else [],
            sessions={
                str(key): dict(value)
                for key, value in sessions.items()
                if isinstance(value, dict)
            }
            if isinstance(sessions, dict)
            else {},
            stats={str(key): int(value) for key, value in stats.items() if isinstance(value, int)}
            if isinstance(stats, dict)
            else {},
        )

    @classmethod
    def load(cls, path: Path | str | None = None) -> GatewayState:
        """Прочитать состояние; отсутствие или порча файла — пустое состояние."""
        target = Path(path) if path is not None else state_path()
        try:
            raw = target.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return cls()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            return cls()
        return cls.from_dict(data)

    def save(self, path: Path | str | None = None) -> None:
        """Атомарно записать состояние (без остатка ``*.tmp``)."""
        target = Path(path) if path is not None else state_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = self.to_dict()
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
            paths.replace_file(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    # --- курсоры ------------------------------------------------------------

    def set_cursor(self, platform: str, cursor: Any) -> None:
        """Сохранить курсор опроса платформы (секреты вычищаются)."""
        self.cursors[str(platform)] = _scrub(cursor)

    def cursor_for(self, platform: str) -> Any:
        """Курсор опроса платформы (``None``, если платформа ещё не опрашивалась)."""
        return self.cursors.get(str(platform))

    # --- дедупликация событий ----------------------------------------------

    def is_seen(self, event_id: str) -> bool:
        """Обрабатывалось ли событие раньше."""
        return str(event_id) in self.seen

    def remember_event(self, event_id: str) -> bool:
        """Запомнить событие в кольце; ``True`` — событие новое."""
        value = str(event_id)
        if value in self.seen:
            return False
        self.seen.append(value)
        if len(self.seen) > MAX_SEEN:
            del self.seen[: len(self.seen) - MAX_SEEN]
        return True

    # --- сессии -------------------------------------------------------------

    def mark_running(self, session: str) -> None:
        """Отметить сессию как выполняющую ход."""
        self.sessions[str(session)] = {"status": STATUS_RUNNING, "since": _now()}

    def mark_idle(self, session: str) -> None:
        """Отметить сессию как свободную."""
        self.sessions[str(session)] = {"status": STATUS_IDLE, "since": _now()}

    def mark_pending(self, session: str, reason: str | None = None) -> None:
        """Отметить сессию как ожидающую возобновления."""
        record: dict[str, Any] = {"status": STATUS_PENDING, "since": _now()}
        if reason:
            record["reason"] = str(reason)
        self.sessions[str(session)] = record

    def session_status(self, session: str) -> str | None:
        """Статус сессии или ``None``, если сессия не отмечена."""
        record = self.sessions.get(str(session))
        return str(record.get("status")) if isinstance(record, dict) else None

    def list_pending(self) -> list[str]:
        """Сессии, ожидающие возобновления (в стабильном порядке)."""
        return sorted(
            key
            for key, record in self.sessions.items()
            if isinstance(record, dict) and record.get("status") == STATUS_PENDING
        )

    def pending_count(self) -> int:
        """Сколько сессий ожидает возобновления."""
        return len(self.list_pending())

    # --- статистика ---------------------------------------------------------

    def bump(self, name: str, amount: int = 1) -> int:
        """Увеличить счётчик и вернуть новое значение."""
        key = str(name)
        self.stats[key] = int(self.stats.get(key, 0)) + int(amount)
        return self.stats[key]


def _now() -> str:
    return utcnow().isoformat()
