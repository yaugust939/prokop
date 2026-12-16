"""CLI памяти источников: ``memory sources list|show|note`` (T10, 0.19.0)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_USAGE, main
from prokop.config import Config
from prokop.memory.sources import SourceMemory, SourceStore


def make_ctx(tmp_path: Path, **overrides: Any) -> Context:
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: Config(),
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def seed_sources(home: Path) -> None:
    memory = SourceMemory(SourceStore.for_home(home))
    try:
        memory.observe_event(
            {
                "source": {"platform": "max", "chat_type": "group", "chat_id": "-100"},
                "author": {"user_id": "42", "name": "Иван", "username": "ivan"},
                "timestamp": "2026-12-10T10:00:00",
            }
        )
        memory.apply_chat_info(
            {
                "platform": "max",
                "chat_type": "group",
                "chat_id": "-100",
                "title": "Группа Ремонт",
                "member_count": 5,
            }
        )
        memory.record_system_event(
            "bot_added",
            platform="max",
            chat_type="group",
            chat_id="-100",
            detail="бот добавлен",
            at="2026-12-10T09:00:00",
        )
        memory.set_note("max:group:-100", "правило", "отвечать кратко")
        memory.observe_event(
            {
                "source": {
                    "platform": "telegram",
                    "chat_type": "channel",
                    "chat_id": "-100500",
                },
                "author": {"user_id": "7", "name": "Анна"},
                "timestamp": "2026-12-11T12:00:00",
            }
        )
    finally:
        memory.store.close()


def test_memory_sources_list_json_and_text(tmp_path):
    home = tmp_path / "home"
    seed_sources(home)
    ctx = make_ctx(tmp_path)
    assert main(["memory", "sources", "list", "--json"], context=ctx) == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    assert payload["count"] == 2
    keys = {item["source_key"] for item in payload["sources"]}
    assert keys == {"max:group:-100", "telegram:channel:-100500"}
    group = next(item for item in payload["sources"] if item["source_key"] == "max:group:-100")
    assert group["title"] == "Группа Ремонт"
    assert group["participants_count"] == 1

    ctx_text = make_ctx(tmp_path)
    assert main(["memory", "sources", "list"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "max:group:-100" in text
    assert "Группа Ремонт" in text

    ctx_platform = make_ctx(tmp_path)
    assert (
        main(["memory", "sources", "list", "--platform", "telegram", "--json"], context=ctx_platform)
        == EXIT_OK
    )
    filtered = json.loads(out(ctx_platform))
    assert filtered["count"] == 1
    assert filtered["sources"][0]["source_key"] == "telegram:channel:-100500"


def test_memory_sources_list_empty_does_not_create_db(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["memory", "sources", "list", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload == {"sources": [], "count": 0}
    assert not (tmp_path / "home" / "sources.db").exists()


def test_memory_sources_show_by_key_and_chat_id(tmp_path):
    home = tmp_path / "home"
    seed_sources(home)
    ctx = make_ctx(tmp_path)
    assert (
        main(["memory", "sources", "show", "max:group:-100", "--json"], context=ctx)
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["found"] is True
    assert payload["source_key"] == "max:group:-100"
    assert payload["source"]["title"] == "Группа Ремонт"
    assert "Источник:" in payload["card"]
    assert payload["card"]
    assert payload["participants"] and payload["participants"][0]["user_id"] == "42"
    assert payload["notes"] and payload["notes"][0]["key"] == "правило"
    assert payload["events"] and payload["events"][0]["event"] == "bot_added"
    assert payload["counts"] == {
        "participants": 1,
        "notes": 1,
        "events": 1,
    }

    ctx_chat = make_ctx(tmp_path)
    assert (
        main(
            [
                "memory",
                "sources",
                "show",
                "-100",
                "--platform",
                "max",
                "--json",
            ],
            context=ctx_chat,
        )
        == EXIT_OK
    ), err(ctx_chat)
    assert json.loads(out(ctx_chat))["source_key"] == "max:group:-100"

    ctx_text = make_ctx(tmp_path)
    assert main(["memory", "sources", "show", "max:group:-100"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "Источник:" in text
    assert "Участники" in text
    assert "Иван" in text
    assert "правило: отвечать кратко" in text
    assert "bot_added" in text

    ctx_missing = make_ctx(tmp_path)
    assert (
        main(["memory", "sources", "show", "max:group:-999", "--json"], context=ctx_missing)
        == EXIT_OK
    )
    missing = json.loads(out(ctx_missing))
    assert missing["found"] is False
    assert missing["source"] is None


def test_memory_sources_show_empty_profile_keeps_no_db(tmp_path):
    ctx = make_ctx(tmp_path)
    assert (
        main(["memory", "sources", "show", "-100", "--platform", "max"], context=ctx)
        == EXIT_OK
    )
    assert "не найден" in out(ctx).lower()
    assert not (tmp_path / "home" / "sources.db").exists()


def test_memory_sources_note_redacts_and_resolves_chat_id(tmp_path):
    home = tmp_path / "home"
    seed_sources(home)

    ctx = make_ctx(tmp_path)
    assert (
        main(
            [
                "--json",
                "memory",
                "sources",
                "note",
                "max:group:-100",
                "секрет",
                "token=abc123 user@mail.ru",
            ],
            context=ctx,
        )
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["ok"] is True
    assert payload["source_key"] == "max:group:-100"
    assert payload["note"]["key"] == "секрет"
    assert "abc123" not in payload["note"]["value"]
    assert "user@mail.ru" not in payload["note"]["value"]

    # Заметка по chat_id с --platform.
    ctx_chat = make_ctx(tmp_path)
    assert (
        main(
            [
                "--json",
                "memory",
                "sources",
                "note",
                "-100",
                "тема",
                "ремонт",
                "--platform",
                "max",
            ],
            context=ctx_chat,
        )
        == EXIT_OK
    ), err(ctx_chat)
    saved = json.loads(out(ctx_chat))
    assert saved["ok"] is True
    assert saved["source_key"] == "max:group:-100"
    assert saved["note"]["key"] == "тема"
    assert saved["note"]["value"] == "ремонт"

    ctx_show = make_ctx(tmp_path)
    assert (
        main(["memory", "sources", "show", "max:group:-100", "--json"], context=ctx_show)
        == EXIT_OK
    )
    notes = {note["key"]: note["value"] for note in json.loads(out(ctx_show))["notes"]}
    assert notes["тема"] == "ремонт"
    assert notes["секрет"] and "abc123" not in notes["секрет"]
    assert "user@mail.ru" not in notes["секрет"]


def test_memory_sources_note_unknown_chat_id_returns_error_without_db(tmp_path):
    ctx = make_ctx(tmp_path)
    code = main(
        [
            "memory",
            "sources",
            "note",
            "-777",
            "ключ",
            "значение",
            "--platform",
            "max",
        ],
        context=ctx,
    )
    assert code == EXIT_USAGE
    assert "не найден" in err(ctx).lower()
    assert not (tmp_path / "home" / "sources.db").exists()
