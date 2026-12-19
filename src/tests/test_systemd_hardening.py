"""Шаблоны systemd-юнитов: минимальные привилегии и запрет секретов в юнитах."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "deploy" / "systemd"


def _parse(name: str) -> dict[str, str]:
    text = (UNITS / name).read_text(encoding="utf-8")
    data: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "[", ";")) or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if key == "Environment" and key in data:
            data[key] = data[key] + " " + value
        else:
            data[key] = value
    return data


def test_gateway_service_runs_unprivileged_with_hardening():
    unit = _parse("prokop-gateway.service")
    assert unit["User"] == "prokop"
    assert unit["Group"] == "prokop"
    assert unit["WorkingDirectory"] == "/opt/prokop"
    assert "PROKOP_HOME=/var/lib/prokop/home" in unit["Environment"]
    assert unit["EnvironmentFile"].startswith("/etc/prokop/")
    assert unit["UMask"] == "0077"
    assert unit["NoNewPrivileges"] == "yes"
    assert unit["ProtectSystem"] == "strict"
    assert unit["ReadWritePaths"] == "/var/lib/prokop/home"
    assert unit["ProtectHome"] in ("yes", "true")
    assert unit["PrivateTmp"] == "yes"
    assert unit["CapabilityBoundingSet"] == ""


def test_proxy_service_runs_as_separate_user_and_writes_only_logs():
    unit = _parse("gigachat-proxy.service")
    assert unit["User"] == "prokop-proxy"
    assert unit["Group"] == "prokop-proxy"
    assert unit["User"] != _parse("prokop-gateway.service")["User"]
    assert unit["WorkingDirectory"] == "/opt/gigachat-proxy"
    assert unit["ReadWritePaths"] == "/opt/gigachat-proxy/logs"
    assert unit["NoNewPrivileges"] == "yes"
    assert unit["ProtectSystem"] == "strict"
    assert unit["UMask"] == "0077"
    assert unit["CapabilityBoundingSet"] == ""


def test_unit_templates_contain_no_secret_values():
    for path in sorted(UNITS.glob("*.service")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(
            r"(?i)(api[_-]?key|token|password|secret)\s*[=:]\s*\S{6,}", text
        )
