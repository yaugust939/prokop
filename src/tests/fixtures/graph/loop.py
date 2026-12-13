"""Фикстура: цикл loop с телом и условием until_bash."""

from __future__ import annotations

from prokop.graph import Graph, loop, step


def build() -> Graph:
    """Собрать граф: setup → fix (loop до файла done.flag) → report."""
    return Graph(
        "loop",
        [
            step("setup", "Подготовить окружение"),
            loop(
                "fix",
                [
                    step("attempt", "Внести правку", role="worker"),
                    step("check", "Проверить правку", role="check"),
                ],
                until_bash="test -f done.flag",
                max_iterations=5,
            ),
            step("report", "Собрать отчёт по циклу"),
        ],
        description="loop: тело из двух шагов до появления done.flag",
    )
