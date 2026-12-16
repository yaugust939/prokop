"""Интеграционные тесты MAX-групп, каналов и вложений (0.18.0).

Без сети: реальный ``MaxAdapter`` поверх ``httpx.MockTransport`` и
``GatewayRuntime`` с фейковым ``run_turn``. Проверяются: адресация в группе и
канале (упоминание, reply, ``require_mention`` per-platform), self-loop,
``bot_started`` → ``/start``, встроенные команды без модели, ``allowed_chats``,
разные сессии для разных чатов, игнор ``message_edited``/``bot_added``,
цитирование исходного сообщения только в первой части, ответ в ``chat_id``
(не в ``user_id``), отправка файла ``send_file`` через реальный upload и
повтор ``attachment.not.ready`` без реального сна.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.commands import handle_builtin_command
from prokop.gateway.max import MaxAdapter
from prokop.gateway.runtime import GatewayRuntime
from prokop.gateway.state import GatewayState
from prokop.tools.chat_file import handle_send_file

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


@pytest.fixture()
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "report.pdf").write_bytes(b"%PDF-1.4 data")
    monkeypatch.setenv("PROKOP_WORKSPACE", str(root))
    return root


class MaxRouter:
    """Транспорт-маршрутизатор MAX: /me, /updates, upload, /messages."""

    def __init__(
        self,
        batches: list[list[dict[str, Any]]],
        *,
        fail_attachment_once: bool = False,
    ) -> None:
        self.batches = [list(batch) for batch in batches]
        self.fail_attachment_once = fail_attachment_once
        self.messages: list[dict[str, Any]] = []
        self.requests: list[httpx.Request] = []
        self.uploads = 0
        self.attachment_attempts = 0
        self.polls = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if request.method == "GET" and path == "/me":
            return httpx.Response(200, json=dict(BOT))
        if request.method == "GET" and path == "/updates":
            self.polls += 1
            batch = self.batches.pop(0) if self.batches else []
            return httpx.Response(200, json={"updates": batch, "marker": self.polls})
        if path.endswith("/actions"):
            return httpx.Response(200, json={"success": True})
        if path == "/uploads":
            self.uploads += 1
            return httpx.Response(
                200, json={"url": "https://upload.example/media"}
            )
        if request.url.host == "upload.example":
            return httpx.Response(
                200, json={"fileId": "file-1", "token": "up-tok"}
            )
        if request.method == "POST" and path == "/messages":
            body: dict[str, Any] = {}
            if request.content:
                try:
                    parsed = json.loads(request.content.decode("utf-8"))
                    if isinstance(parsed, dict):
                        body = parsed
                except (json.JSONDecodeError, UnicodeDecodeError):
                    body = {}
            params = dict(request.url.params)
            self.messages.append({"params": params, "body": body})
            if "attachments" in body:
                self.attachment_attempts += 1
                if self.fail_attachment_once and self.attachment_attempts == 1:
                    return httpx.Response(
                        400,
                        json={
                            "code": "attachment.not.ready",
                            "message": "Key: errors.process.attachment.file.not.processed",
                        },
                    )
            return httpx.Response(
                200,
                json={"message": {"body": {"mid": f"sent-{len(self.messages)}"}}},
            )
        return httpx.Response(404, json={"message": "not found"})


class Snooze:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


def make_adapter(router: MaxRouter, **kwargs: Any) -> MaxAdapter:
    client = httpx.AsyncClient(transport=httpx.MockTransport(router))
    return MaxAdapter(TOKEN, client=client, **kwargs)


def msg_update(
    text: str,
    *,
    chat_id: int = -100,
    chat_type: str = "chat",
    user_id: int = 42,
    mid: str = "mid-1",
    link: Optional[dict[str, Any]] = None,
    is_channel: bool = False,
    update_type: str = "message_created",
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "sender": {"user_id": user_id, "first_name": "Иван"},
        "recipient": {"chat_id": chat_id, "chat_type": chat_type},
        "body": {"mid": mid, "text": text},
    }
    if link is not None:
        message["link"] = link
    update: dict[str, Any] = {
        "update_type": update_type,
        "chat_id": chat_id,
        "message": message,
    }
    if is_channel:
        update["is_channel"] = True
    return update


def make_runtime(
    adapter: MaxAdapter,
    turn,
    *,
    authorizer: Optional[SenderGate] = None,
    addressing: Optional[AddressingPolicy] = None,
    addressing_by_platform: Optional[dict[str, AddressingPolicy]] = None,
) -> GatewayRuntime:
    return GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        authorizer=authorizer if authorizer is not None else SenderGate(allow_all=True),
        addressing=addressing if addressing is not None else AddressingPolicy(),
        addressing_by_platform=addressing_by_platform,
        event_command_handler=handle_builtin_command,
    )


def recording_turn(reply: str = "ответ"):
    calls: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        calls.append((session, text))
        return reply

    return turn, calls


def message_posts(router: MaxRouter) -> list[dict[str, Any]]:
    return router.messages


def attachment_messages(router: MaxRouter) -> list[dict[str, Any]]:
    return [item for item in router.messages if "attachments" in item["body"]]


def text_messages(router: MaxRouter) -> list[dict[str, Any]]:
    return [item for item in router.messages if "text" in item["body"]]


# --- адресация в группе -----------------------------------------------------


def test_group_without_mention_is_ignored():
    router = MaxRouter([[msg_update("реплика в воздух")]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    assert router.messages == []
    assert runtime.stats.get("not_addressed") == 1


def test_group_mention_runs_turn_and_replies_with_link():
    router = MaxRouter([[msg_update("@prokop_bot помоги", mid="mid-1")]])
    adapter = make_adapter(router)
    turn, calls = recording_turn("ответ агента")

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "@prokop_bot помоги")]
    posts = message_posts(router)
    assert len(posts) == 1
    assert posts[0]["params"]["chat_id"] == "-100"
    assert "user_id" not in posts[0]["params"]
    assert posts[0]["body"]["text"] == "ответ агента"
    assert posts[0]["body"]["format"] == "markdown"
    assert posts[0]["body"]["link"] == {"type": "reply", "mid": "mid-1"}


def test_group_reply_splits_and_links_only_first_part():
    router = MaxRouter([[msg_update("@prokop_bot длинно", mid="mid-77")]])
    adapter = make_adapter(router)
    turn, calls = recording_turn("я" * 5000)

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert len(calls) == 1
    posts = message_posts(router)
    assert len(posts) >= 2
    assert all(item["params"]["chat_id"] == "-100" for item in posts)
    assert all("user_id" not in item["params"] for item in posts)
    assert posts[0]["body"]["link"] == {"type": "reply", "mid": "mid-77"}
    assert all("link" not in item["body"] for item in posts[1:])
    assert all(item["body"]["format"] == "markdown" for item in posts)


def test_reply_to_bot_message_runs_turn():
    update = msg_update(
        "уточняю",
        mid="mid-2",
        link={
            "type": "reply",
            "message": {"mid": "bot-1", "sender": {"user_id": 999}},
        },
    )
    router = MaxRouter([[update]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "уточняю")]
    assert message_posts(router)


def test_require_mention_false_per_platform_answers_without_mention():
    router = MaxRouter([[msg_update("просто вопрос")]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(
        adapter,
        turn,
        addressing=AddressingPolicy(require_mention=True),
        addressing_by_platform={"max": AddressingPolicy(require_mention=False)},
    )
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "просто вопрос")]
    assert message_posts(router)


def test_global_require_mention_false_answers_without_mention():
    router = MaxRouter([[msg_update("просто вопрос")]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(
        adapter, turn, addressing=AddressingPolicy(require_mention=False)
    )
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "просто вопрос")]
    assert message_posts(router)


def test_self_message_ignored_even_without_mention_requirement():
    router = MaxRouter([[msg_update("эхо бота", user_id=999)]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(
        adapter, turn, addressing=AddressingPolicy(require_mention=False)
    )
    asyncio.run(runtime.run(once=True))

    assert calls == []
    assert router.messages == []


# --- канал ------------------------------------------------------------------


def test_channel_with_mention_replies_to_chat_id():
    router = MaxRouter(
        [[msg_update("@prokop_bot пост", chat_id=-200, chat_type="channel", is_channel=True, mid="mid-ch")]]
    )
    adapter = make_adapter(router)
    turn, calls = recording_turn("ответ в канал")

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:channel:-200", "@prokop_bot пост")]
    posts = message_posts(router)
    assert len(posts) == 1
    assert posts[0]["params"]["chat_id"] == "-200"
    assert "user_id" not in posts[0]["params"]
    assert posts[0]["body"]["format"] == "markdown"
    assert posts[0]["body"]["link"] == {"type": "reply", "mid": "mid-ch"}


def test_channel_without_mention_is_ignored():
    router = MaxRouter(
        [[msg_update("просто пост", chat_id=-200, chat_type="channel", is_channel=True)]]
    )
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    assert router.messages == []
    assert runtime.stats.get("not_addressed") == 1


# --- bot_started и встроенные команды --------------------------------------


def test_bot_started_sends_start_without_model_and_link():
    update = {
        "update_type": "bot_started",
        "timestamp": 1737500130100,
        "chat_id": 367048457,
        "user": {"user_id": 7165150, "name": "Владелец"},
    }
    router = MaxRouter([[update]])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    posts = message_posts(router)
    assert len(posts) == 1
    assert posts[0]["params"]["chat_id"] == "367048457"
    assert "user_id" not in posts[0]["params"]
    assert "PROKOP" in posts[0]["body"]["text"]
    assert "link" not in posts[0]["body"]


def test_id_command_in_group_answers_without_model():
    router = MaxRouter(
        [[msg_update("/id@prokop_bot", chat_id=-100, chat_type="chat", user_id=42, mid="mid-id")]]
    )
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    posts = message_posts(router)
    assert len(posts) == 1
    text = posts[0]["body"]["text"]
    assert "platform: max" in text
    assert "chat_type: group" in text
    assert "chat_id: -100" in text
    assert "user_id: 42" in text
    assert posts[0]["params"]["chat_id"] == "-100"


# --- доступ по чатам, несколько групп, игнор служебных событий -------------


def test_allowed_chats_blocks_foreign_group():
    updates = [
        msg_update("@prokop_bot раз", chat_id=-100, mid="m1"),
        msg_update("@prokop_bot два", chat_id=-200, mid="m2"),
    ]
    router = MaxRouter([updates])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    gate = SenderGate(allow_all=True)
    gate.allow_chat("max", "-100")
    runtime = make_runtime(adapter, turn, authorizer=gate)
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "@prokop_bot раз")]
    posts = message_posts(router)
    assert len(posts) == 1
    assert posts[0]["params"]["chat_id"] == "-100"


def test_group_user_whitelist_and_chat_whitelist():
    router = MaxRouter(
        [[msg_update("@prokop_bot раз", chat_id=-100, user_id=42, mid="m1")]]
    )
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    gate = SenderGate()
    gate.grant("max", "42")
    gate.allow_chat("max", "-100")
    runtime = make_runtime(adapter, turn, authorizer=gate)
    asyncio.run(runtime.run(once=True))

    assert calls == [("max:group:-100", "@prokop_bot раз")]
    posts = message_posts(router)
    assert len(posts) == 1
    assert posts[0]["params"]["chat_id"] == "-100"


def test_group_foreign_user_is_denied_even_in_allowed_chat():
    router = MaxRouter(
        [[msg_update("@prokop_bot два", chat_id=-100, user_id=43, mid="m2")]]
    )
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    gate = SenderGate()
    gate.grant("max", "42")
    gate.allow_chat("max", "-100")
    runtime = make_runtime(adapter, turn, authorizer=gate)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    assert router.messages == []


def test_two_groups_have_distinct_sessions_and_answers():
    updates = [
        msg_update("@prokop_bot раз", chat_id=-100, mid="m1"),
        msg_update("@prokop_bot два", chat_id=-200, mid="m2"),
    ]
    router = MaxRouter([updates])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert {session for session, _text in calls} == {
        "max:group:-100",
        "max:group:-200",
    }
    assert {text for _session, text in calls} == {"@prokop_bot раз", "@prokop_bot два"}
    posts = message_posts(router)
    assert {item["params"]["chat_id"] for item in posts} == {"-100", "-200"}


def test_message_edited_and_bot_added_do_not_run_turn():
    updates = [
        msg_update("ред.", chat_id=-100, mid="m1", update_type="message_edited"),
        {"update_type": "bot_added", "chat_id": -100},
    ]
    router = MaxRouter([updates])
    adapter = make_adapter(router)
    turn, calls = recording_turn()

    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert calls == []
    assert router.messages == []


# --- send_file в группе и канале -------------------------------------------


@pytest.mark.parametrize(
    ("chat_type", "chat_id", "is_channel", "expected_key"),
    [
        ("chat", -100, False, "max:group:-100"),
        ("channel", -200, True, "max:channel:-200"),
    ],
)
def test_send_file_in_group_and_channel(
    workspace, chat_type, chat_id, is_channel, expected_key
):
    results: list[dict[str, Any]] = []

    async def turn(session: str, text: str) -> str:
        raw = await handle_send_file(path="report.pdf", caption="Отчёт")
        results.append(json.loads(raw))
        return "файл отправлен"

    router = MaxRouter(
        [[msg_update("@prokop_bot отправь отчёт", chat_id=chat_id, chat_type=chat_type, is_channel=is_channel, mid="m-file")]]
    )
    adapter = make_adapter(router)
    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert results and results[0]["ok"] is True
    assert results[0]["chat_id"] == str(chat_id)
    assert results[0]["platform"] == "max"
    assert router.uploads == 1
    attachments = attachment_messages(router)
    assert len(attachments) == 1
    assert attachments[0]["params"]["chat_id"] == str(chat_id)
    assert "user_id" not in attachments[0]["params"]
    attachment = attachments[0]["body"]["attachments"][0]
    assert attachment["type"] == "file"
    assert attachment["payload"]["token"] == "up-tok"
    assert attachment["text"] == "Отчёт"
    replies = text_messages(router)
    assert replies and replies[0]["params"]["chat_id"] == str(chat_id)


def test_send_file_retries_attachment_not_ready_without_real_sleep(workspace):
    results: list[dict[str, Any]] = []

    async def turn(session: str, text: str) -> str:
        raw = await handle_send_file(path="report.pdf", caption="Отчёт")
        results.append(json.loads(raw))
        return "готово"

    router = MaxRouter(
        [[msg_update("@prokop_bot отправь", chat_id=-100, mid="m-retry")]],
        fail_attachment_once=True,
    )
    snooze = Snooze()
    adapter = make_adapter(
        router, media_ready_delays=(5.0,), sleep_fn=snooze
    )
    runtime = make_runtime(adapter, turn)
    asyncio.run(runtime.run(once=True))

    assert results and results[0]["ok"] is True
    assert snooze.delays == [5.0]
    assert router.attachment_attempts == 2
    attachments = attachment_messages(router)
    assert len(attachments) == 2
    assert all(item["params"]["chat_id"] == "-100" for item in attachments)
    assert all("user_id" not in item["params"] for item in attachments)
