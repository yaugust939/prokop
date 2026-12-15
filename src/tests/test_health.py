"""Тесты состояния здоровья провайдеров/ключей (``providers/health.py``)."""

from __future__ import annotations

import json
import logging

from prokop.providers.errors import key_id_of
from prokop.providers.health import (
    HEALTH_VERSION,
    HealthState,
    ProviderHealth,
)

KEY = "sk-health-canary-secret-123456"


def test_provider_health_dataclass_snapshot_defaults():
    record = ProviderHealth(provider="deepseek")
    snapshot = record.snapshot(now=100.0)
    assert snapshot == {
        "state": "ok",
        "cooldown_until": None,
        "failures": 0,
        "last_category": None,
        "keys": {},
    }


def test_health_state_defaults_empty_and_no_file(tmp_path):
    path = tmp_path / "health.json"
    state = HealthState(path=path, now_fn=lambda: 100.0)
    assert state.providers == {}
    snap = state.snapshot()
    assert snap["version"] == HEALTH_VERSION == 1
    assert snap["providers"] == {}
    assert not path.exists(), "загрузка не создаёт файл"


def test_mark_provider_failure_doubles_cooldown_up_to_cap(tmp_path):
    now = {"t": 100.0}
    state = HealthState(path=tmp_path / "health.json", now_fn=lambda: now["t"])
    first = state.mark_provider_failure(
        "primary", "transient", cooldown_s=60.0, max_cooldown_s=200.0
    )
    assert first == 160.0
    second = state.mark_provider_failure(
        "primary", "transient", cooldown_s=60.0, max_cooldown_s=200.0
    )
    assert second == 100.0 + 120.0
    third = state.mark_provider_failure(
        "primary", "transient", cooldown_s=60.0, max_cooldown_s=200.0
    )
    assert third == 100.0 + 200.0, "удвоение упирается в max_cooldown_s"
    snap = state.snapshot()["providers"]["primary"]
    assert snap["state"] == "cooldown"
    assert snap["failures"] == 3
    assert snap["last_category"] == "transient"
    assert state.in_cooldown("primary") is True
    assert state.cooldown_remaining("primary") == 200.0

    # После кулдауна провайдер доступен, а успех сбрасывает пометку.
    now["t"] = 301.0
    assert state.in_cooldown("primary") is False
    assert state.cooldown_remaining("primary") == 0.0
    state.mark_provider_ok("primary")
    snap = state.snapshot()["providers"]["primary"]
    assert snap["state"] == "ok"
    assert snap["failures"] == 0
    assert snap["last_category"] is None


def test_keys_stored_only_by_key_id(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="prokop.providers.health")
    path = tmp_path / "health.json"
    state = HealthState(path=path, now_fn=lambda: 100.0)
    key_id = key_id_of(KEY)
    state.mark_key_rate_limited("primary", key_id, retry_after=7.0, cap_s=60.0)
    state.mark_key_auth_failed("primary", key_id)
    snap = state.snapshot()["providers"]["primary"]["keys"][key_id]
    assert snap["state"] == "disabled"
    assert snap["last_category"] == "auth"

    state.mark_key_rate_limited("primary", key_id, retry_after=7.0, cap_s=60.0)
    snap = state.snapshot()["providers"]["primary"]["keys"][key_id]
    assert snap["state"] == "cooldown"
    assert snap["cooldown_until"] == 107.0

    state.mark_key_ok("primary", key_id)
    snap = state.snapshot()["providers"]["primary"]["keys"][key_id]
    assert snap["state"] == "ok"
    assert snap["failures"] == 0

    text = path.read_text(encoding="utf-8")
    assert KEY not in text
    assert KEY not in repr(state.snapshot())
    assert KEY not in caplog.text


def test_save_is_atomic_valid_json_v1(tmp_path):
    path = tmp_path / "nested" / "state" / "health.json"
    state = HealthState(path=path, now_fn=lambda: 100.0)
    state.mark_provider_ok("deepseek")
    state.mark_key_auth_failed("deepseek", key_id_of(KEY))
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == 1
    assert data["providers"]["deepseek"]["state"] == "ok"
    assert data["providers"]["deepseek"]["keys"][key_id_of(KEY)]["state"] == "disabled"
    assert not list(path.parent.glob("*.tmp")), "временный файл убран"


def test_load_roundtrip_other_process(tmp_path):
    path = tmp_path / "health.json"
    first = HealthState(path=path, now_fn=lambda: 100.0)
    first.mark_key_auth_failed("deepseek", key_id_of(KEY))
    second = HealthState(path=path, now_fn=lambda: 100.0)
    snapshot = second.snapshot()
    assert snapshot["providers"]["deepseek"]["state"] == "ok"
    assert snapshot["providers"]["deepseek"]["keys"][key_id_of(KEY)]["state"] == "disabled"


def test_corrupt_or_missing_file_gives_empty_state_with_warning(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="prokop.providers.health")
    missing = tmp_path / "missing.json"
    state = HealthState(path=missing, now_fn=lambda: 1.0)
    assert state.providers == {}
    # Отсутствие файла — штатное состояние (debug, без warning на каждый запуск).
    assert not [rec for rec in caplog.records if rec.levelno >= logging.WARNING]

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{не json", encoding="utf-8")
    caplog.clear()
    state = HealthState(path=corrupt, now_fn=lambda: 1.0)
    assert state.providers == {}
    assert any("health" in rec.message.lower() for rec in caplog.records)

    wrong_version = tmp_path / "v2.json"
    wrong_version.write_text(json.dumps({"version": 2, "providers": {}}), encoding="utf-8")
    caplog.clear()
    state = HealthState(path=wrong_version, now_fn=lambda: 1.0)
    assert state.providers == {}
    assert any("версия" in rec.message.lower() for rec in caplog.records)


def test_save_failure_keeps_memory_state_and_does_not_raise(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="prokop.providers.health")
    blocked = tmp_path / "blocked"
    blocked.write_text("файл вместо каталога", encoding="utf-8")
    state = HealthState(path=blocked / "health.json", now_fn=lambda: 100.0)
    state.mark_provider_failure("primary", "transient", cooldown_s=60.0, max_cooldown_s=600.0)
    assert state.save_errors >= 1
    snap = state.snapshot()["providers"]["primary"]
    assert snap["state"] == "cooldown", "состояние осталось в памяти"
    assert snap["failures"] == 1
    assert any("health" in rec.message.lower() for rec in caplog.records)


def test_persist_false_never_touches_disk(tmp_path):
    state = HealthState(path=None, persist=False, now_fn=lambda: 1.0)
    state.mark_provider_ok("primary")
    assert state.path is None
    assert state.save() is True
    assert state.snapshot()["providers"]["primary"]["state"] == "ok"
