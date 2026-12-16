"""CLI памяти 3.0: sessions summary/recall/prune, memory search/forget, doctor (T10)."""

from __future__ import annotations

import io
import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, EXIT_USAGE, main
from prokop.config import Config
from prokop.memory.file_provider import FileMemoryProvider
from prokop.memory.session_summary import update_session_summary
from prokop.memory.sources import SourceMemory, SourceStore
from prokop.store.search import ensure_fts, search_messages
from prokop.store.sessions import SessionStore
from prokop.timeutil import utcnow


def make_ctx(tmp_path: Path, *, config: Config | None = None, **overrides: Any) -> Context:
    cfg = config or Config()
    ctx = Context(
        home=tmp_path / "home",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda _home: cfg,
    )
    for name, value in overrides.items():
        setattr(ctx, name, value)
    return ctx


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def local_meta(*, created_at: str, source: str = "cli", channel: str = "cli") -> dict[str, Any]:
    return {
        "source": source,
        "channel": channel,
        "chat_type": "local",
        "created_at": created_at,
    }


def seed_session(
    home: Path,
    session_id: str,
    *,
    days_ago: int = 0,
    source: str = "cli",
    text: str = "обсуждали договор",
) -> None:
    stamp = (utcnow() - timedelta(days=days_ago)).isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session(session_id, source=source, model="test")
        store.add_message(
            session_id,
            "user",
            text,
            created_at=stamp,
            meta=local_meta(created_at=stamp, source=source),
        )
        store.add_message(
            session_id,
            "assistant",
            f"ответ: {text}",
            created_at=stamp,
            meta=local_meta(created_at=stamp, source=source),
        )
        update_session_summary(store, session_id)
    finally:
        store.close()


# --- sessions summary / recall / prune -------------------------------------


def test_sessions_recall_three_days_ago_finds_old_not_today(tmp_path):
    home = tmp_path / "home"
    seed_session(home, "old-session", days_ago=3, text="ремонт двигателя")
    seed_session(home, "today-session", days_ago=0, text="сегодняшняя встреча")

    ctx = make_ctx(tmp_path)
    code = main(
        ["sessions", "recall", "что", "делал", "3", "дня", "назад", "--json"],
        context=ctx,
    )
    assert code == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    ids = [hit["session_id"] for hit in payload["hits"]]
    assert "old-session" in ids
    assert "today-session" not in ids
    assert payload["count"] == len(payload["hits"]) >= 1
    assert "Из прошлых сессий:" in payload["block"]
    assert any(hit["session_id"] == "old-session" for hit in payload["hits"])

    # Текстовый режим тоже отдаёт блок.
    ctx_text = make_ctx(tmp_path)
    assert main(["sessions", "recall", "что", "делал", "3", "дня", "назад"], context=ctx_text) == EXIT_OK
    assert "Из прошлых сессий:" in out(ctx_text)
    assert "ремонт двигателя" in out(ctx_text)


def test_sessions_recall_without_db_does_not_create_it(tmp_path):
    ctx = make_ctx(tmp_path)
    assert main(["sessions", "recall", "договор", "--json"], context=ctx) == EXIT_OK
    payload = json.loads(out(ctx))
    assert payload["count"] == 0
    assert payload["hits"] == []
    assert not (tmp_path / "home" / "state.db").exists()


def test_sessions_summary_builds_and_refreshes(tmp_path):
    home = tmp_path / "home"
    stamp = utcnow().isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session("s-new", source="cli", model="test")
        store.add_message(
            "s-new",
            "user",
            "собрать отчёт по проекту",
            created_at=stamp,
            meta=local_meta(created_at=stamp),
        )
    finally:
        store.close()
    # Саммари ещё не собрано.
    ctx_check = make_ctx(tmp_path)
    store = SessionStore(home)
    try:
        assert store.get_summary("s-new") is None
    finally:
        store.close()

    ctx = make_ctx(tmp_path)
    assert main(["sessions", "summary", "s-new", "--json"], context=ctx) == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    assert payload["session_id"] == "s-new"
    assert payload["refreshed"] is True
    assert "Сессия: s-new" in payload["summary"]
    assert payload["record"]["summary"] == payload["summary"]
    assert payload["meta"] and payload["meta"][0]["source"] == "cli"

    ctx_again = make_ctx(tmp_path)
    assert main(["sessions", "summary", "s-new", "--json"], context=ctx_again) == EXIT_OK
    assert json.loads(out(ctx_again))["refreshed"] is False

    ctx_refresh = make_ctx(tmp_path)
    assert main(["sessions", "summary", "s-new", "--refresh", "--json"], context=ctx_refresh) == EXIT_OK
    assert json.loads(out(ctx_refresh))["refreshed"] is True

    ctx_text = make_ctx(tmp_path)
    assert main(["sessions", "summary", "s-new"], context=ctx_text) == EXIT_OK
    assert "Сессия: s-new" in out(ctx_text)

    ctx_missing = make_ctx(tmp_path)
    assert main(["sessions", "summary", "нет-такой"], context=ctx_missing) == EXIT_USAGE
    assert "не найдена" in err(ctx_missing)


def test_sessions_prune_days_removes_old_and_rebuilds_fts(tmp_path):
    home = tmp_path / "home"
    seed_session(home, "old-journal", days_ago=10, text="старыйуникальныйтермин")
    seed_session(home, "fresh-journal", days_ago=1, text="свежая тема")

    ctx = make_ctx(tmp_path)
    assert main(["sessions", "prune", "--days", "5", "--json"], context=ctx) == EXIT_OK, err(ctx)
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
        hits = search_messages(store.connection(), "старыйуникальныйтермин", limit=10)
        assert hits == []
        ensure_fts(store.connection())
        hits_again = search_messages(store.connection(), "свежая", limit=10)
        assert hits_again
    finally:
        store.close()

    # Без --days и retention_days=0 — ошибка использования.
    ctx_bad = make_ctx(tmp_path)
    assert main(["sessions", "prune"], context=ctx_bad) == EXIT_USAGE


# --- memory search: журнал и саммари без изменения count -------------------


def test_memory_search_sees_journal_and_summaries_without_changing_count(tmp_path):
    home = tmp_path / "home"
    provider = FileMemoryProvider(home)
    provider._append({"kind": "fact", "key": "отчёт", "value": "квартальный отчёт"})
    seed_session(home, "s-report", days_ago=0, text="квартальный отчёт по стройке")

    ctx = make_ctx(tmp_path)
    assert main(["--json", "memory", "search", "квартальный"], context=ctx) == EXIT_OK, err(ctx)
    payload = json.loads(out(ctx))
    assert payload["count"] == 1
    assert len(payload["records"]) == 1
    assert payload["journal_count"] >= 1
    assert len(payload["journal"]) == payload["journal_count"]
    assert any(hit["session_id"] == "s-report" for hit in payload["journal"])
    assert payload["summaries"]
    assert any(hit["session_id"] == "s-report" for hit in payload["summaries"])

    ctx_text = make_ctx(tmp_path)
    assert main(["memory", "search", "квартальный"], context=ctx_text) == EXIT_OK
    text = out(ctx_text)
    assert "квартальный отчёт" in text
    assert "Журнал ходов:" in text
    assert "Саммари сессий:" in text


# --- memory forget --all / --purge -----------------------------------------


def _seed_forget_profile(home: Path) -> None:
    provider = FileMemoryProvider(home)
    provider._append({"kind": "fact", "key": "город", "value": "Москва"})
    provider._append({"kind": "fact", "key": "стек", "value": "Python"})
    stamp = utcnow().isoformat()
    store = SessionStore(home)
    try:
        store.ensure_session("s1", source="gateway", model="test")
        meta = {
            "source": "gateway",
            "channel": "max",
            "chat_type": "group",
            "chat_id": "-100",
            "created_at": stamp,
        }
        store.add_message("s1", "user", "журнальное сообщение", created_at=stamp, meta=meta)
        store.add_message("s1", "assistant", "ответ журнала", created_at=stamp, meta=meta)
        store.add_message("s1", "user", "обычное сообщение без меты", created_at=stamp)
        update_session_summary(store, "s1")
    finally:
        store.close()
    memory = SourceMemory(SourceStore.for_home(home))
    try:
        memory.observe_event(
            {
                "source": {"platform": "max", "chat_type": "group", "chat_id": "-100"},
                "author": {"user_id": "1", "name": "Иван"},
            }
        )
        memory.set_note("max:group:-100", "правило", "значение")
    finally:
        memory.store.close()


def test_memory_forget_all_keeps_w2_removed_and_clears_new_tables(tmp_path):
    home = tmp_path / "home"
    _seed_forget_profile(home)

    ctx = make_ctx(tmp_path)
    assert main(["--json", "memory", "forget", "--all"], context=ctx) == EXIT_OK, err(ctx)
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

    # W2-семантика: messages.content на месте, но meta/саммари/sources очищены.
    store = SessionStore(home)
    try:
        messages = store.connection().execute(
            "SELECT content FROM messages WHERE session_id = 's1' ORDER BY position"
        ).fetchall()
        contents = [row["content"] for row in messages]
        assert "журнальное сообщение" in contents
        assert "обычное сообщение без меты" in contents
        assert store.count_session_meta("s1") == 0
        assert store.get_summary("s1") is None
    finally:
        store.close()
    source_store = SourceStore.for_home(home)
    try:
        assert source_store.count_sources() == 0
    finally:
        source_store.close()

    # Пустой профиль: нули и без создания баз.
    empty_tmp = tmp_path / "empty"
    empty_tmp.mkdir()
    ctx_empty = make_ctx(empty_tmp)
    assert main(["--json", "memory", "forget", "--all"], context=ctx_empty) == EXIT_OK
    assert json.loads(out(ctx_empty))["removed"] == {
        "jsonl": 0,
        "index": 0,
        "messages": 0,
    }
    assert not (empty_tmp / "home" / "state.db").exists()
    assert not (empty_tmp / "home" / "sources.db").exists()


def test_memory_forget_all_purge_deletes_journal_messages(tmp_path):
    home = tmp_path / "home"
    _seed_forget_profile(home)

    ctx = make_ctx(tmp_path)
    assert (
        main(["--json", "memory", "forget", "--all", "--purge"], context=ctx)
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["purge"] is True
    assert set(payload["removed"]) == {"jsonl", "index", "messages"}
    assert payload["cleaned"]["journal_messages"] == 2

    store = SessionStore(home)
    try:
        messages = store.connection().execute(
            "SELECT content FROM messages WHERE session_id = 's1' ORDER BY position"
        ).fetchall()
        contents = [row["content"] for row in messages]
        assert "журнальное сообщение" not in contents
        assert "ответ журнала" not in contents
        assert "обычное сообщение без меты" in contents
        assert store.count_session_meta("s1") == 0
        assert store.get_summary("s1") is None
    finally:
        store.close()


# --- memory forget --source ------------------------------------------------


def test_memory_forget_source_cleans_source_journal_and_scoped_facts(tmp_path):
    home = tmp_path / "home"
    provider = FileMemoryProvider(home)
    provider._append(
        {
            "kind": "fact",
            "key": "цех",
            "value": "групповой факт",
            "source": "max:group:-100",
        }
    )
    provider._append({"kind": "fact", "key": "общий", "value": "глобальный факт"})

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
        store.add_message("max:group:-100:t-1", "user", "привет", created_at=stamp, meta=meta)
        store.add_message("max:group:-100:t-1", "assistant", "ответ", created_at=stamp, meta=meta)
        update_session_summary(store, "max:group:-100:t-1")
    finally:
        store.close()
    memory = SourceMemory(SourceStore.for_home(home))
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

    # По chat_id + --platform.
    ctx = make_ctx(tmp_path)
    assert (
        main(
            [
                "--json",
                "memory",
                "forget",
                "--source",
                "-100",
                "--platform",
                "max",
            ],
            context=ctx,
        )
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["source_key"] == "max:group:-100"
    assert payload["found"] is True
    removed = payload["removed"]
    assert removed["jsonl"] == 1
    assert removed["messages"] == 2
    assert removed["meta"] == 2
    assert removed["summaries"] == 1
    assert removed["sources"] == 1
    assert removed["participants"] == 1
    assert removed["events"] == 1
    assert removed["notes"] == 1

    lines = [
        json.loads(line)
        for line in (home / "memory" / "memory.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert all(line.get("source") != "max:group:-100" for line in lines)
    assert any(line.get("key") == "общий" for line in lines)
    store = SessionStore(home)
    try:
        assert store.get_messages("max:group:-100:t-1") == []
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


def test_memory_forget_source_missing_files_gives_zeros_without_creating(tmp_path):
    ctx = make_ctx(tmp_path)
    assert (
        main(
            ["--json", "memory", "forget", "--source", "max:group:-999"],
            context=ctx,
        )
        == EXIT_OK
    ), err(ctx)
    payload = json.loads(out(ctx))
    assert payload["source_key"] == "max:group:-999"
    assert payload["removed_total"] == 0
    assert all(value == 0 for value in payload["removed"].values())
    home = tmp_path / "home"
    assert not (home / "sources.db").exists()
    assert not (home / "state.db").exists()

    ctx2 = make_ctx(tmp_path)
    assert (
        main(
            ["--json", "memory", "forget", "--source", "-999", "--platform", "max"],
            context=ctx2,
        )
        == EXIT_OK
    )
    payload2 = json.loads(out(ctx2))
    assert payload2["found"] is False
    assert payload2["removed_total"] == 0
    assert not (home / "sources.db").exists()


# --- doctor ----------------------------------------------------------------


def test_doctor_memory30_check_is_read_only_and_exit_zero(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK, err(ctx)
    text = out(ctx)
    assert "память 3.0" in text
    assert "sessions: выкл" in text
    assert "sources: выкл" in text
    assert not (home / "state.db").exists()
    assert not (home / "sources.db").exists()
    assert not (home / "memory" / "memory.db").exists()


def test_doctor_warns_about_broken_sources_db_without_creating_state(tmp_path):
    home = tmp_path / "home"
    home.mkdir(parents=True)
    (home / "sources.db").write_text("не sqlite", encoding="utf-8")
    ctx = make_ctx(tmp_path)
    assert main(["doctor"], context=ctx) == EXIT_OK, err(ctx)
    text = out(ctx)
    assert "предупреждение" in text
    assert "sources.db" in text
    assert not (home / "state.db").exists()
