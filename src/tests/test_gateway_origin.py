"""Тесты происхождения хода и ``observe_update`` адаптеров (T06, 0.19.0).

Проверяется: ``TurnOrigin`` bind/current/reset, ``origin_from_session_key``,
``Author.username`` и ``SystemEvent``, ``MaxAdapter.observe_update`` для
``bot_added``/``bot_removed`` при неизменном ``normalize`` (возвращает
``None``), Telegram ``my_chat_member``/``chat_member``, VK ``None``.
Без сети.
"""

from __future__ import annotations

from prokop.gateway.events import Author, SystemEvent
from prokop.gateway.max import MaxAdapter
from prokop.gateway.origin import (
    TurnOrigin,
    bind_turn_origin,
    current_turn_origin,
    origin_from_event,
    origin_from_session_key,
    reset_turn_origin,
)
from prokop.gateway.telegram import TelegramAdapter
from prokop.gateway.vk import VkAdapter

MAX_TOKEN = "max-test-token"
TG_TOKEN = "123456:test-token"


# --- TurnOrigin -------------------------------------------------------------


def test_origin_bind_current_reset():
    assert current_turn_origin() is None
    origin = TurnOrigin(
        platform="max", chat_type="group", chat_id="-100",
        user_id="42", name="Иван", username="ivan",
    )
    token = bind_turn_origin(origin)
    assert current_turn_origin() is origin
    assert origin.channel == "max"
    assert origin.author_id == "42"
    assert origin.author_name == "Иван"
    assert origin.source_key == "max:group:-100"
    assert origin.source == "gateway"
    reset_turn_origin(token)
    assert current_turn_origin() is None


def test_origin_nested_bind_and_reset_restores_previous():
    outer = TurnOrigin(platform="telegram", chat_type="dm", chat_id="1")
    inner = TurnOrigin(platform="max", chat_type="group", chat_id="-2")
    token_outer = bind_turn_origin(outer)
    token_inner = bind_turn_origin(inner)
    assert current_turn_origin() is inner
    reset_turn_origin(token_inner)
    assert current_turn_origin() is outer
    reset_turn_origin(token_outer)
    assert current_turn_origin() is None


def test_reset_with_none_token_clears():
    bind_turn_origin(TurnOrigin(platform="max", chat_type="dm", chat_id="1"))
    reset_turn_origin(None)
    assert current_turn_origin() is None


def test_origin_from_session_key():
    origin = origin_from_session_key("max:group:-100:topic-7")
    assert origin is not None
    assert (origin.platform, origin.chat_type, origin.chat_id, origin.thread_id) == (
        "max", "group", "-100", "topic-7"
    )
    dm = origin_from_session_key("telegram:dm:42:ignored")
    assert dm is not None
    assert (dm.platform, dm.chat_type, dm.chat_id, dm.thread_id) == (
        "telegram", "dm", "42", None
    )
    plain = origin_from_session_key("vk:group:200")
    assert plain is not None and plain.thread_id is None
    assert origin_from_session_key("") is None
    assert origin_from_session_key("bad:key") is None
    assert origin_from_session_key(":group:1") is None


def test_origin_from_event():
    class E:
        source = type("S", (), {"platform": "max", "chat_type": "group",
                                "chat_id": "-100", "thread_id": None})()
        author = Author("42", "Иван", "ivan")
        message_id = "m-1"

    origin = origin_from_event(E())
    assert origin is not None
    assert origin.platform == "max"
    assert origin.chat_type == "group"
    assert origin.chat_id == "-100"
    assert origin.user_id == "42"
    assert origin.name == "Иван"
    assert origin.username == "ivan"
    assert origin.message_id == "m-1"
    assert origin_from_event(None) is None


def test_author_username_default_and_positional_compat():
    author = Author("u1", "Имя")
    assert author.username is None
    author2 = Author("u1", "Имя", "nick")
    assert author2.username == "nick"
    assert author2 == Author(user_id="u1", name="Имя", username="nick")


def test_system_event_fields():
    event = SystemEvent(
        event="bot_added", platform="max", chat_type="group", chat_id="-100",
        title="Группа", member_count=5, at="2026-12-01T10:00:00+00:00",
    )
    assert event.event == "bot_added"
    assert event.title == "Группа"
    assert event.username is None
    assert event.user_id is None
    assert event.detail is None


# --- MAX --------------------------------------------------------------------


def test_max_normalize_fills_username_and_bot_events_stay_none():
    adapter = MaxAdapter(MAX_TOKEN)
    update = {
        "update_type": "message_created",
        "chat_id": -100,
        "message": {
            "sender": {"user_id": 42, "name": "Иван", "username": "ivan"},
            "recipient": {"chat_id": -100, "chat_type": "chat"},
            "body": {"mid": "mid-1", "text": "привет"},
        },
    }
    event = adapter.normalize(update)
    assert event is not None
    assert event.author.name == "Иван"
    assert event.author.username == "ivan"

    bot_added = {
        "update_type": "bot_added",
        "timestamp": 1737500130100,
        "chat_id": -100,
        "chat": {"chat_id": -100, "type": "chat", "title": "Группа",
                 "participants_count": 7},
        "user": {"user_id": 1, "username": "admin"},
    }
    bot_removed = {
        "update_type": "bot_removed",
        "chat_id": -100,
        "chat": {"chat_id": -100, "type": "chat"},
        "timestamp": 1737500230100,
    }
    assert adapter.normalize(bot_added) is None
    assert adapter.normalize(bot_removed) is None
    assert adapter.observe_update(update) is None

    added = adapter.observe_update(bot_added)
    assert isinstance(added, SystemEvent)
    assert added.event == "bot_added"
    assert added.platform == "max"
    assert added.chat_type == "group"
    assert added.chat_id == "-100"
    assert added.title == "Группа"
    assert added.member_count == 7
    assert added.username == "admin"
    assert added.at is not None and added.at.startswith("2025-01-21T")

    removed = adapter.observe_update(bot_removed)
    assert removed is not None
    assert removed.event == "bot_removed"
    assert removed.chat_type == "group"
    assert removed.chat_id == "-100"


# --- Telegram ---------------------------------------------------------------


def test_telegram_username_and_member_events():
    adapter = TelegramAdapter(TG_TOKEN)
    update = {
        "update_id": 10,
        "message": {
            "message_id": 5,
            "chat": {"id": -100, "type": "supergroup", "title": "Группа"},
            "from": {"id": 42, "first_name": "Иван", "username": "ivan_tg"},
            "text": "привет",
        },
    }
    event = adapter.normalize(update)
    assert event is not None
    assert event.author.username == "ivan_tg"
    assert adapter.observe_update(update) is None

    member_update = {
        "update_id": 11,
        "my_chat_member": {
            "chat": {"id": -100, "type": "supergroup", "title": "Группа"},
            "from": {"id": 1, "first_name": "Админ"},
            "date": 1737500130,
            "old_chat_member": {"status": "left", "user": {"id": 999}},
            "new_chat_member": {"status": "member", "user": {"id": 999}},
        },
    }
    assert adapter.normalize(member_update) is None
    added = adapter.observe_update(member_update)
    assert isinstance(added, SystemEvent)
    assert added.event == "bot_added"
    assert added.platform == "telegram"
    assert added.chat_type == "group"
    assert added.chat_id == "-100"
    assert added.title == "Группа"
    assert added.at is not None

    left_update = {
        "update_id": 12,
        "my_chat_member": {
            "chat": {"id": -100, "type": "supergroup"},
            "old_chat_member": {"status": "member", "user": {"id": 999}},
            "new_chat_member": {"status": "left", "user": {"id": 999}},
        },
    }
    removed = adapter.observe_update(left_update)
    assert removed is not None
    assert removed.event == "bot_removed"
    assert removed.chat_id == "-100"

    # chat_member с тем же переходом статуса
    chat_member = {
        "update_id": 13,
        "chat_member": {
            "chat": {"id": -200, "type": "group", "title": "Чат"},
            "old_chat_member": {"status": "left", "user": {"id": 999}},
            "new_chat_member": {"status": "administrator", "user": {"id": 999}},
        },
    }
    added2 = adapter.observe_update(chat_member)
    assert added2 is not None and added2.event == "bot_added"
    assert added2.chat_id == "-200"


# --- VK ---------------------------------------------------------------------


def test_vk_observe_update_none_and_username_optional():
    adapter = VkAdapter("vk1.a.TEST", 1)
    assert adapter.observe_update({"type": "message_new"}) is None
    update = {
        "type": "message_new",
        "object": {
            "message": {
                "peer_id": 2000000001,
                "from_id": 42,
                "text": "привет",
                "from_user": {"screen_name": "ivan_vk"},
            }
        },
    }
    event = adapter.normalize(update)
    assert event is not None
    assert event.author.username == "ivan_vk"
    no_user = {
        "type": "message_new",
        "object": {"message": {"peer_id": 2000000001, "from_id": 42, "text": "x"}},
    }
    event2 = adapter.normalize(no_user)
    assert event2 is not None
    assert event2.author.username is None
