"""Тесты журнала сообщений хода и аддитивных таблиц памяти 3.0 (T03).

Проверяется: запись ролей user/assistant/tool с метаданными ``message_meta``,
редакция и лимиты, tool-сводка, ``delegate→subagent``, suffix после истории,
fallback FakeTurn, resume без дубля user, best-effort при сбое журнала,
``PRAGMA user_version == 2`` и идемпотентное открытие старой v2-базы,
поиск саммари/журнала, ``prune_journal`` и очистка новых таблиц.
"""

from __future__ import annotations

import logging
import sqlite3
from types import SimpleNamespace

import pytest

from prokop.loop.messages import Message
from prokop.memory.settings import SessionsConfig
from prokop.store.journal import TurnJournal, short_tool_calls, tool_summary
from prokop.store.search import (
    ANY,
    search_journal,
    search_summaries,
    search_sessions,
)
from prokop.store.sessions import SCHEMA_VERSION, SessionStore


@pytest.fixture()
def store(home):
    s = SessionStore(home)
    yield s
    s.close()


@pytest.fixture()
def journal(store):
    cfg = SessionsConfig(
        enabled=True,
        journal=True,
        summaries=True,
        message_max_chars=20000,
        tool_summary_chars=600,
        max_messages_per_session=5000,
    )
    return TurnJournal(store, config=cfg)


def make_result(messages=None, final_response=None):
    return SimpleNamespace(
        messages=list(messages or []),
        final_response=final_response,
    )


def turn_messages(prompt: str = "привет", answer: str = "готово"):
    user = Message(role="user", content=prompt)
    call = {
        "id": "call-1",
        "name": "run_command",
        "arguments": '{"command": "echo token=abc"}',
    }
    assistant_tool = Message(role="assistant", content="", tool_calls=[call])
    tool = Message(
        role="tool",
        content="строка 1\nстрока 2 token=abc",
        tool_name="run_command",
        tool_call_id="call-1",
    )
    assistant = Message(role="assistant", content=answer)
    return [user, assistant_tool, tool, assistant]


# --- запись хода ----------------------------------------------------------


def test_record_turn_writes_user_assistant_tool(store, journal):
    messages = turn_messages()
    result = make_result(messages, "готово")
    counts = journal.record_turn(
        "s1",
        prompt="привет",
        result=result,
        source="cli",
    )
    assert counts["ok"] == 1
    assert counts["user"] == 1
    assert counts["assistant"] == 2
    assert counts["tool"] == 1
    rows = store.get_messages("s1")
    assert [r["role"] for r in rows] == ["user", "assistant", "tool", "assistant"]
    meta = store.get_session_meta("s1")
    assert len(meta) == 4
    assert all(m["session_id"] == "s1" for m in meta)
    assert all(m["source"] == "cli" for m in meta)
    session = store.get_session("s1")
    assert session is not None
    assert session["source"] == "cli"


def test_system_and_reasoning_not_written(store, journal):
    system = Message(role="system", content="системный промпт")
    user = Message(role="user", content="вопрос")
    assistant = Message(
        role="assistant", content="ответ", reasoning="скрытые рассуждения"
    )
    result = make_result([system, user, assistant], "ответ")
    journal.record_turn("s1", prompt="вопрос", result=result)
    rows = store.get_messages("s1")
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert all("рассуждения" not in (r["content"] or "") for r in rows)
    assert all(r["reasoning"] is None for r in rows)


def test_reasoning_absent_from_journal_payload_and_warning_logs(
    store, journal, monkeypatch, caplog
):
    reasoning = "скрытые рассуждения с token=secret"
    user = Message(role="user", content="вопрос")
    assistant = Message(role="assistant", content="ответ", reasoning=reasoning)
    journal.record_turn("s1", prompt="вопрос", result=make_result([user, assistant], "ответ"))
    rows = store.get_messages("s1")
    assert [r["role"] for r in rows] == ["user", "assistant"]
    assert all("рассуждения" not in (r["content"] or "") for r in rows)
    assert all(r["reasoning"] is None for r in rows)
    assert all("рассуждения" not in str(m) for m in store.get_session_meta("s1"))

    # Сбой записи не выводит reasoning в warning (только тип ошибки).
    def boom(*args, **kwargs):
        raise RuntimeError(f"сбой записи: {reasoning}")

    monkeypatch.setattr(store, "add_message", boom)
    with caplog.at_level(logging.WARNING, logger="prokop.store.journal"):
        journal.record_turn(
            "s2", prompt="вопрос", result=make_result([user, assistant], "ответ")
        )
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings
    for line in warnings:
        assert "рассуждения" not in line
        assert "token=secret" not in line


def test_meta_fields_on_gateway_turn(store, journal):
    user = Message(role="user", content="в группе")
    assistant = Message(role="assistant", content="ответ")
    result = make_result([user, assistant], "ответ")
    journal.record_turn(
        "max:group:-100",
        prompt="в группе",
        result=result,
        source="gateway",
        channel="max",
        chat_type="group",
        chat_id="-100",
        thread_id="t-7",
        author_id="u-42",
        author_name="Иван",
        model="m1",
    )
    meta = store.get_session_meta("max:group:-100")
    assert len(meta) == 2
    assert {m["author_id"] for m in meta} == {"u-42"}
    assert {m["author_name"] for m in meta} == {"Иван"}
    first = meta[0]
    assert first["source"] == "gateway"
    assert first["channel"] == "max"
    assert first["chat_type"] == "group"
    assert first["chat_id"] == "-100"
    assert first["thread_id"] == "t-7"
    assert first["created_at"]
    assert store.get_session("max:group:-100")["model"] == "m1"


def test_origin_duck_typing(store, journal):
    origin = SimpleNamespace(
        source="gateway",
        channel="telegram",
        chat_type="supergroup",
        chat_id="-555",
        thread_id="t-1",
        author_id="u-1",
        author_name="Анна",
    )
    result = make_result(
        [Message(role="user", content="вопрос"), Message(role="assistant", content="да")],
        "да",
    )
    journal.record_turn("s-origin", prompt="вопрос", result=result, origin=origin)
    meta = store.get_session_meta("s-origin")
    assert meta[0]["channel"] == "telegram"
    assert meta[0]["chat_id"] == "-555"
    assert meta[0]["thread_id"] == "t-1"
    assert meta[0]["author_name"] == "Анна"


# --- редакция и лимиты ----------------------------------------------------


def test_user_redaction_and_limit(store):
    cfg = SessionsConfig(enabled=True, message_max_chars=120)
    journal = TurnJournal(store, config=cfg)
    secret_prompt = "token=abc user@mail.ru " + ("я" * 500)
    user = Message(role="user", content=secret_prompt)
    journal.record_turn("s1", prompt=secret_prompt, result=make_result([user]))
    row = store.get_messages("s1")[0]
    assert len(row["content"]) <= 120
    assert "abc" not in row["content"]
    assert "user@mail.ru" not in row["content"]
    assert "token=***" in row["content"] or "***" in row["content"]


def test_user_strips_memory_context(store, journal):
    injected = (
        "<memory-context>\nфон\nданные\n</memory-context>\n\n"
        "оригинальный вопрос"
    )
    user = Message(role="user", content=injected)
    result = make_result([user], "ответ")
    journal.record_turn("s1", prompt="оригинальный вопрос", result=result)
    row = store.get_messages("s1")[0]
    assert row["content"] == "оригинальный вопрос"
    assert "memory-context" not in row["content"]


def test_assistant_tool_calls_shortened_and_redacted(store, journal):
    long_args = "token=abc " + "x" * 400
    call = {"id": "c1", "name": "memory_save", "arguments": long_args}
    assistant = Message(role="assistant", content="сохраню", tool_calls=[call])
    result = make_result([assistant])
    journal.record_turn("s1", prompt="q", result=result)
    row = store.get_messages("s1")[0]
    import json

    calls = json.loads(row["tool_calls"])
    assert len(calls) == 1
    assert calls[0]["id"] == "c1"
    assert calls[0]["name"] == "memory_save"
    assert len(calls[0]["arguments"]) <= 200
    assert "abc" not in calls[0]["arguments"]
    assert "***" in calls[0]["arguments"]


def test_tool_summary_one_line_limited_and_redacted(store):
    cfg = SessionsConfig(enabled=True, tool_summary_chars=80)
    journal = TurnJournal(store, config=cfg)
    tool = Message(
        role="tool",
        content="первая\nвторая\tтретья token=secret " + ("z" * 300),
        tool_name="run_command",
        tool_call_id="call-9",
    )
    journal.record_turn("s1", prompt="q", result=make_result([tool]))
    row = store.get_messages("s1")[0]
    assert row["role"] == "tool"
    assert "\n" not in row["content"]
    assert "\t" not in row["content"]
    assert len(row["content"]) <= 80
    assert "secret" not in row["content"]
    assert row["tool_name"] == "run_command"
    assert row["tool_call_id"] == "call-9"


def test_tool_summary_default_limit_600():
    summary = tool_summary("a " * 1000, max_chars=600)
    assert len(summary) <= 600
    assert summary.endswith("…")


def test_delegate_sets_subagent_source(store, journal):
    assistant = Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "d1", "name": "delegate", "arguments": "{}"}],
    )
    tool = Message(
        role="tool",
        content="ответ субагента",
        tool_name="delegate",
        tool_call_id="d1",
    )
    user = Message(role="user", content="сделай")
    journal.record_turn(
        "s1",
        prompt="сделай",
        result=make_result([user, assistant, tool]),
        source="cli",
    )
    meta = store.get_session_meta("s1")
    by_role = {m["role"]: m for m in meta}
    assert by_role["user"]["source"] == "cli"
    assert by_role["assistant"]["source"] == "cli"
    assert by_role["tool"]["source"] == "subagent"


def test_short_tool_calls_handles_openai_shape():
    calls = short_tool_calls(
        [
            {
                "id": "x",
                "type": "function",
                "function": {"name": "delegate", "arguments": '{"a": 1}'},
            }
        ]
    )
    assert calls == [{"id": "x", "name": "delegate", "arguments": '{"a": 1}'}]


# --- suffix / fallback / resume -------------------------------------------


def test_suffix_after_history_by_identity(store, journal):
    old_user = Message(role="user", content="старое")
    old_assistant = Message(role="assistant", content="старый ответ")
    new_user = Message(role="user", content="новое")
    new_assistant = Message(role="assistant", content="новый ответ")
    history = [old_user, old_assistant]
    result = make_result([old_user, old_assistant, new_user, new_assistant])
    counts = journal.record_turn(
        "s1", prompt="новое", result=result, history=history
    )
    assert counts["user"] == 1
    assert counts["assistant"] == 1
    rows = store.get_messages("s1")
    assert [r["content"] for r in rows] == ["новое", "новый ответ"]


def test_fallback_fake_turn(store, journal):
    # FakeTurn: словари вместо Message, результат без суффикса истории.
    result = make_result([{"role": "user", "content": "эхо"}], "эхо: привет")
    counts = journal.record_turn("s1", prompt="привет", result=result)
    assert counts["user"] == 1
    assert counts["assistant"] == 1
    rows = store.get_messages("s1")
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "привет"),
        ("assistant", "эхо: привет"),
    ]


def test_fallback_empty_messages(store, journal):
    result = make_result([], "ответ модели")
    counts = journal.record_turn("s1", prompt="вопрос", result=result)
    assert counts["messages"] == 2
    rows = store.get_messages("s1")
    assert [r["role"] for r in rows] == ["user", "assistant"]


def test_resume_does_not_duplicate_user(store, journal):
    # Первый ход до паузы: user + assistant с вызовом инструмента.
    user = Message(role="user", content="запусти")
    call_assistant = Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "g1", "name": "run_command", "arguments": "{}"}],
    )
    journal.record_turn(
        "s1", prompt="запусти", result=make_result([user, call_assistant])
    )
    assert [r["role"] for r in store.get_messages("s1")] == ["user", "assistant"]

    # Продолжение (resume): история та же, новых user нет.
    tool = Message(
        role="tool", content="done", tool_name="run_command", tool_call_id="g1"
    )
    final = Message(role="assistant", content="готово")
    result = make_result([user, call_assistant, tool, final])
    counts = journal.record_turn(
        "s1", prompt="запусти", result=result, history=[user, call_assistant], resume=True
    )
    assert counts["user"] == 0
    assert counts["tool"] == 1
    assert counts["assistant"] == 1
    assert [r["role"] for r in store.get_messages("s1")] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


def test_resume_fallback_does_not_add_user(store, journal):
    result = make_result([], "продолжение ответа")
    counts = journal.record_turn(
        "s1", prompt="запусти", result=result, resume=True
    )
    assert counts["user"] == 0
    assert counts["assistant"] == 1
    assert [r["role"] for r in store.get_messages("s1")] == ["assistant"]


def test_resume_with_existing_journal_and_no_history_no_duplicates(store, journal):
    user = Message(role="user", content="запусти")
    call_assistant = Message(
        role="assistant",
        content="",
        tool_calls=[{"id": "g1", "name": "run_command", "arguments": "{}"}],
    )
    journal.record_turn(
        "s1", prompt="запусти", result=make_result([user, call_assistant])
    )
    # Resume без переданной истории, но с теми же объектами в result.messages.
    tool = Message(
        role="tool", content="done", tool_name="run_command", tool_call_id="g1"
    )
    final = Message(role="assistant", content="готово")
    result = make_result([user, call_assistant, tool, final])
    counts = journal.record_turn("s1", prompt="запусти", result=result, resume=True)
    assert counts["user"] == 0
    assert counts["messages"] == 2
    assert [r["role"] for r in store.get_messages("s1")] == [
        "user",
        "assistant",
        "tool",
        "assistant",
    ]


# --- best-effort и callback ------------------------------------------------


def test_journal_failure_does_not_raise_or_leak_text(store, monkeypatch, caplog):
    journal = TurnJournal(store, config=SessionsConfig(enabled=True))

    def boom(*args, **kwargs):
        raise RuntimeError("сбой записи token=abc секретный текст")

    monkeypatch.setattr(store, "add_message", boom)
    result = make_result(
        [Message(role="user", content="секретный текст")],
        "ответ",
    )
    with caplog.at_level(logging.WARNING, logger="prokop.store.journal"):
        counts = journal.record_turn("s1", prompt="секретный текст", result=result)
    assert counts["ok"] == 0
    assert counts["messages"] == 0
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "должно быть предупреждение"
    for line in warnings:
        assert "секретный текст" not in line
        assert "abc" not in line
        assert "token=" not in line


def test_summary_updater_called_and_errors_swallowed(store):
    calls: list[str] = []
    cfg = SessionsConfig(enabled=True, summaries=True)
    journal = TurnJournal(
        store, config=cfg, summary_updater=lambda sid: calls.append(sid)
    )
    result = make_result([Message(role="user", content="q")], "a")
    journal.record_turn("s1", prompt="q", result=result)
    assert calls == ["s1"]

    def broken(sid):
        raise RuntimeError("саммари недоступно")

    journal2 = TurnJournal(store, config=cfg, summary_updater=broken)
    counts = journal2.record_turn("s2", prompt="q", result=result)
    assert counts["ok"] == 1


def test_journal_flag_off_writes_nothing(store):
    journal = TurnJournal(store, config=SessionsConfig(enabled=True, journal=False))
    result = make_result([Message(role="user", content="q")], "a")
    counts = journal.record_turn("s1", prompt="q", result=result)
    assert counts["messages"] == 0
    assert store.get_messages("s1") == []


def test_ensure_session_idempotent(store, journal):
    journal.ensure_session("s1", source="tui", model="m1")
    journal.ensure_session("s1", source="cli", model="m2")
    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0]["id"] == "s1"
    assert sessions[0]["source"] == "tui"
    assert sessions[0]["model"] == "m1"


def test_local_channel_defaults(store, journal):
    msg = Message(role="user", content="q")
    journal.record_turn("s-cli", prompt="q", result=make_result([msg]), source="cli")
    journal.record_turn("s-chat", prompt="q", result=make_result([msg]), source="chat")
    journal.record_turn("s-task", prompt="q", result=make_result([msg]), source="task")
    assert store.get_session_meta("s-cli")[0]["channel"] == "cli"
    assert store.get_session_meta("s-chat")[0]["channel"] == "local"
    assert store.get_session_meta("s-task")[0]["channel"] == "cli"


def test_max_messages_per_session_soft_cap(store):
    cfg = SessionsConfig(enabled=True, max_messages_per_session=3)
    journal = TurnJournal(store, config=cfg)
    for i in range(4):
        result = make_result([Message(role="user", content=f"q{i}")])
        journal.record_turn("s1", prompt=f"q{i}", result=result)
    rows = store.get_messages("s1")
    assert len(rows) == 3
    assert [r["content"] for r in rows] == ["q1", "q2", "q3"]
    # метаданные удалённых сообщений ушли каскадом
    assert store.count_session_meta("s1") == 3


# --- схема и идемпотентность -----------------------------------------------


def test_user_version_stays_2_and_new_tables_exist(store):
    assert SCHEMA_VERSION == 2
    version = store._conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == 2
    tables = {
        row[0]
        for row in store._conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {
        "message_meta",
        "session_summaries",
        "session_summaries_fts",
        "session_summaries_fts_tri",
        "messages",
    } <= tables
    columns = [
        row[1] for row in store._conn.execute("PRAGMA table_info(messages)").fetchall()
    ]
    assert "meta" not in columns and "source" not in columns, "messages не ALTER-ится"


def test_reopen_old_v2_database_is_idempotent(home):
    # Имитируем базу 0.18.1: v2 без новых таблиц.
    first = SessionStore(home)
    sid = first.create_session(source="cli")
    first.add_message(sid, "user", "старое сообщение")
    for table in (
        "message_meta",
        "session_summaries",
        "session_summaries_fts",
        "session_summaries_fts_tri",
    ):
        first._conn.execute(f"DROP TABLE IF EXISTS {table}")
    first.close()

    second = SessionStore(home)
    try:
        assert second._conn.execute("PRAGMA user_version").fetchone()[0] == 2
        tables = {
            row[0]
            for row in second._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {"message_meta", "session_summaries", "session_summaries_fts"} <= tables
        assert second.get_messages(sid)[0]["content"] == "старое сообщение"
    finally:
        second.close()

    # Повторное открытие — тоже без ошибок.
    third = SessionStore(home)
    try:
        assert third._conn.execute("PRAGMA user_version").fetchone()[0] == 2
    finally:
        third.close()


def test_add_message_meta_rolls_back_with_message(store, monkeypatch):
    sid = store.create_session()

    def boom(*args, **kwargs):
        raise RuntimeError("индекс недоступен")

    monkeypatch.setattr("prokop.store.sessions.index_message", boom)
    with pytest.raises(RuntimeError):
        store.add_message(
            sid, "user", "текст", meta={"source": "cli", "channel": "cli"}
        )
    assert store.get_messages(sid) == []
    assert store.get_session_meta(sid) == []


def test_add_message_created_at_preserved(store):
    sid = store.create_session()
    store.add_message(
        sid,
        "user",
        "текст",
        created_at="2026-01-02T03:04:05",
        meta={"source": "cli", "created_at": "2026-01-02T03:04:05"},
    )
    row = store.get_messages(sid)[0]
    assert row["created_at"] == "2026-01-02T03:04:05"
    meta = store.get_session_meta(sid)[0]
    assert meta["created_at"] == "2026-01-02T03:04:05"


# --- саммари, поиск, чистка ------------------------------------------------


def test_upsert_summary_and_fts_search(store):
    store.upsert_summary(
        "s1",
        {
            "summary": "Сессия: s1 Тема: договор поставки",
            "source": "cli",
            "source_key": None,
            "topics": ["договор", "поставка"],
            "message_count": 2,
            "first_at": "2026-12-01T10:00:00",
            "last_at": "2026-12-01T10:05:00",
        },
    )
    store.upsert_summary(
        "s1",
        {"summary": "Сессия: s1 Тема: договор аренды", "source_key": None},
    )
    rows = store.list_summaries()
    assert len(rows) == 1
    assert "аренды" in rows[0]["summary"]
    import json

    assert json.loads(rows[0]["topics"]) == ["договор", "поставка"]  # поля не затёрты
    hits = search_summaries(store._conn, "аренды")
    assert len(hits) == 1
    assert hits[0]["session_id"] == "s1"
    assert search_summaries(store._conn, "поставки") == []
    assert store._conn.execute(
        "SELECT COUNT(*) FROM session_summaries_fts"
    ).fetchone()[0] == 1


def test_summary_fts_filter_by_source_key(store):
    store.upsert_summary("local-1", {"summary": "договор локальный", "source_key": None})
    store.upsert_summary(
        "max:group:-100", {"summary": "договор в группе", "source_key": "max:group:-100"}
    )
    store.upsert_summary(
        "max:group:-200", {"summary": "договор в другой", "source_key": "max:group:-200"}
    )
    assert {h["session_id"] for h in search_summaries(store._conn, "договор", source_key=ANY)} == {
        "local-1",
        "max:group:-100",
        "max:group:-200",
    }
    local = search_summaries(store._conn, "договор", source_key=None)
    assert [h["session_id"] for h in local] == ["local-1"]
    group = search_summaries(
        store._conn, "договор", source_key="max:group:-100"
    )
    assert [h["session_id"] for h in group] == ["max:group:-100"]
    assert {r["session_id"] for r in store.list_summaries(source_key=None)} == {"local-1"}
    assert {
        r["session_id"] for r in store.list_summaries(source_key="max:group:-200")
    } == {"max:group:-200"}


def test_summary_list_window_and_delete(store):
    store.upsert_summary(
        "old",
        {
            "summary": "старое",
            "first_at": "2026-12-01T10:00:00",
            "last_at": "2026-12-01T10:10:00",
        },
    )
    store.upsert_summary(
        "new",
        {
            "summary": "новое",
            "first_at": "2026-12-10T10:00:00",
            "last_at": "2026-12-10T10:10:00",
        },
    )
    assert [r["session_id"] for r in store.list_summaries(since="2026-12-05T00:00:00")] == [
        "new"
    ]
    assert [r["session_id"] for r in store.list_summaries(until="2026-12-05T00:00:00")] == [
        "old"
    ]
    assert store.delete_summary("old") is True
    assert store.get_summary("old") is None
    assert search_summaries(store._conn, "старое") == []
    assert store.delete_summary("old") is False


def test_search_journal_filters_by_source_and_enriches_meta(store, journal):
    journal.record_turn(
        "s-local",
        prompt="договор локальный",
        result=make_result([Message(role="user", content="договор локальный")]),
        source="cli",
    )
    journal.record_turn(
        "max:group:-100",
        prompt="договор в группе",
        result=make_result([Message(role="user", content="договор в группе")]),
        source="gateway",
        channel="max",
        chat_type="group",
        chat_id="-100",
        author_id="u-1",
        author_name="Иван",
    )
    all_hits = search_journal(store._conn, "договор")
    assert len(all_hits) == 2
    local_hits = search_journal(store._conn, "договор", source_key=None)
    assert [h["session_id"] for h in local_hits] == ["s-local"]
    group_hits = search_journal(store._conn, "договор", source_key="max:group:-100")
    assert len(group_hits) == 1
    hit = group_hits[0]
    assert hit["source"] == "gateway"
    assert hit["channel"] == "max"
    assert hit["chat_id"] == "-100"
    assert hit["author_id"] == "u-1"
    assert hit["author_name"] == "Иван"
    # Существующий поиск по сессиям не сломан.
    assert len(search_sessions(store._conn, "договор")) == 2


def test_prune_journal(store, journal):
    journal.record_turn(
        "old-session",
        prompt="старое",
        result=make_result([Message(role="user", content="старое")]),
        source="cli",
    )
    journal.record_turn(
        "new-session",
        prompt="свежее",
        result=make_result([Message(role="user", content="свежее")]),
        source="cli",
    )
    store._conn.execute(
        "UPDATE message_meta SET created_at = '2026-01-01T00:00:00' WHERE session_id = 'old-session'"
    )
    store._conn.execute(
        "UPDATE messages SET created_at = '2026-01-01T00:00:00' WHERE session_id = 'old-session'"
    )
    store.upsert_summary(
        "old-session",
        {"summary": "старое", "last_at": "2026-01-01T00:00:00", "first_at": "2026-01-01T00:00:00"},
    )
    store.upsert_summary(
        "new-session",
        {"summary": "свежее", "last_at": "2026-12-17T00:00:00", "first_at": "2026-12-17T00:00:00"},
    )
    result = store.prune_journal("2026-12-01T00:00:00")
    assert result == {"messages": 1, "summaries": 1}
    assert store.get_messages("old-session") == []
    assert store.get_session_meta("old-session") == []
    assert store.get_summary("old-session") is None
    assert len(store.get_messages("new-session")) == 1
    # FTS перестроен: старого текста нет, свежий находится.
    assert search_summaries(store._conn, "старое") == []
    assert len(search_summaries(store._conn, "свежее")) == 1
    assert all(
        "старое" not in (r["content"] or "")
        for r in store._conn.execute("SELECT content FROM messages")
    )
    assert store._conn.execute(
        "SELECT COUNT(*) FROM messages_fts"
    ).fetchone()[0] == 1


def test_delete_journal_source_and_all(store, journal):
    def write(session_id, text, **meta):
        journal.record_turn(
            session_id,
            prompt=text,
            result=make_result([Message(role="user", content=text)]),
            source="gateway" if meta else "cli",
            **meta,
        )

    write("max:group:-100", "группа договор", channel="max", chat_type="group", chat_id="-100")
    write("max:group:-200", "другая договор", channel="max", chat_type="group", chat_id="-200")
    write("local", "локальный договор")
    store.upsert_summary(
        "max:group:-100",
        {"summary": "группа", "source_key": "max:group:-100"},
    )
    store.upsert_summary(
        "max:group:-200",
        {"summary": "другая", "source_key": "max:group:-200"},
    )

    removed = store.delete_journal_source("max:group:-100")
    assert removed["messages"] == 1
    assert removed["summaries"] == 1
    assert store.get_messages("max:group:-100") == []
    assert store.get_summary("max:group:-100") is None
    assert len(store.get_messages("max:group:-200")) == 1
    assert store.get_summary("max:group:-200") is not None

    # forget --all без purge: messages остаются, новые таблицы очищены.
    cleared = store.delete_all_journal(purge=False)
    assert cleared["summaries"] == 1
    assert cleared["messages"] == 0
    assert store.get_session_meta("local") == []
    assert len(store.get_messages("local")) == 1
    assert store.list_summaries() == []

    # повторно пишем и делаем purge: журнальные messages с мета удаляются.
    write("max:group:-200", "ещё раз", channel="max", chat_type="group", chat_id="-200")
    purged = store.delete_all_journal(purge=True)
    # после очистки меты без purge старые сообщения уже не опознаются как журнал
    assert purged["messages"] == 1
    remaining = store.get_messages("max:group:-200")
    assert [r["content"] for r in remaining] == ["другая договор"]
    assert store._conn.execute("SELECT COUNT(*) FROM message_meta").fetchone()[0] == 0


def test_trim_and_delete_handles_like_source_errors(store):
    with pytest.raises(ValueError):
        store.delete_journal_source("без-двоеточий")
    assert store.delete_journal_source("max:group:-999")["messages"] == 0
