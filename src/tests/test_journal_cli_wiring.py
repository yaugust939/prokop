"""Проводка журнала и источников в CLI/gateway (T09, 0.19.0).

Проверяется: при ``memory.sessions.enabled`` CLI turn/chat/task/gateway
пишут ``messages`` с ``message_meta`` (source/channel/chat_id/thread_id/
author_id), одна сессия на CLI turn (usage в неё же), ``source="chat"``/
``"task"``/``"gateway"`` + origin-поля, ``SourceMemory`` подключён к
``GatewayRuntime`` и наблюдает событие; при выключенных секциях новых
записей нет, ``sources.db`` не создаётся; сломанный ``session_store_factory``
не роняет ход (WARNING без текста сообщения).
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.gateway.cache import AgentCache
from prokop.gateway.config import gateway_config_from_dict
from prokop.gateway.events import Author, InboundEvent, Source
from prokop.gateway.origin import (
    TurnOrigin,
    bind_turn_origin,
    reset_turn_origin,
)
from prokop.store.sessions import SessionStore

KEY = "sk-test-journal-wiring-key"


@dataclass
class FakeTurnResult:
    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None
    tokens_in: int = 11
    tokens_out: int = 22
    tool_calls: int = 0
    wall_s: float = 0.1

    def __post_init__(self) -> None:
        if self.messages is None:
            self.messages = []


class FakeTransport:
    def __init__(self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0) -> None:
        self.profile = profile
        self.api_key = api_key
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeTurn:
    """Ход-заглушка: сообщения-словари (журнал идёт fallback-путём)."""

    fail_with: Optional[str] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> FakeTurnResult:
        if FakeTurn.fail_with:
            return FakeTurnResult(
                failed=True, error=FakeTurn.fail_with, completed=False
            )
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=[{"role": "user", "content": prompt}],
            tokens_in=11,
            tokens_out=22,
        )


def make_config(
    *, sessions: bool = True, sources: bool = False, summaries: bool = True
) -> Config:
    return Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "toolsets": {"enabled": []},
            "memory": {
                "sessions": {"enabled": sessions, "summaries": summaries},
                "sources": {"enabled": sources},
            },
        }
    )


def make_ctx(
    tmp_path: Path,
    config: Config,
    *,
    stdin_text: str = "",
    env: Optional[dict[str, str]] = None,
    **overrides: Any,
) -> Context:
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env=env if env is not None else {"DEEPSEEK_API_KEY": KEY},
        stdin=io.StringIO(stdin_text),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: config,
        transport_factory=FakeTransport,
        turn_factory=FakeTurn,
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def read_store(ctx: Context) -> SessionStore:
    return SessionStore(ctx.home)


@pytest.fixture(autouse=True)
def _reset_fakes():
    FakeTurn.fail_with = None
    yield
    FakeTurn.fail_with = None


# --- CLI turn -------------------------------------------------------------


def test_cli_turn_writes_journal_and_single_session(tmp_path):
    ctx = make_ctx(tmp_path, make_config(sessions=True))
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1, "usage и журнал пишут в одну сессию хода"
        session = sessions[0]
        assert session["source"] == "cli"
        assert session["tokens_in"] == 11
        assert session["tokens_out"] == 22
        usage = store.get_usage(session["id"])
        assert len(usage) == 1
        assert usage[0]["tokens_in"] == 11
        assert usage[0]["tokens_out"] == 22

        messages = store.get_messages(session["id"])
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[0]["content"] == "привет"
        assert messages[1]["content"] == "эхо: привет"

        meta = store.get_session_meta(session["id"])
        assert len(meta) == 2
        for row in meta:
            assert row["source"] == "cli"
            assert row["channel"] == "cli"
            assert row["chat_type"] == "local"
            assert "chat_id" in row and row["chat_id"] is None
            assert "thread_id" in row and row["thread_id"] is None
            assert "author_id" in row and row["author_id"] is None
        summary = store.get_summary(session["id"])
        assert summary is not None
        assert "Сессия:" in summary["summary"]
    finally:
        store.close()


def test_cli_turn_disabled_writes_no_journal(tmp_path):
    ctx = make_ctx(tmp_path, make_config(sessions=False))
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        sid = sessions[0]["id"]
        assert sessions[0]["tokens_in"] == 11
        assert store.get_messages(sid) == []
        assert store.get_session_meta(sid) == []
        assert store.get_summary(sid) is None
        assert not (ctx.home / "sources.db").exists()
    finally:
        store.close()


def test_cli_turn_survives_broken_session_store(tmp_path, caplog):
    def broken_store(home: Path) -> Any:
        raise RuntimeError("секретный текст ошибки store")

    ctx = make_ctx(
        tmp_path,
        make_config(sessions=True),
        session_store_factory=broken_store,
    )
    with caplog.at_level(logging.WARNING):
        code = main(["--json", "turn", "привет"], context=ctx)
    assert code == EXIT_OK
    payload = json.loads(ctx.stdout.getvalue())
    assert payload["response"] == "эхо: привет"
    assert caplog.records, "ошибка журнала должна дать WARNING"
    warning_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "RuntimeError" in warning_text
    assert "секретный текст" not in warning_text
    assert all("секретный текст" not in r.getMessage() for r in caplog.records)


# --- chat / task ----------------------------------------------------------


def test_chat_writes_journal_with_source_chat(tmp_path):
    ctx = make_ctx(
        tmp_path,
        make_config(sessions=True),
        stdin_text="привет\nexit\n",
    )
    assert main(["chat"], context=ctx) == EXIT_OK
    assert "эхо: привет" in ctx.stdout.getvalue()

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "chat"
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        meta = store.get_session_meta(sid)
        assert len(meta) == 2
        assert {row["source"] for row in meta} == {"chat"}
        assert {row["channel"] for row in meta} == {"local"}
        assert {row["chat_type"] for row in meta} == {"local"}
    finally:
        store.close()


def test_chat_disabled_does_not_write_journal(tmp_path):
    ctx = make_ctx(
        tmp_path,
        make_config(sessions=False),
        stdin_text="привет\nexit\n",
    )
    assert main(["chat"], context=ctx) == EXIT_OK

    store = read_store(ctx)
    try:
        # Без журнала chat сам сессию не создаёт (0.18.1).
        assert store.list_sessions() == []
        assert store._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    finally:
        store.close()


def test_task_turn_writes_journal_with_source_task(tmp_path):
    ctx = make_ctx(tmp_path, make_config(sessions=True))
    result = asyncio.run(commands._turn_async(ctx, "цель задачи", source="task"))
    assert result.code == 0

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "task"
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        meta = store.get_session_meta(sid)
        assert len(meta) == 2
        assert {row["source"] for row in meta} == {"task"}
        assert {row["channel"] for row in meta} == {"cli"}
        assert {row["chat_type"] for row in meta} == {"local"}
    finally:
        store.close()


# --- gateway turn ---------------------------------------------------------


def test_gateway_turn_writes_origin_meta(tmp_path):
    config = make_config(sessions=True)
    ctx = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(ctx, config)
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=config,
    )
    token = bind_turn_origin(
        TurnOrigin(
            platform="max",
            chat_type="group",
            chat_id="-100",
            thread_id="t-7",
            user_id="u-42",
            name="Иван",
            username="ivan",
        )
    )
    try:
        result = asyncio.run(run_turn("max:group:-100:t-7", "привет в группе"))
    finally:
        reset_turn_origin(token)
    assert getattr(result, "failed", False) is False

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        session = sessions[0]
        assert session["id"] == "max:group:-100:t-7"
        assert session["source"] == "gateway"
        messages = store.get_messages(session["id"])
        assert [m["role"] for m in messages] == ["user", "assistant"]
        meta = store.get_session_meta(session["id"])
        assert len(meta) == 2
        first = meta[0]
        assert first["source"] == "gateway"
        assert first["channel"] == "max"
        assert first["chat_type"] == "group"
        assert first["chat_id"] == "-100"
        assert first["thread_id"] == "t-7"
        assert first["author_id"] == "u-42"
        assert first["author_name"] == "Иван"
    finally:
        store.close()


def test_gateway_turn_origin_fallback_from_session_key(tmp_path):
    config = make_config(sessions=True)
    ctx = make_ctx(tmp_path, config)
    target = commands.resolve_turn_target(ctx, config)
    run_turn = commands._gateway_run_turn(
        ctx,
        AgentCache(),
        target.profile,
        target.api_key,
        target.model_name,
        target=target,
        config=config,
    )
    asyncio.run(run_turn("telegram:dm:1", "привет"))

    store = read_store(ctx)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        sid = sessions[0]["id"]
        assert sid == "telegram:dm:1"
        assert sessions[0]["source"] == "gateway"
        meta = store.get_session_meta(sid)
        assert meta and meta[0]["source"] == "gateway"
        assert meta[0]["channel"] == "telegram"
        assert meta[0]["chat_type"] == "dm"
        assert meta[0]["chat_id"] == "1"
    finally:
        store.close()


# --- gateway sources wiring ------------------------------------------------


class FakePollingAdapter:
    platform = "max"
    retry_safe = False
    cursor = None

    def __init__(self, event: Optional[InboundEvent] = None) -> None:
        self._event = event

    async def connect(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def get_updates(self, timeout: int = 25):
        return []

    def normalize(self, update):
        return self._event

    def set_cursor(self, cursor) -> bool:
        self.cursor = cursor
        return True

    async def send_text(self, chat_id, text, *, reply_to=None):
        from prokop.gateway.adapters import SendResult

        return SendResult.success("1")

    async def set_typing(self, chat_id, *, action="typing") -> None:
        return None


GATEWAY_SECTION = {
    "enabled": True,
    "platforms": {"max": {"enabled": True, "allow_all": True}},
}


def build_runtime(tmp_path, monkeypatch, *, sessions: bool, sources: bool):
    from prokop.cli import commands as commands_module

    config = make_config(sessions=sessions, sources=sources)
    monkeypatch.setattr(
        commands_module,
        "build_adapters",
        lambda cfg, env: [FakePollingAdapter()],
    )
    ctx = make_ctx(
        tmp_path,
        config,
        env={
            "DEEPSEEK_API_KEY": KEY,
            "PROKOP_MAX_TOKEN": "max-test-token",
        },
    )
    gw = gateway_config_from_dict(GATEWAY_SECTION)
    runtime = commands_module._build_gateway_runtime(ctx, gw)
    return ctx, runtime


def test_gateway_runtime_wires_source_memory_and_summary_updater(
    tmp_path, monkeypatch
):
    ctx, runtime = build_runtime(
        tmp_path, monkeypatch, sessions=True, sources=True
    )
    try:
        assert runtime.source_memory is not None
        assert runtime.summary_updater is not None
        adapter = runtime.adapters[0]
        event = InboundEvent(
            text="привет",
            author=Author(user_id="42", name="Иван", username="ivan"),
            source=Source(platform="max", chat_type="group", chat_id="-100"),
            event_id="e-1",
        )
        adapter._event = event
        runtime._accept(adapter, {"raw": True})
        source = runtime.source_memory.get_source("max:group:-100")
        assert source is not None
        assert source["message_count"] == 1
        assert (ctx.home / "sources.db").exists()
        participants = runtime.source_memory.participants("max:group:-100")
        assert any(p["user_id"] == "42" for p in participants)
    finally:
        store = getattr(runtime.source_memory, "store", None)
        if store is not None:
            store.close()


def test_gateway_runtime_disabled_does_not_create_sources_db(
    tmp_path, monkeypatch
):
    ctx, runtime = build_runtime(
        tmp_path, monkeypatch, sessions=False, sources=False
    )
    assert runtime.source_memory is None
    assert runtime.summary_updater is None
    assert not (ctx.home / "sources.db").exists()

    class FakeRuntime:
        state = None
        adapters = []

        async def run(self, once: bool = False) -> None:
            return None

    ctx.gateway_runtime_factory = lambda: FakeRuntime()
    assert main(["gateway", "run", "--once"], context=ctx) == EXIT_OK
    assert not (ctx.home / "sources.db").exists()
