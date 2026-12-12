"""Тесты гибридного отбора памяти: score, порог, дедуп, бюджет, морфология.

Ключевые инварианты: релевантная запись идёт первой, нерелевантная не проходит
порог, блок не выходит за бюджет и не рвёт строки посередине, дедупликация
держится на ключе/тексте, а русские словоформы находятся по основе. Recall
меряется **end-to-end** через индекс провайдера: кандидатов даёт
``MemoryStore.candidates`` (основы + префиксы), а не подставленные вручную
записи, иначе тест мерил бы сам себя.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from prokop.memory.file_provider import FileMemoryProvider
from prokop.memory.provider import render_parts
from prokop.memory.retrieval import (
    RetrievalConfig,
    render_block,
    select_parts,
    stems,
    tokens,
)

#: Пары «запрос → значение в другой словоформе»: 20 тем без пересечений основ.
RU_PAIRS = [
    ("договор", "условия договора согласованы"),
    ("поставка", "график поставки на неделю"),
    ("оплата", "оплату подтвердил заказчик"),
    ("проект", "проекта сроки сдвинуты"),
    ("смета", "сметой занимается инженер"),
    ("отопление", "отопления схема готова"),
    ("электрика", "электрику проверил мастер"),
    ("канализация", "канализацией займёмся весной"),
    ("фундамент", "фундамента заливка в мае"),
    ("крыша", "крышей кроют бригаду"),
    ("окна", "окнами займётся мастер"),
    ("документ", "документы подписаны"),
    ("задача", "задачи на неделю расписаны"),
    ("встреча", "встречу перенесли на пятницу"),
    ("отчёт", "отчётом доволен заказчик"),
    ("бюджет", "бюджета не хватает"),
    ("вендор", "вендора выбрали на совете"),
    ("срок", "сроки подтверждены"),
    ("инструмент", "инструменты закуплены"),
    ("память", "памяти индекс готов"),
]


def fact(key: str, value: str, at: str = "2026-12-01T10:00:00") -> dict:
    return {"kind": "fact", "key": key, "value": value, "at": at}


def turn(value: str, at: str = "2026-12-01T10:00:00") -> dict:
    return {"kind": "turn", "value": value, "at": at}


def test_tokens_are_canonical_for_cyrillic():
    """Токены: кириллица, нижний регистр, ``ё`` → ``е``, короткие отбрасываются."""
    assert tokens("Тёплый ПОЛ и дом") == {"теплый", "пол", "дом"}
    assert stems("договора") == stems("договором") == {"договор"}
    assert stems("город") != stems("городская")
    assert stems("дом") != stems("домашний")


def test_relevant_record_goes_first_and_irrelevant_dropped():
    candidates = [
        fact("погода", "сегодня ясно", at="2026-12-12T10:00:00"),
        fact("отопление", "тёплый пол смонтирован", at="2026-12-01T10:00:00"),
        turn("запрос: сделай отчёт | ответ: готово", at="2026-12-11T10:00:00"),
    ]
    parts = select_parts(candidates, "тёплый пол", RetrievalConfig())

    assert [part["key"] for part in parts] == ["отопление"]
    assert parts[0]["score"] >= 0.8, "полное пересечение основ + факт"
    assert "сегодня ясно" not in render_parts(parts)


def test_irrelevant_query_returns_empty_block():
    """Ниже порога — пусто: нерелевантная память в контекст не попадает."""
    candidates = [fact("погода", "сегодня ясно", at="2026-12-12T10:00:00")]
    parts = select_parts(candidates, "договор поставки", RetrievalConfig())
    assert parts == []
    assert render_block(parts) == ""


def test_empty_query_returns_recent_facts():
    """Пустой запрос — свежие факты, без дайджестов и без повторов ключа."""
    candidates = [
        fact("старый", "первый", at="2026-11-01T10:00:00"),
        fact("свежий", "второй", at="2026-12-01T10:00:00"),
        fact("свежий", "второй, но новее", at="2026-12-10T10:00:00"),
        turn("запрос: погода | ответ: ясно", at="2026-12-12T10:00:00"),
    ]
    parts = select_parts(candidates, "  ", RetrievalConfig(prefetch_limit=2))

    assert [part["kind"] for part in parts] == ["fact", "fact"]
    assert [part["text"] for part in parts] == ["второй, но новее", "первый"]


def test_dedup_by_key_and_by_digest_text():
    """Дубли схлопываются: факты по ключу, дайджесты по нормализованному тексту."""
    candidates = [
        fact("Проект", "старое про проект", at="2026-11-01T10:00:00"),
        fact("проект", "новое про проект", at="2026-12-01T10:00:00"),
        turn("запрос:  проект | ответ: ок", at="2026-11-15T10:00:00"),
        turn("Запрос: проект | ответ: ок", at="2026-12-02T10:00:00"),
    ]
    parts = select_parts(candidates, "проект", RetrievalConfig())

    facts = [part for part in parts if part["kind"] == "fact"]
    digests = [part for part in parts if part["kind"] == "digest"]
    assert [part["text"] for part in facts] == ["новое про проект"]
    assert [part["text"] for part in digests] == ["Запрос: проект | ответ: ок"]
    assert len(parts) == 2


def test_budget_keeps_block_under_2000_and_lines_whole():
    """500 длинных фактов: блок ≤ 2000 символов, строки не рвутся посередине."""
    values = [" ".join([f"деталь {index:03d} пола"] * 8) for index in range(500)]
    candidates = [
        fact(f"ключ-{index}", value, at="2026-12-01T10:00:00")
        for index, value in enumerate(values)
    ]
    parts = select_parts(candidates, "деталь", RetrievalConfig(prefetch_limit=500))
    assert len(parts) == 500

    block = render_block(parts)
    assert len(block) <= 2000
    full_lines = {
        f"- ключ-{index}: {value}" for index, value in enumerate(values)
    }
    lines = block.splitlines()
    assert lines[0] == "Из постоянной памяти:"
    assert all(line in full_lines for line in lines[1:-1]), "строка разрезана"
    assert lines[-1].endswith("…")


def test_render_block_keeps_short_text_intact():
    parts = select_parts([fact("город", "Тверь")], "город", RetrievalConfig())
    assert render_block(parts) == render_parts(parts)
    assert render_block(parts, budget_chars=0) == ""


def test_legacy_mode_disables_hybrid_selection():
    """Режим ``legacy``: гибрид молчит, работает прежний провайдер."""
    candidates = [fact("город", "Тверь")]
    assert select_parts(candidates, "город", RetrievalConfig(mode="legacy")) == []


def test_unknown_mode_disables_hybrid_selection():
    """Опечатка в режиме не ломает ход: гибрид просто выключен."""
    candidates = [fact("город", "Тверь")]
    assert select_parts(candidates, "город", RetrievalConfig(mode="чепуха")) == []


@pytest.fixture()
def recall_profile(tmp_path):
    """Профиль с 20 фактами: ключи не совпадают со словами запросов."""
    home = tmp_path / "profile"
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True)
    records = [
        {
            "at": f"2026-11-{index + 1:02d}T10:00:00",
            "kind": "fact",
            "key": f"тема-{index}",
            "value": value,
            "session": "s1",
        }
        for index, (_query, value) in enumerate(RU_PAIRS)
    ]
    path.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    provider = FileMemoryProvider(home)
    try:
        yield provider
    finally:
        asyncio.run(provider.shutdown())


def test_recall_at_5_end_to_end(recall_profile, capsys):
    """recall@5 на реальном пути: индекс → candidates → resolve → parts."""
    hits = 0
    misses: list[tuple[str, list[str]]] = []
    for query, answer in RU_PAIRS:
        parts = recall_profile.prefetch_parts(query)
        if any(part["text"] == answer for part in parts):
            hits += 1
        else:
            misses.append((query, [part["text"] for part in parts]))

    recall = hits / len(RU_PAIRS)
    with capsys.disabled():
        print(
            f"\nrecall@5 (end-to-end, индекс) = {hits}/{len(RU_PAIRS)} = {recall:.2f}; "
            f"промахи: {misses}"
        )
    assert len(RU_PAIRS) == 20
    assert recall >= 16 / 20, f"recall@5={recall:.2f}, промахи: {misses}"


def test_prefetch_parts_marks_candidates_from_index(recall_profile):
    """Части приходят из индекса: кандидаты помечены FTS, оценка их учитывает."""
    parts = recall_profile.prefetch_parts("поставка")
    assert [part["text"] for part in parts] == ["график поставки на неделю"]
    assert parts[0]["score"] >= 1.0, "вклад FTS-находки реальный, а не нулевой"
