"""Провайдер памяти и секции 3.0 (T08, 0.19.0).

Проверяется: по умолчанию ``Config()`` набор инструментов и prefetch как в
0.18.1, ``sources.db``/``state.db`` не создаются; при включённых секциях
в группе prefetch содержит карточку источника и блок прошлых сессий, но не
данные чужой группы; локальный и DM-ходы не видят групповые факты;
``source_note`` вне чата возвращает JSON-ошибку; ``source_note``/
``source_read`` в группе работают; ``memory_save`` в группе пишет ``source``;
бюджеты блоков соблюдаются; секреты маскируются; забывание чистит саммари и
scoped-записи источника.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from prokop.config import Config
from prokop.memory.factory import build_manager
from prokop.memory.file_provider import FileMemoryProvider, NOTE_VALUE_MAX_LENGTH
from prokop.memory.session_summary import update_session_summary
from prokop.memory.sources import SourceMemory, SourceStore
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_config(
    *,
    sessions: bool = True,
    sources: bool = True,
    sessions_cfg: dict[str, Any] | None = None,
    sources_cfg: dict[str, Any] | None = None,
) -> Config:
    sessions_section: dict[str, Any] = {"enabled": sessions}
    sessions_section.update(sessions_cfg or {})
    sources_section: dict[str, Any] = {"enabled": sources}
    sources_section.update(sources_cfg or {})
    return Config.from_dict(
        {
            "memory": {
                "sessions": sessions_section,
                "sources": sources_section,
            }
        }
    )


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


def observe_group(home: Path, config: Config, chat_id: str, title: str) -> None:
    memory = SourceMemory(
        SourceStore.for_home(home), config=config.memory.sources
    )
    try:
        event = SimpleNamespace(
            source=SimpleNamespace(
                platform="max", chat_type="group", chat_id=chat_id
            ),
            author=SimpleNamespace(
                user_id="42", name="Иван", username="ivan"
            ),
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


def seed_group_session(
    home: Path,
    session_id: str,
    chat_id: str,
    topic: str,
    *,
    days_ago: int = 3,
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
            "author_id": "42",
            "author_name": "Иван",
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
            meta=meta,
        )
        update_session_summary(store, session_id)
    finally:
        store.close()


# --- по умолчанию (0.18.1) -------------------------------------------------


def test_default_config_keeps_tools_and_prefetch_and_creates_no_new_files(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    provider = file_provider(Config(), home)
    assert provider.sessions_config.enabled is False
    assert provider.sources_config.enabled is False

    names = {
        schema["function"]["name"] for schema in provider.get_tool_schemas()
    }
    assert names == {"memory_save", "memory_search", "memory_forget"}

    run(provider.handle_tool_call("memory_save", {"key": "город", "value": "Москва"}))
    text = run(provider.prefetch("какой город"))
    assert text == "Из постоянной памяти:\n- город: Москва"
    assert "Источник:" not in text
    assert "Из прошлых сессий:" not in text
    assert not (home / "sources.db").exists()
    assert not (home / "state.db").exists()
    run(provider.shutdown())


# --- включённые секции: группа --------------------------------------------


def test_group_prefetch_has_source_card_and_recall_isolated(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config()
    provider = file_provider(config, home)
    assert provider.sessions_config.enabled is True
    assert provider.sources_config.enabled is True
    names = {
        schema["function"]["name"] for schema in provider.get_tool_schemas()
    }
    assert names == {
        "memory_save",
        "memory_search",
        "memory_forget",
        "source_note",
        "source_read",
    }

    observe_group(home, config, "-100", "Группа Ремонт")
    observe_group(home, config, "-200", "Группа Склад")
    seed_group_session(home, "max:group:-100:t-1", "-100", "ремонт двигателя")
    seed_group_session(home, "max:group:-200:t-1", "-200", "закупка мебели")

    # Факты: групповой A, групповой B и глобальный.
    provider.init(
        session_id="max:group:-100:t-1",
        home=str(home),
        platform="max",
        agent_context=group_context("max:group:-100", "-100"),
    )
    saved = json.loads(
        run(
            provider.handle_tool_call(
                "memory_save", {"key": "цех", "value": "групповой факт А"}
            )
        )
    )
    assert saved["ok"] is True
    assert saved["source"] == "max:group:-100"

    provider.init(
        home=str(home),
        platform="max",
        agent_context=group_context("max:group:-200", "-200"),
    )
    run(
        provider.handle_tool_call(
            "memory_save", {"key": "склад", "value": "факт группы Б"}
        )
    )
    provider.init(
        home=str(home),
        agent_context={"channel": "cli", "chat_type": "local"},
    )
    run(
        provider.handle_tool_call(
            "memory_save", {"key": "общий", "value": "глобальный факт"}
        )
    )

    # JSONL и memory_records содержат source у группового факта.
    lines = [
        json.loads(line)
        for line in provider.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    group_line = next(
        line
        for line in lines
        if line.get("key") == "цех" and line.get("kind") == "fact"
    )
    assert group_line["source"] == "max:group:-100"
    conn = sqlite3.connect(str(provider.index_path))
    try:
        row = conn.execute(
            "SELECT source FROM memory_records WHERE key = 'цех' AND kind = 'fact'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] == "max:group:-100"

    # Группа A: карточка, recall и только свои + глобальные факты.
    provider.init(
        session_id="max:group:-100:t-1",
        home=str(home),
        platform="max",
        agent_context=group_context("max:group:-100", "-100"),
    )
    text = run(provider.prefetch("что делал 3 дня назад"))
    assert "Источник:" in text
    assert "Группа Ремонт" in text
    assert "Из прошлых сессий:" in text
    assert "ремонт двигателя" in text
    assert "закупка мебели" not in text
    assert "Группа Склад" not in text

    fact_text = run(provider.prefetch("факт"))
    assert "групповой факт А" in fact_text
    assert "глобальный факт" in fact_text
    assert "факт группы Б" not in fact_text

    found = json.loads(
        run(provider.handle_tool_call("memory_search", {"query": "факт"}))
    )
    assert {record["key"] for record in found["records"]} == {"цех", "общий"}
    assert found["count"] == 2

    # CLI-ход: только глобальные факты, никаких групповых саммари/карточки.
    provider.init(
        home=str(home),
        agent_context={"channel": "cli", "chat_type": "local"},
    )
    cli_text = run(provider.prefetch("что делал 3 дня назад"))
    assert "Источник:" not in cli_text
    assert "Из прошлых сессий:" not in cli_text
    assert "ремонт двигателя" not in cli_text
    cli_facts = run(provider.prefetch("факт"))
    assert "глобальный факт" in cli_facts
    assert "групповой факт А" not in cli_facts
    assert "факт группы Б" not in cli_facts
    cli_found = json.loads(
        run(provider.handle_tool_call("memory_search", {"query": "факт"}))
    )
    assert {record["key"] for record in cli_found["records"]} == {"общий"}

    # DM-ход: групповые факты тоже не видны, карточки нет (inject_dm=false).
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
    dm_facts = run(provider.prefetch("факт"))
    assert "глобальный факт" in dm_facts
    assert "групповой факт А" not in dm_facts
    assert "факт группы Б" not in dm_facts
    assert "Источник:" not in dm_facts
    dm_found = json.loads(
        run(provider.handle_tool_call("memory_search", {"query": "факт"}))
    )
    assert {record["key"] for record in dm_found["records"]} == {"общий"}

    # Старый вызов без init(agent_context): фильтр не применяется.
    fresh = file_provider(config, home)
    unfiltered = {record["key"] for record in fresh.search("факт")}
    assert unfiltered == {"цех", "склад", "общий"}

    run(provider.shutdown())
    run(fresh.shutdown())


# --- инструменты источника -------------------------------------------------


def test_source_note_outside_chat_returns_error(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config()
    provider = file_provider(config, home)
    provider.init(agent_context={"channel": "cli", "chat_type": "local"})
    payload = json.loads(
        run(
            provider.handle_tool_call(
                "source_note", {"key": "правило", "value": "значение"}
            )
        )
    )
    assert "error" in payload
    read = json.loads(run(provider.handle_tool_call("source_read", {})))
    assert "error" in read

    # Без init(agent_context) тоже вне чата.
    fresh = file_provider(config, home)
    assert "error" in json.loads(
        run(fresh.handle_tool_call("source_note", {"key": "k", "value": "v"}))
    )
    run(provider.shutdown())
    run(fresh.shutdown())


def test_source_note_and_read_in_group_work_and_redact(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config()
    provider = file_provider(config, home)
    observe_group(home, config, "-100", "Группа Ремонт")
    provider.init(
        session_id="max:group:-100:t-1",
        home=str(home),
        platform="max",
        agent_context=group_context("max:group:-100", "-100"),
    )

    note = json.loads(
        run(
            provider.handle_tool_call(
                "source_note",
                {
                    "key": "правило",
                    "value": "token=abc123 user@mail.ru звонить +79991234567",
                },
            )
        )
    )
    assert note["ok"] is True
    assert note["source_key"] == "max:group:-100"

    too_long = json.loads(
        run(
            provider.handle_tool_call(
                "source_note",
                {"key": "длинно", "value": "я" * (NOTE_VALUE_MAX_LENGTH + 1)},
            )
        )
    )
    assert "error" in too_long

    read = json.loads(run(provider.handle_tool_call("source_read", {})))
    assert read["source_key"] == "max:group:-100"
    assert read["found"] is True
    assert "Источник:" in read["card"]
    assert len(read["card"]) <= config.memory.sources.prompt_budget_chars
    assert any(row["user_id"] == "42" for row in read["participants"])
    note_row = next(row for row in read["notes"] if row["key"] == "правило")
    raw = json.dumps(read, ensure_ascii=False)
    assert "abc123" not in raw
    assert "user@mail.ru" not in raw
    assert "79991234567" not in raw
    assert note_row["value"] != "token=abc123 user@mail.ru звонить +79991234567"

    # Карточка в prefetch тоже без секретов и в бюджете.
    prefetch = run(provider.prefetch("правило"))
    assert "abc123" not in prefetch
    assert "user@mail.ru" not in prefetch
    run(provider.shutdown())


def test_block_budgets_are_respected(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config(
        sessions_cfg={"recall_budget_chars": 120},
        sources_cfg={"prompt_budget_chars": 150},
    )
    provider = file_provider(config, home)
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
    recall = next(text for text in texts if text.startswith("Из прошлых сессий:"))
    assert len(card) <= 150
    assert len(recall) <= 120
    run(provider.shutdown())


# --- забывание -------------------------------------------------------------


def test_forget_key_removes_matching_summary_when_sessions_enabled(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config(sessions=True, sources=False)
    provider = file_provider(config, home)
    store = SessionStore(home)
    try:
        store.ensure_session("s1", source="cli", model="test")
        store.add_message(
            "s1",
            "user",
            "запомни договор с поставщиком",
            meta={
                "source": "cli",
                "channel": "cli",
                "chat_type": "local",
            },
        )
        update_session_summary(store, "s1")
        assert store.get_summary("s1") is not None
    finally:
        store.close()
    provider.init(agent_context={"channel": "cli", "chat_type": "local"})
    run(provider.handle_tool_call("memory_save", {"key": "договор", "value": "подписан"}))
    assert provider.forget("договор") is True
    store = SessionStore(home)
    try:
        summary = store.get_summary("s1")
    finally:
        store.close()
    assert summary is None or "договор" not in str(summary.get("summary") or "")
    run(provider.shutdown())


def test_forget_source_cleans_scoped_facts_and_journal(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    config = make_config()
    provider = file_provider(config, home)
    seed_group_session(home, "max:group:-100:t-1", "-100", "ремонт двигателя")
    provider.init(
        session_id="max:group:-100:t-1",
        home=str(home),
        platform="max",
        agent_context=group_context("max:group:-100", "-100"),
    )
    run(
        provider.handle_tool_call(
            "memory_save", {"key": "цех", "value": "групповой факт"}
        )
    )
    provider.init(
        agent_context={"channel": "cli", "chat_type": "local"}
    )
    run(
        provider.handle_tool_call(
            "memory_save", {"key": "общий", "value": "глобальный факт"}
        )
    )

    report = provider.forget_source("max:group:-100")
    assert report["jsonl"] == 1
    assert report["messages"] == 2
    assert report["meta"] == 2
    assert report["summaries"] == 1

    lines = [
        json.loads(line)
        for line in provider.path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(line.get("source") != "max:group:-100" for line in lines)
    assert any(line.get("key") == "общий" for line in lines)
    store = SessionStore(home)
    try:
        assert store.get_summary("max:group:-100:t-1") is None
        assert store.get_messages("max:group:-100:t-1") == []
    finally:
        store.close()
    run(provider.shutdown())
