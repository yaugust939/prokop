"""Фикстура: ветвление when с ветками then/else и шагом после."""

from __future__ import annotations

from prokop.graph import Graph, step, when


def build() -> Graph:
    """Собрать граф: start → choice (then/else) → finish."""
    return Graph(
        "when",
        [
            step("start", "Прочитать вход"),
            when(
                "choice",
                "rc == 0",
                then=[
                    step("good", "Разобрать успешный результат"),
                ],
                else_=[
                    step("bad", "Разобрать ошибку", role="worker"),
                    step("retry", "Подготовить повтор", role="worker"),
                ],
            ),
            step("finish", "Зафиксировать итог"),
        ],
        description="when: rc == 0 → good, иначе bad → retry",
    )
