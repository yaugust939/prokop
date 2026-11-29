"""Тесты постоянной памяти."""

from __future__ import annotations

import asyncio
import json

import pytest

from prokop.memory.file_provider import FileMemoryProvider
from prokop.memory.manager import MemoryManager
from prokop.memory.provider import BuiltinMemoryProvider, MemoryProvider
from prokop.memory.injection import (
    wrap_memory_context,
    scrub_memory_context,
    inject_into_user_message,
    MEMORY_CONTEXT_MARKER,
)


def test_wrap_and_scrub_memory_context():
    block = wrap_memory_context("факт о пользователе")
    assert MEMORY_CONTEXT_MARKER in block
    cleaned = scrub_memory_context(f"до {block} после")
    assert "факт о пользователе" not in cleaned
    assert cleaned.startswith("до")


def test_wrap_empty_returns_empty():
    assert wrap_memory_context("") == ""
    assert wrap_memory_context(None) == ""


def test_inject_into_user_message_keeps_text():
    merged = inject_into_user_message("вопрос", "контекст")
    assert merged.endswith("вопрос")
    assert MEMORY_CONTEXT_MARKER in merged


class _FailingProvider(MemoryProvider):
    name = "failing"

    async def prefetch(self, query):
        raise RuntimeError("сбой")


class _StaticProvider(MemoryProvider):
    """Провайдер с фиксированным контекстом предзагрузки."""

    def __init__(self, name: str, text: str) -> None:
        self.name = name
        self.text = text

    async def prefetch(self, query):
        return self.text


class _Recorder(MemoryProvider):
    """Провайдер, запоминающий синхронизированные ходы."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.turns = []

    async def sync_turn(self, user_message, assistant_message, messages):
        self.turns.append((user_message, assistant_message))


class _BrokenPartsProvider(MemoryProvider):
    """Провайдер, отдающий заведомо неверные части предзагрузки."""

    name = "broken-parts"

    def __init__(self, result) -> None:
        self.result = result

    def prefetch_parts(self, query=""):
        return self.result


class _AsyncPartsProvider(MemoryProvider):
    """Провайдер с асинхронным `prefetch_parts` (менеджер должен дождаться)."""

    name = "async-parts"

    async def prefetch_parts(self, query=""):
        return [{"kind": "fact", "key": "async-key", "text": "async-value"}]


class _CustomPrefetchProvider(FileMemoryProvider):
    """Подкласс файлового провайдера: пустые parts, но свой текст prefetch."""

    name = "custom-prefetch"

    def prefetch_parts(self, query=""):
        return []

    async def prefetch(self, query):
        return "Из памяти: важный текст"


def test_builtin_always_first_and_max_one_external():
    manager = MemoryManager()
    external = BuiltinMemoryProvider()
    external.name = "external"
    manager.set_external(external)
    providers = manager.providers()
    assert providers[0].name == "builtin"
    assert len(providers) == 2


def test_prefetch_failure_does_not_block_others():
    manager = MemoryManager()
    manager.set_external(_FailingProvider())
    combined = asyncio.run(manager.prefetch("запрос"))
    # Встроенный вернул пустой контекст, сбой внешнего не уронил вызов.
    assert isinstance(combined, str)


def test_prefetch_with_real_builtin_and_file_providers(tmp_path):
    """Реальный встроенный провайдер: в предзагрузку идут только части файлового.

    Контракт `BuiltinMemoryProvider.prefetch_parts` пуст: встроенная память живёт
    в процессе и в контекст хода не отдаётся, поэтому проверяется фактическое
    хранение (через `handle_tool_call`) и отсутствие его факта в `prefetch`.
    """
    manager = MemoryManager()
    file_provider = FileMemoryProvider(tmp_path / "profile")
    manager.set_external(file_provider)

    assert json.loads(
        asyncio.run(
            manager.builtin.handle_tool_call("memory_write", {"key": "город", "value": "Москва"})
        )
    )["ok"] is True
    assert json.loads(
        asyncio.run(manager.handle_tool_call("memory_save", {"key": "стек", "value": "Python"}))
    )["ok"] is True

    assert isinstance(manager.builtin, BuiltinMemoryProvider)
    assert json.loads(
        asyncio.run(manager.builtin.handle_tool_call("memory_read", {}))
    ) == {"город": "Москва"}
    assert [fact["key"] for fact in file_provider.facts()] == ["стек"]

    combined = asyncio.run(manager.prefetch("город стек"))
    assert "Python" in combined
    assert "Москва" not in combined, "prefetch встроенного пуст по контракту"


def test_writer_wins_over_structured_non_writer(tmp_path):
    """Структурный не-писатель: конфликт по ключу решает писатель.

    Тест ломается, если `_dedupe_facts` сделать тождеством (обе строки попадут
    в вывод): встроенный слот — настоящий файловый провайдер со старым значением.
    """
    process = FileMemoryProvider(tmp_path / "process")
    asyncio.run(process.handle_tool_call("memory_save", {"key": "версия", "value": "3.11"}))
    profile = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(profile.handle_tool_call("memory_save", {"key": "версия", "value": "3.13"}))

    manager = MemoryManager(builtin=process)
    manager.set_external(profile)

    combined = asyncio.run(manager.prefetch("версия"))
    assert "- версия: 3.13" in combined
    assert "3.11" not in combined


def test_prefetch_dedups_real_providers_in_favor_of_external(tmp_path):
    """Кросс-провайдерный дедуп по настоящему ключу (два файловых провайдера)."""
    process = FileMemoryProvider(tmp_path / "process")
    profile = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(process.handle_tool_call("memory_save", {"key": "стек", "value": "Python 3.11"}))
    asyncio.run(process.handle_tool_call("memory_save", {"key": "город", "value": "Москва"}))
    asyncio.run(profile.handle_tool_call("memory_save", {"key": "стек", "value": "Python 3.12"}))

    manager = MemoryManager(builtin=process)
    manager.set_external(profile)

    combined = asyncio.run(manager.prefetch("стек город"))
    assert "3.12" in combined        # значение писателя победило
    assert "3.11" not in combined
    assert "Москва" in combined      # уникальный ключ второго провайдера сохранён


def test_sync_turn_writes_only_to_external_provider():
    """Одна запись: ход пишется только во внешний провайдер."""
    builtin = _Recorder("builtin")
    external = _Recorder("file")
    manager = MemoryManager(builtin=builtin)
    manager.set_external(external)

    async def scenario():
        await manager.sync_turn("вопрос", "ответ", [])
        await manager.shutdown()

    asyncio.run(scenario())
    assert external.turns == [("вопрос", "ответ")]
    assert builtin.turns == []


def test_sync_turn_falls_back_to_builtin_without_external():
    builtin = _Recorder("builtin")
    manager = MemoryManager(builtin=builtin)

    async def scenario():
        await manager.sync_turn("вопрос", "ответ", [])
        await manager.shutdown()

    asyncio.run(scenario())
    assert builtin.turns == [("вопрос", "ответ")]


# --- один писатель (M1) ----------------------------------------------------


def test_tool_schemas_have_only_writer_tools(tmp_path):
    """При файловом писателе встроенные write/read-инструменты не показываются."""
    manager = MemoryManager()
    manager.set_external(FileMemoryProvider(tmp_path / "profile"))

    names = {schema["function"]["name"] for schema in manager.tool_schemas()}
    assert names == {"memory_save", "memory_search", "memory_forget"}
    assert "memory_write" not in names
    assert "memory_read" not in names


def test_tool_schemas_have_builtin_tools_without_external():
    names = {schema["function"]["name"] for schema in MemoryManager().tool_schemas()}
    assert names == {"memory_write", "memory_read"}


def test_memory_write_rejected_when_file_is_writer(tmp_path):
    """Вызов write-инструмента встроенного отвергается понятной ошибкой."""
    file_provider = FileMemoryProvider(tmp_path / "profile")
    manager = MemoryManager()
    manager.set_external(file_provider)

    payload = json.loads(
        asyncio.run(manager.handle_tool_call("memory_write", {"key": "к", "value": "v"}))
    )
    assert "error" in payload
    assert "memory_save" in payload["error"]
    assert file_provider.facts() == []
    assert asyncio.run(manager.builtin.handle_tool_call("memory_read", {})) == "{}"


def test_fact_saved_by_model_survives_restart(tmp_path):
    """Факт, сохранённый моделью (memory_save), виден новому экземпляру провайдера."""
    manager = MemoryManager()
    manager.set_external(FileMemoryProvider(tmp_path / "profile"))

    asyncio.run(manager.handle_tool_call("memory_save", {"key": "стек", "value": "Python"}))

    restarted = FileMemoryProvider(tmp_path / "profile")
    assert "Python" in asyncio.run(restarted.prefetch("стек"))


# --- дедуп и предзагрузка: структурный контракт ---------------------------


def test_prefetch_keeps_both_digests_with_same_prefix(tmp_path):
    """Дайджесты ходов не дедуплицируются, даже если префикс строки совпадает."""
    process = FileMemoryProvider(tmp_path / "process")
    profile = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(process.sync_turn("сборка", "собрано", []))
    asyncio.run(profile.sync_turn("тесты", "зелёные", []))

    manager = MemoryManager(builtin=process)
    manager.set_external(profile)

    combined = asyncio.run(manager.prefetch("запрос"))
    assert combined.count("- (прошлый ход)") == 2
    assert "сборка" in combined and "тесты" in combined


def test_fact_and_digest_with_same_text_do_not_conflict(tmp_path):
    """Текст факта и текст дайджеста совпадают — конфликтов и потерь нет."""
    provider = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "тема", "value": "сборка"}))
    asyncio.run(provider.sync_turn("сборка", "сборка", []))

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("сборка"))
    assert "- тема: сборка" in combined
    assert combined.count("- (прошлый ход)") == 1


def test_provider_without_structured_contract_is_supported():
    """Сторонний провайдер без `prefetch_parts`: текст не теряется (fallback)."""
    manager = MemoryManager()
    manager.set_external(_StaticProvider("legacy", "Из памяти: факт X"))

    combined = asyncio.run(manager.prefetch("факт"))
    assert "факт X" in combined


# --- устойчивость merge (невалидные части, async, дубли) -------------------


@pytest.mark.parametrize(
    "result",
    [
        ["просто текст"],
        [None],
        {"kind": "fact", "key": "x", "text": "y"},
        [{"kind": "fact", "key": "x"}],
        [{"kind": "bogus", "key": "x", "text": "y"}],
    ],
    ids=["строка", "None", "dict-вместо-списка", "без-text", "неизвестный-kind"],
)
def test_invalid_parts_do_not_break_merge(tmp_path, caplog, result):
    """Невалидная часть провайдера пропускается: память других провайдеров цела."""
    process = FileMemoryProvider(tmp_path / "process")
    asyncio.run(process.handle_tool_call("memory_save", {"key": "стек", "value": "Python"}))
    manager = MemoryManager(builtin=process)
    manager.set_external(_BrokenPartsProvider(result))

    with caplog.at_level("WARNING", logger="prokop.memory.manager"):
        combined = asyncio.run(manager.prefetch("стек"))

    assert "Python" in combined, "память файлового провайдера потеряна"
    assert "отброшена" in caplog.text or "вместо списка" in caplog.text


def test_async_prefetch_parts_is_awaited():
    """`async def prefetch_parts` не теряется: результат дожидается."""
    manager = MemoryManager()
    manager.set_external(_AsyncPartsProvider())

    combined = asyncio.run(manager.prefetch("ключ"))
    assert "async-key: async-value" in combined


def test_duplicate_key_within_provider_keeps_latest(tmp_path):
    """`адрес` и `Адрес` у одного провайдера: остаётся самая свежая запись."""
    provider = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "адрес", "value": "Москва"}))
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "Адрес", "value": "Питер"}))

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("адрес"))
    assert "Питер" in combined
    assert "Москва" not in combined
    assert len([line for line in combined.splitlines() if line.startswith("- ")]) == 1


def test_duplicate_key_within_provider_reverse_order(tmp_path):
    """Обратный порядок сохранения: побеждает последняя запись."""
    provider = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "Адрес", "value": "Питер"}))
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "адрес", "value": "Москва"}))

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("адрес"))
    assert "Москва" in combined
    assert "Питер" not in combined


class _DupPartsProvider(MemoryProvider):
    """Сторонний провайдер с двумя частями одного ключа."""

    name = "dup-parts"

    def prefetch_parts(self, query=""):
        return [
            {"kind": "fact", "key": "адрес", "text": "Москва"},
            {"kind": "fact", "key": "Адрес", "text": "Питер"},
        ]


def test_duplicate_key_within_third_party_provider_keeps_latest():
    """Внутрипровайдерный дедуп работает и для структурных сторонних частей."""
    manager = MemoryManager()
    manager.set_external(_DupPartsProvider())

    combined = asyncio.run(manager.prefetch("адрес"))
    assert "Питер" in combined
    assert "Москва" not in combined
    assert len([line for line in combined.splitlines() if line.startswith("- ")]) == 1



def test_subclass_with_custom_prefetch_keeps_text(tmp_path):
    """Подкласс файлового провайдера с пустыми parts: его `prefetch` не теряется."""
    provider = _CustomPrefetchProvider(tmp_path / "profile")
    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("что угодно"))
    assert "важный текст" in combined


def test_render_skips_empty_digest_and_fact():
    """Пустой дайджест не оставляет висячий заголовок; пустой факт не печатается."""
    from prokop.memory.provider import render_parts

    assert render_parts([{"kind": "digest", "key": None, "text": ""}]) == ""
    assert render_parts([{"kind": "digest", "key": None, "text": "  \n "}]) == ""
    assert render_parts([{"kind": "fact", "key": "x", "text": "   "}]) == ""


# --- репро третьего ревью (структурный дедуп) -----------------------------


def test_repro_keys_with_colon_are_not_collapsed(tmp_path):
    """`адрес` и `адрес: офис` — разные ключи: оба факта в предзагрузке."""
    provider = FileMemoryProvider(tmp_path / "profile")
    for key, value in (("адрес", "Москва"), ("адрес: офис", "Тверь")):
        payload = json.loads(
            asyncio.run(provider.handle_tool_call("memory_save", {"key": key, "value": value}))
        )
        assert payload["ok"] is True

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("адрес"))
    assert "- адрес: Москва" in combined
    assert "- адрес: офис: Тверь" in combined


def test_repro_multiline_value_does_not_shadow_phone(tmp_path):
    """Значение «шаг1\\n- телефон: 000» не подменяет факт телефона."""
    provider = FileMemoryProvider(tmp_path / "profile")
    asyncio.run(provider.handle_tool_call("memory_save", {"key": "телефон", "value": "+7 999"}))
    asyncio.run(
        provider.handle_tool_call("memory_save", {"key": "план", "value": "шаг1\n- телефон: 000"})
    )

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("телефон"))
    assert "+7 999" in combined
    assert "- телефон: +7 999" in combined
    assert "- телефон: 000" not in combined.splitlines()


# --- многострочный дайджест не подменяет факт (M2-репро) -------------------


@pytest.mark.parametrize("fact_first", [True, False])
def test_real_fact_survives_multiline_digest(tmp_path, fact_first):
    """Репро ревьюера: строка-продолжение дайджеста не должна съедать факт.

    Настоящий факт ``адрес = Москва: Тверская 1`` и «списочный» дайджест
    ``ответ: "План:\\n- адрес: проверить"``; проверяется оба порядка записей.
    """
    provider = FileMemoryProvider(tmp_path / "profile")
    provider.path.parent.mkdir(parents=True, exist_ok=True)
    fact = {"kind": "fact", "key": "адрес", "value": "Москва: Тверская 1"}
    digest = {"kind": "turn", "value": 'ответ: "План:\n- адрес: проверить"'}
    records = [fact, digest] if fact_first else [digest, fact]
    provider.path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )

    manager = MemoryManager()
    manager.set_external(provider)

    combined = asyncio.run(manager.prefetch("адрес план"))
    assert "Москва: Тверская 1" in combined, "настоящий факт выброшен дайджестом"


def test_builtin_memory_tools():
    provider = BuiltinMemoryProvider()
    written = asyncio.run(provider.handle_tool_call("memory_write", {"key": "k", "value": "v"}))
    assert json.loads(written)["ok"] is True
    read = asyncio.run(provider.handle_tool_call("memory_read", {}))
    assert json.loads(read)["k"] == "v"


def test_manager_routes_tool_calls():
    manager = MemoryManager()
    result = asyncio.run(manager.handle_tool_call("memory_write", {"key": "a", "value": "b"}))
    assert result is not None
    unknown = asyncio.run(manager.handle_tool_call("no_such_tool", {}))
    assert unknown is None
