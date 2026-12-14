"""Тесты рантайма гейтвея: опрос, дедупликация, адресация, доставка, дренаж.

Сети нет: адаптеры фейковые, ход — колбэк-заглушка, сон подменяется записью
пауз. Проверяются факты, которые видит человек: ответ дошёл до ``send_text``,
неадресованное не запускает ход, повтор события не повторяет ход, очередь
даёт ответы по порядку, прерывание — один ответ, дренаж помечает сессию
ожидающей, следующий запуск её продолжает, ретрай только у ``retry_safe``.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from prokop.gateway.adapters import ErrorCategory, SendResult
from prokop.gateway.addressing import AddressingPolicy
from prokop.gateway.auth import SenderGate
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.guard import SessionGuard, TurnMode
from prokop.gateway.runtime import (
    DEFAULT_RESUME_PROMPT,
    MAX_SEND_ATTEMPTS,
    GatewayRuntime,
    parse_session_key,
    response_text,
)
from prokop.gateway.state import GatewayState
from prokop.lockfile import FileLock, LockError


def run(coro):
    return asyncio.run(coro)


class FakeAdapter:
    """Адаптер платформы без сети: отдаёт заготовленные пачки событий."""

    platform = "telegram"
    retry_safe = False

    def __init__(self, batches=None) -> None:
        self.batches = list(batches or [])
        self.cursor = None
        self.sent: list[tuple[str, str]] = []
        self.typing: list[str] = []
        self.updates_calls: list[int] = []
        self.disconnected = 0
        self.send_plan: list[SendResult] = []

    async def get_updates(self, timeout=25):
        self.updates_calls.append(timeout)
        return self.batches.pop(0) if self.batches else []

    def normalize(self, update):
        return update

    async def send_text(self, chat_id, text, *, reply_to=None):
        self.sent.append((chat_id, text))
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
) -> InboundEvent:
    return InboundEvent(
        text=text,
        author=Author("u1", "Иван"),
        source=Source(platform=platform, chat_type=chat_type, chat_id=chat_id),
        event_id=event_id,
        mentions_bot=mentions_bot,
    )


def make_runtime(
    adapter: FakeAdapter,
    *,
    run_turn=None,
    state: GatewayState | None = None,
    **kwargs,
) -> GatewayRuntime:
    return GatewayRuntime(
        [adapter],
        run_turn=run_turn or echo_turn,
        state=state if state is not None else GatewayState(),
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
    adapter = FakeAdapter([])
    runtime = make_runtime(adapter)

    async def scenario() -> None:
        await runtime.stop()
        await runtime.stop()

    run(scenario())
    assert adapter.disconnected == 1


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
