"""Проводка ssh-бэкенда профилем: терминал, политика, граф и диагностика.

Профиль (``PROKOP_HOME``) указывает ``backends.type: ssh`` — команда
``run_command`` и условие графа ``until_bash`` идут на «удалённую машину»
через фейковый клиент, который пишет argv в ``calls.jsonl``, сам разбирает
удалённую команду (``cd … || { … } && exec …`` через ``shlex``), переводит путь
``/srv/w`` в локальный каталог и исполняет argv. Сеть не используется и
реальный ``ssh`` не запускается: проверяется только проводка.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop import home as home_mod
from prokop.backends.config import backend_from_profile
from prokop.backends.errors import InfrastructureError
from prokop.cli.commands import Context, _ssh_check
from prokop.config import Config, save_config
from prokop.graph.runner import BashConditionError, GraphRunner
from prokop.security import audit as audit_mod
from prokop.security import policy as policy_mod
from prokop.security.audit import AuditLog
from prokop.tools.command import TOOL_NAME, handle_run_command, register_tools
from prokop.tools.dispatcher import TOOL_ERROR_MARKER, handle_function_call
from prokop.tools.registry import get_registry, reset_registry

#: Фейковый клиент ssh: журнал вызовов и исполнение удалённой команды.
#:
#: Удалённый корень ``/srv/w`` отображается на каталог ``workspace`` рядом со
#: скриптом. ``-G`` печатает фиктивный конфиг: так ``doctor`` проверяется без
#: соединения. Окружение переменные не читаются — бэкенд их не форвардит.
FAKE_CLI = '''\
"""Фейковый клиент ssh: журнал вызовов и исполнение удалённой команды."""

import json
import shlex
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.with_name("workspace")
LOG = HERE.with_name("calls.jsonl")
BASE = "/srv/w"
args = sys.argv[1:]

with LOG.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(args, ensure_ascii=False) + "\\n")

if "-G" in args:
    print("hostname fake.example.com")
    print("port 2222")
    print("user deploy")
    sys.exit(0)

remote = args[-1]
tokens = shlex.split(remote)
# cd <путь> || { echo prokop:remote-workdir-missing >&2 ; exit 1 ; } && exec <argv…>
prefix = [
    "cd",
    tokens[1] if len(tokens) > 1 else "",
    "||",
    "{",
    "echo",
    "prokop:remote-workdir-missing",
    ">&2",
    ";",
    "exit",
    "1",
    ";",
    "}",
    "&&",
    "exec",
]
if len(tokens) < 15 or tokens[:14] != prefix:
    print("fake ssh: неожиданная удалённая команда: " + remote, file=sys.stderr)
    sys.exit(98)

path, argv = tokens[1], tokens[14:]
if path == BASE:
    rel = ""
elif path.startswith(BASE + "/"):
    rel = path[len(BASE) + 1:]
else:
    rel = None
cwd = ROOT if not rel else ROOT / rel
if rel is None or not cwd.is_dir():
    # как настоящая dash/sh: код 1, текст оболочки и маркер префикса
    print("sh: 1: cd: can't cd to " + path, file=sys.stderr)
    print("prokop:remote-workdir-missing", file=sys.stderr)
    sys.exit(1)

try:
    completed = subprocess.run(
        argv,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
except FileNotFoundError:
    print("fake ssh: команда не найдена: " + " ".join(argv), file=sys.stderr)
    sys.exit(127)

sys.stdout.write(completed.stdout or "")
sys.stderr.write(completed.stderr or "")
sys.exit(completed.returncode)
'''

#: Команда, которую политика детектирует как разрушительную.
DENY_COMMAND = "rm -rf /"


# --- вспомогательное ------------------------------------------------------


def _calls(log: Path) -> list[list[str]]:
    if not log.exists():
        return []
    return [
        json.loads(line)
        for line in log.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _setup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    ssh_bin: Optional[list[str]] = None,
    **ssh: Any,
) -> tuple[Path, Path, Path]:
    """Профиль ``type: ssh`` с фейковым клиентом; вернуть workspace, скрипт, лог."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    script = tmp_path / "fake_ssh.py"
    script.write_text(FAKE_CLI, encoding="utf-8")
    section = {
        "type": "ssh",
        "enabled": enabled,
        "ssh": {
            "host": "fake.example.com",
            "remote_workdir": "/srv/w",
            "ssh_bin": ssh_bin or [sys.executable, str(script)],
            **ssh,
        },
    }
    root = tmp_path / "profiles"
    home = root / "ssh"
    home.mkdir(parents=True)
    save_config(Config.from_dict({"backends": section}), home)
    monkeypatch.setenv(home_mod.ENV_HOME, str(root))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "ssh")
    monkeypatch.setenv("PROKOP_WORKSPACE", str(workspace))
    home_mod.reset_cache()
    return workspace, script, script.with_name("calls.jsonl")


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


def test_profile_builds_ssh_backend(tmp_path, monkeypatch):
    workspace, _, _ = _setup(tmp_path, monkeypatch, user="deploy", port=2222)

    backend = backend_from_profile(workdir=str(workspace), timeout=7)

    assert backend.name == "ssh"
    assert backend.timeout == 7
    assert backend.options.user == "deploy"
    assert backend.options.port == 2222
    assert backend.options.remote_workdir == "/srv/w"


def test_ssh_profile_runs_command_through_fake_client(tmp_path, monkeypatch):
    workspace, _, log = _setup(tmp_path, monkeypatch)

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('в-ssh')"],
            cwd=str(workspace),
        )
    )

    assert payload["ok"] is True
    assert payload["backend"] == "ssh"
    assert "в-ssh" in payload["output"]

    calls = _calls(log)
    assert len(calls) == 1
    args = calls[0]
    assert args[0] == "-T"
    assert "BatchMode=yes" in args
    assert "StrictHostKeyChecking=yes" in args
    assert "-p" in args
    # после хоста ровно один элемент: собранная удалённая команда
    assert len(args) - args.index("fake.example.com") - 1 == 1
    assert args[-1].startswith(
        "cd /srv/w || { echo prokop:remote-workdir-missing >&2 ; exit 1 ; } "
        "&& exec "
    )
    assert "print" in args[-1]


def test_missing_remote_directory_through_profile(tmp_path, monkeypatch):
    """Локальный каталог есть, на «удалённой стороне» нет → отдельная ошибка."""
    workspace, _, log = _setup(tmp_path, monkeypatch)
    backend = backend_from_profile(workdir=str(workspace), timeout=5)
    ghost = workspace / "ghost"
    ghost.mkdir()
    ghost.rmdir()

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv([sys.executable, "-c", "print(1)"], cwd=str(ghost))

    assert "удалённый рабочий каталог не найден: /srv/w/ghost" in str(exc.value)
    assert "воркспейс не синхронизирован" in str(exc.value)
    assert len(_calls(log)) == 1


def test_ssh_disabled_does_not_fall_back_to_local(tmp_path, monkeypatch):
    workspace, _, log = _setup(tmp_path, monkeypatch, enabled=False)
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


def test_missing_client_is_structured_error_without_local_fallback(
    tmp_path, monkeypatch
):
    workspace, _, log = _setup(
        tmp_path, monkeypatch, ssh_bin=["prokop-no-such-ssh-binary"]
    )
    marker = workspace / "local_marker"

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", f"open(r'{marker}', 'w').close()"],
            cwd=str(workspace),
        )
    )

    assert payload["ok"] is False
    assert "не удалось запустить ssh" in payload["error"]
    assert "backends.ssh" in payload["hint"]
    assert _calls(log) == []
    assert not marker.exists()


def test_only_configured_client_is_started(tmp_path, monkeypatch):
    """Реальный ssh не запускается: по PATH его нет, клиент берётся из секции."""
    empty_path = tmp_path / "empty-path"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    workspace, _, log = _setup(tmp_path, monkeypatch)

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('только фейк')"],
            cwd=str(workspace),
        )
    )

    assert payload["ok"] is True
    assert payload["backend"] == "ssh"
    assert "только фейк" in payload["output"]
    assert len(_calls(log)) == 1


def test_env_is_rejected_and_secret_stays_out_of_calls(tmp_path, monkeypatch):
    workspace, _, log = _setup(tmp_path, monkeypatch)
    backend = backend_from_profile(workdir=str(workspace), timeout=5)

    with pytest.raises(InfrastructureError) as exc:
        backend.run_argv(
            [sys.executable, "-c", "print('нет')"],
            cwd=str(workspace),
            env={"TOKEN": "s3cr3t"},
        )

    message = str(exc.value)
    assert "не передаёт окружение" in message
    assert "s3cr3t" not in message
    assert _calls(log) == []
    log_text = log.read_text(encoding="utf-8") if log.exists() else ""
    assert "s3cr3t" not in log_text


# --- политика остаётся до бэкенда -----------------------------------------


def test_denied_command_is_not_sent_to_ssh(tmp_path, monkeypatch, policy):
    workspace, _, log = _setup(tmp_path, monkeypatch)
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


def test_until_bash_uses_ssh_backend(tmp_path, monkeypatch, policy):
    _, _, log = _setup(tmp_path, monkeypatch)
    audit = AuditLog(tmp_path / "audit", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)

    runner = GraphRunner(None)
    code, output = asyncio.run(
        runner._run_bash([sys.executable, "-c", "print('условие')"])
    )

    assert code == 0
    assert "условие" in output
    calls = _calls(log)
    assert calls and calls[0][0] == "-T"
    assert calls[0][-1].startswith(
        "cd /srv/w || { echo prokop:remote-workdir-missing >&2 ; exit 1 ; } "
        "&& exec "
    )


def test_until_bash_denied_is_not_sent_to_ssh(tmp_path, monkeypatch, policy):
    _, _, log = _setup(tmp_path, monkeypatch)
    audit = AuditLog(tmp_path / "audit", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)

    runner = GraphRunner(None)
    with pytest.raises(BashConditionError) as exc:
        asyncio.run(runner._run_bash(["rm", "-rf", "/"]))

    assert "запрещена политикой" in str(exc.value)
    assert _calls(log) == []


# --- диагностика ----------------------------------------------------------


def test_doctor_check_reports_configured_ssh(tmp_path, monkeypatch):
    workspace, script, log = _setup(tmp_path, monkeypatch, user="deploy")
    config = Config.from_dict(
        {
            "backends": {
                "type": "ssh",
                "ssh": {
                    "host": "fake.example.com",
                    "user": "deploy",
                    "remote_workdir": "/srv/w",
                    "ssh_bin": [sys.executable, str(script)],
                },
            }
        }
    )
    ctx = Context(
        home=tmp_path / "home",
        profile="ssh",
        env={},
        stdin=io.StringIO(),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: config,
    )

    ok, detail = _ssh_check(ctx, config)

    assert ok is True
    assert detail == (
        "deploy@fake.example.com:22, ключ agent, known_hosts yes, "
        "remote_workdir /srv/w"
    )
    # проба разбирает конфигурацию клиента и не открывает соединение
    assert _calls(log)[-1][-2:] == ["-G", "fake.example.com"]
    assert workspace.exists()
