"""Фикстура: граф с циклом в зависимостях (validate → code=cycle)."""

from __future__ import annotations

from prokop.graph import Graph, step


def build() -> Graph:
    """Собрать заведомо некорректный граф: a зависит от b, b зависит от a."""
    return Graph(
        "bad_cycle",
        [
            step("a", "Шаг A", needs=("b",)),
            step("b", "Шаг B", needs=("a",)),
        ],
        description="Цикл зависимостей a → b → a",
    )
