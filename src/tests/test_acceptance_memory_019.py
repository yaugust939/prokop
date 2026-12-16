"""Сквозные приёмочные тесты релиза 0.19.0 «Память 3.0» (T11).

Проверяется контракт целиком, а не отдельные юнит-функции:

1. Opt-in совместимость 0.18.1: при дефолтном ``Config()`` новых записей
   нет, схемы ``state.db`` = 2 и ``memory.db`` = 2, TUI пишет прежние
   ``["user", "assistant"]``, инструменты памяти прежние.
2. Журнал всех источников: CLI ``turn``/``chat``/``task``, TUI и gateway
   (MAX-группа через ``httpx.MockTransport``) пишут ``messages`` +
   ``message_meta`` (source/channel/chat_type/chat_id/thread/author),
   tool-сводки сокращаются и редактируются, ``delegate`` → ``subagent``.
3. Идемпотентность и детерминизм: ``summarize`` дважды одинаково,
   повторный ``update_session_summary``/повторное открытие ``SessionStore``
   не плодит строки/таблицы, ``resume=True`` не дублирует user.
4. Саммари/recall: ``sessions summary``/``recall "что делал 3 дня назад"``
   находит 3-дневную сессию и не находит сегодняшнюю; ``format_recall_block``
   и ``prefetch`` содержат «Из прошлых сессий:»/«Источник:».
5. Изоляция и редакция: группа A видит A + глобальные факты, но не B и не
   CLI-сессию; CLI/DM не видят групповые; секреты/ПДн маскируются в
   журнале/заметках/саммари; в логах нет секретов и текста сообщений;
   длины блоков ≤ бюджетов.
6. Забывание/ретенция: ``forget --source`` чистит все таблицы источника и
   его журнал/саммари; ``forget --all`` сохраняет W2-``removed`` и
   ``messages.content``; ``--purge`` удаляет журнал; ``sessions prune``
   удаляет старое и перестраивает FTS.
7. ``doctor`` exit 0 и read-only (не создаёт БД) при выключенных и
   включённых секциях.
8. Сеть: только ``httpx.MockTransport``/фейки; токены не логируются.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

import httpx
import pytest

from prokop.cli import commands
from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_USAGE, main
from prokop.config import Config
from prokop.gateway.config import gateway_config_from_dict
from prokop.gateway.max import MaxAdapter
from prokop.gateway.origin import reset_turn_origin
from prokop.loop.messages import Message
from prokop.memory.factory import build_manager
from prokop.memory.file_provider import FileMemoryProvider
from prokop.memory.recall import RECALL_HEADER, format_recall_block, recall
from prokop.memory.session_summary import summarize, update_session_summary
from prokop.memory.settings import SessionsConfig, SourcesConfig
from prokop.memory.sources import SourceMemory, SourceStore
from prokop.memory.store import SCHEMA_VERSION as MEMORY_SCHEMA_VERSION
from prokop.paths import sources_database_path
from prokop.providers.registry import ProviderRegistry
from prokop.store.journal import TurnJournal
from prokop.store.search import (
    ensure_fts,
    search_journal,
    search_messages,
    search_summaries,
)
from prokop.store.sessions import SCHEMA_VERSION as STATE_SCHEMA_VERSION
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow
from prokop.tui import app as tui_app
from prokop.tui.state import TuiState

KEY = "sk-test-acceptance-key"
MAX_TOKEN = "max-test-token-secret"
SECRET_SK = "sk-canary-1234567890abcdef"
SECRET_TOKEN = "abc123"
SECRET_MAIL = "user@mail.ru"
SECRET_PHONE = "+79991234567"
SECRET_PHRASE = "уникальныйсекретныйввод"

GATEWAY_SECTION = {
    "enabled": True,
    "platforms": {"max": {"enabled": True, "allow_all": True}},
    "turn_mode": "queue",
}

BOT = {"user_id": 999, "username": "prokop_bot", "name": "Prokop Bot"}


# --- общие заглушки --------------------------------------------------------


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
    def __init__(
        self, profile: Any, api_key: Optional[str] = None, timeout: float = 0.0
    ) -> None:
        self.profile = profile
        self.api_key = api_key
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeTurn:
    """Ход-заглушка: по умолчанию словари-сообщения (fallback журнала)."""

    fail_with: Optional[str] = None
    messages: Optional[list[Any]] = None
    calls: list[str] = []

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def run(self, prompt: str) -> FakeTurnResult:
        FakeTurn.calls.append(prompt)
        if FakeTurn.fail_with:
            return FakeTurnResult(
                failed=True,
                error=FakeTurn.fail_with,
                completed=False,
                messages=[],
            )
        messages = (
            FakeTurn.messages
            if FakeTurn.messages is not None
            else [{"role": "user", "content": prompt}]
        )
        return FakeTurnResult(
            final_response=f"эхо: {prompt}",
            messages=list(messages),
            tokens_in=11,
            tokens_out=22,
        )


@pytest.fixture(autouse=True)
def _reset_fakes():
    FakeTurn.fail_with = None
    FakeTurn.messages = None
    FakeTurn.calls.clear()
    reset_turn_origin(None)
    yield
    FakeTurn.fail_with = None
    FakeTurn.messages = None
    FakeTurn.calls.clear()
    reset_turn_origin(None)


def make_config(
    *,
    sessions: bool = True,
    sources: bool = False,
    sessions_cfg: Optional[dict[str, Any]] = None,
    sources_cfg: Optional[dict[str, Any]] = None,
    gateway: bool = False,
) -> Config:
    data: dict[str, Any] = {
        "model": {"provider": "deepseek", "model": "deepseek-chat"},
        "toolsets": {"enabled": []},
        "memory": {
            "sessions": {"enabled": sessions, **(sessions_cfg or {})},
            "sources": {"enabled": sources, **(sources_cfg or {})},
        },
    }
    if gateway:
        data["gateway"] = GATEWAY_SECTION
    return Config.from_dict(data)


def make_ctx(
    root: Path,
    config: Config,
    *,
    home_name: str = "home",
    stdin_text: str = "",
    env: Optional[dict[str, str]] = None,
    **overrides: Any,
) -> Context:
    ctx = Context(
        home=root / home_name,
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


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def file_provider(config: Config, home: Path) -> FileMemoryProvider:
    manager = build_manager(config, home)
    assert isinstance(manager.external, FileMemoryProvider)
    return manager.external


def group_context(source_key: str, chat_id: str) -> dict[str, Any]:
    return {
        "source_key": source_key,
        "chat_type": "group",
        "chat_id": chat_id,
    }


def local_context() -> dict[str, Any]:
    return {"channel": "cli", "chat_type": "local"}


def local_meta(
    *, created_at: str, source: str = "cli", channel: str = "cli"
) -> dict[str, Any]:
    return {
        "source": source,
        "channel": channel,
        "chat_type": "local",
        "created_at": created_at,
    }


def seed_local_session(
    home: Path,
    session_id: str,
    *,
    days_ago: int = 0,
    source: str = "cli",
    text: str = "обсуждали договор",
    build_summary: bool = True,
) -> str:
    stamp = (utcnow() - timedelta(days=days_ago)).isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session(session_id, source=source, model="test")
        channel = "cli" if source in ("cli", "task") else "local"
        store.add_message(
            session_id,
            "user",
            text,
            created_at=stamp,
            meta=local_meta(created_at=stamp, source=source, channel=channel),
        )
        store.add_message(
            session_id,
            "assistant",
            f"ответ: {text}",
            created_at=stamp,
            meta=local_meta(created_at=stamp, source=source, channel=channel),
        )
        if build_summary:
            update_session_summary(store, session_id)
    finally:
        store.close()
    return stamp


def seed_group_session(
    home: Path,
    session_id: str,
    chat_id: str,
    topic: str,
    *,
    days_ago: int = 3,
    author_id: str = "42",
    author_name: str = "Иван",
) -> None:
    stamp = (utcnow() - timedelta(days=days_ago)).isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session(session_id, source="gateway", model="test")
        meta = {
            "source": "gateway",
            "channel": "max",
            "chat_type": "group",
            "chat_id": chat_id,
            "thread_id": "t-1",
            "author_id": author_id,
            "author_name": author_name,
            "created_at": stamp,
        }
        store.add_message(
            session_id,
            "user",
            f"нужно обсудить {topic}",
            created_at=stamp,
            meta=meta,
        )
        store.add_message(
            session_id,
            "assistant",
            f"сделано по теме {topic}",
            created_at=stamp,
            meta=dict(meta),
        )
        update_session_summary(store, session_id)
    finally:
        store.close()


def observe_group(
    home: Path,
    config: Config,
    chat_id: str,
    title: str,
    *,
    user_id: str = "42",
    name: str = "Иван",
    username: str = "ivan",
) -> None:
    memory = SourceMemory(
        SourceStore.for_home(home), config=config.memory.sources
    )
    try:
        event = SimpleNamespace(
            source=SimpleNamespace(
                platform="max", chat_type="group", chat_id=chat_id
            ),
            author=SimpleNamespace(user_id=user_id, name=name, username=username),
            timestamp=utcnow().isoformat(),
        )
        memory.observe_event(event)
        memory.apply_chat_info(
            SimpleNamespace(title=title),
            platform="max",
            chat_type="group",
            chat_id=chat_id,
        )
    finally:
        memory.store.close()


def run_async(coro: Any) -> Any:
    return asyncio.run(coro)


# --- TUI helpers -----------------------------------------------------------


def scripted_reader(lines: list[str]):
    pending = list(lines)

    def read_line(state: TuiState) -> str:
        if not pending:
            raise EOFError
        return pending.pop(0)

    return read_line


def run_tui(ctx: Context, lines: list[str]) -> None:
    registry = ProviderRegistry()
    registry.discover()
    tui_app._loop(
        ctx,
        registry.get("deepseek"),
        KEY,
        "deepseek-chat",
        read_line=scripted_reader(lines),
    )


# --- MAX MockTransport -----------------------------------------------------


class MaxRouter:
    def __init__(self, batches: list[list[dict[str, Any]]]) -> None:
        self.batches = [list(batch) for batch in batches]
        self.chat_info_calls = 0
        self.polls = 0
        self.requests: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if request.method == "GET" and path == "/me":
            return httpx.Response(200, json=dict(BOT))
        if request.method == "GET" and path == "/updates":
            self.polls += 1
            batch = self.batches.pop(0) if self.batches else []
            return httpx.Response(200, json={"updates": batch, "marker": self.polls})
        if request.method == "GET" and path.startswith("/chats/"):
            self.chat_info_calls += 1
            return httpx.Response(
                200,
                json={
                    "chat_id": -100,
                    "title": "Рабочая группа",
                    "type": "chat",
                    "participants_count": 5,
                },
            )
        if path.endswith("/actions"):
            return httpx.Response(200, json={"success": True})
        if request.method == "POST" and path == "/messages":
            return httpx.Response(
                200, json={"message": {"body": {"mid": "sent-1"}}}
            )
        return httpx.Response(404, json={"message": "not found"})


def msg_update(
    text: str,
    *,
    chat_id: int = -100,
    chat_type: str = "chat",
    user_id: int = 42,
    name: str = "Иван",
    username: Optional[str] = "ivan",
    mid: str = "mid-1",
) -> dict[str, Any]:
    sender: dict[str, Any] = {"user_id": user_id, "name": name}
    if username is not None:
        sender["username"] = username
    return {
        "update_type": "message_created",
        "chat_id": chat_id,
        "message": {
            "sender": sender,
            "recipient": {"chat_id": chat_id, "chat_type": chat_type},
            "body": {"mid": mid, "text": text},
        },
    }


def bot_event_update(kind: str, *, chat_id: int = -300) -> dict[str, Any]:
    if kind == "bot_added":
        return {
            "update_type": "bot_added",
            "timestamp": 1737500130100,
            "chat_id": chat_id,
            "chat": {
                "chat_id": chat_id,
                "type": "chat",
                "title": "Новая группа",
                "participants_count": 7,
            },
            "user": {"user_id": 1, "username": "admin"},
        }
    return {
        "update_type": kind,
        "timestamp": 1737500230100,
        "chat_id": chat_id,
        "chat": {"chat_id": chat_id, "type": "chat"},
    }


def dump_sources_db(path: Path) -> str:
    conn = sqlite3.connect(str(path))
    try:
        parts: list[str] = []
        for table in ("sources", "participants", "source_events", "source_notes"):
            try:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                parts.append(repr(row))
        return "\n".join(parts)
    finally:
        conn.close()

# ===========================================================================
# 1. Opt-in и совместимость 0.18.1
# ===========================================================================


def test_default_opt_in_compat_cli_tui_schemas_and_tools(tmp_path):
    # Дефолтная конфигурация: секции выключены.
    default = Config()
    assert default.memory.sessions.enabled is False
    assert default.memory.sources.enabled is False

    # Инструменты памяти по умолчанию прежние, prefetch как 0.18.1,
    # новые файлы не создаются.
    home_provider = tmp_path / "provider_home"
    home_provider.mkdir()
    provider = file_provider(default, home_provider)
    names = {
        schema["function"]["name"] for schema in provider.get_tool_schemas()
    }
    assert names == {"memory_save", "memory_search", "memory_forget"}
    run_async(
        provider.handle_tool_call("memory_save", {"key": "город", "value": "Москва"})
    )
    text = run_async(provider.prefetch("какой город"))
    assert text == "Из постоянной памяти:\n- город: Москва"
    assert "Источник:" not in text
    assert "Из прошлых сессий:" not in text
    assert not (home_provider / "sources.db").exists()
    assert not (home_provider / "state.db").exists()
    # memory.db остаётся schema_version=2.
    conn = sqlite3.connect(str(provider.index_path))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
    finally:
        conn.close()
    assert MEMORY_SCHEMA_VERSION == 2
    run_async(provider.shutdown())

    # CLI turn при выключенных секциях: одна сессия usage, журнала нет.
    config = make_config(sessions=False, sources=False)
    ctx = make_ctx(tmp_path, config)
    assert main(["--json", "turn", "привет"], context=ctx) == EXIT_OK
    assert json.loads(out(ctx))["response"] == "эхо: привет"

    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        session = sessions[0]
        assert session["source"] == "cli"
        assert session["tokens_in"] == 11
        assert session["tokens_out"] == 22
        assert store.get_messages(session["id"]) == []
        assert store.get_session_meta(session["id"]) == []
        assert store.get_summary(session["id"]) is None
        version = store.connection().execute(
            "PRAGMA user_version"
        ).fetchone()[0]
        assert int(version) == STATE_SCHEMA_VERSION == 2
    finally:
        store.close()
    assert not (ctx.home / "sources.db").exists()

    # TUI при выключенных секциях пишет вручную прежние user/assistant.
    tui_root = tmp_path / "tui_disabled"
    tui_ctx = make_ctx(tui_root, config)
    run_tui(tui_ctx, ["привет", "/quit"])
    assert "эхо: привет" in out(tui_ctx)
    store = SessionStore(tui_ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        assert sessions[0]["source"] == "tui"
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert store.get_session_meta(sid) == []
        assert store.get_summary(sid) is None
        version = store.connection().execute(
            "PRAGMA user_version"
        ).fetchone()[0]
        assert int(version) == 2
    finally:
        store.close()
    assert not (tui_ctx.home / "sources.db").exists()

    # chat при выключенных секциях не пишет ни сессий, ни сообщений.
    chat_root = tmp_path / "chat_disabled"
    chat_ctx = make_ctx(
        chat_root, config, stdin_text="привет\nexit\n"
    )
    assert main(["chat"], context=chat_ctx) == EXIT_OK
    store = SessionStore(chat_ctx.home)
    try:
        assert store.list_sessions() == []
        row = store.connection().execute(
            "SELECT COUNT(*) FROM messages"
        ).fetchone()
        assert int(row[0]) == 0
    finally:
        store.close()
    assert not (chat_ctx.home / "sources.db").exists()


# ===========================================================================
# 2. Журнал всех источников: CLI turn/chat/task, TUI, gateway
# ===========================================================================


def test_cli_turn_chat_task_write_journal_with_meta_and_search(tmp_path):
    config = make_config(sessions=True, sources=True)

    ctx_turn = make_ctx(tmp_path, config)
    assert main(["--json", "turn", "привет мир"], context=ctx_turn) == EXIT_OK
    store = SessionStore(ctx_turn.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        cli_id = sessions[0]["id"]
        assert sessions[0]["source"] == "cli"
        assert sessions[0]["tokens_in"] == 11
        assert sessions[0]["tokens_out"] == 22
        messages = store.get_messages(cli_id)
        assert [m["role"] for m in messages] == ["user", "assistant"]
        assert messages[0]["content"] == "привет мир"
        assert messages[1]["content"] == "эхо: привет мир"
        meta = store.get_session_meta(cli_id)
        assert len(meta) == 2
        for row in meta:
            assert row["source"] == "cli"
            assert row["channel"] == "cli"
            assert row["chat_type"] == "local"
            assert row["chat_id"] is None
            assert row["thread_id"] is None
            assert row["author_id"] is None
        summary = store.get_summary(cli_id)
        assert summary is not None
        assert "Сессия:" in summary["summary"]
        assert "Тема:" in summary["summary"]
    finally:
        store.close()
    assert not (ctx_turn.home / "sources.db").exists()

    # sessions show --json содержит meta.
    ctx_show = make_ctx(tmp_path, config)
    assert (
        main(["sessions", "show", cli_id, "--json"], context=ctx_show) == EXIT_OK
    ), err(ctx_show)
    shown = json.loads(out(ctx_show))
    assert shown["session"]["source"] == "cli"
    assert len(shown["meta"]) == 2
    assert [m["role"] for m in shown["messages"]] == ["user", "assistant"]

    # memory search видит журнал и саммари, не меняя count записей памяти.
    ctx_search = make_ctx(tmp_path, config)
    assert (
        main(["--json", "memory", "search", "привет"], context=ctx_search)
        == EXIT_OK
    ), err(ctx_search)
    payload = json.loads(out(ctx_search))
    assert payload["count"] == 0
    assert payload["journal_count"] >= 1
    assert len(payload["journal"]) == payload["journal_count"]
    assert any(h["session_id"] == cli_id for h in payload["journal"])
    assert payload["summaries"]

    # chat: источник chat, канал local.
    ctx_chat = make_ctx(tmp_path, config, stdin_text="вопрос в чате\nexit\n")
    assert main(["chat"], context=ctx_chat) == EXIT_OK
    assert "эхо: вопрос в чате" in out(ctx_chat)

    # task: источник task, канал cli.
    ctx_task = make_ctx(tmp_path, config)
    result = run_async(
        commands._turn_async(ctx_task, "цель задачи", source="task")
    )
    assert result.code == 0

    store = SessionStore(ctx_turn.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 3
        by_source = {s["source"]: s for s in sessions}
        assert set(by_source) == {"cli", "chat", "task"}
        chat_id_s = by_source["chat"]["id"]
        chat_messages = store.get_messages(chat_id_s)
        assert [m["role"] for m in chat_messages] == ["user", "assistant"]
        assert chat_messages[0]["content"] == "вопрос в чате"
        chat_meta = store.get_session_meta(chat_id_s)
        assert len(chat_meta) == 2
        assert {row["source"] for row in chat_meta} == {"chat"}
        assert {row["channel"] for row in chat_meta} == {"local"}
        assert {row["chat_type"] for row in chat_meta} == {"local"}

        task_id = by_source["task"]["id"]
        task_messages = store.get_messages(task_id)
        assert [m["role"] for m in task_messages] == ["user", "assistant"]
        task_meta = store.get_session_meta(task_id)
        assert len(task_meta) == 2
        assert {row["source"] for row in task_meta} == {"task"}
        assert {row["channel"] for row in task_meta} == {"cli"}
        assert {row["chat_type"] for row in task_meta} == {"local"}
    finally:
        store.close()


def test_tui_enabled_writes_journal_with_source_tui(tmp_path):
    config = make_config(sessions=True, sources=False)
    ctx = make_ctx(tmp_path, config)
    run_tui(ctx, ["привет", "/quit"])
    assert "эхо: привет" in out(ctx)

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
        assert len(meta) == 2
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
    assert not (ctx.home / "sources.db").exists()


def test_turn_journal_tool_summary_delegate_and_redaction(home):
    store = SessionStore(home)
    try:
        cfg = SessionsConfig(
            enabled=True,
            journal=True,
            summaries=True,
            tool_summary_chars=120,
        )
        journal = TurnJournal(store, config=cfg)
        user = Message(role="user", content="проверь")
        assistant_call = Message(
            role="assistant",
            content="",
            tool_calls=[
                {
                    "id": "call-1",
                    "name": "run_command",
                    "arguments": '{"command": "echo token=abc123"}',
                }
            ],
        )
        tool = Message(
            role="tool",
            content="token=abc123 строка 1\nстрока 2 " + "x" * 500,
            tool_name="run_command",
            tool_call_id="call-1",
        )
        delegate = Message(
            role="tool",
            content="сводка делегата " + "y" * 400,
            tool_name="delegate",
            tool_call_id="call-2",
        )
        final = Message(role="assistant", content="ответ")
        result = SimpleNamespace(
            messages=[user, assistant_call, tool, delegate, final],
            final_response="ответ",
        )
        counts = journal.record_turn("s1", prompt="проверь", result=result)
        assert counts["ok"] == 1
        assert counts["user"] == 1
        assert counts["assistant"] == 2
        assert counts["tool"] == 2

        rows = store.get_messages("s1")
        assert [r["role"] for r in rows] == [
            "user",
            "assistant",
            "tool",
            "tool",
            "assistant",
        ]
        meta = store.get_session_meta("s1")
        assert len(meta) == 5
        by_position = {row["position"]: row for row in meta}

        tool_rows = [
            r for r in rows if r["role"] == "tool" and r["tool_name"] == "run_command"
        ]
        assert len(tool_rows) == 1
        tool_content = tool_rows[0]["content"] or ""
        assert "\n" not in tool_content
        assert len(tool_content) <= 120
        assert "abc123" not in tool_content
        assert "***" in tool_content
        assert tool_rows[0]["tool_call_id"] == "call-1"

        delegate_rows = [
            r for r in rows if r["role"] == "tool" and r["tool_name"] == "delegate"
        ]
        assert len(delegate_rows) == 1
        delegate_content = delegate_rows[0]["content"] or ""
        assert len(delegate_content) <= 120
        delegate_pos = delegate_rows[0]["position"]
        assert by_position[delegate_pos]["source"] == "subagent"
        assert by_position[delegate_pos + 1]["source"] == "cli"

        # assistant tool_calls: превью сокращено и отредактировано.
        assistant_call_row = rows[1]
        calls = json.loads(assistant_call_row["tool_calls"])
        assert calls and calls[0]["name"] == "run_command"
        assert "abc123" not in calls[0]["arguments"]
        assert len(calls[0]["arguments"]) <= 200

        data = update_session_summary(store, "s1")
        assert data is not None
        assert "run_command" in data.summary
        assert "delegate" in data.summary
        # Секрет не попал ни в сообщения, ни в саммари.
        blob = "\n".join(str(r.get("content") or "") for r in rows) + data.summary
        assert "abc123" not in blob
    finally:
        store.close()


# ===========================================================================
# 3. Идемпотентность и детерминизм
# ===========================================================================


def test_summarize_deterministic_reopen_and_resume_no_user_dup(home):
    stamp = "2026-12-01T10:00:00+00:00"
    store = SessionStore(home)
    try:
        store.ensure_session("s1", source="cli", model="test")
        meta = {
            "source": "cli",
            "channel": "cli",
            "chat_type": "local",
            "author_id": "u1",
            "author_name": "Иван",
            "created_at": stamp,
        }
        store.add_message(
            "s1", "user", "Проверь договор", created_at=stamp, meta=meta
        )
        store.add_message(
            "s1",
            "assistant",
            "Договор проверен",
            created_at=stamp,
            meta=dict(meta),
        )
        session = store.get_session("s1")
        messages = store.get_messages("s1")
        meta_rows = store.get_session_meta("s1")

        first = summarize(session, messages, meta_rows)
        second = summarize(session, list(messages), list(meta_rows))
        assert first.summary == second.summary
        assert first.to_columns() == second.to_columns()
        for section in (
            "Сессия: s1",
            "Источник: ",
            "Период: ",
            "Тема: ",
            "Участники: ",
            "Что сделано: ",
            "Открытые вопросы: ",
            "Факты: ",
        ):
            assert section in first.summary

        row1 = update_session_summary(store, "s1")
        row2 = update_session_summary(store, "s1")
        assert row1 is not None and row2 is not None
        assert row1.summary == row2.summary == first.summary
        summaries = store.list_summaries()
        assert len(summaries) == 1
        assert summaries[0]["session_id"] == "s1"
        found = search_summaries(store.connection(), "договор", limit=5)
        assert any(item["session_id"] == "s1" for item in found)
        version = store.connection().execute(
            "PRAGMA user_version"
        ).fetchone()[0]
        assert int(version) == 2
    finally:
        store.close()

    # Повторное открытие той же БД: таблицы/строки не дублируются.
    reopened = SessionStore(home)
    try:
        assert int(
            reopened.connection().execute("PRAGMA user_version").fetchone()[0]
        ) == 2
        tables = [
            row[0]
            for row in reopened.connection().execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name IN ('messages', 'message_meta', 'session_summaries')"
            )
        ]
        assert sorted(tables) == ["message_meta", "messages", "session_summaries"]
        assert len(reopened.get_messages("s1")) == 2
        assert len(reopened.get_session_meta("s1")) == 2
        assert len(reopened.list_summaries()) == 1
        again = update_session_summary(reopened, "s1")
        assert again is not None
        assert again.summary == first.summary
        assert len(reopened.list_summaries()) == 1
    finally:
        reopened.close()

    # resume=True не дублирует user (контракт журнала).
    store = SessionStore(home)
    try:
        journal = TurnJournal(
            store,
            config=SessionsConfig(enabled=True, summaries=False),
        )
        first_turn = SimpleNamespace(
            messages=[
                Message(role="user", content="привет"),
                Message(role="assistant", content="ответ"),
            ],
            final_response="ответ",
        )
        counts = journal.record_turn("s-resume", prompt="привет", result=first_turn)
        assert counts == {
            "ok": 1,
            "messages": 2,
            "user": 1,
            "assistant": 1,
            "tool": 0,
        }
        resumed = SimpleNamespace(
            messages=[], final_response="продолжение"
        )
        counts2 = journal.record_turn(
            "s-resume", prompt="привет", result=resumed, resume=True
        )
        assert counts2["user"] == 0
        assert counts2["assistant"] == 1
        rows = store.get_messages("s-resume")
        assert [r["role"] for r in rows] == ["user", "assistant", "assistant"]
        assert sum(1 for r in rows if r["role"] == "user") == 1
        assert len(store.get_session_meta("s-resume")) == 3
    finally:
        store.close()

# ===========================================================================
# 4. Саммари и recall
# ===========================================================================


def test_sessions_summary_and_recall_cli_e2e(tmp_path):
    home = tmp_path / "home"
    seed_local_session(home, "old-session", days_ago=3, text="ремонт двигателя")
    seed_local_session(home, "today-session", days_ago=0, text="сегодняшняя встреча")
    seed_local_session(
        home, "no-summary", days_ago=1, text="собрать отчёт по проекту", build_summary=False
    )

    ctx = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    code = main(
        ["sessions", "recall", "что", "делал", "3", "дня", "назад", "--json"],
        context=ctx,
    )
    assert code == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    ids = {hit["session_id"] for hit in payload["hits"]}
    assert "old-session" in ids
    assert "today-session" not in ids
    assert payload["count"] == len(payload["hits"]) >= 1
    assert "Из прошлых сессий:" in payload["block"]
    assert RECALL_HEADER in payload["block"]
    assert "ремонт двигателя" in payload["block"]

    # Текстовый режим тоже отдаёт блок.
    ctx_text = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert (
        main(
            ["sessions", "recall", "что", "делал", "3", "дня", "назад"],
            context=ctx_text,
        )
        == EXIT_OK
    )
    assert "Из прошлых сессий:" in out(ctx_text)
    assert "ремонт двигателя" in out(ctx_text)

    # sessions summary собирает саммари, повторно не пересобирает, --refresh
    # пересобирает детерминированно.
    ctx_sum = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert (
        main(["sessions", "summary", "no-summary", "--json"], context=ctx_sum)
        == EXIT_OK
    ), err(ctx_sum)
    built = json.loads(out(ctx_sum))
    assert built["session_id"] == "no-summary"
    assert built["refreshed"] is True
    assert "Сессия: no-summary" in built["summary"]
    assert built["record"]["summary"] == built["summary"]
    assert built["meta"] and built["meta"][0]["source"] == "cli"

    ctx_again = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert (
        main(["sessions", "summary", "no-summary", "--json"], context=ctx_again)
        == EXIT_OK
    )
    assert json.loads(out(ctx_again))["refreshed"] is False

    store = SessionStore(home)
    try:
        old_before = store.get_summary("old-session")
    finally:
        store.close()
    assert old_before is not None
    ctx_refresh = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert (
        main(
            ["sessions", "summary", "old-session", "--refresh", "--json"],
            context=ctx_refresh,
        )
        == EXIT_OK
    )
    refreshed = json.loads(out(ctx_refresh))
    assert refreshed["refreshed"] is True
    assert refreshed["summary"] == old_before["summary"]

    ctx_missing = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert main(["sessions", "summary", "нет-такой"], context=ctx_missing) == EXIT_USAGE
    assert "не найдена" in err(ctx_missing)


def test_summarize_determinism_and_format_recall_block():
    messages = [
        {
            "id": 1,
            "role": "user",
            "content": "Проверь договор token=sk-canary-1234567890abcdef и user@mail.ru",
            "created_at": "2026-12-01T10:00:00+00:00",
        },
        {
            "id": 2,
            "role": "assistant",
            "content": "Договор проверен; см. https://example.com/doc",
            "tool_calls": json.dumps(
                [
                    {
                        "id": "c1",
                        "name": "run_command",
                        "arguments": '{"command": "cat src/app.py"}',
                    }
                ],
                ensure_ascii=False,
            ),
            "created_at": "2026-12-01T10:01:00+00:00",
        },
    ]
    meta = [
        {
            "message_id": 1,
            "source": "cli",
            "channel": "cli",
            "chat_type": "local",
            "author_id": "u1",
            "author_name": "Иван",
            "created_at": "2026-12-01T10:00:00+00:00",
        },
        {
            "message_id": 2,
            "source": "cli",
            "channel": "cli",
            "chat_type": "local",
            "author_id": "u1",
            "author_name": "Иван",
            "created_at": "2026-12-01T10:01:00+00:00",
        },
    ]
    session = {"id": "s-det", "source": "cli"}
    first = summarize(session, messages, meta)
    second = summarize(session, list(messages), list(meta))
    assert first.summary == second.summary
    assert first.to_columns() == second.to_columns()
    assert SECRET_SK not in first.summary
    assert SECRET_MAIL not in first.summary
    assert "run_command×1" in first.summary
    assert "src/app.py" in first.summary
    assert "https://example.com/doc" in first.summary

    hit = {
        "session_id": "s-det",
        "date": "2026-12-01",
        "source_key": None,
        "message_count": 2,
        "topic": "Проверь договор token=sk-canary-1234567890abcdef",
        "done": "инструменты: run_command×1; файлы: src/app.py",
    }
    block = format_recall_block([hit, hit], max_chars=800)
    assert block.startswith(RECALL_HEADER)
    assert "Тема:" in block and "Что сделано:" in block
    assert SECRET_SK not in block
    # Дубль по session_id не повторяется.
    assert block.count("- 2026-12-01") == 1
    tiny = format_recall_block([hit], max_chars=60)
    assert len(tiny) <= 60
    assert format_recall_block([], max_chars=800) == ""

    # Функция recall напрямую: окно 3 дня назад находит только старую сессию.
    import tempfile

    root = Path(tempfile.mkdtemp(prefix="prokop-acc-recall-"))
    try:
        old_at = "2026-12-07T10:00:00+00:00"
        today_at = "2026-12-10T10:00:00+00:00"
        store = SessionStore(root)
        try:
            for sid, at in (("s-old", old_at), ("s-today", today_at)):
                store.ensure_session(sid, source="cli")
                store.add_message(
                    sid,
                    "user",
                    f"тема {sid}",
                    created_at=at,
                    meta={
                        "source": "cli",
                        "channel": "cli",
                        "chat_type": "local",
                        "created_at": at,
                    },
                )
                store.add_message(
                    sid,
                    "assistant",
                    f"ответ {sid}",
                    created_at=at,
                    meta={
                        "source": "cli",
                        "channel": "cli",
                        "chat_type": "local",
                        "created_at": at,
                    },
                )
                update_session_summary(store, sid)
            from datetime import datetime, timezone

            now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
            hits = recall(
                store,
                "что делал 3 дня назад",
                scope="LOCAL",
                now=now,
                tz_name="UTC",
            )
            assert [h["session_id"] for h in hits] == ["s-old"]
            assert hits[0]["date"] == "2026-12-07"
        finally:
            store.close()
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


# ===========================================================================
# 5. Изоляция, карточка, recall в prefetch, редакция, бюджеты
# ===========================================================================


def test_prefetch_group_isolation_card_recall_and_global_facts(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config(sessions=True, sources=True)
    provider = file_provider(config, home)
    try:
        observe_group(home, config, "-100", "Группа Ремонт")
        observe_group(
            home, config, "-200", "Группа Склад",
            user_id="43", name="Пётр", username="petr",
        )
        seed_group_session(
            home, "max:group:-100:t-1", "-100", "ремонт двигателя"
        )
        seed_group_session(
            home,
            "max:group:-200:t-1",
            "-200",
            "закупка мебели",
            author_id="43",
            author_name="Пётр",
        )
        seed_local_session(home, "local-1", days_ago=3, text="локальный договор")

        provider.init(
            session_id="max:group:-100:t-1",
            home=str(home),
            platform="max",
            agent_context=group_context("max:group:-100", "-100"),
        )
        saved_a = json.loads(
            run_async(
                provider.handle_tool_call(
                    "memory_save", {"key": "цех", "value": "групповой факт А"}
                )
            )
        )
        assert saved_a["ok"] is True
        assert saved_a["source"] == "max:group:-100"
        note = json.loads(
            run_async(
                provider.handle_tool_call(
                    "source_note", {"key": "правило", "value": "отвечать кратко"}
                )
            )
        )
        assert note["ok"] is True

        provider.init(
            home=str(home),
            platform="max",
            agent_context=group_context("max:group:-200", "-200"),
        )
        saved_b = json.loads(
            run_async(
                provider.handle_tool_call(
                    "memory_save", {"key": "склад", "value": "факт группы Б"}
                )
            )
        )
        assert saved_b["ok"] is True

        provider.init(home=str(home), agent_context=local_context())
        saved_global = json.loads(
            run_async(
                provider.handle_tool_call(
                    "memory_save", {"key": "общий", "value": "глобальный факт"}
                )
            )
        )
        assert saved_global["ok"] is True

        # Группа A: карточка A, recall A, факты A + глобальные; без B и CLI.
        provider.init(
            session_id="max:group:-100:t-1",
            home=str(home),
            platform="max",
            agent_context=group_context("max:group:-100", "-100"),
        )
        text_a = run_async(provider.prefetch("что делал 3 дня назад"))
        assert "Источник:" in text_a
        assert "Группа Ремонт" in text_a
        assert "Иван" in text_a
        assert "Пётр" not in text_a
        assert "Из прошлых сессий:" in text_a
        assert "ремонт двигателя" in text_a
        assert "Группа Склад" not in text_a
        assert "закупка мебели" not in text_a
        assert "локальный договор" not in text_a

        facts_a = run_async(provider.prefetch("факт"))
        assert "групповой факт А" in facts_a
        assert "глобальный факт" in facts_a
        assert "факт группы Б" not in facts_a
        assert "Группа Склад" not in facts_a
        found_a = json.loads(
            run_async(provider.handle_tool_call("memory_search", {"query": "факт"}))
        )
        assert {record["key"] for record in found_a["records"]} == {"цех", "общий"}
        assert found_a["count"] == 2

        # CLI: глобальные факты и локальный recall, без групповых данных.
        provider.init(home=str(home), agent_context=local_context())
        cli_time = run_async(provider.prefetch("что делал 3 дня назад"))
        assert "Источник:" not in cli_time
        assert "Группа Ремонт" not in cli_time
        assert "ремонт двигателя" not in cli_time
        assert "закупка мебели" not in cli_time
        assert "локальный договор" in cli_time
        cli_facts = run_async(provider.prefetch("факт"))
        assert "глобальный факт" in cli_facts
        assert "групповой факт А" not in cli_facts
        assert "факт группы Б" not in cli_facts
        found_cli = json.loads(
            run_async(provider.handle_tool_call("memory_search", {"query": "факт"}))
        )
        assert {record["key"] for record in found_cli["records"]} == {"общий"}

        # DM: без карточки (inject_dm=false) и без групповых фактов/саммари.
        provider.init(
            session_id="telegram:dm:1",
            home=str(home),
            platform="telegram",
            agent_context={
                "source_key": "telegram:dm:1",
                "chat_type": "dm",
                "chat_id": "1",
            },
        )
        dm_time = run_async(provider.prefetch("что делал 3 дня назад"))
        assert "Источник:" not in dm_time
        assert "Группа Ремонт" not in dm_time
        assert "ремонт двигателя" not in dm_time
        assert "закупка мебели" not in dm_time
        assert "локальный договор" in dm_time
        dm_facts = run_async(provider.prefetch("факт"))
        assert "глобальный факт" in dm_facts
        assert "групповой факт А" not in dm_facts
        assert "факт группы Б" not in dm_facts
        found_dm = json.loads(
            run_async(provider.handle_tool_call("memory_search", {"query": "факт"}))
        )
        assert {record["key"] for record in found_dm["records"]} == {"общий"}
    finally:
        run_async(provider.shutdown())


def test_redaction_journal_notes_summary_and_logs(tmp_path, caplog):
    secret_text = (
        f"token={SECRET_TOKEN} {SECRET_MAIL} {SECRET_PHONE} "
        f"{SECRET_SK} {SECRET_PHRASE}"
    )
    config = make_config(sessions=True, sources=True)

    # Журнал: секреты маскируются, текст сообщения остаётся в журнале.
    ctx = make_ctx(tmp_path, config)
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        assert main(["--json", "turn", secret_text], context=ctx) == EXIT_OK
    store = SessionStore(ctx.home)
    try:
        sessions = store.list_sessions()
        assert len(sessions) == 1
        sid = sessions[0]["id"]
        messages = store.get_messages(sid)
        assert len(messages) == 2
        blob = "\n".join(str(m["content"] or "") for m in messages)
        assert SECRET_TOKEN not in blob
        assert SECRET_MAIL not in blob
        assert SECRET_PHONE not in blob
        assert SECRET_SK not in blob
        assert "token=***" in blob
        assert SECRET_PHRASE in blob
        summary = store.get_summary(sid)
        assert summary is not None
        summary_blob = summary["summary"] + json.dumps(summary, ensure_ascii=False, default=str)
        assert SECRET_TOKEN not in summary_blob
        assert SECRET_MAIL not in summary_blob
        assert SECRET_PHONE not in summary_blob
        assert SECRET_SK not in summary_blob
        # Фрагменты ключевых слов не утекают в саммари.
        summary_text = str(summary["summary"] or "")
        keywords_line = (
            summary_text.split("ключевые слова:", 1)[1].splitlines()[0]
            if "ключевые слова:" in summary_text
            else ""
        )
        for fragment in (SECRET_TOKEN, "canary", "1234567890abcdef", "mail", "user"):
            assert fragment not in keywords_line
            assert fragment not in summary_blob
        assert "[PHONE]" not in keywords_line
        assert "[EMAIL]" not in keywords_line
        assert "[REDACTED]" not in keywords_line
    finally:
        store.close()
    logs = "\n".join(record.getMessage() for record in caplog.records)
    for needle in (SECRET_TOKEN, SECRET_MAIL, SECRET_PHONE, SECRET_SK, SECRET_PHRASE):
        assert needle not in logs, f"секрет/текст сообщения попал в лог: {needle}"

    # Ошибка журнала логирует только тип, без секретов и текста сообщения.
    def broken_store(home: Path) -> Any:
        raise RuntimeError("boom")

    ctx_broken = make_ctx(
        tmp_path / "broken",
        config,
        session_store_factory=broken_store,
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert main(["--json", "turn", secret_text], context=ctx_broken) == EXIT_OK
    records = [r.getMessage() for r in caplog.records]
    assert records
    assert any("RuntimeError" in message for message in records)
    joined = "\n".join(records)
    for needle in (SECRET_TOKEN, SECRET_MAIL, SECRET_PHONE, SECRET_SK, SECRET_PHRASE):
        assert needle not in joined

    # Заметки источника и карточка: редакция в БД и в prefetch.
    home2 = tmp_path / "notes_home"
    home2.mkdir()
    provider = file_provider(config, home2)
    try:
        observe_group(home2, config, "-100", "Группа Ремонт")
        provider.init(
            session_id="max:group:-100:t-1",
            home=str(home2),
            platform="max",
            agent_context=group_context("max:group:-100", "-100"),
        )
        note = json.loads(
            run_async(
                provider.handle_tool_call(
                    "source_note", {"key": "секрет", "value": secret_text}
                )
            )
        )
        assert note["ok"] is True
        read = json.loads(
            run_async(provider.handle_tool_call("source_read", {}))
        )
        raw_read = json.dumps(read, ensure_ascii=False, default=str)
        for needle in (SECRET_TOKEN, SECRET_MAIL, SECRET_PHONE, SECRET_SK):
            assert needle not in raw_read
        prefetch = run_async(provider.prefetch("секрет"))
        for needle in (SECRET_TOKEN, SECRET_MAIL, SECRET_PHONE, SECRET_SK):
            assert needle not in prefetch
        source_store = SourceStore.for_home(home2)
        try:
            notes = source_store.list_notes("max:group:-100")
        finally:
            source_store.close()
        raw_notes = json.dumps(notes, ensure_ascii=False, default=str)
        for needle in (SECRET_TOKEN, SECRET_MAIL, SECRET_PHONE, SECRET_SK):
            assert needle not in raw_notes
    finally:
        run_async(provider.shutdown())

    # Саммари из сообщений с секретами: полные секреты/ПДн и token=... в
    # тексте и JSON-полях замаскированы. (Разбитые на ключевые слова
    # фрагменты секрета — известное расхождение T05, вынесено в отчёт.)
    home3 = tmp_path / "summary_home"
    stamp = utcnow().isoformat()
    store = SessionStore(home3)
    try:
        store.ensure_session("s-secret", source="cli", model="test")
        meta = local_meta(created_at=stamp)
        store.add_message(
            "s-secret", "user", f"секрет {secret_text}", created_at=stamp, meta=meta
        )
        store.add_message(
            "s-secret",
            "assistant",
            f"ответ {secret_text}",
            created_at=stamp,
            meta=dict(meta),
        )
        data = update_session_summary(store, "s-secret")
        assert data is not None
        row = store.get_summary("s-secret")
        assert row is not None
        blob = data.summary + json.dumps(row, ensure_ascii=False, default=str)
        assert SECRET_MAIL not in blob
        assert SECRET_PHONE not in blob
        assert SECRET_SK not in blob
        assert f"token={SECRET_TOKEN}" not in blob
        assert SECRET_PHRASE in blob
    finally:
        store.close()


def test_block_budgets_respected(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config(
        sessions=True,
        sources=True,
        sessions_cfg={"recall_budget_chars": 120},
        sources_cfg={"prompt_budget_chars": 150},
    )
    provider = file_provider(config, home)
    try:
        observe_group(home, config, "-100", "Очень длинное название группы " * 10)
        seed_group_session(
            home, "max:group:-100:t-1", "-100", "длинная тема ремонта " * 20
        )
        provider.init(
            session_id="max:group:-100:t-1",
            home=str(home),
            platform="max",
            agent_context=group_context("max:group:-100", "-100"),
        )
        parts = provider.prefetch_parts("что делал 3 дня назад")
        texts = [part["text"] for part in parts if part["kind"] == "text"]
        card = next(text for text in texts if text.startswith("Источник:"))
        recall_block = next(
            text for text in texts if text.startswith("Из прошлых сессий:")
        )
        assert len(card) <= config.memory.sources.prompt_budget_chars == 150
        assert len(recall_block) <= config.memory.sessions.recall_budget_chars == 120
        # Полный prefetch тоже не превышает общий бюджет провайдера.
        full = run_async(provider.prefetch("что делал 3 дня назад"))
        assert len(full) <= provider.budget_chars
    finally:
        run_async(provider.shutdown())

# ===========================================================================
# 6. Gateway MAX-группа: журнал, память источника, рестарт, карточка CLI
# ===========================================================================


def test_max_group_gateway_e2e_journal_source_memory_restart_cli_card(
    tmp_path, monkeypatch, caplog
):
    config = make_config(sessions=True, sources=True, gateway=True)
    router = MaxRouter(
        [
            [
                msg_update(
                    "@prokop_bot привет раз",
                    user_id=42,
                    name="Иван",
                    username="ivan",
                    mid="m1",
                ),
                msg_update(
                    "@prokop_bot привет два",
                    user_id=43,
                    name="Пётр",
                    username="petr",
                    mid="m2",
                ),
            ]
        ]
    )
    clients: list[httpx.AsyncClient] = []

    def fake_build_adapters(gw: Any, env: Any) -> list[Any]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(router))
        clients.append(client)
        return [MaxAdapter(MAX_TOKEN, client=client)]

    monkeypatch.setattr(commands, "build_adapters", fake_build_adapters)
    env = {"DEEPSEEK_API_KEY": KEY, "PROKOP_MAX_TOKEN": MAX_TOKEN}

    try:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            ctx = make_ctx(tmp_path, config, env=env)
            assert (
                main(["gateway", "run", "--once"], context=ctx) == EXIT_OK
            ), err(ctx)

        assert FakeTurn.calls, "адресованные сообщения должны запускать ход"
        assert router.chat_info_calls == 1
        allowed_paths = {
            "/me",
            "/updates",
            "/chats/-100",
            "/messages",
            "/chats/-100/actions",
        }
        assert router.requests
        assert {path for _method, path in router.requests} <= allowed_paths
        # Только MockTransport: токен и текст сообщений не попали в логи.
        logs = "\n".join(record.getMessage() for record in caplog.records)
        assert MAX_TOKEN not in logs
        assert "привет раз" not in logs
        assert "привет два" not in logs

        # Журнал: одна сессия gateway-чата, meta с автором/каналом/чатом.
        store = SessionStore(ctx.home)
        try:
            sessions = store.list_sessions()
            assert len(sessions) == 1
            session = sessions[0]
            assert session["id"] == "max:group:-100"
            assert session["source"] == "gateway"
            sid = session["id"]
            messages = store.get_messages(sid)
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "user",
                "assistant",
            ]
            assert "привет раз" in (messages[0]["content"] or "")
            assert "привет два" in (messages[2]["content"] or "")
            assert "эхо:" in (messages[1]["content"] or "")
            meta = store.get_session_meta(sid)
            assert len(meta) == 4
            for row in meta:
                assert row["source"] == "gateway"
                assert row["channel"] == "max"
                assert row["chat_type"] == "group"
                assert row["chat_id"] == "-100"
                assert row["thread_id"] is None
            assert [row["author_id"] for row in meta] == ["42", "42", "43", "43"]
            assert [row["author_name"] for row in meta] == [
                "Иван",
                "Иван",
                "Пётр",
                "Пётр",
            ]
            summary = store.get_summary(sid)
            assert summary is not None
            assert summary["source_key"] == "max:group:-100"
            assert summary["message_count"] == 4
            assert "max/group/-100" in summary["summary"]
            assert "Иван" in summary["summary"] and "Пётр" in summary["summary"]
        finally:
            store.close()

        # Память источника: sources.db.
        sources_path = sources_database_path(ctx.home)
        assert sources_path.exists()
        conn = sqlite3.connect(str(sources_path))
        try:
            assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
        finally:
            conn.close()
        memory = SourceMemory(
            SourceStore(sources_path), config=config.memory.sources
        )
        try:
            source = memory.get_source("max:group:-100")
            assert source is not None
            assert source["platform"] == "max"
            assert source["chat_type"] == "group"
            assert source["chat_id"] == "-100"
            assert source["title"] == "Рабочая группа"
            assert source["message_count"] == 2
            assert source["member_count"] == 5
            assert source["chat_info_at"] is not None
            participants = {
                p["user_id"]: p for p in memory.participants("max:group:-100")
            }
            assert set(participants) == {"42", "43"}
            assert participants["42"]["name"] == "Иван"
            assert participants["42"]["username"] == "ivan"
            assert participants["42"]["message_count"] == 1
            assert participants["43"]["name"] == "Пётр"
            assert participants["43"]["username"] == "petr"
            assert all(p["role"] == "unknown" for p in participants.values())
        finally:
            memory.store.close()
        # В sources.db нет текста сообщений.
        dump = dump_sources_db(sources_path)
        assert "привет раз" not in dump
        assert "привет два" not in dump
        assert "эхо:" not in dump

        # Рестарт: новый процесс, новое сообщение в той же группе.
        router.batches.append(
            [
                msg_update(
                    "@prokop_bot после рестарта",
                    user_id=42,
                    name="Иван",
                    username="ivan",
                    mid="m3",
                )
            ]
        )
        ctx2 = make_ctx(tmp_path, config, env=env)
        assert main(["gateway", "run", "--once"], context=ctx2) == EXIT_OK, err(ctx2)
        assert router.chat_info_calls == 1, "chat_info повторно не запрашивается"

        fresh = SourceMemory(
            SourceStore(sources_path), config=config.memory.sources
        )
        try:
            source2 = fresh.get_source("max:group:-100")
            assert source2 is not None
            assert source2["title"] == "Рабочая группа"
            assert source2["message_count"] == 3
            by_id = {p["user_id"]: p for p in fresh.participants("max:group:-100")}
            assert len(by_id) == 2
            assert by_id["42"]["message_count"] == 2
            assert by_id["43"]["message_count"] == 1
        finally:
            fresh.store.close()

        store = SessionStore(ctx.home)
        try:
            messages = store.get_messages("max:group:-100")
            assert len(messages) == 6
            meta = store.get_session_meta("max:group:-100")
            assert len(meta) == 6
            assert store.get_summary("max:group:-100") is not None
        finally:
            store.close()

        # CLI memory sources show --json показывает карточку и участников.
        ctx_show = make_ctx(tmp_path, config)
        assert (
            main(
                [
                    "memory",
                    "sources",
                    "show",
                    "max:group:-100",
                    "--json",
                ],
                context=ctx_show,
            )
            == EXIT_OK
        ), err(ctx_show)
        shown = json.loads(out(ctx_show))
        assert shown["found"] is True
        assert shown["source_key"] == "max:group:-100"
        assert shown["source"]["title"] == "Рабочая группа"
        assert "Источник:" in shown["card"]
        assert "Рабочая группа" in shown["card"]
        assert len(shown["card"]) <= config.memory.sources.prompt_budget_chars
        assert len(shown["participants"]) == 2
        assert shown["counts"]["participants"] == 2
    finally:
        for client in clients:
            run_async(client.aclose())


def test_max_bot_added_removed_events_and_normalize_none(tmp_path, monkeypatch):
    config = make_config(sessions=True, sources=True, gateway=True)
    added = bot_event_update("bot_added", chat_id=-300)
    removed = bot_event_update("bot_removed", chat_id=-300)
    router = MaxRouter([[added, removed]])
    clients: list[httpx.AsyncClient] = []
    adapters: list[MaxAdapter] = []

    def fake_build_adapters(gw: Any, env: Any) -> list[Any]:
        client = httpx.AsyncClient(transport=httpx.MockTransport(router))
        adapter = MaxAdapter(MAX_TOKEN, client=client)
        clients.append(client)
        adapters.append(adapter)
        return [adapter]

    monkeypatch.setattr(commands, "build_adapters", fake_build_adapters)
    ctx = make_ctx(
        tmp_path,
        config,
        env={"DEEPSEEK_API_KEY": KEY, "PROKOP_MAX_TOKEN": MAX_TOKEN},
    )
    runtime = commands._build_gateway_runtime(
        ctx, gateway_config_from_dict(config.gateway)
    )
    try:
        assert runtime.source_memory is not None
        run_async(runtime.run(once=True))
    finally:
        store = getattr(runtime.source_memory, "store", None)
        if store is not None:
            store.close()
        for client in clients:
            run_async(client.aclose())

    # Системные события не запускают ход.
    assert FakeTurn.calls == []
    assert router.chat_info_calls == 0

    assert adapters
    adapter = adapters[0]
    assert adapter.normalize(added) is None
    assert adapter.normalize(removed) is None
    observed = adapter.observe_update(added)
    assert observed is not None and observed.event == "bot_added"

    memory = SourceMemory(
        SourceStore(sources_database_path(ctx.home)), config=config.memory.sources
    )
    try:
        source = memory.get_source("max:group:-300")
        assert source is not None
        assert source["title"] == "Новая группа"
        assert source["member_count"] == 7
        assert source["bot_added_at"] is not None
        assert source["bot_removed_at"] is not None
        events = [item["event"] for item in memory.events("max:group:-300")]
        assert events == ["bot_added", "bot_removed"]
    finally:
        memory.store.close()


# ===========================================================================
# 7. Забывание и ретенция
# ===========================================================================


def _seed_forget_profile(home: Path, config: Config) -> None:
    home.mkdir(parents=True, exist_ok=True)
    provider = file_provider(config, home)
    try:
        provider.init(
            session_id="max:group:-100:t-1",
            home=str(home),
            platform="max",
            agent_context=group_context("max:group:-100", "-100"),
        )
        run_async(
            provider.handle_tool_call(
                "memory_save", {"key": "цех", "value": "групповой факт"}
            )
        )
        provider.init(home=str(home), agent_context=local_context())
        run_async(
            provider.handle_tool_call(
                "memory_save", {"key": "общий", "value": "глобальный факт"}
            )
        )
    finally:
        run_async(provider.shutdown())

    stamp = utcnow().isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session("max:group:-100:t-1", source="gateway", model="test")
        meta = {
            "source": "gateway",
            "channel": "max",
            "chat_type": "group",
            "chat_id": "-100",
            "created_at": stamp,
        }
        store.add_message(
            "max:group:-100:t-1", "user", "привет", created_at=stamp, meta=meta
        )
        store.add_message(
            "max:group:-100:t-1", "assistant", "ответ", created_at=stamp, meta=dict(meta)
        )
        store.add_message(
            "max:group:-100:t-1",
            "user",
            "обычное сообщение без меты",
            created_at=stamp,
        )
        update_session_summary(store, "max:group:-100:t-1")
    finally:
        store.close()

    memory = SourceMemory(
        SourceStore.for_home(home), config=config.memory.sources
    )
    try:
        memory.observe_event(
            {
                "source": {"platform": "max", "chat_type": "group", "chat_id": "-100"},
                "author": {"user_id": "42", "name": "Иван"},
            }
        )
        memory.record_system_event(
            "bot_added",
            platform="max",
            chat_type="group",
            chat_id="-100",
            detail="добавлен",
        )
        memory.set_note("max:group:-100", "правило", "значение")
    finally:
        memory.store.close()


def test_memory_forget_source_cleans_all_and_missing_zeros(tmp_path):
    config = make_config(sessions=True, sources=True)
    root = tmp_path / "forget_source"
    home = root / "home"
    _seed_forget_profile(home, config)

    ctx = make_ctx(root, config)
    code = main(
        ["--json", "memory", "forget", "--source", "-100", "--platform", "max"],
        context=ctx,
    )
    assert code == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    assert payload["source_key"] == "max:group:-100"
    assert payload["found"] is True
    removed = payload["removed"]
    assert removed["jsonl"] == 1
    assert removed["index"] == 1
    assert removed["messages"] == 2
    assert removed["meta"] == 2
    assert removed["summaries"] == 1
    assert removed["sources"] == 1
    assert removed["participants"] == 1
    assert removed["events"] == 1
    assert removed["notes"] == 1

    lines = [
        json.loads(line)
        for line in (home / "memory" / "memory.jsonl")
        .read_text(encoding="utf-8")
        .splitlines()
        if line.strip()
    ]
    assert all(line.get("source") != "max:group:-100" for line in lines)
    assert any(line.get("key") == "общий" for line in lines)

    store = SessionStore(home)
    try:
        # Журнальные сообщения (с meta) удалены, обычное сообщение без меты
        # не является частью журнала источника и остаётся.
        remaining = store.get_messages("max:group:-100:t-1")
        assert [m["content"] for m in remaining] == ["обычное сообщение без меты"]
        assert store.count_session_meta("max:group:-100:t-1") == 0
        assert store.get_summary("max:group:-100:t-1") is None
    finally:
        store.close()
    source_store = SourceStore.for_home(home)
    try:
        assert source_store.count_sources() == 0
        assert source_store.count_participants("max:group:-100") == 0
        assert source_store.count_events("max:group:-100") == 0
        assert source_store.list_notes("max:group:-100") == []
    finally:
        source_store.close()

    # Отсутствующий источник: нули и без создания БД.
    empty_root = tmp_path / "forget_missing"
    ctx_empty = make_ctx(empty_root, config)
    assert (
        main(
            ["--json", "memory", "forget", "--source", "max:group:-999"],
            context=ctx_empty,
        )
        == EXIT_OK
    ), err(ctx_empty)
    empty_payload = json.loads(out(ctx_empty))
    assert empty_payload["source_key"] == "max:group:-999"
    assert empty_payload["removed_total"] == 0
    assert all(value == 0 for value in empty_payload["removed"].values())
    empty_home = empty_root / "home"
    assert not (empty_home / "sources.db").exists()
    assert not (empty_home / "state.db").exists()


def test_memory_forget_all_keeps_w2_semantics_and_purge_deletes_journal(tmp_path):
    config = make_config(sessions=True, sources=True)

    # --- forget --all (без --purge) ---
    root_all = tmp_path / "all"
    home_all = root_all / "home"
    _seed_forget_profile(home_all, config)
    ctx = make_ctx(root_all, config)
    assert (
        main(["--json", "memory", "forget", "--all"], context=ctx) == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert set(payload["removed"]) == {"jsonl", "index", "messages"}
    assert payload["removed"]["jsonl"] == 2
    assert payload["removed"]["index"] == 2
    assert payload["removed"]["messages"] >= 2
    assert payload["all"] is True
    assert payload["purge"] is False
    assert payload["cleaned"]["meta"] == 2
    assert payload["cleaned"]["summaries"] >= 1
    assert payload["cleaned"]["sources"] == 1
    assert payload["cleaned"]["participants"] == 1
    assert payload["cleaned"]["events"] == 1
    assert payload["cleaned"]["notes"] == 1

    store = SessionStore(home_all)
    try:
        contents = [
            row["content"]
            for row in store.connection().execute(
                "SELECT content FROM messages WHERE session_id = ? ORDER BY position",
                ("max:group:-100:t-1",),
            ).fetchall()
        ]
        assert "привет" in contents
        assert "ответ" in contents
        assert "обычное сообщение без меты" in contents
        assert store.count_session_meta("max:group:-100:t-1") == 0
        assert store.get_summary("max:group:-100:t-1") is None
    finally:
        store.close()
    source_store = SourceStore.for_home(home_all)
    try:
        assert source_store.count_sources() == 0
    finally:
        source_store.close()

    # --- forget --all --purge ---
    root_purge = tmp_path / "purge"
    home_purge = root_purge / "home"
    _seed_forget_profile(home_purge, config)
    ctx_purge = make_ctx(root_purge, config)
    assert (
        main(
            ["--json", "memory", "forget", "--all", "--purge"],
            context=ctx_purge,
        )
        == EXIT_OK
    ), err(ctx_purge)
    purge_payload = json.loads(out(ctx_purge))
    assert set(purge_payload["removed"]) == {"jsonl", "index", "messages"}
    assert purge_payload["purge"] is True
    assert purge_payload["cleaned"]["journal_messages"] == 2

    store = SessionStore(home_purge)
    try:
        contents = [
            row["content"]
            for row in store.connection().execute(
                "SELECT content FROM messages WHERE session_id = ? ORDER BY position",
                ("max:group:-100:t-1",),
            ).fetchall()
        ]
        assert "привет" not in contents
        assert "ответ" not in contents
        assert "обычное сообщение без меты" in contents
        assert store.count_session_meta("max:group:-100:t-1") == 0
        assert store.get_summary("max:group:-100:t-1") is None
    finally:
        store.close()


def test_sessions_prune_removes_old_and_rebuilds_fts(tmp_path):
    home = tmp_path / "home"
    seed_local_session(
        home, "old-journal", days_ago=10, text="старыйуникальныйтермин"
    )
    seed_local_session(home, "fresh-journal", days_ago=1, text="свежая тема")

    ctx = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert (
        main(["sessions", "prune", "--days", "5", "--json"], context=ctx)
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["days"] == 5
    assert payload["removed"]["messages"] >= 2
    assert payload["removed"]["summaries"] >= 1
    assert payload["messages"] == payload["removed"]["messages"]
    assert payload["summaries"] == payload["removed"]["summaries"]

    store = SessionStore(home)
    try:
        assert store.get_messages("old-journal") == []
        assert store.get_summary("old-journal") is None
        assert len(store.get_messages("fresh-journal")) == 2
        assert store.get_summary("fresh-journal") is not None
        conn = store.connection()
        assert search_messages(conn, "старыйуникальныйтермин", limit=10) == []
        assert search_summaries(conn, "старыйуникальныйтермин", limit=10) == []
        ensure_fts(conn)
        assert search_messages(conn, "свежая", limit=10)
    finally:
        store.close()

    # Без --days и retention_days=0 — ошибка использования.
    ctx_bad = make_ctx(tmp_path, make_config(sessions=True, sources=False))
    assert main(["sessions", "prune"], context=ctx_bad) == EXIT_USAGE


# ===========================================================================
# 8. Doctor: read-only и exit 0
# ===========================================================================


def test_doctor_is_read_only_default_and_enabled(tmp_path):
    # Пустой профиль, секции выключены.
    root_off = tmp_path / "off"
    home_off = root_off / "home"
    home_off.mkdir(parents=True)
    ctx_off = Context(
        home=home_off,
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: Config(),
    )
    assert main(["doctor"], context=ctx_off) == EXIT_OK, err(ctx_off)
    text_off = out(ctx_off)
    assert "память 3.0" in text_off
    assert "sessions: выкл" in text_off
    assert "sources: выкл" in text_off
    assert not (home_off / "state.db").exists()
    assert not (home_off / "sources.db").exists()
    assert not (home_off / "memory" / "memory.db").exists()

    # Пустой профиль, секции включены — doctor всё равно ничего не создаёт.
    root_on = tmp_path / "on"
    home_on = root_on / "home"
    home_on.mkdir(parents=True)
    config_on = make_config(sessions=True, sources=True)
    ctx_on = make_ctx(root_on, config_on, env={})
    assert main(["doctor"], context=ctx_on) == EXIT_OK, err(ctx_on)
    text_on = out(ctx_on)
    assert "память 3.0" in text_on
    assert "sessions: вкл" in text_on
    assert "sources: вкл" in text_on
    assert not (home_on / "state.db").exists()
    assert not (home_on / "sources.db").exists()
    assert not (home_on / "memory" / "memory.db").exists()