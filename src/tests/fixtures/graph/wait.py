"""Фикстура: пауза wait на подтверждение человека между шагами."""

from __future__ import annotations

from prokop.graph import Graph, step, wait


def build() -> Graph:
    """Собрать граф: prepare → ask (wait) → apply."""
    return Graph(
        "wait",
        [
            step("prepare", "Подготовить изменение"),
            wait("ask", attention="человек", reason="нужно подтверждение перед применением"),
            step("apply", "Применить подтверждённое изменение"),
        ],
        description="wait: пауза до ответа человека",
    )
