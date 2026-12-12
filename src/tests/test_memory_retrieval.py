"""Тесты гибридного отбора памяти: score, порог, дедуп, бюджет, морфология.

Ключевые инварианты: релевантная запись идёт первой, нерелевантная не проходит
порог, блок не выходит за бюджет и не рвёт строки посередине, дедупликация
держится на ключе/тексте, а русские словоформы находятся по основе.
"""

from __future__ import annotations

import json

from prokop.memory.provider import render_parts
from prokop.memory.retrieval import (
    RetrievalConfig,
    render_block,
    select_parts,
    stems,
    tokens,
)

#: Пары «запрос → значение в другой словоформе»: 20 тем без пересечений.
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


def fact(
    key: str,
    value: str,
    at: str = "2026-12-01T10:00:00",
    fts_hit: bool = False,
) -> dict:
    return {
        "kind": "fact",
        "key": key,
        "value": value,
        "at": at,
        "fts_hit": fts_hit,
    }


def turn(value: str, at: str = "2026-12-01T10:00:00", fts_hit: bool = False) -> dict:
    return {"kind": "turn", "value": value, "at": at, "fts_hit": fts_hit}


def test_tokens_are_canonical_for_cyrillic():
    """Токены: кириллица, нижний регистр, короткие отбрасываются."""
    assert tokens("Тёплый ПОЛ и дом") == {"тёплый", "пол", "дом"}
    assert stems("договора") == stems("договором") == {"дого"}


def test_relevant_record_goes_first_and_irrelevant_dropped():
    candidates = [
        fact("погода", "сегодня ясно", at="2026-12-12T10:00:00"),
        fact("отопление", "тёплый пол смонтирован", at="2026-12-01T10:00:00", fts_hit=True),
        turn("запрос: сделай отчёт | ответ: готово", at="2026-12-11T10:00:00"),
    ]
    parts = select_parts(candidates, "тёплый пол", RetrievalConfig())

    assert [part["key"] for part in parts] == ["отопление"]
    assert parts[0]["score"] > 1.0, "FTS-находка + полное пересечение + факт"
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
        fact("Проект", "старое про проект", at="2026-11-01T10:00:00", fts_hit=True),
        fact("проект", "новое про проект", at="2026-12-01T10:00:00", fts_hit=True),
        turn("запрос:  проект | ответ: ок", at="2026-11-15T10:00:00", fts_hit=True),
        turn("Запрос: проект | ответ: ок", at="2026-12-02T10:00:00", fts_hit=True),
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
        fact(f"ключ-{index}", value, at="2026-12-01T10:00:00", fts_hit=True)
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
    parts = select_parts(
        [fact("город", "Тверь", fts_hit=True)], "город", RetrievalConfig()
    )
    assert render_block(parts) == render_parts(parts)
    assert render_block(parts, budget_chars=0) == ""


def test_legacy_mode_disables_hybrid_selection():
    """Режим ``legacy``: гибрид молчит, работает прежний провайдер."""
    candidates = [fact("город", "Тверь", fts_hit=True)]
    assert select_parts(candidates, "город", RetrievalConfig(mode="legacy")) == []


def test_unknown_mode_disables_hybrid_selection():
    """Опечатка в режиме не ломает ход: гибрид просто выключен."""
    candidates = [fact("город", "Тверь", fts_hit=True)]
    assert select_parts(candidates, "город", RetrievalConfig(mode="чепуха")) == []


def test_index_active_records_rank_without_fts_flag(tmp_path):
    """Путь «индекс → все активные → ранжирование» работает без FTS-признака.

    ``MemoryStore.candidates`` теперь ищет по любому терму (OR), но ранжировать
    умеет и полный набор активных записей: основа+порог отсекают нерелевантное.
    """
    from prokop.memory.store import MemoryStore

    jsonl = tmp_path / "memory" / "memory.jsonl"
    jsonl.parent.mkdir(parents=True)
    records = [
        {
            "at": "2026-12-01T10:00:00",
            "kind": "fact",
            "key": "договор",
            "value": "условия договора согласованы",
        },
        {"at": "2026-12-02T10:00:00", "kind": "fact", "key": "город", "value": "Тверь"},
        {
            "at": "2026-12-03T10:00:00",
            "kind": "turn",
            "value": "запрос: погода | ответ: ясно",
        },
    ]
    jsonl.write_text(
        "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records),
        encoding="utf-8",
    )
    store = MemoryStore(tmp_path / "memory" / "memory.db")
    try:
        store.migrate_jsonl(jsonl)
        active = store.iter_active()
        candidates = store.candidates("какие условия договора")
        parts = select_parts(active, "какие условия договора", RetrievalConfig())
    finally:
        store.close()

    assert [part["text"] for part in parts] == ["условия договора согласованы"]
    assert [row["key"] for row in candidates] == ["договор"], "OR-поиск нашёл фразу"


def _recall_candidates(answer_index: int) -> list[dict]:
    """Ответ — самый старый факт; 19 отвлекающих новее и тоже «из FTS».

    Такой набор проверяет именно морфологию: без сравнения основ ответ
    проигрывает по свежести и выпадает из top-5.
    """
    answer = RU_PAIRS[answer_index][1]
    candidates = [fact(f"тема-{answer_index}", answer, at="2026-01-01T00:00:00", fts_hit=True)]
    for other, (_query, text) in enumerate(RU_PAIRS):
        if other == answer_index:
            continue
        candidates.append(
            fact(f"тема-{other}", text, at="2026-12-01T00:00:00", fts_hit=True)
        )
    return candidates


def test_recall_at_5_ru_morphology(capsys):
    """recall@5 на 20 парах «запрос → словоформа»; значение печатается."""
    hits = 0
    misses: list[str] = []
    for index, (query, answer) in enumerate(RU_PAIRS):
        parts = select_parts(
            _recall_candidates(index), query, RetrievalConfig(prefetch_limit=5)
        )
        if answer in [part["text"] for part in parts]:
            hits += 1
        else:
            misses.append(query)

    recall = hits / len(RU_PAIRS)
    with capsys.disabled():
        print(f"\nrecall@5 RU = {hits}/{len(RU_PAIRS)} = {recall:.2f}; промахи: {misses}")
    assert len(RU_PAIRS) == 20
    assert recall >= 16 / 20, f"recall@5={recall:.2f}, промахи: {misses}"
