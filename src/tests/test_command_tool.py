"""Инструмент ``run_command``: набор ``coding``, argv без оболочки, политика.

Проверяется: регистрация только в ``coding`` (не в ``core``), исполнение
разрешённой команды через argv, отказ на shell-метасимволах, ограничение
``cwd`` рабочим корнем, отказ ``DENY`` без запуска, подтверждение ``ASK``
(отказ и разрешение), маскировка секретов в журнале и эскалация
разрушительных команд (не ``ALLOW``).
"""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from prokop.security import audit as audit_mod
from prokop.security import policy as policy_mod
from prokop.security.audit import AuditLog
from prokop.security.policy import Decision
from prokop.tools.command import (
    SCHEMA,
    TOOLSET,
    TOOL_NAME,
    handle_run_command,
    register_tools,
)
from prokop.tools.dispatcher import TOOL_ERROR_MARKER, handle_function_call
from prokop.tools.registry import ToolRegistry, get_registry, register, reset_registry
from prokop.tools.toolsets import get_tool_definitions, resolve_toolset

#: Команда, которую детектор опасных команд помечает как «нужно одобрение».
ASK_COMMAND = "echo eval"

#: Команды из жёсткого блок-листа: запрещены всегда.
DENY_COMMANDS = ("rm -rf /", "rm -rf /*", "find / -delete")

#: Разрушительные команды: не ``ALLOW`` ни при каких настройках.
DESTRUCTIVE = (
    "rm -rf //",
    'rm -rf "/"',
    "rm -rf /*",
    "rm -rf ~",
    "find / -delete",
    "python -c \"import shutil; shutil.rmtree('/')\"",
    "echo e''val",
)


@pytest.fixture()
def registry():
    """Свежий реестр с зарегистрированным ``run_command``."""
    reset_registry()
    register_tools()
    yield get_registry()
    reset_registry()


@pytest.fixture(autouse=True)
def default_policy(monkeypatch):
    """Политика без пользовательских allow/deny: решения детерминированы."""
    monkeypatch.setattr(
        policy_mod, "get_policy", lambda: policy_mod.SecurityPolicy()
    )


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    """Рабочий корень инструмента: ``cwd`` вне него запрещён."""
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


def _schemas(names: list[str], registry: ToolRegistry) -> set[str]:
    return {
        schema["function"]["name"]
        for schema in get_tool_definitions(names, registry=registry)
    }


def _stub_registry() -> ToolRegistry:
    """Реестр с заглушкой обработчика: политику проверяем без исполнения."""
    reg = ToolRegistry()
    register(TOOL_NAME, TOOLSET, SCHEMA, lambda **_: json.dumps({"ok": True}), registry=reg)
    return reg


def test_run_command_is_in_coding_not_core(registry):
    tool = registry.get(TOOL_NAME)

    assert tool is not None
    assert tool.toolset == TOOLSET == "coding"
    assert TOOL_NAME in resolve_toolset("coding")
    assert TOOL_NAME not in resolve_toolset("core")
    assert TOOL_NAME in _schemas(["coding"], registry)
    assert TOOL_NAME not in _schemas(["core"], registry)


def test_run_command_module_is_in_registrars():
    """Регистратор модуля подключён к общей сборке инструментов."""
    from prokop.tools.toolsets import TOOL_REGISTRARS

    assert ("prokop.tools.command", "register_tools") in TOOL_REGISTRARS


def test_allowed_command_executes_and_is_audited(
    registry, workspace, tmp_path, monkeypatch
):
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)
    argv = [sys.executable, "-c", "print('run-ok')"]

    result = asyncio.run(
        handle_function_call(
            TOOL_NAME,
            {"command": argv, "cwd": str(workspace)},
            registry=registry,
        )
    )

    payload = json.loads(result)
    assert payload["ok"] is True
    assert payload["exit_code"] == 0
    assert "run-ok" in payload["output"]

    rows = [
        json.loads(line)
        for line in audit.path().read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["decision"] == "allow"
    assert rows[-1]["source"] == f"tool:{TOOL_NAME}"
    assert rows[-1]["subject"] == " ".join(argv)


@pytest.mark.parametrize("command", DENY_COMMANDS)
def test_denied_command_is_not_executed(command, registry, tmp_path, monkeypatch):
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return json.dumps({"ok": True})

    reg = ToolRegistry()
    register(TOOL_NAME, TOOLSET, SCHEMA, spy, registry=reg)

    result = asyncio.run(
        handle_function_call(TOOL_NAME, {"command": command}, registry=reg)
    )

    assert TOOL_ERROR_MARKER in result
    assert "запрещена политикой" in result
    assert calls == []
    rows = [
        json.loads(line)
        for line in audit.path().read_text(encoding="utf-8").splitlines()
    ]
    assert rows[-1]["decision"] == "deny"


def test_ask_command_requires_approval(registry):
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return json.dumps({"ok": True})

    reg = ToolRegistry()
    register(TOOL_NAME, TOOLSET, SCHEMA, spy, registry=reg)
    seen: list[tuple[str, str]] = []

    async def deny(name: str, command: str) -> bool:
        seen.append((name, command))
        return False

    refused = asyncio.run(
        handle_function_call(
            TOOL_NAME, {"command": ASK_COMMAND}, registry=reg, approval=deny
        )
    )

    assert TOOL_ERROR_MARKER in refused
    assert "не одобрена" in refused
    assert seen == [(TOOL_NAME, ASK_COMMAND)]
    assert calls == []


def test_approved_ask_command_executes(registry):
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return json.dumps({"ok": True})

    reg = ToolRegistry()
    register(TOOL_NAME, TOOLSET, SCHEMA, spy, registry=reg)

    async def allow(name: str, command: str) -> bool:
        return True

    result = asyncio.run(
        handle_function_call(
            TOOL_NAME, {"command": ASK_COMMAND}, registry=reg, approval=allow
        )
    )

    assert json.loads(result) == {"ok": True}
    assert calls == [{"command": ASK_COMMAND}]


@pytest.mark.parametrize(
    "command",
    [
        "echo hi; rm -rf /",
        "echo hi | cat",
        "echo `whoami`",
        "echo $(whoami)",
        "echo hi > out.txt",
        "echo hi\nls",
    ],
)
def test_shell_metacharacters_are_refused(command, workspace):
    payload = json.loads(handle_run_command(command=command, cwd=str(workspace)))

    assert payload["ok"] is False
    assert "метасимвол" in payload["error"]


def test_cwd_outside_workspace_is_refused(workspace, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('nope')"], cwd=str(outside)
        )
    )

    assert payload["ok"] is False
    assert "вне рабочего корня" in payload["error"]


def test_parent_cwd_is_refused(workspace):
    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('nope')"], cwd=".."
        )
    )

    assert payload["ok"] is False
    assert "вне рабочего корня" in payload["error"]


def test_missing_cwd_is_not_created(workspace):
    target = workspace / "nested" / "new"

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('nope')"], cwd=str(target)
        )
    )

    assert payload["ok"] is False
    assert "не найден" in payload["error"]
    assert not target.exists()


def test_relative_cwd_is_resolved_inside_workspace(workspace):
    (workspace / "sub").mkdir()

    payload = json.loads(
        handle_run_command(
            command=[sys.executable, "-c", "print('in-sub')"], cwd="sub"
        )
    )

    assert payload["ok"] is True
    assert "in-sub" in payload["output"]


def test_audit_masks_secrets(registry, tmp_path, monkeypatch):
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)
    command = "deploy --token=supersecret123 API_KEY=abcdef"

    asyncio.run(
        handle_function_call(TOOL_NAME, {"command": command}, registry=_stub_registry())
    )

    rows = [
        json.loads(line)
        for line in audit.path().read_text(encoding="utf-8").splitlines()
    ]
    subject = rows[-1]["subject"]
    assert "supersecret123" not in subject
    assert "abcdef" not in subject
    assert "***" in subject


@pytest.mark.parametrize("command", DESTRUCTIVE)
def test_destructive_commands_are_not_allowed(command):
    decision = policy_mod.SecurityPolicy().check_command(command)

    assert decision.decision is not Decision.ALLOW
