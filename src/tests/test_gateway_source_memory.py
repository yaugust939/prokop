"""Интеграция памяти источников с гейтвеем MAX (T06, 0.19.0).

Без сети: реальный ``MaxAdapter`` поверх ``httpx.MockTransport`` и
``GatewayRuntime``. Проверяется: 2 сообщения от 2 авторов → ``sources.db``
(``source_key="max:group:<id>"``, ``title``, ``message_count=2``, 2 участника);
``chat_info`` ровно 1 HTTP-вызов (и после рестарта тоже); данные переживают
новый ``SourceStore``/``GatewayRuntime``; ``bot_added``/``bot_removed`` →
метки и события; ``TurnOrigin`` виден в ходе и сбрасывается; дренаж обновляет
саммари; при ``source_memory=None`` поведение прежнее.
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

import httpx
import pytest

from prokop import paths
from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.max import MaxAdapter
from prokop.gateway.origin import current_turn_origin
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.memory.settings import SourcesConfig
from prokop.memory.sources import SourceMemory, SourceStore

TOKEN = "max-test-token"
BOT = {"user_id": 999, "username": "prokop_bot", "name": "Prokop Bot"}


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    from prokop import home as home_mod

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "prokop_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    yield tmp_path / "prokop_home"
    home_mod.reset_cache()


class MaxRouter:
    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self.batches = [list(batch) for batch in batches]
        self.chat_info_calls = 0
        self.messages: list[dict[str, Any]] = []
        self.polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/me":
            return httpx.Response(200, json=dict(BOT))
        if request.method == "GET" and path == "/updates":
            self.polls += 1
            batch = self.batches.pop(0) if self.batches else []
            return httpx.Response(200, json={"updates": batch, "marker": self.polls})
        if request.method == "GET" and path.startswith("/chats/"):
            self.chat_info_calls += 1
            return httpx.Response(
                200,
                json={
                    "chat_id": -100,
                    "title": "Рабочая группа",
                    "type": "chat",
                    "participants_count": 5,
                },
            )
        if path.endswith("/actions"):
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path == "/messages":
            self.messages.append({"url": str(request.url)})
            return httpx.Response(
                200, json={"message": {"body": {"mid": f"sent-{len(self.messages)}"}}}
            )
        return httpx.Response(404, json={"message": "not found"})


def msg_update(
    text: str,
    *,
    chat_id: int = -100,
    chat_type: str = "chat",
    user_id: int = 42,
    name: str = "Иван",
    username: Optional[str] = "ivan",
    mid: str = "mid-1",
) -> dict[str, Any]:
    sender: dict[str, Any] = {"user_id": user_id, "name": name}
    if username is not None:
        sender["username"] = username
    return {
        "update_type": "message_created",
        "chat_id": chat_id,
        "message": {
            "sender": sender,
            "recipient": {"chat_id": chat_id, "chat_type": chat_type},
            "body": {"mid": mid, "text": text},
        },
    }


def make_source_memory() -> SourceMemory:
    db_path = paths.resolve_sources_path()
    return SourceMemory(
        SourceStore(db_path), config=SourcesConfig(enabled=True, chat_info=True)
    )


def make_runtime(adapter, turn, *, source_memory=None, summary_updater=None,
                 addressing=None, state=None):
    return GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=state or GatewayState(),
        authorizer=SenderGate(allow_all=True),
        addressing=addressing or AddressingPolicy(),
        guard=SessionGuard(mode=TurnMode.QUEUE),
        source_memory=source_memory,
        summary_updater=summary_updater,
    )


def recording_turn(reply: str = "ответ"):
    calls: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        calls.append((session, text))
        return reply

    return turn, calls


# --- MAX-группа: 2 автора, chat_info ровно 1 раз, рестарт -------------------


def test_max_group_two_authors_sources_and_single_chat_info():
    router = MaxRouter(
        [[
            msg_update(
                "@prokop_bot привет раз", user_id=42, name="Иван",
                username="ivan", mid="m1",
            ),
            msg_update(
                "@prokop_bot привет два", user_id=43, name="Пётр",
                username="petr", mid="m2",
            ),
        ]]
    )
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    memory = make_source_memory()
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory)
        asyncio.run(runtime.run(once=True))
    finally:
        memory.store.close()

    assert len(calls) == 2
    assert router.chat_info_calls == 1

    db_path = paths.resolve_sources_path()
    fresh = SourceMemory(SourceStore(db_path), config=SourcesConfig(enabled=True))
    try:
        source = fresh.get_source("max:group:-100")
        assert source is not None
        assert source["platform"] == "max"
        assert source["chat_type"] == "group"
        assert source["chat_id"] == "-100"
        assert source["title"] == "Рабочая группа"
        assert source["message_count"] == 2
        assert source["member_count"] == 5
        assert source["chat_info_at"] is not None
        participants = fresh.participants("max:group:-100")
        assert len(participants) == 2
        by_id = {p["user_id"]: p for p in participants}
        assert by_id["42"]["name"] == "Иван"
        assert by_id["42"]["username"] == "ivan"
        assert by_id["42"]["message_count"] == 1
        assert by_id["43"]["name"] == "Пётр"
        assert by_id["43"]["username"] == "petr"
        assert by_id["43"]["message_count"] == 1
        assert all(p["role"] == "unknown" for p in participants)
    finally:
        fresh.store.close()

    # Рестарт: новый адаптер/рантайм/хранилище, ещё одно сообщение в той же группе.
    router.batches.append([
        msg_update(
            "@prokop_bot после рестарта", user_id=42, name="Иван",
            username="ivan", mid="m3",
        )
    ])
    adapter2 = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    memory2 = make_source_memory()
    try:
        runtime2 = make_runtime(adapter2, turn, source_memory=memory2)
        asyncio.run(runtime2.run(once=True))
    finally:
        memory2.store.close()

    assert router.chat_info_calls == 1, "chat_info повторно не запрашивается"
    fresh2 = SourceMemory(SourceStore(db_path), config=SourcesConfig(enabled=True))
    try:
        source = fresh2.get_source("max:group:-100")
        assert source["message_count"] == 3
        assert source["title"] == "Рабочая группа"
        participants = fresh2.participants("max:group:-100")
        assert len(participants) == 2
        by_id = {p["user_id"]: p for p in participants}
        assert by_id["42"]["message_count"] == 2
        assert by_id["43"]["message_count"] == 1
    finally:
        fresh2.store.close()


def test_max_group_unaddressed_message_is_observed_but_no_turn():
    router = MaxRouter([[msg_update("просто болтовня", user_id=42)]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    memory = make_source_memory()
    try:
        runtime = make_runtime(
            adapter, turn, source_memory=memory,
            addressing=AddressingPolicy(require_mention=True),
        )
        asyncio.run(runtime.run(once=True))
        source = memory.get_source("max:group:-100")
        assert source is not None
        assert source["message_count"] == 1
        assert source["title"] is None  # chat_info только перед ходом
    finally:
        memory.store.close()
    assert calls == []
    # chat_info — только для адресованного хода (_process), не в _accept.
    assert router.chat_info_calls == 0


# --- bot_added / bot_removed ------------------------------------------------


def test_bot_added_and_removed_record_marks_and_events():
    router = MaxRouter([[
        {
            "update_type": "bot_added",
            "timestamp": 1737500130100,
            "chat_id": -300,
            "chat": {
                "chat_id": -300, "type": "chat",
                "title": "Новая группа", "participants_count": 7,
            },
            "user": {"user_id": 1, "username": "admin"},
        },
        {
            "update_type": "bot_removed",
            "timestamp": 1737500230100,
            "chat_id": -300,
            "chat": {"chat_id": -300, "type": "chat"},
        },
    ]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    memory = make_source_memory()
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory)
        asyncio.run(runtime.run(once=True))
        source = memory.get_source("max:group:-300")
        assert source is not None
        assert source["title"] == "Новая группа"
        assert source["member_count"] == 7
        assert source["bot_added_at"] is not None
        assert source["bot_removed_at"] is not None
        events = memory.events("max:group:-300")
        names = [item["event"] for item in events]
        assert names == ["bot_added", "bot_removed"]
    finally:
        memory.store.close()
    assert calls == [], "системные события не запускают ход"


# --- TurnOrigin, chat_info timeout, дренаж ----------------------------------


def test_turn_origin_bound_during_turn_and_reset_after():
    seen: list[Any] = []

    async def turn(session: str, text: str) -> str:
        seen.append(current_turn_origin())
        return "ответ"

    router = MaxRouter([[msg_update(
        "@prokop_bot вопрос", user_id=42, name="Иван", username="ivan", mid="m1"
    )]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    memory = make_source_memory()
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory)
        asyncio.run(runtime.run(once=True))
    finally:
        memory.store.close()
    assert len(seen) == 1
    origin = seen[0]
    assert origin is not None
    assert origin.platform == "max"
    assert origin.chat_type == "group"
    assert origin.chat_id == "-100"
    assert origin.user_id == "42"
    assert origin.name == "Иван"
    assert origin.username == "ivan"
    assert current_turn_origin() is None


def test_drain_calls_summary_updater_for_active_sessions():
    updated: list[str] = []

    def updater(session_id: str) -> None:
        updated.append(session_id)

    router = MaxRouter([[msg_update("@prokop_bot вопрос", mid="m1")]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    memory = make_source_memory()
    try:
        runtime = make_runtime(
            adapter, turn, source_memory=memory, summary_updater=updater
        )
        asyncio.run(runtime.run(once=True))
    finally:
        memory.store.close()
    assert calls
    assert "max:group:-100" in updated


def test_resume_pending_binds_origin_from_session_key():
    seen: list[Any] = []

    async def turn(session: str, text: str) -> str:
        seen.append(current_turn_origin())
        return "продолжено"

    router = MaxRouter([[]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    state = GatewayState()
    state.mark_pending("max:group:-400", "дренаж")
    memory = make_source_memory()
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory, state=state)
        asyncio.run(runtime.resume_pending())
    finally:
        memory.store.close()
    assert len(seen) == 1
    origin = seen[0]
    assert origin is not None
    assert (origin.platform, origin.chat_type, origin.chat_id) == (
        "max", "group", "-400"
    )
    assert current_turn_origin() is None


def test_chat_info_failure_marks_attempt_once():
    calls = {"chats": 0, "batches": [[msg_update("@prokop_bot вопрос", mid="m1")]]}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/me":
            return httpx.Response(200, json=dict(BOT))
        if request.method == "GET" and path == "/updates":
            batch = calls["batches"].pop(0) if calls["batches"] else []
            return httpx.Response(200, json={"updates": batch, "marker": 1})
        if request.method == "GET" and path.startswith("/chats/"):
            calls["chats"] += 1
            return httpx.Response(500, json={"message": "boom"})
        if path.endswith("/actions"):
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path == "/messages":
            return httpx.Response(200, json={"message": {"body": {"mid": "s1"}}})
        return httpx.Response(404, json={"message": "not found"})

    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    turn, calls_turn = recording_turn()
    memory = make_source_memory()
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory)
        asyncio.run(runtime.run(once=True))
        source = memory.get_source("max:group:-100")
        assert source is not None
        assert source["chat_info_at"] is not None  # попытка отмечена
        assert source["title"] is None
    finally:
        memory.store.close()
    assert calls_turn, "сбой chat_info не роняет ход"
    assert calls["chats"] == 1


# --- source_memory=None: поведение не меняется ------------------------------


def test_source_memory_none_keeps_behavior_and_creates_no_sources_db():
    router = MaxRouter([[msg_update("@prokop_bot привет", mid="m1")]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    runtime = make_runtime(adapter, turn, source_memory=None)
    asyncio.run(runtime.run(once=True))
    assert calls == [("max:group:-100", "@prokop_bot привет")]
    assert router.chat_info_calls == 0
    assert not paths.resolve_sources_path().exists()


def test_source_memory_disabled_does_not_query_chat_info():
    router = MaxRouter([[msg_update("@prokop_bot привет", mid="m1")]])
    adapter = MaxAdapter(
        TOKEN, client=httpx.AsyncClient(transport=httpx.MockTransport(router))
    )
    turn, calls = recording_turn()
    memory = SourceMemory(
        SourceStore(paths.resolve_sources_path()),
        config=SourcesConfig(enabled=False),
    )
    try:
        runtime = make_runtime(adapter, turn, source_memory=memory)
        asyncio.run(runtime.run(once=True))
    finally:
        memory.store.close()
    assert calls
    assert router.chat_info_calls == 0
    assert not paths.resolve_sources_path().exists()
