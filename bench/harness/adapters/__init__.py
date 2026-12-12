"""Реестр адаптеров агентов.

В этом слотe реализованы `fake` (детерминированная заглушка) и `prokop`
(настоящее ядро на replay-транспорте, без сети и секретов). Адаптеры
`prokop-opencode`, `openclaw`, `hermes` добавляются отдельными задачами.
"""

from __future__ import annotations

from .base import AgentAdapter, BaseAdapter, RunEnv, RunResult
from .fake import FakeAdapter
from .prokop import ProkopAdapter

KNOWN_AGENTS = ("fake", "prokop", "prokop-opencode", "openclaw", "hermes")


def create_adapter(name: str, task=None) -> AgentAdapter:
    if name == "fake":
        return FakeAdapter(task)
    if name == "prokop":
        return ProkopAdapter(task)
    raise ValueError(
        f"адаптер {name!r} не реализован в этом слоте; доступны: fake, prokop"
    )


__all__ = [
    "AgentAdapter",
    "BaseAdapter",
    "RunEnv",
    "RunResult",
    "FakeAdapter",
    "ProkopAdapter",
    "KNOWN_AGENTS",
    "create_adapter",
]
