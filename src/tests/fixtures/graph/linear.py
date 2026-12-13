"""Фикстура: линейный граф из трёх шагов (plan → work → verify)."""

from __future__ import annotations

from prokop.graph import Graph, step


def build() -> Graph:
    """Собрать линейный граф; зависимости — по умолчанию от предыдущего шага."""
    return Graph(
        "linear",
        [
            step("plan", "Собрать план задачи"),
            step("work", "Выполнить работу по плану", context="План из шага plan"),
            step("verify", "Проверить результат", role="check"),
        ],
        description="Линейный граф: plan → work → verify",
    )
