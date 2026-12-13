"""Фикстура: ветвление fan_out на две ветки с шагом до и после."""

from __future__ import annotations

from prokop.graph import Graph, fan_out, step


def build() -> Graph:
    """Собрать граф: start → split (две ветки) → finish."""
    return Graph(
        "fanout",
        [
            step("start", "Подготовить вход"),
            fan_out(
                "split",
                [
                    [
                        step("a1", "Ветка A, подготовка"),
                        step("a2", "Ветка A, работа", role="worker"),
                    ],
                    [
                        step("b1", "Ветка B, работа", role="worker"),
                    ],
                ],
                limit=2,
            ),
            step("finish", "Собрать результаты веток", context="Итоги веток split"),
        ],
        description="fan_out: две ветки по два и один шаг",
    )
