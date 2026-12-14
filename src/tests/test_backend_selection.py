"""Выбор бэкенда профилем: инструмент терминала и условие графа.

Профиль (``PROKOP_HOME``) указывает ``backends.type: docker`` — команда
``run_command`` и ``until_bash`` идут в контейнер через фейковый docker CLI,
записывающий argv. Проверяется отсутствие тихого отката на local: при
выключенном Docker ни контейнер, ни локальный процесс не запускаются, а
ответ инструмента содержит причину и подсказку.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from prokop import home as home_mod
from prokop.config import Config, save_config
from prokop.graph.runner import GraphRunner
from prokop.security import audit as audit_mod
from prokop.security import policy as policy_mod
from prokop.security.audit import AuditLog
from prokop.tools.command import TOOL_NAME, handle_run_command, register_tools
from prokop.tools.dispatcher import TOOL_ERROR_MARKER, handle_function_call
from prokop.tools.registry import get_registry, reset_registry

#: Фейковый docker CLI: пишет argv в ``calls.jsonl`` и исполняет команду.
FAKE_CLI = '''\
"""Фейковый docker CLI: журнал вызовов и исполнение команды."""

import json
import subprocess
import sys
from pathlib import Path

LOG = Path(__file__).with_name("calls.jsonl")
args = sys.argv[1:]

with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

if args and args[0] == "rm":
    sys.exit(0)
if args and args[0] == "version":
    print("27.0.0")
    sys.exit(0)

image = "python:3.12-slim"
tail = args[args.index(image) + 1:] if image in args else args
completed = subprocess.run(tail, capture_output=True, text=True, encoding="utf-8", errors="replace")
sys.stdout.write(completed.stdout)
sys.stderr.write(completed.stderr)
sys.exit(completed.returncode)
'''

#: Команда, которую политика детектирует как разрушительную.
DENY_COMMAND = "rm -rf /"


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "fake_docker.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    return script


def _docker_section(script: Path, *, enabled: bool = True, **extra) -> dict:
    section: dict = {
        "type": "docker",
        "enabled": enabled,
        "docker": {"docker_bin": [sys.executable, str(script)], **extra},
    }
    return section


def _profile(
    tmp_path: Path, section: dict | None, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    """Профиль с секцией ``backends`` и рабочим каталогом; вернуть оба пути."""
    root = tmp_path / "profiles"
    home = root / "docker"
    home.mkdir(parents=True)
    if section is not None:
        save_config(Config.from_dict({"backends": section}), home)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setenv(home_mod.ENV_HOME, str(root))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "docker")
    monkeypatch.setenv("PROKOP_WORKSPACE", str(workspace))
    home_mod.reset_cache()
    return home, workspace


@pytest.fixture(autouse=True)
def _reset_home():
    yield
    home_mod.reset_cache()


@pytest.fixture()
def policy():
    """Политика без пользовательских правил: решения детерминированы."""
    previous = policy_mod.get_policy
    policy_mod.get_policy = lambda: policy_mod.SecurityPolicy()
    try:
        yield
    finally:
        policy_mod.get_policy = previous


# --- run_command под профилем ---------------------------------------------


def test_docker_profile_runs_command_in_container(tmp_path, monkeypatch):
    script = _fake_cli(tmp_path)
    _, workspace = _profile(tmp_path, _docker_section(script), monkeypatch)
    log = script.parent / "calls.jsonl"

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('в-контейнере')"],
            cwd=str(workspace),
        )
    )

    assert payload["ok"] is True
    assert payload["backend"] == "docker"
    assert "в-контейнере" in payload["output"]

    calls = _calls(log)
    assert calls, "фейковый docker не вызван"
    args = calls[0]
    assert args[0] == "run"
    assert "--rm" in args
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("-w") + 1] == "/workspace"
    assert args[args.index("--mount") + 1].endswith(",target=/workspace")


def test_docker_disabled_does_not_fall_back_to_local(tmp_path, monkeypatch):
    script = _fake_cli(tmp_path)
    _, workspace = _profile(tmp_path, _docker_section(script, enabled=False), monkeypatch)
    log = script.parent / "calls.jsonl"
    marker = workspace / "local_marker"

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", f"open(r'{marker}', 'w').close()"],
            cwd=str(workspace),
        )
    )

    assert payload["ok"] is False
    assert "выключен" in payload["error"]
    assert payload["hint"]
    assert _calls(log) == []
    assert not marker.exists()


def test_unavailable_docker_returns_structured_error(tmp_path, monkeypatch):
    section = {
        "type": "docker",
        "enabled": True,
        "docker": {"docker_bin": ["prokop-no-such-docker-binary"]},
    }
    _, workspace = _profile(tmp_path, section, monkeypatch)

    payload = json.loads(
        handle_run_command(command=[sys.executable, "-c", "print('нет')"], cwd=str(workspace))
    )

    assert payload["ok"] is False
    assert "docker" in payload["error"].lower()
    assert payload["hint"]


def test_default_profile_keeps_local_payload(tmp_path, monkeypatch):
    _, workspace = _profile(tmp_path, None, monkeypatch)

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('локально')"], cwd=str(workspace)
        )
    )

    assert payload["ok"] is True
    assert "локально" in payload["output"]
    assert "backend" not in payload


# --- политика остаётся до бэкенда -----------------------------------------


def test_denied_command_is_not_sent_to_docker(tmp_path, monkeypatch, policy):
    script = _fake_cli(tmp_path)
    _, workspace = _profile(tmp_path, _docker_section(script), monkeypatch)
    log = script.parent / "calls.jsonl"
    audit = AuditLog(tmp_path / "audit", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)

    reset_registry()
    register_tools()
    try:
        result = asyncio.run(
            handle_function_call(
                TOOL_NAME,
                {"command": DENY_COMMAND, "cwd": str(workspace)},
                registry=get_registry(),
            )
        )
    finally:
        reset_registry()

    assert TOOL_ERROR_MARKER in result
    assert "запрещена политикой" in result
    assert _calls(log) == []


# --- условие графа идёт тем же путём --------------------------------------


def test_until_bash_uses_profile_backend(tmp_path, monkeypatch, policy):
    script = _fake_cli(tmp_path)
    _, workspace = _profile(tmp_path, _docker_section(script), monkeypatch)
    log = script.parent / "calls.jsonl"
    audit = AuditLog(tmp_path / "audit", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)

    runner = GraphRunner(None)
    code, output = asyncio.run(
        runner._run_bash([sys.executable, "-c", "print('условие')"])
    )

    assert code == 0
    assert "условие" in output
    calls = _calls(log)
    assert calls and calls[0][0] == "run"
    assert calls[0][calls[0].index("-w") + 1] == "/workspace"
