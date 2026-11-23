"""Реестр адаптеров агентов.

В этом слоте реализован только `fake`. Адаптеры реальных агентов
(`prokop`, `prokop-opencode`, `openclaw`, `hermes`) добавляются задачами 4.3–4.6.
"""

from __future__ import annotations

from .base import AgentAdapter, BaseAdapter, RunEnv, RunResult
from .fake import FakeAdapter

KNOWN_AGENTS = ("fake", "prokop", "prokop-opencode", "openclaw", "hermes")


def create_adapter(name: str, task=None) -> AgentAdapter:
    if name == "fake":
        return FakeAdapter(task)
    raise ValueError(
        f"адаптер {name!r} не реализован в этом слоте; доступен: fake"
    )


__all__ = [
    "AgentAdapter",
    "BaseAdapter",
    "RunEnv",
    "RunResult",
    "FakeAdapter",
    "KNOWN_AGENTS",
    "create_adapter",
]
