"""Шаблоны systemd-юнитов: минимальные привилегии и запрет секретов в юнитах."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / "deploy" / "systemd"

HARDENING = {
    "UMask": "0077",
    "NoNewPrivileges": "yes",
    "ProtectSystem": "strict",
    "ProtectHome": "yes",
    "PrivateTmp": "yes",
    "PrivateDevices": "yes",
    "ProtectKernelTunables": "yes",
    "ProtectKernelModules": "yes",
    "ProtectKernelLogs": "yes",
    "ProtectControlGroups": "yes",
    "ProtectClock": "yes",
    "ProtectHostname": "yes",
    "RestrictSUIDSGID": "yes",
    "RestrictRealtime": "yes",
    "RestrictNamespaces": "yes",
    "LockPersonality": "yes",
    "RestrictAddressFamilies": "AF_UNIX AF_INET AF_INET6",
    "CapabilityBoundingSet": "",
    "AmbientCapabilities": "",
    "SystemCallArchitectures": "native",
}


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


def _assert_hardening(unit: dict[str, str]) -> None:
    for key, expected in HARDENING.items():
        assert key in unit, f"в юните нет обязательной директивы {key}"
        assert unit[key] == expected, f"{key}={unit[key]!r}, ожидалось {expected!r}"


def test_gateway_service_runs_unprivileged_with_hardening():
    unit = _parse("prokop-gateway.service")
    assert unit["User"] == "prokop"
    assert unit["Group"] == "prokop"
    assert unit["WorkingDirectory"] == "/opt/prokop"
    assert "PROKOP_HOME=/var/lib/prokop/home" in unit["Environment"]
    assert unit["EnvironmentFile"].startswith("/etc/prokop/")
    assert unit["ReadWritePaths"] == "/var/lib/prokop/home"
    _assert_hardening(unit)


def test_proxy_service_runs_as_separate_user_and_writes_only_logs():
    unit = _parse("gigachat-proxy.service")
    assert unit["User"] == "prokop-proxy"
    assert unit["Group"] == "prokop-proxy"
    assert unit["User"] != _parse("prokop-gateway.service")["User"]
    assert unit["WorkingDirectory"] == "/opt/gigachat-proxy"
    assert unit["ReadWritePaths"] == "/opt/gigachat-proxy/logs"
    _assert_hardening(unit)


def test_unit_templates_contain_no_secret_values():
    for path in sorted(UNITS.glob("*.service")):
        text = path.read_text(encoding="utf-8")
        assert not re.search(
            r"(?i)(api[_-]?key|token|password|secret)\s*[=:]\s*\S{6,}", text
        )
