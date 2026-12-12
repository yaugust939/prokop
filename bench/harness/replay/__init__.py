"""Replay-транспорт бенчмарка: сценарий, подмена сети, запуск настоящего ядра.

Публичный интерфейс:

- :func:`load_script` — загрузка и валидация `replay.json`;
- :class:`ReplayScript` — контракт сценария;
- :func:`install` / :class:`ReplayShim` — подмена `ChatCompletionsTransport.call`;
- :func:`run` — один ход настоящего `prokop.cli.main.main()` на replay.
"""

from __future__ import annotations

from .launch import LaunchResult, run
from .script import (
    EXHAUSTED,
    MODEL_DEFAULT,
    SCHEMA,
    ReplayError,
    ReplayScript,
    load_script,
)
from .shim import (
    ENV_FLAG,
    ReplayRefused,
    ReplayShim,
    install,
)

__all__ = [
    "SCHEMA",
    "MODEL_DEFAULT",
    "EXHAUSTED",
    "ReplayError",
    "ReplayScript",
    "load_script",
    "ENV_FLAG",
    "ReplayRefused",
    "ReplayShim",
    "install",
    "LaunchResult",
    "run",
]
