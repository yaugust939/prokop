"""Тесты доступа гейтвея: белый список чатов и идентификатор сообщения.

``allowed_chats`` — белый список чатов платформы: чат вне списка запрещён
даже при ``allow_all``; пустой список ограничений не вводит; старый вызов
``authorize(platform, user_id)`` без ``chat_id`` работает как раньше.
"""

from __future__ import annotations

from prokop.gateway.auth import AuthDecision, SenderGate, UnauthorizedPolicy
from prokop.gateway.config import build_authorizer, gateway_config_from_dict
from prokop.gateway.events import Author, InboundEvent, Source


# --- белый список чатов -----------------------------------------------------


def test_allow_chat_blocks_chat_outside_list_even_with_allow_all():
    gate = SenderGate(allow_all=True)
    gate.allow_chat("max", "chat-1")

    allowed = gate.authorize("max", "u1", chat_id="chat-1")
    denied = gate.authorize("max", "u1", chat_id="chat-2")

    assert allowed.allowed is True
    assert denied.allowed is False
    assert denied.policy is UnauthorizedPolicy.IGNORE
    assert "чат" in (denied.reason or "")


def test_authorize_without_chat_id_behaves_as_before():
    gate = SenderGate(allow_all=True)
    gate.allow_chat("max", "chat-1")

    assert gate.authorize("max", "u1").allowed is True

    restricted = SenderGate()
    restricted.allow_chat("max", "chat-1")
    restricted.grant("max", "u1")
    assert restricted.authorize("max", "u1").allowed is True
    assert restricted.authorize("max", "u2").allowed is False


def test_empty_allowed_chats_is_unrestricted():
    gate = SenderGate(allow_all=True)
    assert gate.authorize("max", "u1", chat_id="any-chat").allowed is True


def test_allowed_chats_does_not_whitelist_sender():
    gate = SenderGate()
    gate.allow_chat("max", "chat-1")

    assert gate.authorize("max", "u1", chat_id="chat-1").allowed is False

    gate.grant("max", "u1")
    assert gate.authorize("max", "u1", chat_id="chat-1").allowed is True


def test_allowed_chats_are_scoped_per_platform():
    gate = SenderGate(allow_all=True)
    gate.allow_chat("max", "chat-1")

    assert gate.authorize("telegram", "u1", chat_id="chat-2").allowed is True
    assert gate.authorize("max", "u1", chat_id="chat-2").allowed is False


def test_chat_whitelisted_helper():
    gate = SenderGate()
    gate.allow_chat("max", " 42 ")
    assert gate.chat_whitelisted("max", "42") is True
    assert gate.chat_whitelisted("max", "43") is False
    assert gate.chat_whitelisted("telegram", "42") is False


def test_build_authorizer_distributes_allowed_chats():
    config = gateway_config_from_dict(
        {
            "enabled": True,
            "allow_all": True,
            "platforms": {
                "max": {"allowed_chats": ["-100", 200], "allowed": ["u1"]},
            },
        }
    )
    gate = build_authorizer(config)

    assert gate.authorize("max", "u1", chat_id="-100").allowed is True
    assert gate.authorize("max", "u1", chat_id="200").allowed is True
    assert gate.authorize("max", "u1", chat_id="300").allowed is False
    # Старый вызов без chat_id не ломается.
    assert gate.authorize("max", "u1").allowed is True
    assert isinstance(gate.authorize("max", "u1", chat_id="300"), AuthDecision)


# --- идентификатор сообщения в событии --------------------------------------


def test_event_message_id_defaults_to_none():
    event = InboundEvent(
        text="привет",
        author=Author("u1", "Иван"),
        source=Source(platform="max", chat_type="dm", chat_id="100"),
    )
    assert event.message_id is None


def test_event_message_id_positional_compatibility():
    """Новое поле — в конце dataclass: старые позиционные вызовы целы."""
    old_style = InboundEvent(
        "привет",
        Author("u1"),
        Source("max", "dm", "100"),
    )
    assert old_style.message_id is None

    explicit = InboundEvent(
        text="привет",
        author=Author("u1"),
        source=Source("max", "group", "200"),
        message_id="mid-7",
    )
    assert explicit.message_id == "mid-7"
