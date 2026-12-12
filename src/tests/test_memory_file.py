"""Тесты файлового провайдера памяти и его подключения по конфигурации."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import re
from pathlib import Path
from typing import Any, Optional

import pytest

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.config import Config
from prokop.memory.factory import (
    BUILTIN,
    available_providers,
    build_manager,
    build_provider,
    resolve_provider_name,
)
from prokop.memory.file_provider import (
    KEY_MAX_LENGTH,
    VALUE_MAX_LENGTH,
    FileMemoryProvider,
)
from prokop.memory.manager import MemoryManager
from prokop.memory.provider import BuiltinMemoryProvider
from prokop.memory.store import JSONL_WATERMARK_KEY, SCHEMA_VERSION, MemoryStore


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def make_provider(tmp_path: Path, **kwargs: Any) -> FileMemoryProvider:
    return FileMemoryProvider(tmp_path / "profile", **kwargs)


def write_records(provider: FileMemoryProvider, records: list[dict[str, Any]]) -> None:
    """Записать записи в файл напрямую (без пошаговых уплотнений)."""
    provider.path.parent.mkdir(parents=True, exist_ok=True)
    provider.path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )



def save(provider: FileMemoryProvider, key: str, value: str) -> dict[str, Any]:
    return json.loads(
        run(provider.handle_tool_call("memory_save", {"key": key, "value": value}))
    )


# --- фабрика --------------------------------------------------------------


def test_factory_no_provider(tmp_path):
    config = Config()
    assert build_provider(config, tmp_path) is None


def test_factory_builtin(tmp_path):
    config = Config()
    config.memory.provider = BUILTIN
    assert build_provider(config, tmp_path) is None


def test_factory_file_provider(tmp_path):
    config = Config()
    config.memory.provider = "file"
    provider = build_provider(config, tmp_path)
    assert isinstance(provider, FileMemoryProvider)


def test_factory_unknown_provider_warns(tmp_path, caplog):
    config = Config()
    config.memory.provider = "нет-такого"
    with caplog.at_level("WARNING"):
        assert build_provider(config, tmp_path) is None
    assert "неизвестен" in caplog.text


def test_factory_case_insensitive(tmp_path):
    config = Config()
    config.memory.provider = "FILE"
    assert isinstance(build_provider(config, tmp_path), FileMemoryProvider)


def test_factory_options(tmp_path):
    config = Config()
    config.memory.provider = "file"
    config.memory.options = {"max_records": 7, "prefetch_limit": 2, "filename": "m.jsonl"}
    provider = build_provider(config, tmp_path)
    assert provider.max_records == 7
    assert provider.prefetch_limit == 2
    assert provider.path.name == "m.jsonl"


def test_build_manager_without_provider_uses_file(tmp_path):
    """Без `memory.provider` подключается файловая память профиля."""
    manager = build_manager(Config(), tmp_path)
    assert isinstance(manager.external, FileMemoryProvider)
    providers = manager.providers()
    assert len(providers) == 2
    assert isinstance(providers[0], BuiltinMemoryProvider)  # встроенный всегда первый


@pytest.mark.parametrize("name", ["builtin", "none", "off"])
def test_build_manager_opt_out(tmp_path, name):
    """Явный opt-out: внешний провайдер не подключается."""
    config = Config()
    config.memory.provider = name
    manager = build_manager(config, tmp_path)
    assert manager.external is None
    assert len(manager.providers()) == 1
    assert isinstance(manager.providers()[0], BuiltinMemoryProvider)


def test_build_manager_unknown_provider_warns(tmp_path, caplog):
    config = Config()
    config.memory.provider = "нет-такого"
    with caplog.at_level("WARNING"):
        manager = build_manager(config, tmp_path)
    assert manager.external is None
    assert "неизвестен" in caplog.text


def test_build_manager_default_passes_options(tmp_path):
    config = Config()
    config.memory.options = {"max_records": 3, "filename": "default.jsonl"}
    manager = build_manager(config, tmp_path)
    assert manager.external.max_records == 3
    assert manager.external.path.name == "default.jsonl"


def test_build_manager_with_file_provider(tmp_path):
    config = Config()
    config.memory.provider = "file"
    manager = build_manager(config, tmp_path)

    providers = manager.providers()
    assert len(providers) == 2
    assert isinstance(providers[0], BuiltinMemoryProvider)  # встроенный всегда первый
    assert isinstance(providers[1], FileMemoryProvider)


def test_available_providers_lists_builtin():
    names = available_providers()
    assert BUILTIN in names
    assert "file" in names


def test_resolve_provider_name():
    config = Config()
    assert resolve_provider_name(config) == "file"  # дефолт
    for alias in ("builtin", "none", "off", " OFF "):
        config.memory.provider = alias
        assert resolve_provider_name(config) == BUILTIN
    config.memory.provider = "FILE"
    assert resolve_provider_name(config) == "file"
    config.memory.provider = "нет-такого"
    assert resolve_provider_name(config) == "нет-такого"


# --- переключение и откат --------------------------------------------------


async def sync_and_shutdown(manager: Any, text: str = "запрос") -> None:
    """Синхронизировать ход и дождаться дренажа очереди записи."""
    await manager.sync_turn(text, "ответ", [])
    await manager.shutdown()


def test_file_memory_notice_is_logged_once(tmp_path, caplog):
    """Одноразовое INFO-уведомление о включении файловой памяти (маркер в профиле)."""
    with caplog.at_level("INFO", logger="prokop.memory.factory"):
        build_manager(Config(), tmp_path)
    assert "файловая память включена" in caplog.text
    assert "memory.provider: builtin" in caplog.text
    assert (tmp_path / "memory" / ".enabled-notice").exists()

    caplog.clear()
    with caplog.at_level("INFO", logger="prokop.memory.factory"):
        build_manager(Config(), tmp_path)
    assert "файловая память включена" not in caplog.text


def test_builtin_opt_out_does_not_touch_memory_file(tmp_path):
    """`builtin`/`none`/`off` не создают и не читают ни JSONL, ни индекс."""
    for alias in ("builtin", "none", "off"):
        home = tmp_path / alias
        config = Config()
        config.memory.provider = alias
        manager = build_manager(config, home)

        assert manager.external is None
        assert not (home / "memory").exists(), f"{alias}: каталог памяти создан"

        assert run(manager.prefetch("стек")) == ""
        asyncio.run(sync_and_shutdown(manager))
        assert not (home / "memory").exists(), f"{alias}: память записана в файл"
        assert not (home / "memory" / "memory.db").exists(), f"{alias}: создан индекс"


def test_switch_file_builtin_file_roundtrip(tmp_path):
    """Обратимость: дефолт → builtin → дефолт без потери фактов."""
    # 1. Дефолт: файл создан, факт переживает новый экземпляр.
    manager = build_manager(Config(), tmp_path)
    assert isinstance(manager.external, FileMemoryProvider)
    save(manager.external, "стек", "Python")
    again = build_manager(Config(), tmp_path).external
    assert isinstance(again, FileMemoryProvider)
    assert "Python" in run(again.prefetch("стек"))

    path = again.path
    assert path.exists()
    digest = hashlib.sha256(path.read_bytes()).hexdigest()

    # 2. builtin: файл не читается и не меняется.
    opt_out = Config()
    opt_out.memory.provider = "builtin"
    manager_builtin = build_manager(opt_out, tmp_path)
    assert manager_builtin.external is None
    assert run(manager_builtin.prefetch("стек")) == ""
    asyncio.run(sync_and_shutdown(manager_builtin, "ход без файловой памяти"))
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    assert [f["key"] for f in again.facts()] == ["стек"]

    # 3. Обратно на дефолт: старые факты видны.
    restored = build_manager(Config(), tmp_path).external
    assert isinstance(restored, FileMemoryProvider)
    assert "Python" in run(restored.prefetch("стек"))


# --- хранилище ------------------------------------------------------------


def test_save_and_read_fact(tmp_path):
    provider = make_provider(tmp_path)
    assert save(provider, "стек", "Python 3.11")["ok"] is True

    facts = provider.facts()
    assert [f["key"] for f in facts] == ["стек"]
    assert facts[0]["value"] == "Python 3.11"


def test_fact_survives_restart(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "значение")

    again = make_provider(tmp_path)
    assert [f["key"] for f in again.facts()] == ["ключ"]


def test_latest_fact_wins(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "первое")
    save(provider, "ключ", "второе")

    facts = provider.facts()
    assert len(facts) == 1
    assert facts[0]["value"] == "второе"


def test_sync_turn_saves_digest(tmp_path):
    provider = make_provider(tmp_path)
    provider.session_id = "s1"
    run(provider.sync_turn("вопрос про сборку", "ответ про сборку", []))

    records = provider.search("сборку")
    assert records
    assert records[0]["kind"] == "turn"
    assert "вопрос про сборку" in records[0]["value"]


def test_sync_turn_digest_is_single_line(tmp_path):
    """Многострочный ответ хода сплющивается: продолжений-«фактов» не появляется."""
    provider = make_provider(tmp_path)
    run(provider.sync_turn('вопрос: "адрес?"', 'ответ: "План:\r\n- адрес: проверить"', []))

    records = provider._read()
    assert len(records) == 1
    value = records[0]["value"]
    assert "\n" not in value and "\r" not in value
    assert "План: - адрес: проверить" in value

    text = run(provider.prefetch("адрес план"))
    assert not any(
        line.strip().startswith("- адрес: проверить") for line in text.splitlines()
    ), "дайджест дал отдельную строку, похожую на факт"


def test_prefetch_keeps_two_digests(tmp_path):
    """Два дайджеста с одинаковым префиксом не схлопываются."""
    provider = make_provider(tmp_path)
    run(provider.sync_turn("первый", "ответ первый", []))
    run(provider.sync_turn("второй", "ответ второй", []))

    text = run(provider.prefetch("ответ"))
    assert text.count("- (прошлый ход)") == 2


def test_legacy_multiline_fact_is_rendered_one_line(tmp_path):
    """Legacy-запись с `\\n` в значении: не падаем, ключ не подменён, одна строка."""
    provider = make_provider(tmp_path)
    provider.path.parent.mkdir(parents=True, exist_ok=True)
    provider.path.write_text(
        json.dumps(
            {"kind": "fact", "key": "телефон", "value": "+7 999\n- телефон: 000"},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )

    text = run(provider.prefetch("телефон"))
    assert "- телефон: +7 999 - телефон: 000" in text
    assert [fact["key"] for fact in provider.facts()] == ["телефон"]

    manager = MemoryManager()
    manager.set_external(provider)
    combined = run(manager.prefetch("телефон"))
    assert "- телефон: +7 999 - телефон: 000" in combined


def test_memory_save_normalizes_key_and_value(tmp_path):
    """Запись нормализует ключ и значение: одна запись — одна строка."""
    provider = make_provider(tmp_path)
    payload = json.loads(
        run(
            provider.handle_tool_call(
                "memory_save", {"key": "  телефон \n", "value": " +7\n999 "}
            )
        )
    )
    assert payload == {"ok": True, "key": "телефон"}

    facts = provider.facts()
    assert facts[0]["key"] == "телефон"
    assert facts[0]["value"] == "+7 999"


def test_memory_save_rejects_blank_key(tmp_path):
    provider = make_provider(tmp_path)
    payload = json.loads(
        run(provider.handle_tool_call("memory_save", {"key": " \n ", "value": "x"}))
    )
    assert "error" in payload


def test_broken_line_is_skipped(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "значение")
    with open(provider.path, "a", encoding="utf-8") as handle:
        handle.write("это не json\n\n")

    assert [f["key"] for f in provider.facts()] == ["ключ"]


def test_missing_storage_is_empty(tmp_path):
    provider = make_provider(tmp_path)
    assert provider.facts() == []
    assert run(provider.prefetch("что угодно")) == ""


def test_backup_paths(tmp_path):
    """Снимок профиля включает и JSONL, и индекс: без .db память неполная."""
    provider = make_provider(tmp_path)
    paths = provider.backup_paths()
    assert str(provider.path) in paths
    assert str(provider.index_path) in paths
    assert paths[-1].endswith("memory.db")


def test_index_file_created_after_save(tmp_path):
    """Индекс появляется рядом с файлом памяти и отдаёт актуальную запись."""
    from prokop.memory.store import MemoryStore

    provider = make_provider(tmp_path)
    save(provider, "город", "Москва")

    assert provider.index_path.exists()
    with MemoryStore(provider.index_path) as store:
        assert store.counts()["records"] == 1
        assert store.schema_version() == SCHEMA_VERSION


def test_prefetch_uses_index_without_reading_jsonl(tmp_path, monkeypatch):
    """При актуальном индексе JSONL не читается: prefetch идёт из memory.db."""
    provider = make_provider(tmp_path)
    save(provider, "город", "Москва")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("JSONL прочитан, хотя индекс актуален")

    monkeypatch.setattr(provider, "_read", boom)
    assert "Москва" in run(provider.prefetch("какой город"))
    assert [fact["key"] for fact in provider.facts()] == ["город"]


def test_index_resyncs_after_external_rewrite(tmp_path):
    """Внешняя перезапись файла (уплотнение, forget) подхватывается индексом."""
    provider = make_provider(tmp_path)
    save(provider, "старый", "значение")
    save(provider, "город", "Москва")

    write_records(provider, [{"kind": "fact", "key": "город", "value": "Тверь"}])

    assert [fact["value"] for fact in provider.facts()] == ["Тверь"]
    assert "Тверь" in run(provider.prefetch("город"))
    assert "значение" not in run(provider.prefetch("старый"))


def test_legacy_mode_keeps_file_only_behaviour(tmp_path):
    """`retrieval="legacy"` — прежний путь: индекс не создаётся."""
    provider = make_provider(tmp_path, retrieval="legacy")
    save(provider, "стек", "Python и httpx")

    assert not provider.index_path.exists()
    assert "Python и httpx" in run(provider.prefetch("какой стек"))
    assert provider.search("httpx")[0]["key"] == "стек"
    assert [fact["key"] for fact in provider.facts()] == ["стек"]


def test_broken_index_falls_back_to_file(tmp_path):
    """Испорченный memory.db не роняет память: WARNING и чтение по файлу."""
    provider = make_provider(tmp_path)
    save(provider, "город", "Москва")

    provider.index_path.write_bytes(b"not a sqlite database")
    assert "Москва" in run(provider.prefetch("город"))
    assert provider.search("Москва")[0]["value"] == "Москва"
    assert provider.facts()[0]["key"] == "город"


def test_factory_index_options(tmp_path):
    """Опции индекса и режима доходят до провайдера; `index: false` — legacy."""
    from prokop.paths import resolve_memory_index_path

    config = Config()
    config.memory.provider = "file"

    provider = build_provider(config, tmp_path)
    assert provider.retrieval == "index"
    assert provider.index_path == resolve_memory_index_path(tmp_path)

    config.memory.options = {"retrieval": "legacy"}
    assert build_provider(config, tmp_path).retrieval == "legacy"

    config.memory.options = {"index": False}
    assert build_provider(config, tmp_path).retrieval == "legacy"

    config.memory.options = {"budget_chars": 500, "digest_ttl_days": 7, "min_score": 0.5}
    provider = build_provider(config, tmp_path)
    assert provider.budget_chars == 500
    assert provider.digest_ttl_days == 7
    assert provider.min_score == 0.5



def test_is_available_and_system_prompt(tmp_path):
    provider = make_provider(tmp_path)
    assert provider.is_available() is True
    assert "память" in provider.system_prompt_block().lower()


def test_init_sets_session(tmp_path):
    provider = make_provider(tmp_path)
    provider.init(session_id="session-1")
    assert provider.session_id == "session-1"


# --- релевантность --------------------------------------------------------


def test_prefetch_matches_query(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "стек", "Python и httpx")
    save(provider, "город", "Москва")

    text = run(provider.prefetch("какой стек используется"))
    assert "Python и httpx" in text
    assert "Москва" not in text


def test_prefetch_without_match_is_empty(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "стек", "Python")
    assert run(provider.prefetch("погода на завтра")) == ""


def test_prefetch_cyrillic(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "проект", "ядро агента")
    assert "ядро агента" in run(provider.prefetch("расскажи про проект"))


def test_prefetch_limit(tmp_path):
    provider = make_provider(tmp_path, prefetch_limit=2)
    for index in range(5):
        save(provider, f"ключ{index}", "общее слово")
    assert len(provider.search("общее слово")) == 2


def test_prefetch_empty_query_returns_latest_facts(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "первый", "a")
    save(provider, "второй", "b")

    records = provider.search("")
    assert len(records) == 2


def test_search_dedups_facts_by_key(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "старое значение")
    save(provider, "ключ", "новое значение")

    records = provider.search("значение")
    assert len(records) == 1
    assert records[0]["value"] == "новое значение"


# --- инструменты ----------------------------------------------------------


def test_tool_schemas_cover_three_tools(tmp_path):
    names = {
        schema["function"]["name"] for schema in make_provider(tmp_path).get_tool_schemas()
    }
    assert names == {"memory_save", "memory_search", "memory_forget"}


def test_tool_save_rejects_empty_value(tmp_path):
    provider = make_provider(tmp_path)
    payload = json.loads(
        run(provider.handle_tool_call("memory_save", {"key": "ключ", "value": "  \n "}))
    )
    assert "error" in payload
    assert "пустое значение" in payload["error"]


def test_save_limits(tmp_path):
    provider = make_provider(tmp_path)

    long_key = "к" * (KEY_MAX_LENGTH + 1)
    payload = json.loads(
        run(provider.handle_tool_call("memory_save", {"key": long_key, "value": "v"}))
    )
    assert "error" in payload
    assert "ключ длиннее" in payload["error"]

    long_value = "v" * (VALUE_MAX_LENGTH + 1)
    payload = json.loads(
        run(provider.handle_tool_call("memory_save", {"key": "ключ", "value": long_value}))
    )
    assert "error" in payload
    assert "значение длиннее" in payload["error"]


def test_forget_uses_normalized_key(tmp_path):
    """`forget("адрес")` удаляет факт `Адрес` (сравнение нормализованных ключей)."""
    provider = make_provider(tmp_path)
    save(provider, "Адрес", "Москва")

    assert provider.forget("адрес") is True
    assert provider.facts() == []


def test_tool_save_requires_key(tmp_path):
    provider = make_provider(tmp_path)
    payload = json.loads(run(provider.handle_tool_call("memory_save", {"value": "x"})))
    assert "error" in payload


def test_tool_search(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "значение")
    payload = json.loads(
        run(provider.handle_tool_call("memory_search", {"query": "значение"}))
    )
    assert payload["count"] == 1
    assert payload["records"][0]["key"] == "ключ"


def test_tool_forget(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "ключ", "значение")

    first = json.loads(run(provider.handle_tool_call("memory_forget", {"key": "ключ"})))
    assert first["ok"] is True
    second = json.loads(run(provider.handle_tool_call("memory_forget", {"key": "ключ"})))
    assert second["ok"] is False


def test_tool_forget_requires_key(tmp_path):
    provider = make_provider(tmp_path)
    payload = json.loads(run(provider.handle_tool_call("memory_forget", {})))
    assert "error" in payload


def test_unknown_tool_returns_error(tmp_path):
    provider = make_provider(tmp_path)
    payload = json.loads(run(provider.handle_tool_call("нет-такого", {})))
    assert "error" in payload


# --- пределы --------------------------------------------------------------


def test_max_records_compaction(tmp_path):
    provider = make_provider(tmp_path, max_records=5)
    for index in range(12):
        save(provider, f"ключ{index}", f"значение{index}")

    lines = [
        line for line in provider.path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(lines) <= 5
    # Остались самые свежие записи.
    keys = {fact["key"] for fact in provider.facts()}
    assert "ключ11" in keys
    assert "ключ0" not in keys


def test_compaction_keeps_facts_over_digests(tmp_path):
    """2000 дайджестов + 5 фактов: факты целы, дайджесты усечены до лимита."""
    provider = make_provider(tmp_path, max_records=2000)
    records = [{"kind": "turn", "value": f"ход {index}"} for index in range(2000)]
    records += [{"kind": "fact", "key": f"факт{index}", "value": f"v{index}"} for index in range(5)]
    write_records(provider, records)

    provider._compact_if_needed()
    stored = provider._read()

    assert len(stored) == 2000
    facts = {record["key"] for record in stored if record.get("kind") == "fact"}
    assert facts == {f"факт{index}" for index in range(5)}
    assert len([record for record in stored if record.get("kind") == "turn"]) == 1995


def test_compaction_keeps_newest_facts_and_drops_all_digests(tmp_path):
    """2000 фактов + 500 дайджестов: остаются 2000 фактов, дайджестов 0."""
    provider = make_provider(tmp_path, max_records=2000)
    records = [{"kind": "fact", "key": f"ф{index}", "value": "v"} for index in range(2000)]
    records += [{"kind": "turn", "value": f"ход {index}"} for index in range(500)]
    write_records(provider, records)

    provider._compact_if_needed()
    stored = provider._read()

    assert len(stored) == 2000
    assert [record.get("kind") for record in stored] == ["fact"] * 2000
    assert {record["key"] for record in stored} == {f"ф{index}" for index in range(2000)}


def test_compaction_keeps_newest_facts_by_time_not_file_order(tmp_path):
    """Лимит меньше числа фактов: выживают свежие по времени, а не последние в файле."""
    provider = make_provider(tmp_path, max_records=2)
    write_records(
        provider,
        [
            {"kind": "fact", "key": "f3", "value": "v3", "at": "2026-01-03T00:00:00"},
            {"kind": "fact", "key": "f1", "value": "v1", "at": "2026-01-01T00:00:00"},
            {"kind": "fact", "key": "f4", "value": "v4", "at": "2026-01-04T00:00:00"},
            {"kind": "fact", "key": "f2", "value": "v2", "at": "2026-01-02T00:00:00"},
        ],
    )

    provider._compact_if_needed()
    stored = provider._read()

    assert [record["key"] for record in stored] == ["f3", "f4"]  # две свежие, порядок файла


def test_compaction_treats_legacy_record_without_kind_as_fact(tmp_path):
    """Legacy-запись без `kind` считается фактом и не вытесняется как дайджест."""
    provider = make_provider(tmp_path, max_records=2)
    write_records(
        provider,
        [
            {"kind": "turn", "value": "старый ход"},
            {"key": "legacy", "value": "без kind"},
            {"kind": "turn", "value": "новый ход"},
        ],
    )

    provider._compact_if_needed()
    stored = provider._read()

    assert len(stored) == 2
    assert any(record.get("key") == "legacy" for record in stored)
    assert "старый ход" not in [record.get("value") for record in stored]


def test_compaction_keeps_single_backup(tmp_path):
    """Первая перезапись файла сохраняет предыдущую версию как ``*.bak``."""
    provider = make_provider(tmp_path, max_records=3)
    for index in range(6):
        save(provider, f"к{index}", "v")

    backup = provider.path.with_name(provider.path.name + ".bak")
    assert backup.exists()
    assert "к0" in backup.read_text(encoding="utf-8")
    digest = hashlib.sha256(backup.read_bytes()).hexdigest()

    # Последующие перезаписи резервную копию не затирают.
    provider.forget("к1")
    assert hashlib.sha256(backup.read_bytes()).hexdigest() == digest


def test_compaction_keeps_file_valid(tmp_path):
    provider = make_provider(tmp_path, max_records=3)
    for index in range(8):
        save(provider, f"к{index}", "v")
    for line in provider.path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            assert isinstance(json.loads(line), dict)


def test_forget_keeps_other_records(tmp_path):
    provider = make_provider(tmp_path)
    save(provider, "a", "1")
    save(provider, "b", "2")
    provider.forget("a")
    assert [f["key"] for f in provider.facts()] == ["b"]


def test_forget_report_uses_custom_filename(tmp_path):
    """Нестандартное имя файла памяти забывается, отчёт не врёт."""
    provider = make_provider(tmp_path, filename="custom.jsonl")
    save(provider, "город", "Москва")

    report = provider.forget_report("город")

    assert report.jsonl == 1, "jsonl по фактическому пути"
    assert report.index == 1, "индекс по фактическому пути"
    assert provider.facts() == []
    assert provider.path.name == "custom.jsonl"
    assert provider.path.exists() and provider.path.read_text(encoding="utf-8") == ""

    with MemoryStore(provider.index_path) as store:
        assert store.counts()["records"] == 0


def test_forget_updates_index_watermark(tmp_path):
    """После забывания watermark соответствует файлу: лишней пересборки нет."""
    provider = make_provider(tmp_path)
    save(provider, "город", "Москва")
    provider.forget("город")

    store = provider._index()
    try:
        assert store is not None
        assert store.get_meta(JSONL_WATERMARK_KEY) == provider._file_stats()
        assert store.counts()["records"] == 0
    finally:
        provider._close_store()



# --- CLI ------------------------------------------------------------------


def make_ctx(tmp_path: Path, provider: Optional[str] = None) -> Context:
    def loader(home: Path) -> Config:
        config = Config()
        config.memory.provider = provider
        return config

    return Context(
        home=tmp_path / "profile",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=loader,
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def test_cli_memory_list_empty(tmp_path):
    ctx = make_ctx(tmp_path, "file")
    assert main(["memory", "list"], context=ctx) == EXIT_OK
    assert "нет" in out(ctx).lower()


def test_cli_memory_flow(tmp_path):
    provider = FileMemoryProvider(tmp_path / "profile")
    save(provider, "стек", "Python и httpx")

    ctx = make_ctx(tmp_path, "file")
    assert main(["memory", "list"], context=ctx) == EXIT_OK
    assert "Python и httpx" in out(ctx)

    ctx2 = make_ctx(tmp_path, "file")
    assert main(["--json", "memory", "search", "httpx"], context=ctx2) == EXIT_OK
    payload = json.loads(out(ctx2))
    assert payload["count"] == 1

    ctx3 = make_ctx(tmp_path, "file")
    assert main(["memory", "forget", "стек"], context=ctx3) == EXIT_OK
    assert "удалён" in out(ctx3)


def test_cli_memory_forget_missing_key(tmp_path):
    ctx = make_ctx(tmp_path, "file")
    assert main(["memory", "forget", "нет-такого"], context=ctx) == EXIT_OK
    assert "не найден" in out(ctx)


def test_cli_memory_non_file_provider(tmp_path):
    ctx = make_ctx(tmp_path, "builtin")
    assert main(["memory", "list"], context=ctx) == EXIT_OK
    assert "не поддерживает" in out(ctx)


def test_cli_memory_default_is_file(tmp_path):
    """Без `memory.provider` CLI работает с файловым провайдером профиля."""
    provider = FileMemoryProvider(tmp_path / "profile")
    save(provider, "город", "Москва")

    ctx = make_ctx(tmp_path, None)
    assert main(["memory", "list"], context=ctx) == EXIT_OK
    assert "Москва" in out(ctx)


def test_cli_memory_requires_subcommand(tmp_path):
    from prokop.cli.main import EXIT_USAGE

    ctx = make_ctx(tmp_path, "file")
    assert main(["memory"], context=ctx) == EXIT_USAGE


def test_cli_memory_works_without_key(tmp_path):
    ctx = make_ctx(tmp_path, "file")
    assert main(["memory", "list"], context=ctx) == EXIT_OK


# --- гигиена --------------------------------------------------------------


def test_memory_sources_have_no_personal_paths():
    import prokop.memory as package

    root = Path(package.__file__).resolve().parent
    rx = re.compile(r"C:\\Users\\|C:/Users/|/home/[A-Za-z0-9._-]+/")
    offenders = []
    for file in root.rglob("*.py"):
        for num, line in enumerate(file.read_text(encoding="utf-8").splitlines(), 1):
            if rx.search(line):
                offenders.append(f"{file.relative_to(root)}:{num}")
    assert not offenders, f"личные абсолютные пути: {offenders}"
