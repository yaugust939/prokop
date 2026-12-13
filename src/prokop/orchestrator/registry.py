"""Реестр проектов и сессий оркестратора: ``opencode.db`` → снимок ``registry.json``.

Источник истины — SQLite-база opencode (``~/.local/share/opencode/opencode.db``,
переопределяется ``OPENCODE_DB``). Из неё читаются **только три** таблицы:

- ``project``            — проекты (``id``, ``worktree``, ``name``, времена);
- ``project_directory``  — дополнительные каталоги проекта;
- ``session``            — сессии (``id``, ``project_id``, ``directory``,
  ``title``, ``agent``, ``model``, ``cost``, ``tokens_*``, ``time_*``).

Каждая таблица читается одним защищённым ``SELECT ... ORDER BY time_updated
DESC LIMIT n``. Таблицы ``message``/``part`` (и ``session_message``/
``session_part``) не читаются никогда: у владельца база ~6.6 ГБ, а для
маршрутизации достаточно метаданных — обход контента не нужен.

Обогащённый снимок живёт в ``home_dir()/orchestrator/registry.json``
(``version``, ``updated_at``, ``projects``, ``sessions``, ``aliases``) и
перезаписывается атомарно: временный файл в том же каталоге + ``os.replace``,
всё под межпроцессной блокировкой ``_FileLock`` (паттерн ``prokop/cron/store.py``).

Graceful degrade: нет файла базы, другая схема, битые строки, база занята —
``refresh()`` не бросает исключений и не затирает последний известный снимок
пустым. Оперативный реестр *исполняемых* задач живёт отдельно, в
``orchestrator/tasks.json`` (``prokop.orchestrator.tasks``).
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional
from urllib.parse import quote

from prokop.cron.store import LOCK_TIMEOUT_SECONDS, _FileLock
from prokop.home import home_dir
from prokop.orchestrator.tasks import DEFAULT_AGENT

#: Переменная окружения с путём к базе opencode (для тестов и нестандартных сборок).
ENV_OPENCODE_DB = "OPENCODE_DB"

#: Имя файла снимка и файла блокировки в каталоге ``orchestrator/`` профиля.
REGISTRY_FILENAME = "registry.json"
LOCK_FILENAME = "registry.lock"

#: Версия формата снимка (не версия пакета).
SNAPSHOT_VERSION = 1

#: Сколько секунд ждём занятую базу, прежде чем сдаться (read-only чтение).
DB_TIMEOUT_SECONDS = 5.0

#: Пределы выборки: снимок должен оставаться маленьким.
PROJECT_LIMIT = 200
SESSION_LIMIT = 200

#: Длина заголовка сессии в снимке (полный текст в реестре не нужен).
TITLE_LIMIT = 200

#: Виртуальный проект для системных/кросс-проектных запросов.
GLOBAL_PROJECT = "global"

STATUS_ACTIVE = "active"
STATUS_ARCHIVED = "archived"

#: Колонки, которые читаем из ``project`` (остальное — лишнее для маршрутизации).
_PROJECT_COLUMNS: tuple[str, ...] = (
    "id",
    "worktree",
    "name",
    "time_created",
    "time_updated",
    "time_archived",
)

#: Колонки ``project_directory``.
_DIRECTORY_COLUMNS: tuple[str, ...] = ("project_id", "directory", "time_created")

#: Колонки ``session``.
_SESSION_COLUMNS: tuple[str, ...] = (
    "id",
    "project_id",
    "parent_id",
    "directory",
    "title",
    "agent",
    "model",
    "cost",
    "tokens_input",
    "tokens_output",
    "time_created",
    "time_updated",
)

#: Разделители пути, которые не попадают в алиас.
_ALIAS_RX = re.compile(r"[^\w]+", re.UNICODE)


class RegistryError(Exception):
    """Ошибка реестра (не взята блокировка, снимок не записан)."""


def _now_iso() -> str:
    """Текущее время в ISO 8601 (UTC, секунды)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_path(value: Any) -> str:
    """Нормализовать путь к нативному виду ОС (без хвостового разделителя)."""
    if not value:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    try:
        return str(Path(text))
    except (OSError, ValueError):  # pragma: no cover - экзотические строки
        return text


def _short(value: Any, limit: int = TITLE_LIMIT) -> str:
    """Строка из БД, обрезанная до ``limit`` (``None`` → пустая)."""
    if value is None:
        return ""
    text = str(value)
    return text if len(text) <= limit else text[:limit]


# --- записи снимка ---------------------------------------------------------


@dataclass
class Project:
    """Проект в снимке реестра."""

    path: str
    alias: str = ""
    name: str = ""
    project_id: str = ""
    default_agent: str = DEFAULT_AGENT
    routing_keywords: tuple[str, ...] = ()
    tracker: Optional[str] = None
    initialized: bool = False
    status: str = STATUS_ACTIVE
    sessions: int = 0
    time_updated: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "alias": self.alias,
            "name": self.name,
            "project_id": self.project_id,
            "default_agent": self.default_agent,
            "routing_keywords": list(self.routing_keywords),
            "tracker": self.tracker,
            "initialized": bool(self.initialized),
            "status": self.status,
            "sessions": int(self.sessions),
            "time_updated": int(self.time_updated or 0),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Project":
        if not isinstance(data, dict):
            raise TypeError("запись проекта должна быть объектом")
        path = norm_path(data.get("path"))
        if not path:
            raise ValueError("у проекта нет path")
        keywords = data.get("routing_keywords") or ()
        if isinstance(keywords, str):
            keywords = (keywords,)
        return cls(
            path=path,
            alias=_short(data.get("alias"), 64),
            name=_short(data.get("name")),
            project_id=_short(data.get("project_id"), 64),
            default_agent=_short(data.get("default_agent"), 64) or DEFAULT_AGENT,
            routing_keywords=tuple(str(k) for k in keywords if str(k).strip()),
            tracker=_short(data.get("tracker")) or None,
            initialized=bool(data.get("initialized")),
            status=_short(data.get("status"), 32) or STATUS_ACTIVE,
            sessions=int(data.get("sessions") or 0),
            time_updated=int(data.get("time_updated") or 0),
        )


@dataclass
class Session:
    """Сессия в снимке реестра."""

    id: str
    project_id: str = ""
    alias: str = ""
    directory: str = ""
    title: str = ""
    agent: str = ""
    model: str = ""
    cost: float = 0.0
    tokens_input: int = 0
    tokens_output: int = 0
    time_created: int = 0
    time_updated: int = 0
    parent_id: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project_id": self.project_id,
            "alias": self.alias,
            "directory": self.directory,
            "title": self.title,
            "agent": self.agent,
            "model": self.model,
            "cost": float(self.cost or 0.0),
            "tokens_input": int(self.tokens_input or 0),
            "tokens_output": int(self.tokens_output or 0),
            "time_created": int(self.time_created or 0),
            "time_updated": int(self.time_updated or 0),
            "parent_id": self.parent_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Session":
        if not isinstance(data, dict):
            raise TypeError("запись сессии должна быть объектом")
        session_id = _short(data.get("id"), 64)
        if not session_id:
            raise ValueError("у сессии нет id")
        return cls(
            id=session_id,
            project_id=_short(data.get("project_id"), 64),
            alias=_short(data.get("alias"), 64),
            directory=norm_path(data.get("directory")),
            title=_short(data.get("title")),
            agent=_short(data.get("agent"), 64),
            model=_short(data.get("model"), 200),
            cost=float(data.get("cost") or 0.0),
            tokens_input=int(data.get("tokens_input") or 0),
            tokens_output=int(data.get("tokens_output") or 0),
            time_created=int(data.get("time_created") or 0),
            time_updated=int(data.get("time_updated") or 0),
            parent_id=_short(data.get("parent_id"), 64) or None,
        )


@dataclass
class Snapshot:
    """Снимок реестра: проекты, сессии и карта алиасов."""

    version: int = SNAPSHOT_VERSION
    updated_at: str = ""
    projects: list[Project] = field(default_factory=list)
    sessions: list[Session] = field(default_factory=list)
    aliases: dict[str, str] = field(default_factory=dict)

    # --- поиск ------------------------------------------------------------

    def project_by_alias(self, alias: str) -> Optional[Project]:
        """Проект по алиасу (регистронезависимо)."""
        key = (alias or "").strip().lower()
        if not key:
            return None
        for project in self.projects:
            if project.alias.lower() == key:
                return project
        path = self.aliases.get(key)
        if path:
            for project in self.projects:
                if project.path == path:
                    return project
        return None

    def project_by_path(self, path: str) -> Optional[Project]:
        """Проект по точному пути (регистронезависимо на Windows)."""
        needle = norm_path(path)
        if not needle:
            return None
        for project in self.projects:
            if project.path == needle:
                return project
        for project in self.projects:
            if project.path.lower() == needle.lower():
                return project
        return None

    def session_by_id(self, session_id: str) -> Optional[Session]:
        """Сессия по id."""
        key = (session_id or "").strip()
        if not key:
            return None
        for session in self.sessions:
            if session.id == key:
                return session
        return None

    def project_for_session(self, session_id: str) -> Optional[Project]:
        """Проект сессии (по ``project_id``, иначе по каталогу сессии)."""
        session = self.session_by_id(session_id)
        if session is None:
            return None
        for project in self.projects:
            if session.project_id and project.project_id == session.project_id:
                return project
        if session.directory:
            return self.project_by_path(session.directory)
        return None

    # --- сериализация -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": int(self.version or SNAPSHOT_VERSION),
            "updated_at": self.updated_at,
            "projects": [p.to_dict() for p in self.projects],
            "sessions": [s.to_dict() for s in self.sessions],
            "aliases": dict(self.aliases),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Snapshot":
        """Собрать снимок из JSON: битые записи пропускаются, не роняя чтение."""
        if not isinstance(data, dict):
            return cls()
        projects: list[Project] = []
        for item in data.get("projects") or ():
            try:
                projects.append(Project.from_dict(item))
            except (TypeError, ValueError):
                continue
        sessions: list[Session] = []
        for item in data.get("sessions") or ():
            try:
                sessions.append(Session.from_dict(item))
            except (TypeError, ValueError):
                continue
        aliases: dict[str, str] = {}
        raw_aliases = data.get("aliases")
        if isinstance(raw_aliases, dict):
            for alias, path in raw_aliases.items():
                key = _normalize_alias(str(alias))
                value = norm_path(path)
                if key and value:
                    aliases[key] = value
        version = data.get("version")
        return cls(
            version=int(version) if isinstance(version, int) else SNAPSHOT_VERSION,
            updated_at=_short(data.get("updated_at"), 64),
            projects=projects,
            sessions=sessions,
            aliases=aliases,
        )


# --- пути ------------------------------------------------------------------


def db_path() -> Path:
    """Путь к базе opencode: ``OPENCODE_DB`` либо стандартный для ОС."""
    override = os.environ.get(ENV_OPENCODE_DB)
    if override:
        return Path(override).expanduser()
    return Path.home() / ".local" / "share" / "opencode" / "opencode.db"


def registry_dir() -> Path:
    """Каталог снимка реестра в домашнем каталоге профиля."""
    return home_dir() / "orchestrator"


def registry_path() -> Path:
    """Путь снимка реестра по умолчанию."""
    return registry_dir() / REGISTRY_FILENAME


def _lock_path(path: Path) -> Path:
    return path.parent / LOCK_FILENAME


# --- чтение базы opencode --------------------------------------------------


def _connect(db: Optional[Path] = None) -> Optional[sqlite3.Connection]:
    """Открыть базу **только для чтения**; ``None``, если открыть нельзя."""
    target = Path(db) if db else db_path()
    try:
        if not target.is_file():
            return None
    except OSError:
        return None
    uri = "file:" + quote(target.as_posix(), safe="/:") + "?mode=ro"
    try:
        con = sqlite3.connect(uri, uri=True, timeout=DB_TIMEOUT_SECONDS)
        con.row_factory = sqlite3.Row
        return con
    except sqlite3.Error:
        return None


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    """Имена колонок таблицы (пусто, если таблицы нет или схема не читается)."""
    try:
        rows = con.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    names: set[str] = set()
    for row in rows:
        try:
            names.add(str(row[1]))
        except (IndexError, TypeError):  # pragma: no cover - защита от чужой схемы
            continue
    return names


def _select(
    con: sqlite3.Connection,
    table: str,
    wanted: Iterable[str],
    limit: int,
    *,
    order_by: str = "time_updated",
) -> list[sqlite3.Row]:
    """Прочитать разрешённые колонки таблицы с сортировкой и пределом.

    Колонки, которых нет в схеме, пропускаются; нет таблицы — пустой список.
    Никакая другая таблица здесь не упоминается.
    """
    available = _columns(con, table)
    if not available:
        return []
    columns = [name for name in wanted if name in available]
    if not columns:
        return []
    order = order_by if order_by in available else (
        "time_created" if "time_created" in available else ""
    )
    sql = f"SELECT {', '.join(columns)} FROM {table}"
    if order:
        sql += f" ORDER BY {order} DESC"
    sql += " LIMIT ?"
    try:
        return con.execute(sql, (max(0, int(limit)),)).fetchall()
    except sqlite3.Error:
        return []


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    """Значение колонки из строки (терпит чужой ``row_factory``)."""
    try:
        return row[key]
    except (IndexError, KeyError, TypeError):
        return default


def _normalize_alias(value: str) -> str:
    """Нормализовать алиас: нижний регистр, слова через дефис."""
    return _ALIAS_RX.sub("-", (value or "").strip().lower()).strip("-_")


def _alias_for_path(path: str, *, is_global: bool = False) -> str:
    """Алиас по имени каталога проекта."""
    if is_global:
        return GLOBAL_PROJECT
    name = Path(path.rstrip("/\\") or path).name
    return _normalize_alias(name) or "project"


def _resolve_aliases(
    projects: list[Project], previous: Snapshot
) -> dict[str, str]:
    """Назначить алиасы: алиасы прошлого снимка в приоритете, затем имя каталога.

    Карта ``aliases`` из прежнего снимка — редактируемая оператором: если путь
    ещё существует, его алиас сохраняется. Новым проектам алиас строится из
    имени каталога, совпадения разводятся суффиксом ``-2``, ``-3``.
    """
    aliases: dict[str, str] = {}
    used: set[str] = set()
    by_path: dict[str, str] = {}
    for alias, path in previous.aliases.items():
        key = _normalize_alias(alias)
        if key and path and path not in by_path:
            by_path[path] = key
    for project in previous.projects:
        if project.path and project.alias and project.path not in by_path:
            by_path[project.path] = _normalize_alias(project.alias) or _alias_for_path(
                project.path
            )

    def _take(candidate: str, path: str) -> str:
        key = candidate or "project"
        base, index = key, 2
        while key in used:
            key = f"{base}-{index}"
            index += 1
        used.add(key)
        aliases[key] = path
        return key

    def _is_global(project: Project) -> bool:
        return project.alias == GLOBAL_PROJECT or project.path.strip("/\\") == ""

    # Виртуальный `global` забирает зарезервированный алиас первым.
    ordered = sorted(projects, key=lambda p: (not _is_global(p),))
    for project in ordered:
        candidate = by_path.get(project.path) or _alias_for_path(
            project.path, is_global=_is_global(project)
        )
        if _is_global(project):
            candidate = GLOBAL_PROJECT
        project.alias = _take(candidate, project.path)
    return aliases


def _tracker_state(path: str) -> tuple[Optional[str], bool]:
    """Есть ли у проекта свой трекер ``.prokop/tasks.md``."""
    if not path:
        return None, False
    try:
        base = Path(path)
        if not base.is_dir():
            return None, False
        tracker = base / ".prokop" / "tasks.md"
        if tracker.is_file():
            return str(tracker), True
    except (OSError, ValueError):  # pragma: no cover - права/битый путь
        return None, False
    return None, False


def _collect_projects(con: sqlite3.Connection, limit: int) -> list[Project]:
    """Собрать проекты из ``project`` + ``project_directory``."""
    directories: dict[str, str] = {}
    for row in _select(con, "project_directory", _DIRECTORY_COLUMNS, limit, order_by="time_created"):
        project_id = str(_row_get(row, "project_id") or "")
        directory = norm_path(_row_get(row, "directory"))
        if project_id and directory and project_id not in directories:
            directories[project_id] = directory

    projects: list[Project] = []
    seen: set[str] = set()
    for row in _select(con, "project", _PROJECT_COLUMNS, limit):
        project_id = str(_row_get(row, "id") or "")
        path = norm_path(_row_get(row, "worktree")) or directories.get(project_id, "")
        if not path or path in seen:
            continue
        seen.add(path)
        name = _short(_row_get(row, "name")) or Path(path.rstrip("/\\") or path).name or GLOBAL_PROJECT
        archived = _row_get(row, "time_archived")
        projects.append(
            Project(
                path=path,
                name=name,
                project_id=project_id,
                status=STATUS_ARCHIVED if archived else STATUS_ACTIVE,
                time_updated=int(_row_get(row, "time_updated") or 0),
            )
        )
    return projects


def _collect_sessions(con: sqlite3.Connection, limit: int) -> list[Session]:
    """Собрать сессии из ``session`` (заголовок обрезается)."""
    sessions: list[Session] = []
    for row in _select(con, "session", _SESSION_COLUMNS, limit):
        session_id = _short(_row_get(row, "id"), 64)
        if not session_id:
            continue
        sessions.append(
            Session(
                id=session_id,
                project_id=_short(_row_get(row, "project_id"), 64),
                directory=norm_path(_row_get(row, "directory")),
                title=_short(_row_get(row, "title")),
                agent=_short(_row_get(row, "agent"), 64),
                model=_short(_row_get(row, "model")),
                cost=float(_row_get(row, "cost") or 0.0),
                tokens_input=int(_row_get(row, "tokens_input") or 0),
                tokens_output=int(_row_get(row, "tokens_output") or 0),
                time_created=int(_row_get(row, "time_created") or 0),
                time_updated=int(_row_get(row, "time_updated") or 0),
                parent_id=_short(_row_get(row, "parent_id"), 64) or None,
            )
        )
    return sessions


# --- снимок ----------------------------------------------------------------


@contextmanager
def locked(path: Optional[Path] = None, timeout: float = LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
    """Межпроцессная блокировка записи снимка."""
    target = Path(path) if path else registry_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = _FileLock(_lock_path(target), timeout=timeout)
    if not lock.acquire():
        raise RegistryError(
            f"ACQUIRE_FAILED: блокировка {_lock_path(target).name} не взята за {timeout:g} с"
        )
    try:
        yield
    finally:
        lock.release()


def load(path: Optional[Path] = None) -> Snapshot:
    """Прочитать снимок; отсутствие/порча файла → пустой снимок (без исключения)."""
    target = Path(path) if path else registry_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return Snapshot()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return Snapshot()
    return Snapshot.from_dict(data)


def save(snapshot: Snapshot, path: Optional[Path] = None) -> Path:
    """Атомарно записать снимок (tmp + ``os.replace``) под блокировкой."""
    target = Path(path) if path else registry_path()
    with locked(target):
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(snapshot.to_dict(), handle, ensure_ascii=False, indent=2)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:  # pragma: no cover - гонка с очисткой
                    pass
    return target


def _merge(previous: Snapshot, projects: list[Project], sessions: list[Session]) -> Snapshot:
    """Diff → merge: обогащённые поля прежнего снимка переживают обновление."""
    by_path = {project.path: project for project in previous.projects}
    counts: dict[str, int] = {}
    for session in sessions:
        counts[session.project_id] = counts.get(session.project_id, 0) + 1

    merged: list[Project] = []
    for project in projects:
        old = by_path.get(project.path)
        if old is not None:
            project.default_agent = old.default_agent or project.default_agent
            project.routing_keywords = old.routing_keywords or project.routing_keywords
            if old.tracker and project.tracker is None:
                project.tracker = old.tracker
                project.initialized = True
            if old.status == STATUS_ARCHIVED and project.status == STATUS_ACTIVE:
                project.status = STATUS_ARCHIVED
        tracker, initialized = _tracker_state(project.path)
        if tracker:
            project.tracker = tracker
        project.initialized = bool(project.initialized or initialized)
        project.sessions = counts.get(project.project_id, 0)
        merged.append(project)

    aliases = {project.alias: project.path for project in merged}
    for session in sessions:
        for project in merged:
            if session.project_id and project.project_id == session.project_id:
                session.alias = project.alias
                break
        else:
            if session.directory:
                for project in merged:
                    if project.path.lower() == session.directory.lower():
                        session.alias = project.alias
                        break
    return Snapshot(
        version=SNAPSHOT_VERSION,
        updated_at=_now_iso(),
        projects=merged,
        sessions=sessions,
        aliases=aliases,
    )


def refresh(
    *,
    db: Optional[Path] = None,
    path: Optional[Path] = None,
    project_limit: int = PROJECT_LIMIT,
    session_limit: int = SESSION_LIMIT,
) -> Snapshot:
    """Синхронизировать снимок с ``opencode.db``: SELECT → diff → merge → save.

    Возвращает объект с ``projects`` и ``sessions``. Если база отсутствует,
    недоступна или её схема не даёт ни одной записи, возвращается последний
    известный снимок (или пустой снимок) — файл пустыми данными не затирается.
    """
    target = Path(path) if path else registry_path()
    previous = load(target)
    connection = _connect(db)
    projects: list[Project] = []
    sessions: list[Session] = []
    if connection is not None:
        try:
            projects = _collect_projects(connection, project_limit)
            sessions = _collect_sessions(connection, session_limit)
        finally:
            try:
                connection.close()
            except sqlite3.Error:  # pragma: no cover - закрытие не критично
                pass
    if not projects and not sessions:
        return previous

    _resolve_aliases(projects, previous)
    snapshot = _merge(previous, projects, sessions)
    save(snapshot, target)
    return snapshot


__all__ = [
    "DB_TIMEOUT_SECONDS",
    "DEFAULT_AGENT",
    "ENV_OPENCODE_DB",
    "GLOBAL_PROJECT",
    "LOCK_FILENAME",
    "PROJECT_LIMIT",
    "Project",
    "REGISTRY_FILENAME",
    "RegistryError",
    "SESSION_LIMIT",
    "SNAPSHOT_VERSION",
    "STATUS_ACTIVE",
    "STATUS_ARCHIVED",
    "Session",
    "Snapshot",
    "db_path",
    "load",
    "locked",
    "norm_path",
    "refresh",
    "registry_dir",
    "registry_path",
    "save",
]
