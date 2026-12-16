"""Тесты рантайма гейтвея: подключение, курсоры, опрос, доставка, дренаж.

Сети нет: фейковые адаптеры и `httpx.MockTransport` для реальных. Проверяются
факты, которые видит человек: подключение до опроса (без него не работают
упоминания в группе), восстановленный курсор, ответ дошёл до ``send_text`` с
тредом и ``event_id``, неадресованное не запускает ход, повтор события не
повторяет ход, очередь даёт ответы по порядку, прерывание — один ответ, дренаж
помечает сессию ожидающей, следующий запуск её продолжает, ретрай только у
``retry_safe``, состояние пишется туда, откуда его читает `gateway status`.
"""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from prokop.gateway.adapters import ErrorCategory, SendResult
from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.runtime import (
    DEFAULT_RESUME_PROMPT,
    MAX_SEND_ATTEMPTS,
    GatewayConnectionError,
    GatewayRuntime,
    parse_session_key,
    response_text,
)
from prokop.gateway.state import GatewayState
from prokop.gateway.telegram import TelegramAdapter
from prokop.gateway.vk import VkAdapter
from prokop.lockfile import FileLock, LockError


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Ни один тест не должен писать в реальный ``~/.prokop``."""
    from prokop import home as home_mod

    monkeypatch.setenv(home_mod.ENV_HOME, str(tmp_path / "prokop_home"))
    monkeypatch.setenv(home_mod.ENV_PROFILE, "test")
    home_mod.reset_cache()
    yield tmp_path / "prokop_home"
    home_mod.reset_cache()


def run(coro):
    return asyncio.run(coro)


class FakeAdapter:
    """Адаптер платформы без сети: отдаёт заготовленные пачки событий."""

    platform = "telegram"
    retry_safe = False

    def __init__(self, batches=None, *, fail_connect: bool = False) -> None:
        self.batches = list(batches or [])
        self.cursor = None
        self.cursor_accepts = True
        self.cursor_at_first_poll = None
        self.sent: list[tuple[str, str]] = []
        self.sent_kwargs: list[dict] = []
        self.typing: list[str] = []
        self.updates_calls: list[int] = []
        self.connects = 0
        self.disconnected = 0
        self.fail_connect = fail_connect
        self.send_plan: list[SendResult] = []

    async def connect(self):
        self.connects += 1
        if self.fail_connect:
            raise RuntimeError("401 Unauthorized")

    async def get_updates(self, timeout=25):
        if self.cursor_at_first_poll is None:
            self.cursor_at_first_poll = self.cursor
        self.updates_calls.append(timeout)
        return self.batches.pop(0) if self.batches else []

    def normalize(self, update):
        return update

    def set_cursor(self, cursor):
        if not self.cursor_accepts:
            return False
        self.cursor = cursor
        return True

    async def send_text(self, chat_id, text, *, reply_to=None, event_id=None, thread_id=None):
        self.sent.append((chat_id, text))
        self.sent_kwargs.append(
            {"reply_to": reply_to, "event_id": event_id, "thread_id": thread_id}
        )
        if self.send_plan:
            return self.send_plan.pop(0)
        return SendResult.success("1")

    async def set_typing(self, chat_id, *, action="typing"):
        self.typing.append(chat_id)

    async def disconnect(self):
        self.disconnected += 1


def event(
    text: str = "привет",
    *,
    chat_type: str = "dm",
    chat_id: str = "100",
    event_id: str | None = "1",
    platform: str = "telegram",
    mentions_bot: bool = False,
    thread_id: str | None = None,
    message_id: str | None = None,
    is_callback: bool = False,
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(
            platform=platform, chat_type=chat_type, chat_id=chat_id, thread_id=thread_id
        ),
        event_id=event_id,
        mentions_bot=mentions_bot,
        message_id=message_id,
        is_callback=is_callback,
    )


def make_runtime(
    adapter: FakeAdapter,
    *,
    run_turn=None,
    state: GatewayState | None = None,
    state_path=None,
    **kwargs,
) -> GatewayRuntime:
    return GatewayRuntime(
        [adapter],
        run_turn=run_turn or echo_turn,
        state=state if state is not None else GatewayState(),
        state_path=state_path,
        authorizer=SenderGate(allow_all=True),
        **kwargs,
    )


def make_multi_runtime(adapters, *, state_path=None, **kwargs) -> GatewayRuntime:
    return GatewayRuntime(
        adapters,
        run_turn=echo_turn,
        state=kwargs.pop("state", GatewayState()),
        state_path=state_path,
        authorizer=SenderGate(allow_all=True),
        **kwargs,
    )


async def echo_turn(session: str, text: str) -> str:
    return f"эхо: {text}"


class Sleeper:
    """Подмена ``asyncio.sleep``: запоминает паузы и не тратит время."""

    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.delays.append(seconds)


# --- вспомогательные функции ----------------------------------------------


def test_parse_session_key():
    assert parse_session_key("telegram:group:-100") == ("telegram", "-100")
    assert parse_session_key("vk:dm:42") == ("vk", "42")
    assert parse_session_key("telegram:channel:1:77") == ("telegram", "1")
    assert parse_session_key("мусор") is None
    assert parse_session_key("") is None


def test_response_text_from_string_and_object():
    class Turn:
        final_response = "итог"
        error = None

    assert response_text("просто строка") == "просто строка"
    assert response_text(Turn()) == "итог"
    assert response_text(None) == ""
    assert "сбой" in response_text(type("X", (), {"final_response": None, "error": "сбой"})())


def test_non_polling_adapter_is_rejected():
    class NoPolling:
        platform = "telegram"

    with pytest.raises(TypeError) as excinfo:
        make_runtime(NoPolling())  # type: ignore[arg-type]
    assert "PollingAdapter" in str(excinfo.value)


# --- B1: подключение -------------------------------------------------------


def test_run_connects_and_disconnects_each_adapter_once():
    adapter = FakeAdapter([[event()]])
    runtime = make_runtime(adapter)
    run(runtime.run(once=True))

    assert adapter.connects == 1
    assert adapter.disconnected == 1
    assert runtime.connected == ()


def test_connect_failure_stops_start_without_polling(isolated_home):
    first = FakeAdapter([[event()]])
    second = FakeAdapter([[event()]], fail_connect=True)
    second.platform = "max"
    runtime = make_multi_runtime([first, second], state_path=isolated_home / "s.json")

    with pytest.raises(GatewayConnectionError) as excinfo:
        run(runtime.run(once=True))

    assert excinfo.value.platform == "max"
    assert first.updates_calls == [] and second.updates_calls == []
    assert first.connects == 1 and second.connects == 1
    # Подключённый отключён, неподключённый — нет; повторного disconnect нет.
    assert first.disconnected == 1
    assert second.disconnected == 0
    assert runtime.stats.get("connect_failures") == 1


def test_connect_failure_does_not_leak_lock(tmp_path):
    path = tmp_path / "gateway" / "gateway.lock"
    adapter = FakeAdapter([], fail_connect=True)
    runtime = make_runtime(adapter, lock=FileLock(path, timeout=0.2))

    with pytest.raises(GatewayConnectionError):
        run(runtime.run(once=True))

    probe = FileLock(path, timeout=0.2)
    assert probe.acquire() is True
    probe.release()


# --- B2: курсоры восстанавливаются ----------------------------------------


def test_saved_cursor_is_applied_before_first_poll():
    state = GatewayState()
    state.set_cursor("telegram", 42)
    adapter = FakeAdapter([])
    run(make_runtime(adapter, state=state).run(once=True))

    assert adapter.cursor_at_first_poll == 42


def test_rejected_cursor_is_logged_not_silent(caplog):
    """Битый курсор в состоянии не принимается молча: в лог уходит warning."""
    state = GatewayState()
    state.set_cursor("telegram", {"bad": 1})
    adapter = FakeAdapter([])
    adapter.cursor_accepts = False

    with caplog.at_level(logging.WARNING):
        run(make_runtime(adapter, state=state).run(once=True))

    assert "не принял сохранённый курсор" in caplog.text


def test_cursor_restored_for_real_telegram_adapter(isolated_home):
    seen: list[dict] = []

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": {"id": 42, "username": "bot"}})
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx.Response(200, json={"ok": True, "result": []})

    adapter = TelegramAdapter(
        "1:TEST", client=httpx.AsyncClient(transport=httpx.MockTransport(responder))
    )
    state = GatewayState()
    state.set_cursor("telegram", 42)
    runtime = GatewayRuntime(
        [adapter],
        run_turn=echo_turn,
        state=state,
        state_path=isolated_home / "state.json",
        authorizer=SenderGate(allow_all=True),
    )
    run(runtime.run(once=True))

    assert seen and seen[0]["offset"] == 42


def test_cursor_restored_for_real_vk_adapter(isolated_home):
    poll_params: list[dict] = []

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "groups.getLongPollServer" in url:
            return httpx.Response(
                200, json={"response": {"key": "k", "server": "https://lp.example/x", "ts": 10}}
            )
        if "groups.getById" in url:
            return httpx.Response(200, json={"response": {"groups": [{"id": 1}]}})
        poll_params.append(dict(request.url.params))
        return httpx.Response(200, json={"ts": 78, "updates": []})

    adapter = VkAdapter(
        "vk1.t", 1, client=httpx.AsyncClient(transport=httpx.MockTransport(responder))
    )
    state = GatewayState()
    state.set_cursor("vk", {"ts": 77, "server": "https://lp.example/x"})
    runtime = GatewayRuntime(
        [adapter],
        run_turn=echo_turn,
        state=state,
        state_path=isolated_home / "state.json",
        authorizer=SenderGate(allow_all=True),
    )
    run(runtime.run(once=True))

    assert poll_params and poll_params[0]["ts"] == "77"
    assert adapter.cursor["ts"] == 78


# --- доставка --------------------------------------------------------------


def test_response_reaches_send_text():
    adapter = FakeAdapter([[event("привет")]])
    seen: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        seen.append((session, text))
        return "ответ агента"

    runtime = make_runtime(adapter, run_turn=turn)
    run(runtime.run(once=True))

    assert seen == [("telegram:dm:100", "привет")]
    assert adapter.sent == [("100", "ответ агента")]
    assert adapter.typing == ["100"]
    assert adapter.disconnected == 1


def test_delivery_passes_event_id_and_thread():
    adapter = FakeAdapter([[event("привет", event_id="42", thread_id="7")]])
    run(make_runtime(adapter).run(once=True))

    assert adapter.sent_kwargs[-1] == {
        "reply_to": None,
        "event_id": "42",
        "thread_id": "7",
    }


def test_event_text_is_passed_byte_for_byte():
    text = "  @prokop_bot  привет,\nкак дела?  "
    adapter = FakeAdapter([[event(text, chat_type="group", mentions_bot=True)]])
    captured: list[str] = []

    async def turn(session: str, received: str) -> str:
        captured.append(received)
        return "ок"

    run(make_runtime(adapter, run_turn=turn).run(once=True))

    assert captured == [text]


def test_unaddressed_group_message_does_not_run_turn():
    adapter = FakeAdapter([[event("реплика в воздух", chat_type="group")]])
    calls: list[str] = []

    async def turn(session: str, text: str) -> str:
        calls.append(text)
        return "не должно быть"

    runtime = make_runtime(adapter, run_turn=turn)
    run(runtime.run(once=True))

    assert calls == []
    assert adapter.sent == []
    assert runtime.stats.get("not_addressed") == 1


def test_group_message_with_mention_is_answered():
    adapter = FakeAdapter(
        [[event("@prokop_bot помоги", chat_type="group", mentions_bot=True)]]
    )
    run(make_runtime(adapter).run(once=True))
    assert adapter.sent


def test_policy_without_mention_requirement_answers_group():
    adapter = FakeAdapter([[event("просто реплика", chat_type="group")]])
    runtime = make_runtime(
        adapter, addressing=AddressingPolicy(require_mention=False)
    )
    run(runtime.run(once=True))
    assert adapter.sent


def test_normalize_failure_is_skipped():
    class Broken(FakeAdapter):
        def normalize(self, update):
            raise ValueError("мусор")

    adapter = Broken([[event()]])
    run(make_runtime(adapter).run(once=True))
    assert adapter.sent == []


def test_poll_failure_does_not_stop_cycle():
    class Flaky(FakeAdapter):
        def __init__(self):
            super().__init__([[event()]])
            self.failed = False

        async def get_updates(self, timeout=25):
            if not self.failed:
                self.failed = True
                raise RuntimeError("сеть")
            return await super().get_updates(timeout=timeout)

    adapter = Flaky()
    runtime = make_runtime(adapter)
    run(runtime.run(once=True))
    assert runtime.stats.get("poll_failures") == 1


# --- сквозной путь на реальном адаптере (B1 + M3) -------------------------


def telegram_router(updates: list[dict], sent: list[dict]):
    """Транспорт Telegram: getMe → бот, getUpdates → пачка, sendMessage → id."""

    def responder(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/getMe"):
            return httpx.Response(
                200, json={"ok": True, "result": {"id": 42, "username": "prokop_bot"}}
            )
        if url.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": updates})
        if url.endswith("/sendChatAction"):
            return httpx.Response(200, json={"ok": True, "result": True})
        body = json.loads(request.content.decode("utf-8"))
        sent.append(body)
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 5}})

    return responder


def group_message(text: str, *, mention: bool = True, thread_id: int | None = None) -> dict:
    message: dict = {
        "message_id": 1,
        "text": text,
        "from": {"id": 77, "first_name": "Иван"},
        "chat": {"id": -100, "type": "supergroup"},
    }
    if mention:
        message["entities"] = [
            {"type": "mention", "offset": 0, "length": len("@prokop_bot")}
        ]
    if thread_id is not None:
        message["message_thread_id"] = thread_id
    return {"update_id": 100, "message": message}


def real_telegram_runtime(update: dict, sent: list[dict], calls: list[str], **kwargs):
    adapter = TelegramAdapter(
        "1:TEST",
        client=httpx.AsyncClient(transport=httpx.MockTransport(telegram_router([update], sent))),
    )

    async def turn(session: str, text: str) -> str:
        calls.append(text)
        return "ответ"

    runtime = GatewayRuntime(
        [adapter],
        run_turn=turn,
        state=GatewayState(),
        state_path=kwargs.pop("state_path", None),
        authorizer=SenderGate(allow_all=True),
        **kwargs,
    )
    return runtime


def test_real_telegram_connect_enables_group_mention(isolated_home):
    """Упоминание распознаётся только после connect(): bot заполнен им же."""
    sent: list[dict] = []
    calls: list[str] = []
    runtime = real_telegram_runtime(
        group_message("@prokop_bot помоги"), sent, calls, state_path=isolated_home / "s.json"
    )

    run(runtime.run(once=True))

    assert calls == ["@prokop_bot помоги"]
    assert sent and sent[0]["chat_id"] == "-100"


def test_real_telegram_group_without_mention_is_ignored(isolated_home):
    sent: list[dict] = []
    calls: list[str] = []
    runtime = real_telegram_runtime(
        group_message("реплика без упоминания", mention=False),
        sent,
        calls,
        state_path=isolated_home / "s.json",
    )

    run(runtime.run(once=True))

    assert calls == []
    assert sent == []


def test_real_telegram_reply_goes_to_thread(isolated_home):
    sent: list[dict] = []
    calls: list[str] = []
    runtime = real_telegram_runtime(
        group_message("@prokop_bot помоги", thread_id=99),
        sent,
        calls,
        state_path=isolated_home / "s.json",
    )

    run(runtime.run(once=True))

    assert sent and sent[0]["message_thread_id"] == 99


# --- дедупликация ----------------------------------------------------------


def test_duplicate_event_id_is_skipped():
    adapter = FakeAdapter([[event("раз", event_id="42"), event("два", event_id="42")]])
    calls: list[str] = []

    async def turn(session: str, text: str) -> str:
        calls.append(text)
        return "ок"

    runtime = make_runtime(adapter, run_turn=turn)
    run(runtime.run(once=True))

    assert calls == ["раз"]
    assert runtime.stats.get("duplicates") == 1


def test_duplicate_after_restart_is_skipped():
    """Новый процесс на том же состоянии не повторяет ход по тому же событию."""
    state = GatewayState()
    first = FakeAdapter([[event("раз", event_id="42")]])
    run(make_runtime(first, state=state).run(once=True))

    second = FakeAdapter([[event("раз", event_id="42")]])
    calls: list[str] = []

    async def turn(session: str, text: str) -> str:
        calls.append(text)
        return "ок"

    run(make_runtime(second, run_turn=turn, state=state).run(once=True))

    assert calls == []
    assert second.sent == []


def test_event_without_id_is_not_deduplicated():
    adapter = FakeAdapter(
        [[event("раз", event_id=None, chat_id="1"), event("два", event_id=None, chat_id="2")]]
    )
    runtime = make_runtime(adapter)
    run(runtime.run(once=True))
    assert len(adapter.sent) == 2


# --- сериализация по сессии ------------------------------------------------


def test_queue_mode_delivers_two_answers_in_order():
    state = GatewayState()
    adapter = FakeAdapter([[event("первый", event_id="1"), event("второй", event_id="2")]])
    order: list[str] = []

    async def turn(session: str, text: str) -> str:
        order.append(f"start:{text}")
        await asyncio.sleep(0.01)
        order.append(f"end:{text}")
        return f"ответ:{text}"

    runtime = make_runtime(
        adapter,
        run_turn=turn,
        state=state,
        guard=SessionGuard(mode=TurnMode.QUEUE),
    )
    run(runtime.run(once=True))

    assert [text for _chat, text in adapter.sent] == ["ответ:первый", "ответ:второй"]
    assert order == [
        "start:первый",
        "end:первый",
        "start:второй",
        "end:второй",
    ]


def test_interrupt_mode_answers_only_last_event_of_batch():
    adapter = FakeAdapter([[event("первый", event_id="1"), event("второй", event_id="2")]])
    runtime = make_runtime(adapter)
    run(runtime.run(once=True))

    assert [text for _chat, text in adapter.sent] == ["эхо: второй"]
    assert runtime.stats.get("interrupted") == 1


def test_interrupt_mode_cancels_running_turn():
    """Новое сообщение в следующем проходе отменяет уже идущий ход сессии."""
    adapter = FakeAdapter([[event("первый", event_id="1")], [event("второй", event_id="2")]])
    finished: list[str] = []

    async def turn(session: str, text: str) -> str:
        if text == "первый":
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                finished.append(f"cancelled:{text}")
                raise
        finished.append(text)
        return f"ответ:{text}"

    runtime = make_runtime(adapter, run_turn=turn)

    async def scenario() -> None:
        task = asyncio.create_task(runtime.run(once=False))
        await asyncio.sleep(0.05)
        await runtime.stop()
        await asyncio.wait({task}, timeout=2.0)

    run(scenario())

    assert "cancelled:первый" in finished
    assert [text for _chat, text in adapter.sent] == ["ответ:второй"]
    assert runtime.stats.get("interrupted") == 1


def test_cancelled_turn_does_not_clear_new_running_status():
    """Позднее завершение отменённого хода не затирает `running` нового."""
    runtime = make_runtime(FakeAdapter([]))
    session = "telegram:dm:100"

    first = runtime._begin_turn(session)
    second = runtime._begin_turn(session)
    assert runtime.state.session_status(session) == "running"

    runtime._end_turn(session, first)  # отменённый ход дошёл до finally
    assert runtime.state.session_status(session) == "running"

    runtime._end_turn(session, second)
    assert runtime.state.session_status(session) == "idle"


def test_two_sessions_do_not_block_each_other():
    adapter = FakeAdapter(
        [[event("раз", chat_id="1", event_id="1"), event("два", chat_id="2", event_id="2")]]
    )
    order: list[str] = []

    async def turn(session: str, text: str) -> str:
        await asyncio.sleep(0.01 if text == "раз" else 0)
        order.append(text)
        return "ок"

    run(make_runtime(adapter, run_turn=turn).run(once=True))

    assert sorted(order) == ["два", "раз"]


def test_concurrency_is_capped():
    events = [event(f"q{index}", chat_id=str(index), event_id=str(index)) for index in range(6)]
    adapter = FakeAdapter([events])
    active = {"now": 0, "peak": 0}

    async def turn(session: str, text: str) -> str:
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        await asyncio.sleep(0.01)
        active["now"] -= 1
        return "ок"

    runtime = make_runtime(adapter, run_turn=turn, max_concurrent_turns=2)
    run(runtime.run(once=True))

    assert active["peak"] <= 2
    assert len(adapter.sent) == 6


# --- доставка: ретраи ------------------------------------------------------


def test_retry_safe_adapter_retries_rate_limit():
    adapter = FakeAdapter([[event("привет")]])
    adapter.retry_safe = True
    adapter.send_plan = [
        SendResult.failure(ErrorCategory.RATE_LIMIT),
        SendResult.success("2"),
    ]
    sleeper = Sleeper()

    runtime = make_runtime(adapter, sleeper=sleeper)
    run(runtime.run(once=True))

    assert len(adapter.sent) == 2
    assert sleeper.delays == [0.5]
    assert runtime.stats.get("send_retries") == 1
    assert runtime.stats.get("delivered") == 1
    assert {item["event_id"] for item in adapter.sent_kwargs} == {"1"}


def test_not_retry_safe_adapter_sends_once():
    adapter = FakeAdapter([[event("привет")]])
    adapter.send_plan = [
        SendResult.failure(ErrorCategory.RATE_LIMIT),
        SendResult.success("2"),
    ]
    sleeper = Sleeper()

    runtime = make_runtime(adapter, sleeper=sleeper)
    run(runtime.run(once=True))

    assert len(adapter.sent) == 1
    assert sleeper.delays == []
    assert runtime.stats.get("send_failures") == 1


def test_retry_stops_after_max_attempts():
    adapter = FakeAdapter([[event("привет")]])
    adapter.retry_safe = True
    adapter.send_plan = [
        SendResult.failure(ErrorCategory.RATE_LIMIT) for _ in range(MAX_SEND_ATTEMPTS)
    ]
    sleeper = Sleeper()

    runtime = make_runtime(adapter, sleeper=sleeper)
    run(runtime.run(once=True))

    assert len(adapter.sent) == MAX_SEND_ATTEMPTS
    assert sleeper.delays == [0.5, 1.0]
    assert runtime.stats.get("send_failures") == 1


def test_non_retryable_error_is_not_retried():
    adapter = FakeAdapter([[event("привет")]])
    adapter.retry_safe = True
    adapter.send_plan = [SendResult.failure(ErrorCategory.INVALID)]
    sleeper = Sleeper()

    run(make_runtime(adapter, sleeper=sleeper).run(once=True))

    assert len(adapter.sent) == 1
    assert sleeper.delays == []


# --- дренаж и автопродолжение ---------------------------------------------


def test_stop_marks_pending_and_disconnects():
    state = GatewayState()
    adapter = FakeAdapter([[event("долгий ход")]])

    async def slow_turn(session: str, text: str) -> str:
        await asyncio.sleep(5)
        return "поздно"

    runtime = make_runtime(
        adapter, run_turn=slow_turn, state=state, drain_seconds=0.05
    )

    async def scenario() -> None:
        task = asyncio.create_task(runtime.run(once=False))
        await asyncio.sleep(0.02)
        await runtime.stop()
        await asyncio.wait({task}, timeout=2.0)

    run(scenario())

    assert state.list_pending() == ["telegram:dm:100"]
    assert state.session_status("telegram:dm:100") == "pending"
    assert adapter.disconnected == 1
    assert adapter.sent == []


def test_stop_is_idempotent():
    """Повторный stop() не отключает адаптеры ещё раз и не падает."""
    adapter = FakeAdapter([[event()]])
    runtime = make_runtime(adapter)
    run(runtime.run(once=True))
    assert adapter.disconnected == 1

    run(runtime.stop())
    assert adapter.disconnected == 1


def test_stop_before_run_does_not_touch_unconnected_adapters():
    adapter = FakeAdapter([])
    runtime = make_runtime(adapter)

    async def scenario() -> None:
        await runtime.stop()
        await runtime.stop()

    run(scenario())
    assert adapter.disconnected == 0


def test_pending_session_resumes_with_prompt_and_reply():
    state = GatewayState(profile="test")
    state.mark_pending("telegram:dm:777", "дренаж")
    state.remember_event("старое")
    adapter = FakeAdapter([])
    prompts: list[tuple[str, str]] = []

    async def turn(session: str, text: str) -> str:
        prompts.append((session, text))
        return "продолжение готово"

    runtime = make_runtime(adapter, run_turn=turn, state=state)
    run(runtime.run(once=True))

    assert prompts == [("telegram:dm:777", DEFAULT_RESUME_PROMPT)]
    assert adapter.sent == [("777", "продолжение готово")]
    assert state.list_pending() == []
    assert state.session_status("telegram:dm:777") == "idle"
    assert runtime.stats.get("resumed") == 1


def test_pending_session_without_adapter_stays_pending():
    state = GatewayState()
    state.mark_pending("max:dm:5", "дренаж")
    adapter = FakeAdapter([])

    runtime = make_runtime(adapter, state=state)
    run(runtime.run(once=True))

    assert state.list_pending() == ["max:dm:5"]


def test_resume_failure_keeps_session_pending():
    state = GatewayState()
    state.mark_pending("telegram:dm:9", "дренаж")

    async def broken(session: str, text: str) -> str:
        raise RuntimeError("модель недоступна")

    runtime = make_runtime(FakeAdapter([]), run_turn=broken, state=state)
    run(runtime.run(once=True))

    assert state.list_pending() == ["telegram:dm:9"]
    assert runtime.stats.get("resume_failures") == 1


# --- состояние, курсор, блокировка ----------------------------------------


def test_cursor_is_saved_after_poll():
    state = GatewayState()
    adapter = FakeAdapter([])
    adapter.cursor = 42

    run(make_runtime(adapter, state=state).run(once=True))

    assert state.cursor_for("telegram") == 42


def test_state_is_written_to_given_path(isolated_home):
    """Пишем туда, откуда читает `gateway status` (ctx.home/gateway/state.json)."""
    path = isolated_home / "test" / "gateway" / "state.json"
    adapter = FakeAdapter([[event("привет")]])

    run(make_runtime(adapter, state_path=path).run(once=True))

    assert path.exists()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["pid"] is not None
    assert payload["started_at"]


def test_state_is_saved_at_start_with_pid(isolated_home):
    """Живой процесс виден в status: pid записан до опроса."""
    path = isolated_home / "start.json"
    adapter = FakeAdapter([])
    runtime = make_runtime(adapter, state_path=path)
    seen_at_poll: list[dict] = []

    original = adapter.get_updates

    async def spy(timeout=25):
        seen_at_poll.append(json.loads(path.read_text(encoding="utf-8")))
        return await original(timeout=timeout)

    adapter.get_updates = spy  # type: ignore[method-assign]
    run(runtime.run(once=True))

    assert seen_at_poll and seen_at_poll[0]["pid"] is not None


def test_runtime_marks_started_and_runs_poll_timeout():
    adapter = FakeAdapter([])
    state = GatewayState()
    run(make_runtime(adapter, state=state, poll_timeout=7).run(once=True))

    assert adapter.updates_calls == [7]
    assert state.pid is not None
    assert state.started_at


def test_no_platform_token_in_state(capsys, caplog):
    """Токеном считается всё, что похоже на секрет: его нет ни в файле, ни в логах."""
    token = "123456:SECRET-TOKEN"
    adapter = FakeAdapter([[event("привет")]])

    runtime = make_runtime(adapter)
    runtime.state.set_cursor("telegram", {"token": token, "offset": 1})
    with caplog.at_level(logging.DEBUG):
        run(runtime.run(once=True))

    assert token not in caplog.text
    assert token not in str(runtime.state.to_dict())


def test_second_runtime_on_same_lock_raises(tmp_path):
    path = tmp_path / "gateway" / "gateway.lock"
    first = make_runtime(FakeAdapter([]), lock=FileLock(path, timeout=0.2))
    second = make_runtime(FakeAdapter([]), lock=FileLock(path, timeout=0.2))

    async def scenario() -> None:
        task = asyncio.create_task(first.run(once=False))
        await asyncio.sleep(0.02)
        try:
            with pytest.raises(LockError):
                await second.run(once=True)
        finally:
            await first.stop()
            await asyncio.wait({task}, timeout=2.0)

    run(scenario())


def test_lock_is_released_after_stop(tmp_path):
    path = tmp_path / "gateway" / "gateway.lock"
    runtime = make_runtime(FakeAdapter([]), lock=FileLock(path, timeout=0.2))

    run(runtime.run(once=True))

    probe = FileLock(path, timeout=0.2)
    assert probe.acquire() is True
    probe.release()


# --- 0.18.0: per-platform адресация, цитирование, встроенные команды --------


def test_addressing_by_platform_overrides_global():
    adapter = FakeAdapter(
        [[event("без упоминания", chat_type="group", platform="telegram")]]
    )
    runtime = make_runtime(
        adapter,
        addressing=AddressingPolicy(require_mention=True),
        addressing_by_platform={"telegram": AddressingPolicy(require_mention=False)},
    )

    run(runtime.run(once=True))

    assert adapter.sent


def test_addressing_by_platform_falls_back_to_global():
    adapter = FakeAdapter([[event("без упоминания", chat_type="group", platform="max")]])
    adapter.platform = "max"
    runtime = make_runtime(
        adapter,
        addressing=AddressingPolicy(require_mention=True),
        addressing_by_platform={"telegram": AddressingPolicy(require_mention=False)},
    )

    run(runtime.run(once=True))

    assert adapter.sent == []
    assert runtime.stats.get("not_addressed") == 1


def test_delivery_passes_message_id_as_reply_to():
    adapter = FakeAdapter([[event("привет", message_id="mid-9")]])
    run(make_runtime(adapter).run(once=True))

    assert adapter.sent_kwargs[-1]["reply_to"] == "mid-9"


def test_delivery_without_message_id_passes_no_reply_to():
    adapter = FakeAdapter([[event("привет", message_id=None)]])
    run(make_runtime(adapter).run(once=True))

    assert adapter.sent_kwargs[-1]["reply_to"] is None


def test_callback_delivery_has_no_reply_to():
    adapter = FakeAdapter([[event("да", message_id="orig-1", is_callback=True)]])
    run(make_runtime(adapter).run(once=True))

    assert adapter.sent_kwargs[-1]["reply_to"] is None


def test_delivery_to_adapter_without_reply_to_argument():
    class MinimalAdapter(FakeAdapter):
        async def send_text(self, chat_id, text):
            self.sent.append((chat_id, text))
            return SendResult.success("1")

    adapter = MinimalAdapter([[event("привет", message_id="mid-9")]])
    runtime = make_runtime(adapter)

    run(runtime.run(once=True))

    assert adapter.sent == [("100", "эхо: привет")]


def test_builtin_command_is_delivered_without_model_turn():
    from prokop.gateway.commands import handle_builtin_command

    adapter = FakeAdapter([[event("/id@prokop_bot", chat_type="group", platform="max", chat_id="-100")]])
    adapter.platform = "max"
    calls: list[str] = []

    async def turn(session: str, text: str) -> str:
        calls.append(text)
        return "модель"

    runtime = make_runtime(
        adapter,
        run_turn=turn,
        addressing_by_platform={"max": AddressingPolicy(require_mention=False)},
        event_command_handler=handle_builtin_command,
    )

    run(runtime.run(once=True))

    assert calls == []
    assert adapter.sent
    chat_id, text = adapter.sent[0]
    assert chat_id == "-100"
    assert "platform: max" in text
    assert "chat_id: -100" in text
    assert "user_id: u1" in text
    assert adapter.sent_kwargs[0]["reply_to"] is None


def test_command_handler_returns_none_but_builtin_works():
    from prokop.gateway.commands import handle_builtin_command

    adapter = FakeAdapter([[event("/start", platform="max", chat_id="42")]])
    adapter.platform = "max"
    runtime = make_runtime(adapter, event_command_handler=handle_builtin_command)

    run(runtime.run(once=True))

    assert adapter.sent and adapter.sent[0][0] == "42"
    assert "PROKOP" in adapter.sent[0][1]
    assert adapter.sent_kwargs[0]["reply_to"] is None
