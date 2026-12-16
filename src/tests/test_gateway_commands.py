"""Тесты встроенных команд бота: ``/start``, ``/help``, ``/id``.

Проверяется: команды обрабатываются без вызова модели и до legacy
``command_handler``/кэша/хода; неавторизованный отправитель получает
``IGNORED``; ``/id`` показывает платформу, вид чата, chat_id и user_id, а для
группы/канала — подсказку про ``allowed_chats`` и ``require_mention``;
``/cmd@username`` и аргументы не ломают распознавание; авторization движка
передаёт ``chat_id`` в белый список чатов. Сеть не используется.
"""

from __future__ import annotations

import asyncio

from prokop.gateway.auth import SenderGate
from prokop.gateway.commands import BUILTIN_COMMANDS, handle_builtin_command
from prokop.gateway.engine import Gateway, HandleOutcome
from prokop.gateway.events import Author, InboundEvent, Source


def _event(
    text: str,
    *,
    platform: str = "max",
    chat_type: str = "dm",
    chat_id: str = "42",
    user_id: str = "42",
    message_id: str | None = None,
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author(user_id, "Иван"),
        source=Source(
            platform=platform, chat_type=chat_type, chat_id=chat_id, thread_id=None
        ),
        message_id=message_id,
    )


def _gateway(calls: list[str] | None = None, **kwargs):
    calls = calls if calls is not None else []

    async def run_turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ модели"

    return Gateway(run_turn, **kwargs), calls


# --- чистая функция команд --------------------------------------------------


def test_builtin_commands_list():
    assert BUILTIN_COMMANDS == ("start", "help", "id")


def test_start_in_dm_has_help_and_id_hints():
    text = handle_builtin_command(_event("/start"))
    assert text is not None
    assert "PROKOP" in text
    assert "/help" in text
    assert "/id" in text
    assert "@username" not in text


def test_start_in_group_mentions_addressing():
    text = handle_builtin_command(_event("/start", chat_type="group", chat_id="-100"))
    assert text is not None
    assert "@username" in text
    assert "ответом" in text


def test_help_lists_commands_and_addressing():
    text = handle_builtin_command(_event("/help", chat_type="channel", chat_id="-200"))
    assert text is not None
    for token in (
        "/start",
        "/help",
        "/id",
        "/new",
        "/reset",
        "/stop",
        "@username",
        "require_mention",
    ):
        assert token in text


def test_id_shows_platform_chat_and_user():
    text = handle_builtin_command(
        _event("/id", platform="max", chat_type="group", chat_id="-100", user_id="42")
    )
    assert text is not None
    assert "platform: max" in text
    assert "chat_type: group" in text
    assert "chat_id: -100" in text
    assert "user_id: 42" in text
    assert "allowed_chats" in text
    assert "require_mention" in text


def test_id_in_dm_has_no_group_hint():
    text = handle_builtin_command(_event("/id", chat_type="dm", chat_id="42"))
    assert text is not None
    assert "allowed_chats" not in text
    assert "user_id: 42" in text


def test_command_with_mention_and_arguments():
    text = handle_builtin_command(
        _event("/id@prokop_bot подробнее", chat_type="group", chat_id="-100")
    )
    assert text is not None
    assert "chat_id: -100" in text

    start = handle_builtin_command(_event("/start@prokop_bot"))
    assert start is not None and "PROKOP" in start


def test_non_builtin_text_and_commands_return_none():
    assert handle_builtin_command(_event("привет")) is None
    assert handle_builtin_command(_event("/weather")) is None
    assert handle_builtin_command(_event("/stop")) is None
    assert handle_builtin_command(_event("/new")) is None
    assert handle_builtin_command(_event("/reset")) is None
    assert handle_builtin_command(_event("/")) is None
    assert handle_builtin_command(_event("")) is None


# --- движок: команда без модели и до legacy-обработчика --------------------


def test_engine_builtin_command_does_not_call_model():
    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
    )
    result = asyncio.run(gw.handle(_event("/start")))

    assert result.outcome is HandleOutcome.COMMAND
    assert result.text and "PROKOP" in result.text
    assert calls == []


def test_engine_help_command_works_in_group():
    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
    )
    result = asyncio.run(
        gw.handle(_event("/help", chat_type="group", chat_id="-100"))
    )

    assert result.outcome is HandleOutcome.COMMAND
    assert "/id" in (result.text or "")
    assert calls == []


def test_engine_unauthorized_command_is_ignored():
    gw, calls = _gateway(
        authorizer=SenderGate(),
        event_command_handler=handle_builtin_command,
    )
    result = asyncio.run(gw.handle(_event("/start")))

    assert result.outcome is HandleOutcome.IGNORED
    assert result.text is None
    assert calls == []


def test_engine_builtin_wins_over_legacy_command_handler():
    legacy: list[tuple[str, str, str]] = []

    def command_handler(text: str, platform: str, user_id: str):
        legacy.append((text, platform, user_id))
        return "legacy"

    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
        command_handler=command_handler,
    )
    result = asyncio.run(gw.handle(_event("/help")))

    assert result.outcome is HandleOutcome.COMMAND
    assert "/start" in (result.text or "")
    assert legacy == []
    assert calls == []


def test_engine_handler_none_falls_through_to_legacy_command_handler():
    legacy: list[tuple[str, str, str]] = []

    def command_handler(text: str, platform: str, user_id: str):
        legacy.append((text, platform, user_id))
        return "legacy: " + text

    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=lambda event: None,
        command_handler=command_handler,
    )
    result = asyncio.run(gw.handle(_event("/plan")))

    assert result.outcome is HandleOutcome.COMMAND
    assert result.text == "legacy: /plan"
    assert legacy == [("/plan", "max", "42")]
    assert calls == []


def test_engine_unknown_command_goes_to_model():
    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
    )
    result = asyncio.run(gw.handle(_event("/weather")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert calls == ["/weather"]


def test_engine_non_command_goes_to_model():
    gw, calls = _gateway(
        authorizer=SenderGate(allow_all=True),
        event_command_handler=handle_builtin_command,
    )
    result = asyncio.run(gw.handle(_event("просто вопрос")))

    assert result.outcome is HandleOutcome.RESPONDED
    assert calls == ["просто вопрос"]


# --- движок: авторизация по чату -------------------------------------------


def test_engine_authorize_uses_event_chat_id():
    gate = SenderGate(allow_all=True)
    gate.allow_chat("max", "-100")
    gw, calls = _gateway(
        authorizer=gate,
        event_command_handler=handle_builtin_command,
    )

    denied = asyncio.run(
        gw.handle(_event("/start", chat_type="group", chat_id="-200"))
    )
    allowed = asyncio.run(
        gw.handle(_event("/start", chat_type="group", chat_id="-100"))
    )

    assert denied.outcome is HandleOutcome.IGNORED
    assert denied.text is None
    assert allowed.outcome is HandleOutcome.COMMAND
    assert calls == []
