"""Тесты состояния гейтвея: курсоры, события, сессии, атомарная запись.

Проверяется контракт файла ``<дом>/gateway/state.json``: битый JSON — пустое
состояние без исключения, запись атомарна (после сохранения нет ``*.tmp``),
кольцо событий ограничено, секретов в файле нет, профили изолированы.
"""

from __future__ import annotations

import json

from prokop import paths
from prokop.gateway.state import (
    LOCK_FILENAME,
    MAX_SEEN,
    STATE_FILENAME,
    STATUS_IDLE,
    STATUS_PENDING,
    STATUS_RUNNING,
    GatewayState,
    lock_path,
    state_path,
)


def read_json(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# --- путь и профили -------------------------------------------------------


def test_state_path_lives_in_gateway_dir(home):
    assert paths.GATEWAY_DIR == "gateway"
    assert paths.resolve_gateway_path() == home / "test" / "gateway"
    assert state_path() == home / "test" / "gateway" / STATE_FILENAME
    assert lock_path() == home / "test" / "gateway" / LOCK_FILENAME


def test_profiles_have_separate_files(home):
    first = paths.resolve_gateway_path("alpha")
    second = paths.resolve_gateway_path("beta")
    assert first != second
    assert state_path("alpha") != state_path("beta")
    assert lock_path("alpha") != lock_path("beta")
    assert state_path("alpha").parent == first


# --- чтение и запись ------------------------------------------------------


def test_load_missing_file_is_empty(tmp_path):
    state = GatewayState.load(tmp_path / "нет.json")
    assert state.version == 1
    assert state.cursors == {}
    assert state.seen == []
    assert state.sessions == {}
    assert state.stats == {}
    assert state.pending_count() == 0


def test_load_broken_json_is_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{это не json", encoding="utf-8")
    assert GatewayState.load(path).cursors == {}


def test_load_json_with_foreign_shape_is_empty(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('["список"]', encoding="utf-8")
    assert GatewayState.load(path).seen == []


def test_load_partial_file_fills_defaults(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"cursors": {"telegram": 5}}', encoding="utf-8")
    state = GatewayState.load(path)
    assert state.cursor_for("telegram") == 5
    assert state.profile == "default"
    assert state.pid is None
    assert state.seen == []


def test_save_and_load_roundtrip(tmp_path):
    path = tmp_path / "gateway" / "state.json"
    state = GatewayState(profile="test", pid=4242, started_at="2026-12-14T10:00:00+00:00")
    state.set_cursor("telegram", 42)
    state.remember_event("tg:1")
    state.mark_pending("telegram:dm:100", "остановка")
    state.bump("events", 3)
    state.save(path)

    loaded = GatewayState.load(path)
    assert loaded.profile == "test"
    assert loaded.pid == 4242
    assert loaded.started_at == "2026-12-14T10:00:00+00:00"
    assert loaded.cursor_for("telegram") == 42
    assert loaded.is_seen("tg:1") is True
    assert loaded.session_status("telegram:dm:100") == STATUS_PENDING
    assert loaded.stats["events"] == 3


def test_save_leaves_no_tmp_files(tmp_path):
    path = tmp_path / "gateway" / "state.json"
    state = GatewayState()
    state.set_cursor("telegram", 1)
    state.save(path)

    assert path.exists()
    assert [item.name for item in path.parent.iterdir()] == [STATE_FILENAME]


def test_save_overwrites_atomically(tmp_path):
    path = tmp_path / "state.json"
    GatewayState(profile="one").save(path)
    GatewayState(profile="two").save(path)

    assert read_json(path)["profile"] == "two"
    assert list(tmp_path.iterdir()) == [path]


# --- секреты --------------------------------------------------------------


def test_cursor_secrets_are_not_written(tmp_path):
    path = tmp_path / "state.json"
    state = GatewayState()
    state.set_cursor(
        "vk",
        {
            "ts": 77,
            "server": "https://lp.example/wh1",
            "key": "SECRET-POLL-KEY",
            "access_token": "SECRET-TOKEN",
        },
    )
    state.save(path)

    raw = path.read_text(encoding="utf-8")
    assert "SECRET" not in raw
    saved = read_json(path)
    assert saved["cursors"]["vk"]["ts"] == 77
    assert saved["cursors"]["vk"]["server"] == "https://lp.example/wh1"
    assert "key" not in saved["cursors"]["vk"]
    assert "access_token" not in saved["cursors"]["vk"]


def test_state_has_no_token_field():
    state = GatewayState()
    assert "token" not in state.to_dict()
    assert not [name for name in dir(state) if "token" in name.lower()]


def test_foreign_secrets_in_file_are_dropped_on_load(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(
        json.dumps({"cursors": {"vk": {"ts": 5, "key": "SECRET"}}}), encoding="utf-8"
    )
    assert GatewayState.load(path).cursor_for("vk") == {"ts": 5}


# --- кольцо событий -------------------------------------------------------


def test_remember_event_reports_novelty():
    state = GatewayState()
    assert state.remember_event("e1") is True
    assert state.remember_event("e1") is False
    assert state.is_seen("e1") is True
    assert state.is_seen("e2") is False


def test_seen_ring_is_limited_to_max():
    state = GatewayState()
    for index in range(MAX_SEEN + 50):
        state.remember_event(f"e{index}")

    assert len(state.seen) == MAX_SEEN
    assert state.seen[0] == "e50"
    assert state.seen[-1] == f"e{MAX_SEEN + 49}"


def test_seen_ring_is_limited_after_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    state = GatewayState()
    for index in range(MAX_SEEN + 10):
        state.remember_event(f"e{index}")
    state.save(path)

    assert len(read_json(path)["seen"]) == MAX_SEEN
    assert len(GatewayState.load(path).seen) == MAX_SEEN


# --- сессии ---------------------------------------------------------------


def test_mark_running_idle_pending():
    state = GatewayState()
    state.mark_running("telegram:dm:1")
    assert state.session_status("telegram:dm:1") == STATUS_RUNNING

    state.mark_idle("telegram:dm:1")
    assert state.session_status("telegram:dm:1") == STATUS_IDLE

    state.mark_pending("telegram:dm:1", reason="дренаж")
    assert state.session_status("telegram:dm:1") == STATUS_PENDING
    assert state.sessions["telegram:dm:1"]["reason"] == "дренаж"
    assert state.sessions["telegram:dm:1"]["since"]


def test_pending_list_and_count():
    state = GatewayState()
    state.mark_pending("b:dm:2")
    state.mark_pending("a:dm:1")
    state.mark_idle("c:dm:3")

    assert state.list_pending() == ["a:dm:1", "b:dm:2"]
    assert state.pending_count() == 2


def test_session_status_of_unknown_session_is_none():
    assert GatewayState().session_status("нет-такой") is None


def test_sessions_survive_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    state = GatewayState()
    state.mark_pending("telegram:group:-100", "ход не уложился в окно")
    state.save(path)

    loaded = GatewayState.load(path)
    assert loaded.list_pending() == ["telegram:group:-100"]
    assert loaded.sessions["telegram:group:-100"]["reason"] == "ход не уложился в окно"


# --- статистика -----------------------------------------------------------


def test_bump_counts():
    state = GatewayState()
    assert state.bump("events") == 1
    assert state.bump("events", 2) == 3
    assert state.stats == {"events": 3}


def test_from_dict_ignores_broken_stats(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"stats": {"events": "мусор", "turns": 2}}), encoding="utf-8")
    assert GatewayState.load(path).stats == {"turns": 2}
