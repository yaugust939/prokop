"""Тесты реестра оркестратора: чтение ``opencode.db`` и снимок ``registry.json``.

Прод-база владельца (~6.6 ГБ) в тестах не читается: ``OPENCODE_DB`` всегда
указывает на подставной файл во временном каталоге.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from prokop.orchestrator import registry as reg

#: Схема подставной базы: как в opencode 1.19.6, но без ``session_input``,
#: ``message`` и ``part`` — если реестр их читает, тест это покажет.
_FAKE_SCHEMA = """
CREATE TABLE project (
    id TEXT PRIMARY KEY,
    worktree TEXT,
    vcs TEXT,
    name TEXT,
    time_created INTEGER,
    time_updated INTEGER,
    time_archived INTEGER
);
CREATE TABLE project_directory (
    project_id TEXT,
    directory TEXT,
    type TEXT,
    strategy TEXT,
    time_created INTEGER
);
CREATE TABLE session (
    id TEXT PRIMARY KEY,
    project_id TEXT,
    parent_id TEXT,
    slug TEXT,
    directory TEXT,
    title TEXT,
    agent TEXT,
    model TEXT,
    cost REAL,
    tokens_input INTEGER,
    tokens_output INTEGER,
    time_created INTEGER,
    time_updated INTEGER
);
"""


@pytest.fixture()
def projects_dir(tmp_path) -> dict[str, Path]:
    """Каталоги проектов на диске (нужны для ``initialized`` и ``cwd``)."""
    root = tmp_path / "projects"
    alpha = root / "OBS_Alpha"
    beta = root / "SERV_Beta"
    for path in (alpha, beta):
        path.mkdir(parents=True)
    (alpha / ".prokop").mkdir()
    (alpha / ".prokop" / "tasks.md").write_text("# задачи\n", encoding="utf-8")
    return {"root": root, "alpha": alpha, "beta": beta}


def _make_db(path: Path, projects_dir: dict[str, Path], *, broken: bool = False) -> Path:
    """Собрать подставную базу: проекты, каталоги, сессии (включая битые строки)."""
    alpha = str(projects_dir["alpha"])
    beta = str(projects_dir["beta"])
    con = sqlite3.connect(path)
    try:
        con.executescript(_FAKE_SCHEMA)
        con.executemany(
            "INSERT INTO project (id, worktree, vcs, name, time_created, time_updated,"
            " time_archived) VALUES (?,?,?,?,?,?,?)",
            [
                ("p-alpha", alpha, "git", "OBS_Alpha", 1000, 5000, None),
                ("global", "/", None, None, 1000, 4000, None),
                # worktree пуст — путь берётся из project_directory
                ("p-beta", None, None, "SERV_Beta", 1000, 3000, None),
                ("p-archived", str(projects_dir["root"] / "OLD"), None, None, 1000, 2000, 1500),
            ],
        )
        con.executemany(
            "INSERT INTO project_directory (project_id, directory, type, strategy,"
            " time_created) VALUES (?,?,?,?,?)",
            [("p-beta", beta, "main", None, 1200)],
        )
        con.executemany(
            "INSERT INTO session (id, project_id, parent_id, directory, title, agent,"
            " model, cost, tokens_input, tokens_output, time_created, time_updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "ses_alpha0001",
                    "p-alpha",
                    None,
                    alpha,
                    "прогон тестов " + "д" * 400,
                    "прокопий",
                    '{"id":"deepseek-flash"}',
                    1.25,
                    100,
                    20,
                    1000,
                    5000,
                ),
                ("ses_beta0001", "p-beta", None, beta, "beta работа", None, None, 0.0, 0, 0, 1100, 3000),
                # битые строки: неизвестный проект и пустой заголовок
                ("ses_orphan01", "p-missing", None, "", None, None, None, None, None, None, 1200, 2500),
            ],
        )
        if broken:
            con.execute(
                "INSERT INTO session (id, project_id, title, time_updated) VALUES (?,?,?,?)",
                ("", "p-alpha", "без id", 2600),
            )
        con.commit()
    finally:
        con.close()
    return path


@pytest.fixture()
def fake_db(tmp_path, projects_dir, monkeypatch) -> Path:
    """Подставная база + ``OPENCODE_DB`` на неё (прод-БД не читается)."""
    path = _make_db(tmp_path / "opencode.db", projects_dir)
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(path))
    assert reg.db_path() == path
    return path


# --- путь к базе -----------------------------------------------------------


def test_db_path_honors_env_override(monkeypatch, tmp_path):
    override = tmp_path / "custom" / "opencode.db"
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(override))
    assert reg.db_path() == override


def test_db_path_default_is_local_share_opencode(monkeypatch):
    monkeypatch.delenv(reg.ENV_OPENCODE_DB, raising=False)
    default = reg.db_path()
    assert default.name == "opencode.db"
    assert default.parent.name == "opencode"


# --- refresh ---------------------------------------------------------------


def test_refresh_builds_snapshot(home, fake_db, projects_dir):
    """Проекты, сессии и алиасы попадают в снимок; укладываемся в 5 секунд."""
    started = time.monotonic()
    snapshot = reg.refresh()
    elapsed = time.monotonic() - started

    assert elapsed < 5.0, f"refresh занял {elapsed:.2f} с"
    assert len(snapshot.projects) == 4
    assert len(snapshot.sessions) == 3
    assert snapshot.version == reg.SNAPSHOT_VERSION
    assert snapshot.updated_at

    alpha = snapshot.project_by_alias("obs_alpha")
    assert alpha is not None, snapshot.aliases
    assert alpha.path == reg.norm_path(projects_dir["alpha"])
    assert alpha.initialized is True
    assert alpha.tracker and alpha.tracker.endswith("tasks.md")
    assert alpha.sessions == 1

    # путь проекта восстановлен из project_directory
    beta = snapshot.project_by_alias("serv_beta")
    assert beta is not None
    assert beta.path == reg.norm_path(projects_dir["beta"])
    assert beta.initialized is False

    # виртуальный global с зарезервированным алиасом
    assert snapshot.project_by_alias("global") is not None

    # архивный проект отмечен статусом, а не потерян
    archived = snapshot.project_by_alias("old")
    assert archived is not None and archived.status == reg.STATUS_ARCHIVED

    # сессии: связь с алиасом проекта, обрезка заголовка, cost/tokens
    alpha_session = snapshot.session_by_id("ses_alpha0001")
    assert alpha_session is not None
    assert alpha_session.alias == "obs_alpha"
    assert alpha_session.cost == pytest.approx(1.25)
    assert alpha_session.tokens_input == 100
    assert len(alpha_session.title) == reg.TITLE_LIMIT
    assert snapshot.project_for_session("ses_alpha0001").path == alpha.path

    orphan = snapshot.session_by_id("ses_orphan01")
    assert orphan is not None and orphan.alias == ""

    # снимок лежит на диске целиком
    path = reg.registry_path()
    assert path.is_file()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert set(data) == {"version", "updated_at", "projects", "sessions", "aliases"}
    assert data["aliases"]["obs_alpha"] == reg.norm_path(projects_dir["alpha"])
    assert not list(path.parent.glob("*.tmp"))


def test_refresh_missing_db_returns_empty(home, monkeypatch, tmp_path):
    """Нет файла базы → пустой реестр, без исключения и без файла-пустышки."""
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(tmp_path / "nope.db"))
    snapshot = reg.refresh()
    assert snapshot.projects == []
    assert snapshot.sessions == []
    assert not reg.registry_path().exists()


def test_refresh_foreign_schema_degrades(home, tmp_path, monkeypatch):
    """Другая схема (нет project/session) → пусто, без падения."""
    db = tmp_path / "other.db"
    con = sqlite3.connect(db)
    try:
        con.execute("CREATE TABLE session (id TEXT)")  # урезанная, чужая схема
        con.execute("CREATE TABLE unrelated (x TEXT)")
        con.commit()
    finally:
        con.close()
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(db))
    snapshot = reg.refresh()
    assert snapshot.projects == []
    assert snapshot.sessions == []


def test_refresh_tolerates_broken_rows(home, tmp_path, projects_dir, monkeypatch):
    """Битые строки (пустой id, отсутствующий проект) не роняют refresh."""
    db = _make_db(tmp_path / "opencode.db", projects_dir, broken=True)
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(db))
    snapshot = reg.refresh()
    assert len(snapshot.sessions) == 3
    assert all(session.id for session in snapshot.sessions)


def test_refresh_reads_only_metadata_tables(home, tmp_path, projects_dir, monkeypatch):
    """Таблиц message/part/session_input в базе нет — чтение всё равно работает."""
    db = _make_db(tmp_path / "opencode.db", projects_dir)
    con = sqlite3.connect(db)
    try:
        names = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()
    assert "message" not in names and "part" not in names and "session_input" not in names
    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(db))
    assert reg.refresh().projects


def test_refresh_preserves_operator_fields(home, fake_db, projects_dir):
    """Алиас, routing_keywords и default_agent из снимка переживают refresh."""
    alpha = reg.norm_path(projects_dir["alpha"])
    previous = reg.Snapshot(
        projects=[
            reg.Project(
                path=alpha,
                alias="kladez",
                routing_keywords=("витрина", "gibdd"),
                default_agent="browser",
            )
        ],
        aliases={"kladez": alpha},
    )
    reg.save(previous)

    snapshot = reg.refresh()

    project = snapshot.project_by_path(alpha)
    assert project is not None
    assert project.alias == "kladez"
    assert project.routing_keywords == ("витрина", "gibdd")
    assert project.default_agent == "browser"
    assert snapshot.aliases["kladez"] == alpha


def test_refresh_does_not_wipe_snapshot_when_db_unreadable(home, tmp_path, monkeypatch):
    """База пропала → возвращается последний известный снимок, файл не затёрт."""
    known = reg.Snapshot(
        updated_at="2026-01-01T00:00:00+00:00",
        projects=[reg.Project(path=str(tmp_path / "keep"), alias="keep")],
        aliases={"keep": str(tmp_path / "keep")},
    )
    reg.save(known)
    before = reg.registry_path().read_text(encoding="utf-8")

    monkeypatch.setenv(reg.ENV_OPENCODE_DB, str(tmp_path / "gone.db"))
    snapshot = reg.refresh()

    assert [p.alias for p in snapshot.projects] == ["keep"]
    assert reg.registry_path().read_text(encoding="utf-8") == before


# --- снимок: атомарность и устойчивость ------------------------------------


def test_save_is_atomic_and_keeps_old_file_on_failure(home, monkeypatch):
    """Сбой записи не портит прежний снимок и не оставляет временных файлов."""
    first = reg.Snapshot(projects=[reg.Project(path="/x/first", alias="first")])
    reg.save(first)
    path = reg.registry_path()
    assert path.is_file()
    before = path.read_text(encoding="utf-8")

    def boom(*args, **kwargs):
        raise RuntimeError("диск переполнен")

    monkeypatch.setattr(reg.json, "dump", boom)
    with pytest.raises(RuntimeError):
        reg.save(reg.Snapshot(projects=[reg.Project(path="/x/second", alias="second")]))

    assert path.read_text(encoding="utf-8") == before
    assert not list(path.parent.glob("*.tmp"))


def test_load_tolerates_broken_snapshot(home):
    """Битый JSON и битые записи внутри — пустой снимок, без исключения."""
    path = reg.registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{не json", encoding="utf-8")
    assert reg.load().projects == []

    path.write_text(
        json.dumps({"projects": [{"path": ""}, "строка", {"alias": "x"}], "sessions": [{}]}),
        encoding="utf-8",
    )
    snapshot = reg.load()
    assert snapshot.projects == []
    assert snapshot.sessions == []


def test_snapshot_roundtrip(home):
    """``to_dict`` → ``from_dict`` сохраняет поля проекта и сессии."""
    alpha = reg.norm_path("/tmp/alpha")
    original = reg.Snapshot(
        projects=[
            reg.Project(
                path=alpha,
                alias="alpha",
                name="OBS_Alpha",
                project_id="p1",
                routing_keywords=("витрина",),
                tracker="/tmp/alpha/.prokop/tasks.md",
                initialized=True,
                sessions=2,
                time_updated=42,
            )
        ],
        sessions=[reg.Session(id="ses_1", project_id="p1", alias="alpha", title="t", cost=0.5)],
        aliases={"alpha": alpha},
    )
    restored = reg.Snapshot.from_dict(json.loads(json.dumps(original.to_dict())))
    assert restored.to_dict() == original.to_dict()
    assert restored.project_by_alias("ALPHA").path == alpha
    assert restored.session_by_id("ses_1").cost == pytest.approx(0.5)
