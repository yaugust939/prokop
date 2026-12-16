"""Тесты детерминированного саммари сессии (T05, 0.19.0).

Проверяется: ``summarize`` дважды даёт одинаковую строку, все разделы в
фиксированном порядке, участники/инструменты/файлы/ссылки, открытые вопросы
и факты ``memory_save``, бюджет ``max_chars``, редакция секретов,
``update_session_summary`` пишет в ``session_summaries`` и FTS.
"""

from __future__ import annotations

import json

import pytest

from prokop.memory.session_summary import (
    SessionSummaryData,
    summarize,
    update_session_summary,
)
from prokop.memory.settings import SessionsConfig
from prokop.store.search import search_summaries
from prokop.store.sessions import SessionStore

T1 = "2026-12-01T10:00:00+00:00"
T2 = "2026-12-01T10:05:00+00:00"


@pytest.fixture()
def store(home):
    s = SessionStore(home)
    yield s
    s.close()


def make_session(session_id="s1", **extra):
    return {"id": session_id, "source": "cli", **extra}


def msg(role, content, *, created_at=T1, tool_calls=None, tool_name=None, mid=None):
    return {
        "id": mid,
        "role": role,
        "content": content,
        "tool_calls": json.dumps(tool_calls, ensure_ascii=False) if tool_calls else None,
        "tool_name": tool_name,
        "created_at": created_at,
    }


def meta_row(
    *,
    message_id=None,
    source="cli",
    channel="cli",
    chat_type=None,
    chat_id=None,
    author_id=None,
    author_name=None,
    created_at=T1,
):
    return {
        "message_id": message_id,
        "source": source,
        "channel": channel,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "thread_id": None,
        "author_id": author_id,
        "author_name": author_name,
        "created_at": created_at,
    }


def base_messages():
    calls = [
        {
            "id": "c1",
            "name": "run_command",
            "arguments": '{"command": "cat src/prokop/app.py"}',
        },
        {
            "id": "c2",
            "name": "memory_save",
            "arguments": json.dumps({"key": "договор", "value": "№ 42 от 1 декабря"}),
        },
    ]
    return [
        msg("user", "Проверь договор и открой https://example.com/doc", created_at=T1),
        msg("assistant", "Запускаю проверку", created_at=T1, tool_calls=calls),
        msg(
            "tool",
            '{"error": "timeout"}',
            created_at=T2,
            tool_name="run_command",
        ),
        msg(
            "assistant",
            "Готово, файл src/prokop/app.py проверен; см. https://example.com/doc",
            created_at=T2,
        ),
        msg("user", "Что ещё осталось? TODO: доделать отчёт", created_at=T2),
    ]


def base_meta():
    return [
        meta_row(message_id=1, author_id="u1", author_name="Иван", created_at=T1),
        meta_row(message_id=2, author_id=None, author_name=None, created_at=T1),
        meta_row(message_id=3, author_id=None, author_name=None, created_at=T2),
        meta_row(message_id=4, author_id=None, author_name=None, created_at=T2),
        meta_row(message_id=5, author_id="u2", author_name="Пётр", created_at=T2),
    ]


# --- детерминизм и разделы --------------------------------------------------


def test_summarize_is_deterministic():
    messages = base_messages()
    meta = base_meta()
    first = summarize(make_session(), messages, meta)
    second = summarize(make_session(), messages, meta)
    assert isinstance(first, SessionSummaryData)
    assert first.summary == second.summary
    assert first.to_columns() == second.to_columns()
    assert first.summary == summarize(make_session(), list(messages), list(meta)).summary


def test_summary_has_all_sections_in_order():
    text = summarize(make_session(), base_messages(), base_meta()).summary
    prefixes = [
        "Сессия: s1",
        "Источник: cli",
        "Период: 2026-12-01T10:00:00+00:00 .. 2026-12-01T10:05:00+00:00; сообщений: 5",
        "Тема: ",
        "Участники: ",
        "Что сделано: ",
        "Открытые вопросы: ",
        "Факты: ",
    ]
    positions = [text.index(prefix) for prefix in prefixes]
    assert positions == sorted(positions)


def test_topics_participants_and_done():
    data = summarize(make_session(), base_messages(), base_meta())
    assert data.topics
    assert "Проверь договор" in data.topics[0]
    assert "договор" in data.summary
    assert data.participants
    by_user = {p["user_id"]: p for p in data.participants}
    assert by_user["u1"]["name"] == "Иван"
    assert by_user["u1"]["message_count"] == 1
    assert by_user["u2"]["message_count"] == 1
    assert "Иван (u1; сообщений 1)" in data.summary
    assert "Пётр (u2; сообщений 1)" in data.summary
    assert data.tools["run_command"] == 2
    assert data.tools["memory_save"] == 1
    assert "run_command×2" in data.summary
    assert "src/prokop/app.py" in data.files
    assert data.files.count("src/prokop/app.py") == 1
    assert "https://example.com/doc" in data.links
    assert data.links.count("https://example.com/doc") == 1
    assert "memory_save" in data.summary


def test_open_questions_markers_and_tool_errors():
    data = summarize(make_session(), base_messages(), base_meta())
    text = data.summary
    assert "Что ещё осталось? TODO: доделать отчёт" in text
    assert "ошибки инструментов: 1" in text
    assert "TODO" in text


def test_question_with_answer_is_not_open():
    messages = [
        msg("user", "Почему падает тест?", created_at=T1),
        msg("assistant", "Потому что нет фикстуры.", created_at=T2),
    ]
    meta = [
        meta_row(message_id=1, author_id="u1", author_name="Иван"),
        meta_row(message_id=2, author_id=None, author_name=None, created_at=T2),
    ]
    data = summarize(make_session(), messages, meta)
    assert data.open_questions == []
    assert "Открытые вопросы: нет" in data.summary


def test_facts_from_memory_save_tool_calls():
    data = summarize(make_session(), base_messages(), base_meta())
    assert data.facts == ["договор=№ 42 от 1 декабря"]
    assert "Факты: договор=№ 42 от 1 декабря" in data.summary


def test_facts_from_memory_save_tool_summary():
    messages = [
        msg(
            "tool",
            json.dumps({"key": "город", "value": "Санкт-Петербург"}, ensure_ascii=False),
            created_at=T1,
            tool_name="memory_save",
        )
    ]
    data = summarize(make_session(), messages, [meta_row(message_id=1)])
    assert data.facts == ["город=Санкт-Петербург"]


def test_secrets_are_redacted_in_summary_and_fields():
    secret = "sk-canary-1234567890abcdef"
    messages = [
        msg("user", f"Сохрани token={secret} и почту user@example.com", created_at=T1),
        msg(
            "assistant",
            "",
            created_at=T1,
            tool_calls=[
                {
                    "id": "c1",
                    "name": "memory_save",
                    "arguments": json.dumps({"key": "ключ", "value": secret}),
                }
            ],
        ),
    ]
    data = summarize(make_session(), messages, [meta_row(message_id=1)])
    blob = data.summary + json.dumps(data.to_columns(), ensure_ascii=False)
    assert secret not in blob
    assert "user@example.com" not in blob
    assert "***" in data.summary or "[" in data.summary


def test_keywords_do_not_leak_secret_fragments():
    repro = "token=abc123 user@mail.ru +79991234567 sk-canary-1234567890abcdef"
    messages = [msg("user", repro, created_at=T1)]
    first = summarize(make_session(), messages, [])
    second = summarize(make_session(), list(messages), [])

    # Детерминизм не ломается.
    assert first.summary == second.summary
    assert first.to_columns() == second.to_columns()

    keywords_line = first.summary.split("ключевые слова:", 1)[1].splitlines()[0]
    forbidden = (
        "abc123",
        "canary",
        "1234567890abcdef",
        "mail",
        "user",
        "79991234567",
        "1234567890",
        "[EMAIL]",
        "[PHONE]",
        "[REDACTED]",
        "***",
    )
    for fragment in forbidden:
        assert fragment not in keywords_line, f"фрагмент в ключевых словах: {fragment}"
    for fragment in ("abc123", "canary", "1234567890abcdef", "user@mail.ru", "79991234567"):
        assert fragment not in first.summary

    # Секреты в саммари замаскированы, маркеры редакции не дублируются.
    assert "token=***" in first.summary
    assert "[EMAIL]" in first.summary
    assert "[PHONE]" in first.summary
    assert "[REDACTED]" in first.summary

    # Обычный текст сохраняет ключевые слова.
    normal = summarize(
        make_session(),
        [msg("user", "настройка почтового сервера", created_at=T1)],
        [],
    )
    normal_keywords = normal.summary.split("ключевые слова:", 1)[1].splitlines()[0]
    assert "настройк" in normal_keywords
    assert "сервер" in normal_keywords


def test_gateway_source_and_title():
    messages = [msg("user", "привет в группе", created_at=T1)]
    meta = [
        meta_row(
            message_id=1,
            source="gateway",
            channel="max",
            chat_type="group",
            chat_id="-100",
            author_id="u1",
            author_name="Иван",
        )
    ]
    data = summarize(
        {"id": "max:group:-100", "source": "gateway", "title": "Рабочая группа"},
        messages,
        meta,
    )
    assert data.source_key == "max:group:-100"
    assert data.platform == "max"
    assert "Источник: max/group/-100 Рабочая группа" in data.summary


def test_budget_truncates_by_lines():
    data = summarize(make_session(), base_messages(), base_meta(), max_chars=220)
    assert len(data.summary) <= 220
    assert data.summary.endswith("…")
    assert data.summary.startswith("Сессия: s1")
    data_small = summarize(make_session(), base_messages(), base_meta(), max_chars=0)
    assert data_small.summary == ""


# --- update_session_summary ------------------------------------------------


def test_update_session_summary_writes_table_and_fts(store):
    store.ensure_session("s1", source="cli")
    store.add_message(
        "s1", "user", "Расскажи про договор", created_at=T1,
        meta={"source": "cli", "channel": "cli", "author_id": "u1", "author_name": "Иван"},
    )
    store.add_message(
        "s1", "assistant", "Договор проверен", created_at=T2,
        meta={"source": "cli", "channel": "cli", "created_at": T2},
    )
    data = update_session_summary(store, "s1")
    assert data is not None
    row = store.get_summary("s1")
    assert row is not None
    assert row["message_count"] == 2
    assert row["first_at"] == T1
    assert row["last_at"] == T2
    assert json.loads(row["topics"])
    assert "договор" in row["summary"]
    found = search_summaries(store.connection(), "договор", limit=5)
    assert any(item["session_id"] == "s1" for item in found)


def test_update_session_summary_skips_when_summaries_disabled(store):
    store.ensure_session("s1", source="cli")
    store.add_message("s1", "user", "привет", created_at=T1, meta={"source": "cli"})
    result = update_session_summary(
        store, "s1", sessions_config=SessionsConfig(summaries=False)
    )
    assert result is None
    assert store.get_summary("s1") is None


def test_update_session_summary_returns_none_for_missing_session(store):
    assert update_session_summary(store, "missing") is None
