"""Инструмент ``run_command``: набор ``coding`` и политика команд.

Проверяется: регистрация только в ``coding`` (не в ``core``), исполнение
разрешённой команды, отказ ``DENY`` без запуска, подтверждение ``ASK``
(отказ и разрешение) и запись решения в журнал безопасности.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from prokop.security import audit as audit_mod
from prokop.security import policy as policy_mod
from prokop.security.audit import AuditLog
from prokop.tools.command import SCHEMA, TOOLSET, TOOL_NAME, register_tools
from prokop.tools.dispatcher import TOOL_ERROR_MARKER, handle_function_call
from prokop.tools.registry import ToolRegistry, get_registry, register, reset_registry
from prokop.tools.toolsets import get_tool_definitions, resolve_toolset

#: Команда, которую детектор опасных команд помечает как «нужно одобрение».
ASK_COMMAND = "echo eval"

#: Команда из жёсткого блок-листа: запрещена всегда.
DENY_COMMAND = "rm -rf /"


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


def _schemas(names: list[str], registry: ToolRegistry) -> set[str]:
    return {
        schema["function"]["name"]
        for schema in get_tool_definitions(names, registry=registry)
    }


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


def test_allowed_command_executes_and_is_audited(registry, tmp_path, monkeypatch):
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)

    result = asyncio.run(
        handle_function_call(
            TOOL_NAME,
            {"command": "echo run-ok", "cwd": str(tmp_path)},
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
    assert rows[-1]["subject"] == "echo run-ok"


def test_denied_command_is_not_executed(registry, tmp_path, monkeypatch):
    audit = AuditLog(tmp_path / "audit-home", enabled=True)
    monkeypatch.setattr(audit_mod, "get_audit", lambda: audit)
    calls: list[dict] = []

    def spy(**kwargs):
        calls.append(kwargs)
        return json.dumps({"ok": True})

    reg = ToolRegistry()
    register(TOOL_NAME, TOOLSET, SCHEMA, spy, registry=reg)

    result = asyncio.run(
        handle_function_call(TOOL_NAME, {"command": DENY_COMMAND}, registry=reg)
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
