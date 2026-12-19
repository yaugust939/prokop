"""Изоляция профилей PROKOP: имена, пути, хранилища, политика, CLI и шлюз."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from prokop import home as home_mod
from prokop import paths
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_USAGE, main
from prokop.cron.model import Job
from prokop.cron.schedule import parse_schedule
from prokop.cron.store import JobStore
from prokop.cron.ticker import add_job
from prokop.gates.store import GateStore
from prokop.gateway.state import GatewayState, state_path
from prokop.memory.store import MemoryStore
from prokop.security.policy import Decision, SecurityPolicy
from prokop.store.sessions import SessionStore
from prokop.tools import chat_file, ocr_tool


@pytest.fixture()
def root(tmp_path, monkeypatch):
    base = tmp_path / "root"
    base.mkdir()
    monkeypatch.setenv(home_mod.ENV_HOME, str(base))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "alpha")
    home_mod.reset_cache()
    yield base
    home_mod.reset_cache()


def _select(monkeypatch, name: str | None) -> None:
    if name is None:
        monkeypatch.delenv(home_mod.ENV_PROFILE, raising=False)
    else:
        monkeypatch.setenv(home_mod.ENV_PROFILE, name)
    home_mod.reset_cache()


def _ctx(
    profile_home: Path, profile: str, *, env: dict[str, str] | None = None
) -> Context:
    return Context(
        home=profile_home,
        profile=profile,
        env=env or {},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
    )


@pytest.mark.parametrize(
    "name",
    [
        "default",
        "alpha",
        "test-1",
        "a.b",
        "work_2026",
        "Профиль",
    ],
)
def test_safe_profile_names_accepted(root, monkeypatch, name):
    assert home_mod.validate_profile_name(name) == name
    monkeypatch.setenv(home_mod.ENV_PROFILE, name)
    home_mod.reset_cache()
    assert home_mod.profile_name() == name
    assert paths.resolve_home() == root / name


@pytest.mark.parametrize(
    "name",
    [
        "../escape",
        "..\\escape",
        "a/b",
        "a\\b",
        "..",
        ".",
        "alpha.",
        "C:\\Windows",
        "/etc",
        "a\x00b",
        "имя профиля",
        "CON",
        "nul",
        "LPT1",
        "x" * 65,
    ],
)
def test_unsafe_profile_names_rejected(root, monkeypatch, name):
    with pytest.raises(home_mod.InvalidProfileError):
        home_mod.validate_profile_name(name)
    # Абсолютный путь для resolve_home — это готовый каталог профиля,
    # а не имя; как имя профиля он отклоняется env/валидацией выше.
    if "\x00" not in name and not Path(name).is_absolute():
        with pytest.raises(home_mod.InvalidProfileError):
            paths.resolve_home(name)
    if "\x00" not in name:
        monkeypatch.setenv(home_mod.ENV_PROFILE, name)
        home_mod.reset_cache()
        with pytest.raises(home_mod.InvalidProfileError):
            home_mod.home_dir()
    # Ничего за пределами корня не создано.
    assert not (root.parent / "escape").exists()


def test_empty_profile_env_uses_default(root, monkeypatch):
    monkeypatch.setenv(home_mod.ENV_PROFILE, "")
    home_mod.reset_cache()
    assert home_mod.profile_name() == "default"
    assert paths.resolve_home() == root / "default"


def test_home_resolve_blocks_escape(root):
    own = home_mod.resolve("memory", "note.txt")
    assert own == root / "alpha" / "memory" / "note.txt"
    with pytest.raises(ValueError):
        home_mod.resolve("..", "beta", "state.db")
    with pytest.raises(ValueError):
        home_mod.resolve(str(root / "beta"))


def test_cli_rejects_traversal_without_creating_outside_dir(
    root, tmp_path, monkeypatch
):
    monkeypatch.setenv(home_mod.ENV_PROFILE, "../escape")
    home_mod.reset_cache()
    assert main(["sessions", "list"]) == EXIT_USAGE
    assert not (root.parent / "escape").exists()
    assert not (root / "escape").exists()


def test_cli_profile_listed_after_validation(root, monkeypatch, capsys):
    _select(monkeypatch, "alpha")
    assert main(["--json", "config", "show"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["profile"] == "alpha"
    assert Path(payload["home"]) == root / "alpha"


def test_two_profiles_isolate_sessions_memory_gates_cron_gateway(root, monkeypatch):
    home_a = paths.resolve_home("alpha")
    home_b = paths.resolve_home("beta")
    for directory in (home_a, home_b):
        directory.mkdir(parents=True, exist_ok=True)

    # Сессии и подтверждения (гейты) — отдельные state.db.
    store_a = SessionStore(home_a)
    store_b = SessionStore(home_b)
    store_a.create_session(session_id="sess-a", source="cli")
    GateStore(store_a).create(
        "turn-a", "sess-a", "run_command", subject="rm", reason="ask"
    )
    assert [row["id"] for row in store_a.list_sessions()] == ["sess-a"]
    assert store_b.list_sessions() == []
    assert GateStore(store_b).list() == []
    assert paths.database_path(home_a) != paths.database_path(home_b)

    # Память — отдельные индексы.
    mem_a = MemoryStore(paths.resolve_memory_index_path("alpha"))
    mem_b = MemoryStore(paths.resolve_memory_index_path("beta"))
    mem_a.set_meta("owner", "alpha")
    assert mem_a.get_meta("owner") == "alpha"
    assert mem_b.get_meta("owner") is None
    mem_a.close()
    mem_b.close()

    # Cron — отдельные реестры и outbox.
    cron_a = JobStore(home_a)
    cron_b = JobStore(home_b)
    job = Job(
        id="ja",
        name="ja",
        no_agent=True,
        script="echo a",
        schedule=parse_schedule("каждые 1ч"),
        delivery_target="локально",
    )
    from datetime import datetime

    add_job(cron_a, job, now=datetime(2026, 1, 1, 10, 0, 0))
    assert [j.id for j in cron_a.load()] == ["ja"]
    assert cron_b.load() == []

    # Шлюз — своё состояние у каждого профиля.
    _select(monkeypatch, "alpha")
    GatewayState(profile="alpha", cursors={"telegram": "cursor-a"}).save()
    _select(monkeypatch, "beta")
    GatewayState(profile="beta").save()
    assert state_path() == root / "beta" / "gateway" / "state.json"
    _select(monkeypatch, "alpha")
    assert state_path() == root / "alpha" / "gateway" / "state.json"
    assert GatewayState.load().cursors == {"telegram": "cursor-a"}
    _select(monkeypatch, "beta")
    assert GatewayState.load().cursors == {}

    # CLI: профиль beta не видит сессию alpha и наоборот.
    _select(monkeypatch, "alpha")
    ctx_a = _ctx(home_a, "alpha")
    assert main(["--json", "sessions", "list"], context=ctx_a) == EXIT_OK
    rows_a = json.loads(ctx_a.stdout.getvalue())["sessions"]
    assert [row["id"] for row in rows_a] == ["sess-a"]
    ctx_b = _ctx(home_b, "beta")
    assert main(["--json", "sessions", "list"], context=ctx_b) == EXIT_OK
    rows_b = json.loads(ctx_b.stdout.getvalue())["sessions"]
    assert rows_b == []
    store_a.close()
    store_b.close()


def test_policy_hard_denies_foreign_profile_even_with_allow(
    root, monkeypatch, tmp_path
):
    # alpha активен; path_allow пытается разрешить чужой профиль.
    policy = SecurityPolicy.from_config({"paths": {"allow": ["*beta*"]}})
    foreign = root / "beta" / "state.db"
    assert policy.check_path(foreign).decision is Decision.DENY
    assert "другого профиля" in policy.check_path(foreign).reason
    assert (
        policy.check_path(root / "beta" / ".." / "beta" / "state.db").decision
        is Decision.DENY
    )
    assert policy.check_path(root / "alpha" / "state.db").decision is Decision.ALLOW
    assert (
        policy.check_path(tmp_path / "workspace" / "report.pdf").decision
        is Decision.ALLOW
    )
    # Своя память/вложения разрешены, соседняя — нет.
    assert (
        policy.check_path(root / "alpha" / "memory" / "note.txt").decision
        is Decision.ALLOW
    )
    assert (
        policy.check_path(root / "beta" / "logs" / "security.jsonl").decision
        is Decision.DENY
    )
    # Несуществующий чужой профиль и его каталог тоже закрыты (нельзя создать
    # через mail_attachments/checkpoint до первого запуска соседа).
    (root / "gamma").mkdir()
    assert policy.check_path(root / "gamma").decision is Decision.DENY
    assert policy.check_path(root / "gamma" / "state.db").decision is Decision.DENY
    assert policy.check_path(root / "delta").decision is Decision.DENY
    assert policy.check_path(root / "delta" / "state.db").decision is Decision.DENY
    # Существующий общий корневой файл (трекер default-профиля) не профиль.
    (root / "tasks.md").write_text("- tasks\n", encoding="utf-8")
    assert policy.check_path(root / "tasks.md").decision is Decision.ALLOW

    _select(monkeypatch, "beta")
    assert policy.check_path(foreign).decision is Decision.ALLOW
    assert policy.check_path(root / "alpha" / "state.db").decision is Decision.DENY


def test_tools_refuse_foreign_profile_files_within_broad_workspace(root, monkeypatch):
    (root / "alpha").mkdir(parents=True, exist_ok=True)
    (root / "beta").mkdir(parents=True, exist_ok=True)
    (root / "alpha" / "photo.png").write_bytes(b"png")
    (root / "beta" / "photo.png").write_bytes(b"png")
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    assert (
        chat_file.resolve_file(str(root / "alpha" / "photo.png"))
        == root / "alpha" / "photo.png"
    )
    assert (
        ocr_tool.resolve_file(str(root / "alpha" / "photo.png"))
        == root / "alpha" / "photo.png"
    )
    with pytest.raises(chat_file.ChatFileError):
        chat_file.resolve_file(str(root / "beta" / "photo.png"))
    with pytest.raises(ocr_tool.OcrFileError):
        ocr_tool.resolve_file(str(root / "beta" / "photo.png"))
    with pytest.raises(chat_file.ChatFileError):
        chat_file.resolve_file(str(root / "beta" / ".." / "beta" / "photo.png"))
