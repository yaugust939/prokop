"""Тесты hooks: неизменяемые события, реестр и диспетчер без сети."""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import FrozenInstanceError

import pytest

from prokop.hooks import (
    EVENT_NAMES,
    ON_SESSION_END,
    ON_TOOL_RESULT,
    ON_TURN_END,
    HookDispatcher,
    HookRegistry,
    HooksConfig,
    SessionEndEvent,
    ToolResultEvent,
    TurnEndEvent,
    event_type_of,
)


def _tool_event(tool="run_command", **extra):
    return ToolResultEvent(
        session_id="s1",
        turn_id="t1",
        tool=tool,
        outcome="ok",
        duration_ms=2.5,
        message_id=1,
        **extra,
    )


def _turn_event(status="ok", **extra):
    return TurnEndEvent(
        session_id="s1",
        turn_id="t1",
        status=status,
        iterations=2,
        tool_calls=1,
        tokens_in=10,
        tokens_out=20,
        retries=0,
        provider_switches=0,
        wall_s=0.5,
        **extra,
    )


def _session_event(**extra):
    return SessionEndEvent(session_id="s1", reason="new", turns=2, **extra)


# --- события ---------------------------------------------------------------


def test_event_types_and_immutability():
    assert set(EVENT_NAMES) == {"on_tool_result", "on_turn_end", "on_session_end"}
    tool = _tool_event()
    assert event_type_of(tool) == ON_TOOL_RESULT
    assert event_type_of(_turn_event()) == ON_TURN_END
    assert event_type_of(_session_event()) == ON_SESSION_END
    assert event_type_of(TurnEndEvent) == ON_TURN_END
    assert event_type_of({"type": "on_tool_result"}) == ON_TOOL_RESULT

    with pytest.raises(FrozenInstanceError):
        tool.tool = "другой"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        _turn_event().status = "failed"  # type: ignore[misc]
    with pytest.raises(FrozenInstanceError):
        _session_event().reason = "exit"  # type: ignore[misc]


# --- реестр ----------------------------------------------------------------


def test_registry_register_aliases_and_events():
    registry = HookRegistry()
    seen = []

    def hook(event):
        seen.append(event)

    assert registry.register(ON_TOOL_RESULT, hook) is hook
    assert registry.register(TurnEndEvent, lambda e: None)
    assert len(registry) == 2
    assert registry.has_hooks(ON_TOOL_RESULT) is True
    assert registry.has_hooks("on_turn_end") is True
    assert registry.has_hooks("on_session_end") is False
    assert list(registry.hooks_for(ON_TOOL_RESULT)) == [hook]
    registry.unregister(ON_TOOL_RESULT, hook)
    assert registry.has_hooks(ON_TOOL_RESULT) is False


# --- диспетчер: изоляция ошибок и порядок ---------------------------------


def test_throwing_hook_isolated_from_second_and_reports_error():
    config = HooksConfig(queue_size=100, timeout_s=1.0, drain_timeout_s=2.0)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    good_seen = []

    def bad(event):
        raise RuntimeError("сломался hook")

    def good(event):
        good_seen.append(event.tool)

    dispatcher.register(ON_TOOL_RESULT, bad)
    dispatcher.register(ON_TOOL_RESULT, good)
    dispatcher.emit(_tool_event("echo"))
    assert bool(dispatcher.drain(2.0)) is True

    assert good_seen == ["echo"], "второй hook получил событие"
    assert len(errors) == 1
    assert errors[0]["error"] == "сломался hook"
    assert errors[0]["event"] == ON_TOOL_RESULT
    assert "bad" in errors[0]["hook"]
    dispatcher.close()


def test_async_throwing_hook_isolated():
    config = HooksConfig(queue_size=100, timeout_s=1.0)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    seen = []

    async def bad(event):
        raise ValueError("async сбой")

    async def good(event):
        seen.append(event.tool)

    dispatcher.register(ON_TOOL_RESULT, bad)
    dispatcher.register(ON_TOOL_RESULT, good)
    dispatcher.emit(_tool_event("ping"))
    assert bool(dispatcher.drain(2.0)) is True
    assert seen == ["ping"]
    assert errors and errors[0]["error"] == "async сбой"
    dispatcher.close()


def test_hanging_hook_times_out_and_other_hook_still_runs():
    config = HooksConfig(queue_size=100, timeout_s=0.05, drain_timeout_s=2.0)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    seen = []

    async def hanging(event):
        await asyncio.sleep(5)

    def good(event):
        seen.append(event.status)

    dispatcher.register(ON_TURN_END, hanging)
    dispatcher.register(ON_TURN_END, good)
    start = time.monotonic()
    dispatcher.emit(_turn_event())
    assert bool(dispatcher.drain(2.0)) is True
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, "зависший hook не блокирует доставку дольше таймаута"
    assert seen == ["ok"], "второй hook получил событие"
    assert errors and errors[0]["error"] == "timeout"
    dispatcher.close()


def test_sync_hanging_hook_times_out():
    config = HooksConfig(queue_size=100, timeout_s=0.05, drain_timeout_s=2.0)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    release = threading.Event()

    def hanging(event):
        release.wait(2.0)

    dispatcher.register(ON_SESSION_END, hanging)
    dispatcher.emit(_session_event())
    assert bool(dispatcher.drain(2.0)) is True
    assert errors and errors[0]["error"] == "timeout"
    release.set()
    dispatcher.close()


def test_order_of_events_for_one_hook_preserved():
    config = HooksConfig(queue_size=100, timeout_s=1.0)
    dispatcher = HookDispatcher(config)
    seen = []

    def hook(event):
        seen.append(event.tool)

    dispatcher.register(ON_TOOL_RESULT, hook)
    for name in ("one", "two", "three"):
        dispatcher.emit(_tool_event(name))
    assert bool(dispatcher.drain(2.0)) is True
    assert seen == ["one", "two", "three"]
    dispatcher.close()


def test_queue_full_reports_error_without_blocking():
    config = HooksConfig(queue_size=1, timeout_s=2.0, drain_timeout_s=2.0)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    release = threading.Event()
    received = []

    def slow(event):
        received.append(event.tool)
        release.wait(2.0)

    dispatcher.register(ON_TOOL_RESULT, slow)
    dispatcher.emit(_tool_event("first"))
    time.sleep(0.02)
    start = time.monotonic()
    dispatcher.emit(_tool_event("second"))
    elapsed = time.monotonic() - start
    assert elapsed < 0.2, "emit не блокирует вызывающего"
    assert any(item["error"] == "queue_full" for item in errors)
    release.set()
    assert bool(dispatcher.drain(2.0)) is True
    assert received == ["first"]
    dispatcher.close()


def test_emit_does_not_block_caller():
    config = HooksConfig(queue_size=10, timeout_s=1.0)
    dispatcher = HookDispatcher(config)
    release = threading.Event()

    def slow(event):
        release.wait(1.0)

    dispatcher.register(ON_TURN_END, slow)
    start = time.monotonic()
    dispatcher.emit(_turn_event())
    elapsed = time.monotonic() - start
    assert elapsed < 0.1
    release.set()
    assert bool(dispatcher.drain(1.0)) is True
    dispatcher.close()


def test_drain_timeout_is_reported():
    config = HooksConfig(queue_size=10, timeout_s=2.0, drain_timeout_s=0.05)
    errors = []
    dispatcher = HookDispatcher(config, on_hook_error=lambda err: errors.append(err))
    release = threading.Event()

    def slow(event):
        release.wait(2.0)

    dispatcher.register(ON_TOOL_RESULT, slow)
    dispatcher.emit(_tool_event())
    assert bool(dispatcher.drain(0.05)) is False
    assert any(item["error"] == "drain_timeout" for item in errors)
    release.set()
    assert bool(dispatcher.drain(1.0)) is True
    assert not any(item["error"] == "drain_timeout" for item in errors[1:])
    dispatcher.close()


def test_no_observers_no_background_tasks():
    config = HooksConfig(queue_size=10, timeout_s=1.0)
    dispatcher = HookDispatcher(config)
    before = threading.active_count()
    result = dispatcher.emit(_tool_event())
    assert bool(result) is False
    assert dispatcher.worker_count == 0
    assert dispatcher.active_tasks == 0
    assert dispatcher.pending == 0
    assert threading.active_count() == before
    assert bool(dispatcher.drain(0.1)) is True
    dispatcher.close()


def test_drain_and_emit_are_awaitable_in_running_loop():
    config = HooksConfig(queue_size=10, timeout_s=1.0)
    dispatcher = HookDispatcher(config)
    seen = []

    async def hook(event):
        seen.append(event.tool)

    dispatcher.register(ON_TOOL_RESULT, hook)

    async def scenario():
        await dispatcher.emit(_tool_event("async"))
        completed = await dispatcher.drain(1.0)
        assert completed is True

    asyncio.run(scenario())
    assert seen == ["async"]
    dispatcher.close()


def test_on_hook_error_accepts_three_named_args():
    config = HooksConfig(queue_size=10, timeout_s=1.0)
    received = []
    dispatcher = HookDispatcher(
        config,
        on_hook_error=lambda hook, event, error: received.append((hook, event, error)),
    )

    def bad(event):
        raise RuntimeError("бум")

    dispatcher.register(ON_TURN_END, bad)
    dispatcher.emit(_turn_event())
    assert bool(dispatcher.drain(1.0)) is True
    assert received and received[0][1] == ON_TURN_END
    assert received[0][2] == "бум"
    dispatcher.close()


def test_close_is_idempotent_and_emit_after_close_is_noop():
    dispatcher = HookDispatcher(HooksConfig(queue_size=10, timeout_s=1.0))
    seen = []
    dispatcher.register(ON_TOOL_RESULT, lambda event: seen.append(event.tool))
    dispatcher.close()
    dispatcher.close()
    assert dispatcher.closed is True
    dispatcher.emit(_tool_event("ignored"))
    assert dispatcher.pending == 0
    assert seen == []
