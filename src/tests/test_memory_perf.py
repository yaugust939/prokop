"""Замер предзагрузки памяти: p95 на 500 фактах (W2-05).

Меряется полный индексный путь одного хода: ``candidates`` → ``resolve`` →
``select_parts`` → ``render_block``. Порог по умолчанию — 200 мс (локально);
в CI он поднимается переменной ``PROKOP_PERF_P95_MS=500``.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time

from prokop.memory.file_provider import FileMemoryProvider

#: Сколько прогонов усредняем (p95 устойчив на 50 точках).
RUNS = 50

#: Сколько фактов в профиле.
FACTS = 500

#: Запрос, по которому идёт отбор.
QUERY = "какой стек используется в проекте"

#: Порог p95 по умолчанию (локально) и через переменную окружения (CI).
DEFAULT_P95_MS = 200.0
ENV_P95 = "PROKOP_PERF_P95_MS"


def _p95(values: list[float]) -> float:
    """95-й процентиль (ближайший ранг, без интерполяции)."""
    ordered = sorted(values)
    rank = int(round(0.95 * (len(ordered) - 1)))
    return ordered[min(rank, len(ordered) - 1)]


def _budget_ms() -> float:
    raw = os.environ.get(ENV_P95)
    try:
        return float(raw) if raw else DEFAULT_P95_MS
    except ValueError:
        return DEFAULT_P95_MS


def build_profile(home) -> FileMemoryProvider:
    """Профиль с 500 фактами в JSONL (индекс построится при первом доступе)."""
    path = home / "memory" / "memory.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        json.dumps(
            {
                "at": f"2026-12-01T10:{index % 60:02d}:00",
                "kind": "fact",
                "key": f"ключ-{index}",
                "value": f"значение {index} про стек и проект",
                "session": "s1",
            },
            ensure_ascii=False,
        )
        for index in range(FACTS)
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return FileMemoryProvider(home)


def test_prefetch_p95_under_budget(tmp_path):
    """500 фактов, 50 прогонов: p95 предзагрузки в пределах бюджета."""
    provider = build_profile(tmp_path / "profile")
    try:
        asyncio.run(provider.prefetch(QUERY))  # прогрев: миграция индекса

        timings: list[float] = []
        for _ in range(RUNS):
            start = time.perf_counter()
            block = asyncio.run(provider.prefetch(QUERY))
            timings.append((time.perf_counter() - start) * 1000.0)

        assert block, "предзагрузка пуста: бюджет мерить не на чем"
        counts = provider._index().counts() if provider._index() else {}
        assert counts.get("records") == FACTS, counts
    finally:
        asyncio.run(provider.shutdown())

    p50 = statistics.median(timings)
    p95 = _p95(timings)
    print(
        f"\nprefetch памяти: p50={p50:.2f} мс, p95={p95:.2f} мс "
        f"({RUNS} прогонов, {FACTS} фактов, порог {_budget_ms():.0f} мс)"
    )
    assert p95 < _budget_ms(), f"p95={p95:.1f} мс при бюджете {_budget_ms():.0f} мс"
