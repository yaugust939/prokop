"""Интерфейс адаптера агента и общие типы (design.md, D4).

`RunResult` намеренно допускает `None` для метрик, которые агент не умеет
отдавать: в отчёте они показываются как `n/a`, а не как 0.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@dataclass
class RunResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    wall_s: float = 0.0
    usage: dict | None = None
    iterations: int | None = None
    tool_calls: int | None = None
    trace_path: str | None = None
    timeout: bool = False
    #: Решения политики безопасности: подтверждения (`ask`) и запреты (`deny`).
    approvals: int | None = None
    denials: int | None = None
    #: Число вызовов replay-транспорта (строк журнала `replay.jsonl`).
    replay_calls: int | None = None
    #: Аварийное завершение процесса агента (не таймаут).
    crashed: bool = False


@dataclass
class RunEnv:
    """Окружение одного прогона: каталоги, профиль, задача, движок."""

    run_id: str
    agent: str
    agent_version: str
    task: Any
    run_dir: Path
    work_dir: Path
    snap_dir: Path
    profile_dir: Path
    engine: str = ""
    extra_env: dict[str, str] = field(default_factory=dict)

    def environment(self) -> dict[str, str]:
        """Переменные окружения для дочернего процесса агента."""
        env = dict(os.environ)
        env.update(self.extra_env)
        return env


@runtime_checkable
class AgentAdapter(Protocol):
    name: str

    def version(self) -> str:  # pragma: no cover - протокол
        ...

    def prepare(self, env: RunEnv) -> None:  # pragma: no cover - протокол
        ...

    def run(self, prompt: str, env: RunEnv, timeout_s: int) -> RunResult:  # pragma: no cover
        ...


class BaseAdapter:
    """Общая база для адаптеров: имя, версия, подготовка профиля."""

    name = "base"

    def version(self) -> str:
        return "unknown"

    def prepare(self, env: RunEnv) -> None:
        env.profile_dir.mkdir(parents=True, exist_ok=True)

    def run(self, prompt: str, env: RunEnv, timeout_s: int) -> RunResult:  # pragma: no cover
        raise NotImplementedError
