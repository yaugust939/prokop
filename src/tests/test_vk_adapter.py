"""Тесты адаптера VK (Bots Long Poll API).

Сети нет: транспорт ``httpx`` подменяется ``MockTransport``, токен фиктивный.
Факты о платформе — из документации VK (``groups.getLongPollServer``,
``messages.send``, ``messages.setActivity``, ``messages.getConversationsById``)
и из контракта гейтвея: ошибки приходят конвертом ``error`` при ответе 200.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Optional

import httpx
import pytest

from prokop.gateway.adapters import ErrorCategory, SendError, is_retryable, split_text
from prokop.gateway.events import MessageType
from prokop.gateway.vk import (
    DEFAULT_API_VERSION,
    DEFAULT_BASE_URL,
    MAX_TEXT_LENGTH,
    VkAdapter,
    chat_kind,
    code_category,
    error_category,
    generate_random_id,
)

TOKEN = "vk1.a.TEST-GROUP-TOKEN"
GROUP_ID = 123456789
BOT_PEER = -GROUP_ID
LONG_POLL_SERVER = "https://lp.example/wh123456789"


class Recorder:
    """Записывает запросы и отдаёт заготовленные ответы."""

    def __init__(self, responder: Callable[[httpx.Request], httpx.Response]) -> None:
        self.responder = responder
        self.requests: list[httpx.Request] = []
        self.params: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        raw = request.url.params.multi_items()
        self.params.append({key: value for key, value in raw})
        return self.responder(request)

    def urls(self) -> list[str]:
        return [str(request.url) for request in self.requests]

    def methods(self) -> list[str]:
        return [url.rsplit("/", 1)[-1].split("?", 1)[0] for url in self.urls()]


def ok(payload: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(200, json={"response": payload})


def vk_error(code: int, message: str = "ошибка платформы") -> Callable[[httpx.Request], httpx.Response]:
    return lambda request: httpx.Response(
        200, json={"error": {"error_code": code, "error_msg": message}}
    )


def make_adapter(
    responder: Callable[[httpx.Request], httpx.Response],
    **kwargs: Any,
) -> tuple[VkAdapter, Recorder]:
    recorder = Recorder(responder)
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return VkAdapter(TOKEN, GROUP_ID, client=client, **kwargs), recorder


def run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


def long_poll_server(key: str = "poll-key", ts: int = 10) -> Callable[[httpx.Request], httpx.Response]:
    """Ответ ``groups.getLongPollServer``."""
    return ok({"key": key, "server": LONG_POLL_SERVER, "ts": ts})


def router(
    *,
    long_poll: Optional[Callable[[httpx.Request], httpx.Response]] = None,
    send: Optional[Callable[[httpx.Request], httpx.Response]] = None,
    events: Optional[Callable[[httpx.Request], httpx.Response]] = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Маршрутизация: методы API → сообщения, ``server`` → события опроса."""

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith(LONG_POLL_SERVER):
            if events is not None:
                return events(request)
            return httpx.Response(200, json={"ts": 11, "updates": []})
        method = url.rsplit("/", 1)[-1].split("?", 1)[0]
        if method == "groups.getLongPollServer":
            if long_poll is not None:
                return long_poll(request)
            return long_poll_server()(request)
        if method == "messages.send":
            if send is not None:
                return send(request)
            return httpx.Response(200, json={"response": 9001})
        return httpx.Response(200, json={"response": {}})

    return responder


# --- вспомогательные функции ----------------------------------------------


def test_error_category_mapping():
    assert error_category(401) is ErrorCategory.AUTH
    assert error_category(403) is ErrorCategory.AUTH
    assert error_category(429) is ErrorCategory.RATE_LIMIT
    assert error_category(500) is ErrorCategory.TRANSIENT
    assert error_category(400) is ErrorCategory.INVALID
    assert error_category(302) is ErrorCategory.UNKNOWN


def test_code_category_mapping():
    assert code_category(5) is ErrorCategory.AUTH  # User authorization failed
    assert code_category(15) is ErrorCategory.AUTH  # Access denied
    assert code_category(6) is ErrorCategory.RATE_LIMIT  # Too many requests
    assert code_category(9) is ErrorCategory.RATE_LIMIT  # Flood control
    assert code_category(10) is ErrorCategory.TRANSIENT  # Internal server error
    assert code_category(100) is ErrorCategory.INVALID  # Invalid parameter
    assert code_category(901) is ErrorCategory.INVALID  # Нельзя писать пользователю
    assert code_category(12345) is ErrorCategory.UNKNOWN


def test_random_id_is_non_negative_int32():
    value = generate_random_id()
    assert isinstance(value, int)
    assert 0 <= value < 2**31


def test_chat_kind_by_peer_id():
    assert chat_kind(2000000001) == "group"
    assert chat_kind(2000000000) == "group"
    assert chat_kind(42) == "dm"
    assert chat_kind(-42) == "channel"
    assert chat_kind("abc") == "dm"


def test_split_text_is_shared_with_other_adapters():
    assert split_text("короткий", MAX_TEXT_LENGTH) == ["короткий"]


def test_adapter_requires_token():
    with pytest.raises(ValueError):
        VkAdapter("", GROUP_ID)


def test_platform_and_text_limit():
    adapter = VkAdapter(TOKEN, GROUP_ID)
    assert adapter.platform == "vk"
    assert adapter.max_text_length == 4096
    assert adapter.max_text_length == MAX_TEXT_LENGTH
    assert DEFAULT_BASE_URL == "https://api.vk.com/method"
    assert DEFAULT_API_VERSION


def test_adapter_satisfies_polling_contract():
    from prokop.gateway.adapters import PollingAdapter

    assert isinstance(VkAdapter(TOKEN, GROUP_ID), PollingAdapter)


# --- подключение ----------------------------------------------------------


def test_connect_stores_cursor_and_group():
    def responder(request: httpx.Request) -> httpx.Response:
        if "groups.getLongPollServer" in str(request.url):
            return httpx.Response(
                200, json={"response": {"key": "k-1", "server": LONG_POLL_SERVER, "ts": 5}}
            )
        return httpx.Response(
            200, json={"response": {"groups": [{"id": GROUP_ID, "screen_name": "prokop_bot"}]}}
        )

    adapter, recorder = make_adapter(responder)
    run(adapter.connect())

    assert adapter.cursor == {"ts": 5, "server": LONG_POLL_SERVER, "key": "k-1"}
    assert adapter.group["screen_name"] == "prokop_bot"
    assert recorder.methods()[0] == "groups.getLongPollServer"
    assert recorder.params[0]["group_id"] == str(GROUP_ID)
    assert recorder.params[0]["v"] == DEFAULT_API_VERSION


def test_connect_sends_token_in_header_not_query():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())

    assert recorder.requests[0].headers["authorization"] == f"Bearer {TOKEN}"
    assert "access_token" not in recorder.params[0]
    assert TOKEN not in recorder.urls()[0]


def test_connect_auth_failure_raises():
    adapter, _ = make_adapter(vk_error(5, "User authorization failed"))
    with pytest.raises(SendError) as excinfo:
        run(adapter.connect())

    text = str(excinfo.value)
    assert "auth" in text
    assert TOKEN not in text


def test_connect_network_failure_raises():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет соединения")

    adapter, _ = make_adapter(boom)
    with pytest.raises(SendError) as excinfo:
        run(adapter.connect())
    assert "сеть" in str(excinfo.value)
    assert TOKEN not in str(excinfo.value)


def test_connect_without_long_poll_data_raises():
    adapter, _ = make_adapter(ok({"key": "", "server": "", "ts": None}))
    with pytest.raises(SendError):
        run(adapter.connect())


def test_connect_group_lookup_failure_is_not_fatal():
    def responder(request: httpx.Request) -> httpx.Response:
        if "groups.getLongPollServer" in str(request.url):
            return long_poll_server()(request)
        return httpx.Response(500, json={"error": {"error_code": 10}})

    adapter, _ = make_adapter(responder)
    run(adapter.connect())

    assert adapter.group == {}
    assert adapter.cursor["ts"] == 10


# --- отправка -------------------------------------------------------------


def sent_params(recorder: Recorder) -> list[dict[str, str]]:
    return [
        params
        for url, params in zip(recorder.urls(), recorder.params)
        if "messages.send" in url
    ]


def test_send_text_passes_peer_id_message_and_random_id():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    result = run(adapter.send_text("2000000001", "привет"))

    assert result.ok is True
    assert result.message_id == "9001"
    params = sent_params(recorder)[0]
    assert params["peer_id"] == "2000000001"
    assert params["message"] == "привет"
    assert 0 <= int(params["random_id"]) < 2**31
    assert "reply_to" not in params


def test_send_text_random_id_differs_between_calls():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.send_text("42", "один"))
    run(adapter.send_text("42", "один"))

    ids = [params["random_id"] for params in sent_params(recorder)]
    assert len(ids) == 2
    assert ids[0] != ids[1]


def test_random_id_is_stable_for_same_event():
    """Повтор ответа на то же событие идемпотентен: платформа склеит повторы."""
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.send_text("42", "ответ", event_id="42:7"))
    run(adapter.send_text("42", "ответ", event_id="42:7"))

    ids = [params["random_id"] for params in sent_params(recorder)]
    assert len(ids) == 2
    assert ids[0] == ids[1]


def test_random_id_differs_for_different_events():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.send_text("42", "ответ", event_id="42:7"))
    run(adapter.send_text("42", "ответ", event_id="42:8"))

    ids = [params["random_id"] for params in sent_params(recorder)]
    assert ids[0] != ids[1]


def test_parts_of_same_event_have_different_random_ids():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.send_text("42", "а" * (MAX_TEXT_LENGTH + 10), event_id="42:7"))

    sent = sent_params(recorder)
    assert len(sent) == 2
    assert sent[0]["random_id"] != sent[1]["random_id"]


def test_vk_declares_retry_safe():
    assert VkAdapter(TOKEN, GROUP_ID).retry_safe is True


def test_set_cursor_restores_ts_without_touching_fresh_key():
    adapter = VkAdapter(TOKEN, GROUP_ID)
    adapter.cursor = {"ts": 10, "server": "https://lp.example/x", "key": "fresh"}

    assert adapter.set_cursor({"ts": 77}) is True
    assert adapter.cursor["ts"] == 77
    assert adapter.cursor["key"] == "fresh"
    assert adapter.set_cursor({}) is False


def test_set_cursor_does_not_overwrite_fresh_server():
    """Сохранённый адрес не затирает тот, что только что выдал connect()."""
    adapter = VkAdapter(TOKEN, GROUP_ID)
    adapter.cursor = {"ts": 10, "server": LONG_POLL_SERVER, "key": "fresh"}

    assert adapter.set_cursor({"ts": 77, "server": "https://dead.example/wh"}) is True
    assert adapter.cursor["ts"] == 77
    assert adapter.cursor["server"] == LONG_POLL_SERVER


def test_dead_saved_server_does_not_block_polling():
    """Сохранённый 'мёртвый' server не мешает: connect даёт свежий адрес."""
    polled: list[dict] = []

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "groups.getLongPollServer" in url:
            return httpx.Response(
                200, json={"response": {"key": "fresh-key", "server": LONG_POLL_SERVER, "ts": 5}}
            )
        if "groups.getById" in url:
            return httpx.Response(200, json={"response": {"groups": [{"id": GROUP_ID}]}})
        assert url.startswith(LONG_POLL_SERVER), f"ушли на мёртвый адрес: {url}"
        polled.append(dict(request.url.params))
        return httpx.Response(200, json={"ts": 12, "updates": [{"type": "message_new"}]})

    adapter, recorder = make_adapter(responder)
    run(adapter.connect())
    # Состояние из прошлого запуска: старый адрес и старая позиция.
    assert adapter.set_cursor({"ts": 77, "server": "https://dead.example/wh"}) is True

    updates = run(adapter.get_updates())

    assert updates == [{"type": "message_new"}]
    assert polled and polled[0]["ts"] == "77"
    assert not [url for url in recorder.urls() if url.startswith("https://dead.example")]
    assert adapter.cursor["ts"] == 12


def test_http_error_resets_poll_server_and_next_call_refreshes():
    state = {"calls": 0, "long_poll": 0, "polls": []}

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "groups.getLongPollServer" in url:
            state["long_poll"] += 1
            return httpx.Response(
                200,
                json={
                    "response": {
                        "key": f"key-{state['long_poll']}",
                        "server": f"https://lp.example/wh{state['long_poll']}",
                        "ts": 10,
                    }
                },
            )
        if "groups.getById" in url:
            return httpx.Response(200, json={"response": {"groups": [{"id": GROUP_ID}]}})
        state["polls"].append(url.rsplit("/", 1)[-1].split("?", 1)[0])
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(502, json={})
        return httpx.Response(200, json={"ts": 20, "updates": [{"type": "message_new"}]})

    adapter, _ = make_adapter(responder)
    run(adapter.connect())

    assert run(adapter.get_updates()) == []
    # Адрес и ключ сброшены, позиция сохранена.
    assert adapter.cursor["server"] is None
    assert adapter.cursor["key"] is None
    assert adapter.cursor["ts"] == 10

    updates = run(adapter.get_updates())

    assert updates == [{"type": "message_new"}]
    assert state["long_poll"] == 2  # сервер перезапрошен
    assert state["polls"] == ["wh1", "wh2"]  # второй опрос ушёл на новый адрес
    assert adapter.cursor["ts"] == 20


def test_network_error_resets_poll_server():
    def responder(request: httpx.Request) -> httpx.Response:
        if "groups.getLongPollServer" in str(request.url):
            return httpx.Response(
                200, json={"response": {"key": "k", "server": LONG_POLL_SERVER, "ts": 10}}
            )
        if "groups.getById" in str(request.url):
            return httpx.Response(200, json={"response": {"groups": [{"id": GROUP_ID}]}})
        raise httpx.ConnectError("нет соединения")

    adapter, _ = make_adapter(responder)
    run(adapter.connect())

    assert run(adapter.get_updates()) == []
    assert adapter.cursor["server"] is None and adapter.cursor["key"] is None
    assert adapter.cursor["ts"] == 10


def test_send_text_splits_and_replies_only_first_part():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    long_text = "а" * (MAX_TEXT_LENGTH + 10)
    result = run(adapter.send_text("2000000001", long_text, reply_to="777"))

    assert result.ok is True
    sent = sent_params(recorder)
    assert len(sent) == 2
    assert all(len(params["message"]) <= MAX_TEXT_LENGTH for params in sent)
    assert sent[0]["reply_to"] == "777"
    assert "reply_to" not in sent[1]
    assert sent[0]["random_id"] != sent[1]["random_id"]


def test_send_text_empty_is_invalid():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    result = run(adapter.send_text("42", ""))

    assert result.error is ErrorCategory.INVALID
    assert sent_params(recorder) == []


def test_send_text_rate_limit_from_envelope_is_retryable():
    adapter, _ = make_adapter(router(send=vk_error(9, "Flood control")))
    result = run(adapter.send_text("42", "привет"))

    assert result.error is ErrorCategory.RATE_LIMIT
    assert is_retryable(result.error) is True


def test_send_text_rate_limit_from_http_status():
    adapter, _ = make_adapter(
        router(send=lambda request: httpx.Response(429, json={}))
    )
    result = run(adapter.send_text("42", "привет"))

    assert result.error is ErrorCategory.RATE_LIMIT
    assert result.retryable is True


def test_send_text_auth_failure_is_not_retryable():
    adapter, _ = make_adapter(router(send=vk_error(5, "User authorization failed")))
    result = run(adapter.send_text("42", "привет"))

    assert result.error is ErrorCategory.AUTH
    assert result.retryable is False


def test_send_text_network_error_returns_result():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет соединения")

    adapter, _ = make_adapter(router(send=boom))
    result = run(adapter.send_text("42", "привет"))

    assert result.error is ErrorCategory.NETWORK
    assert TOKEN not in (result.detail or "")


def test_send_text_part_failure_returns_that_result():
    calls = {"count": 0}

    def send(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        if calls["count"] == 1:
            return httpx.Response(200, json={"response": 1})
        return httpx.Response(503, json={})

    adapter, _ = make_adapter(router(send=send))
    result = run(adapter.send_text("42", "а" * (MAX_TEXT_LENGTH + 10)))

    assert result.error is ErrorCategory.TRANSIENT
    assert calls["count"] == 2


def test_send_text_server_error_is_transient():
    adapter, _ = make_adapter(
        router(send=lambda request: httpx.Response(500, json={}))
    )
    result = run(adapter.send_text("42", "привет"))
    assert result.error is ErrorCategory.TRANSIENT
    assert result.retryable is True


# --- длинный опрос --------------------------------------------------------


def test_get_updates_uses_cursor_and_updates_ts():
    adapter, recorder = make_adapter(
        router(events=lambda request: httpx.Response(200, json={"ts": 11, "updates": [{"type": "message_new"}]}))
    )
    run(adapter.connect())
    updates = run(adapter.get_updates(timeout=5))

    assert updates == [{"type": "message_new"}]
    poll = [params for url, params in zip(recorder.urls(), recorder.params) if url.startswith(LONG_POLL_SERVER)]
    assert poll[0]["act"] == "a_check"
    assert poll[0]["key"] == "poll-key"
    assert poll[0]["ts"] == "10"
    assert poll[0]["wait"] == "5"
    assert adapter.cursor["ts"] == 11


def test_get_updates_prepares_server_when_cursor_empty():
    adapter, recorder = make_adapter(
        router(events=lambda request: httpx.Response(200, json={"ts": 21, "updates": []}))
    )
    assert run(adapter.get_updates()) == []
    assert recorder.methods()[0] == "groups.getLongPollServer"
    assert adapter.cursor["ts"] == 21


def test_get_updates_failed_1_takes_new_ts():
    seen: list[str] = []

    def events(request: httpx.Request) -> httpx.Response:
        ts = request.url.params["ts"]
        seen.append(ts)
        if len(seen) == 1:
            return httpx.Response(200, json={"failed": 1, "ts": 100})
        return httpx.Response(200, json={"ts": 101, "updates": [{"type": "message_new"}]})

    adapter, _ = make_adapter(router(events=events))
    run(adapter.connect())
    updates = run(adapter.get_updates())

    assert updates == [{"type": "message_new"}]
    assert seen == ["10", "100"]  # новый ts из ответа ушёл в следующий запрос
    assert adapter.cursor["ts"] == 101


def test_get_updates_failed_1_without_ts_returns_empty():
    adapter, _ = make_adapter(
        router(events=lambda request: httpx.Response(200, json={"failed": 1}))
    )
    run(adapter.connect())
    assert run(adapter.get_updates()) == []


def test_get_updates_failed_2_refreshes_key():
    poll_keys: list[str] = []
    refresh = {"count": 0}

    def long_poll(request: httpx.Request) -> httpx.Response:
        # Первый запрос — connect; дальше платформа «выдаёт» обновлённый key.
        refresh["count"] += 1
        if refresh["count"] == 1:
            return long_poll_server(key="poll-key", ts=10)(request)
        return long_poll_server(key="key-1", ts=51)(request)

    def events(request: httpx.Request) -> httpx.Response:
        poll_keys.append(request.url.params["key"])
        if len(poll_keys) == 1:
            return httpx.Response(200, json={"failed": 2})
        return httpx.Response(200, json={"ts": 40, "updates": []})

    adapter, recorder = make_adapter(router(long_poll=long_poll, events=events))
    run(adapter.connect())
    run(adapter.get_updates())

    assert poll_keys == ["poll-key", "key-1"]
    assert adapter.cursor["key"] == "key-1"
    assert recorder.methods().count("groups.getLongPollServer") == 2


def test_get_updates_failed_3_refreshes_key_and_ts():
    poll: list[tuple[str, str]] = []
    refresh = {"count": 0}

    def long_poll(request: httpx.Request) -> httpx.Response:
        refresh["count"] += 1
        if refresh["count"] == 1:
            return long_poll_server(key="poll-key", ts=10)(request)
        return long_poll_server(key="key-1", ts=51)(request)

    def events(request: httpx.Request) -> httpx.Response:
        poll.append((request.url.params["key"], request.url.params["ts"]))
        if len(poll) == 1:
            return httpx.Response(200, json={"failed": 3})
        return httpx.Response(200, json={"ts": 60, "updates": [{"type": "message_new"}]})

    adapter, _ = make_adapter(router(long_poll=long_poll, events=events))
    run(adapter.connect())
    updates = run(adapter.get_updates())

    assert updates == [{"type": "message_new"}]
    assert poll[0] == ("poll-key", "10")
    assert poll[1] == ("key-1", "51")
    assert adapter.cursor["ts"] == 60


def test_get_updates_network_error_returns_empty():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет соединения")

    adapter, _ = make_adapter(router(events=boom))
    run(adapter.connect())
    assert run(adapter.get_updates()) == []


def test_get_updates_http_error_returns_empty():
    adapter, _ = make_adapter(
        router(events=lambda request: httpx.Response(502, json={}))
    )
    run(adapter.connect())
    assert run(adapter.get_updates()) == []
    assert adapter.cursor["ts"] == 10


def test_get_updates_server_prepare_failure_returns_empty():
    adapter, _ = make_adapter(vk_error(5))
    assert run(adapter.get_updates()) == []


# --- нормализация ---------------------------------------------------------


def message_new(message: dict[str, Any], **extra: Any) -> dict[str, Any]:
    update: dict[str, Any] = {"type": "message_new", "object": {"message": message}}
    update.update(extra)
    return update


def normalize(update: dict[str, Any], *, screen_name: str = "prokop_bot") -> Any:
    adapter = VkAdapter(
        TOKEN, GROUP_ID, client=httpx.AsyncClient(transport=httpx.MockTransport(ok({})))
    )
    adapter.group = {"id": GROUP_ID, "screen_name": screen_name}
    return adapter.normalize(update)


def test_normalize_dialog_message():
    event = normalize(
        message_new(
            {
                "peer_id": 42,
                "from_id": 42,
                "id": 100,
                "conversation_message_id": 7,
                "text": "привет",
                "out": 0,
            }
        )
    )
    assert event is not None
    assert event.text == "привет"
    assert event.message_type is MessageType.TEXT
    assert event.author.user_id == "42"
    assert event.source.platform == "vk"
    assert event.source.chat_type == "dm"
    assert event.source.chat_id == "42"
    assert event.event_id == "42:7"


def test_normalize_group_message():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "id": 5,
                "conversation_message_id": 15,
                "text": "в беседе",
            }
        )
    )
    assert event is not None
    assert event.source.chat_type == "group"
    assert event.source.chat_id == "2000000005"
    assert event.event_id == "2000000005:15"


def test_normalize_community_message_is_channel():
    event = normalize(
        message_new({"peer_id": -GROUP_ID, "from_id": BOT_PEER, "id": 1, "text": "пост"})
    )
    assert event is not None
    assert event.source.chat_type == "channel"


def test_normalize_echo_of_own_message_is_ignored():
    echo = message_new(
        {"peer_id": 2000000005, "from_id": BOT_PEER, "id": 9, "text": "наш ответ", "out": 1}
    )
    assert normalize(echo) is None


def test_normalize_incoming_message_is_not_echo():
    incoming = message_new(
        {"peer_id": 2000000005, "from_id": 77, "id": 9, "text": "вопрос", "out": 1}
    )
    assert normalize(incoming) is not None


def test_normalize_mentions_bot_by_group_markup():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "text": "[club123456789|Прокоп] помоги",
            }
        )
    )
    assert event is not None
    assert event.mentions_bot is True


def test_normalize_mention_of_other_community_is_not_bot():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "text": "[club987654321|Другой] помоги",
            }
        )
    )
    assert event is not None
    assert event.mentions_bot is False


def test_normalize_similar_group_id_is_not_bot():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "text": "[club1234567890|Похожий] помоги",
            }
        )
    )
    assert event is not None
    assert event.mentions_bot is False


def test_normalize_mentions_bot_by_screen_name():
    event = normalize(
        message_new(
            {"peer_id": 2000000005, "from_id": 77, "text": "@prokop_bot помоги"}
        )
    )
    assert event is not None
    assert event.mentions_bot is True


def test_normalize_similar_screen_name_is_not_bot():
    event = normalize(
        message_new(
            {"peer_id": 2000000005, "from_id": 77, "text": "@prokop_bot_extra помоги"}
        )
    )
    assert event is not None
    assert event.mentions_bot is False


def test_normalize_reply_to_bot_message():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "id": 3,
                "text": "уточняю",
                "reply_message": {"id": 900, "from_id": BOT_PEER, "text": "ответ бота"},
            }
        )
    )
    assert event is not None
    assert event.reply_to == "900"
    assert event.reply_to_bot is True


def test_normalize_reply_to_human_message():
    event = normalize(
        message_new(
            {
                "peer_id": 2000000005,
                "from_id": 77,
                "id": 3,
                "text": "уточняю",
                "reply_message": {"id": 900, "from_id": 78},
            }
        )
    )
    assert event is not None
    assert event.reply_to_bot is False


def test_normalize_photo_attachment():
    event = normalize(
        message_new(
            {
                "peer_id": 42,
                "from_id": 42,
                "id": 4,
                "text": "смотри",
                "attachments": [
                    {"type": "photo", "photo": {"owner_id": 42, "id": 555}},
                ],
            }
        )
    )
    assert event is not None
    assert event.message_type is MessageType.PHOTO
    assert event.attachments == ["42_555"]


def test_normalize_document_attachment():
    event = normalize(
        message_new(
            {
                "peer_id": 42,
                "from_id": 42,
                "id": 5,
                "attachments": [{"type": "doc", "doc": {"owner_id": 42, "id": 7}}],
            }
        )
    )
    assert event is not None
    assert event.message_type is MessageType.DOCUMENT
    assert event.attachments == ["42_7"]


def test_normalize_empty_message_is_unknown_type():
    event = normalize(message_new({"peer_id": 42, "from_id": 42, "id": 6}))
    assert event is not None
    assert event.message_type is MessageType.UNKNOWN
    assert event.text == ""


def test_normalize_ignores_other_events():
    assert normalize({"type": "message_reply", "object": {}}) is None
    assert normalize({"type": "message_new"}) is None
    assert normalize({"type": "message_new", "object": {"message": {"text": "без peer"}}}) is None
    assert normalize("не объект") is None


def test_normalize_uses_message_id_without_conversation_id():
    event = normalize(message_new({"peer_id": 42, "from_id": 42, "id": 8, "text": "x"}))
    assert event is not None
    assert event.event_id == "42:8"


def test_normalize_event_without_ids_has_no_event_id():
    event = normalize(message_new({"peer_id": 42, "from_id": 42, "text": "x"}))
    assert event is not None
    assert event.event_id is None


# --- индикатор набора и информация о чате ---------------------------------


def test_set_typing_in_dialog_sends_activity():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.set_typing("42"))

    activity = [
        params for url, params in zip(recorder.urls(), recorder.params)
        if "messages.setActivity" in url
    ]
    assert activity
    assert activity[0]["user_id"] == "42"
    assert activity[0]["type"] == "typing"
    assert activity[0]["group_id"] == str(GROUP_ID)


def test_set_typing_skips_conversation():
    adapter, recorder = make_adapter(router())
    run(adapter.connect())
    run(adapter.set_typing("2000000005"))

    assert not [url for url in recorder.urls() if "messages.setActivity" in url]


def test_set_typing_failure_does_not_raise():
    adapter, _ = make_adapter(router(send=vk_error(10, "Internal server error")))
    run(adapter.set_typing("42"))  # не должно бросить


def test_chat_info_for_conversation():
    payload = {
        "count": 1,
        "items": [
            {
                "peer": {"id": 2000000005, "type": "chat"},
                "chat_settings": {"title": "Рабочая беседа", "members_count": 12},
            }
        ],
    }
    adapter, _ = make_adapter(ok(payload))
    info = run(adapter.chat_info("2000000005"))

    assert info.chat_id == "2000000005"
    assert info.title == "Рабочая беседа"
    assert info.kind == "group"
    assert info.member_count == 12


def test_chat_info_falls_back_on_error():
    adapter, _ = make_adapter(vk_error(100, "One of the parameters is invalid"))
    info = run(adapter.chat_info("2000000005"))

    assert info.chat_id == "2000000005"
    assert info.kind == "group"
    assert info.title is None


def test_chat_info_falls_back_on_network_error():
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет соединения")

    adapter, _ = make_adapter(boom)
    info = run(adapter.chat_info("-123"))
    assert info.kind == "channel"


# --- неподдерживаемые операции --------------------------------------------


def test_media_and_cards_are_unsupported():
    adapter, recorder = make_adapter(router())

    assert run(adapter.send_media("42", "файл.pdf")).error is ErrorCategory.UNSUPPORTED
    assert run(adapter.send_cards("42", [{"title": "x"}])).error is ErrorCategory.UNSUPPORTED
    assert run(adapter.edit_message("42", "1", "x")).error is ErrorCategory.UNSUPPORTED
    assert recorder.requests == []


# --- гигиена --------------------------------------------------------------


def test_vk_source_has_no_personal_paths():
    import prokop.gateway.vk as module

    rx = re.compile(r"C:\\Users\\|C:/Users/|/home/[A-Za-z0-9._-]+/")
    source = Path(module.__file__).read_text(encoding="utf-8")
    assert not rx.search(source)
