"""TUI и журнал сообщений (T09, 0.19.0).

При ``memory.sessions.enabled`` TUI не пишет ``user``/``assistant`` вручную:
единственный писатель сообщений — ``TurnJournal`` (через ``run_turn_once``),
``message_meta`` помечается ``source="tui"``, канал ``local``, ``chat_type``
``local``. При выключенных секциях поведение прежнее (``test_tui.py``).
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli.commands import Context
from prokop.config import Config
from prokop.providers.registry import ProviderRegistry
from prokop.store.sessions import SessionStore
from prokop.tui import app as tui_app
from prokop.tui.state import TuiState


@dataclass
class FakeTurnResult:
    final_response: Optional[str] = None
    messages: list[Any] = None  # type: ignore[assignment]
    api_calls: int = 1
    completed: bool = True
    failed: bool = False
    error: Optional[str] = None

    def __post_init__(self) -> None:
        if self.messages is None:
            self.messages = []


class FakeTransport:
    def __init__(self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0) -> None:
        pass

    async def close(self) -> None:
        pass


class FakeTurn:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> FakeTurnResult:
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=[{"role": "user", "content": prompt}],
        )


def make_ctx(tmp_path: Path, *, sessions: bool) -> Context:
    def loader(home: Path) -> Config:
        return Config.from_dict(
            {
                "model": {"provider": "deepseek", "model": "deepseek-chat"},
                "toolsets": {"enabled": []},
                "memory": {"sessions": {"enabled": sessions}},
            }
        )

    return Context(
        home=tmp_path / "home",
        profile="test",
        env={"DEEPSEEK_API_KEY": "k"},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
        transport_factory=FakeTransport,
        turn_factory=FakeTurn,
    )


def scripted_reader(lines: list[str]):
    pending = list(lines)

    def read_line(state: TuiState) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read_line


def run_loop(ctx: Context, lines: list[str]) -> None:
    registry = ProviderRegistry()
    registry.discover()
    tui_app._loop(
        ctx,
        registry.get("deepseek"),
        "k",
        "deepseek-chat",
        read_line=scripted_reader(lines),
    )


def test_tui_enabled_writes_journal_with_source_tui(tmp_path):
    ctx = make_ctx(tmp_path, sessions=True)
    run_loop(ctx, ["привет", "/quit"])
    assert "эхо: привет" in ctx.stdout.getvalue()

    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "tui"
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[0]["content"] == "привет"
        assert messages[1]["content"] == "эхо: привет"
        meta = store.get_session_meta(sid)
        assert len(meta) == 2, "сообщения записаны журналом с meta, а не вручную"
        for row in meta:
            assert row["source"] == "tui"
            assert row["channel"] == "local"
            assert row["chat_type"] == "local"
            assert row["chat_id"] is None
            assert row["thread_id"] is None
            assert row["author_id"] is None
        assert store.get_summary(sid) is not None
    finally:
        store.close()


def test_tui_disabled_keeps_manual_messages_without_meta(tmp_path):
    ctx = make_ctx(tmp_path, sessions=False)
    run_loop(ctx, ["привет", "/quit"])

    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "tui"
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert store.get_session_meta(sid) == []
        assert store.get_summary(sid) is None
    finally:
        store.close()


def test_tui_enabled_new_starts_fresh_session_with_journal(tmp_path):
    ctx = make_ctx(tmp_path, sessions=True)
    run_loop(ctx, ["первый", "/new", "второй", "/quit"])

    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 2
        for session in sessions:
            messages = store.get_messages(session["id"])
            assert [m["role"] for m in messages] == ["user", "assistant"]
            meta = store.get_session_meta(session["id"])
            assert len(meta) == 2
            assert {row["source"] for row in meta} == {"tui"}
    finally:
        store.close()
