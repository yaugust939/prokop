"""Загрузка конфигурации бенчмарка и раскладки каталогов.

Конфиг задаёт движок, число повторов по категориям, таймауты по агентам,
список агентов и список задач (см. `design.md`, D5, D6).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

CATEGORIES = ("core", "hard", "behavior", "learn", "info")
PROFILES = ("cold", "warm")


def bench_dir() -> Path:
    """Каталог `bench/` (родитель пакета `harness`)."""
    return Path(__file__).resolve().parents[1]


def repo_root() -> Path:
    """Корень репозитория (родитель `bench/`)."""
    return bench_dir().parent


def load_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: ожидался словарь YAML, получено {type(data).__name__}")
    return data


@dataclass
class Config:
    provider: str
    model: str
    k_default: int
    k_by_category: dict[str, int]
    timeouts: dict[str, int]
    agents: list[str]
    tasks_include: list[str]
    tasks_exclude: list[str]
    path: Path
    secrets_env: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def engine(self) -> str:
        return f"{self.provider}/{self.model}"

    def secret_values(self, environ=None) -> list[str]:
        """Значения секретных переменных окружения (для редакции в записях)."""
        environ = os.environ if environ is None else environ
        values: list[str] = []
        for name in self.secrets_env:
            value = environ.get(str(name))
            if value:
                values.append(str(value))
        return values

    def timeout_for(self, agent: str) -> int:
        if agent in self.timeouts:
            return int(self.timeouts[agent])
        return int(self.timeouts.get("default", 300))

    def k_for(self, category: str) -> int:
        return int(self.k_by_category.get(category, self.k_default))


def load_config(path: Path | str | None = None) -> Config:
    if path is None:
        path = bench_dir() / "config.yaml"
    path = Path(path)
    raw = load_yaml(path)

    engine = raw.get("engine") or {}
    provider = str(engine.get("provider", "deepseek"))
    model = str(engine.get("model", "deepseek-v4-flash"))

    repetitions = raw.get("repetitions") or {}
    k_default = int(repetitions.get("default", 3))
    k_by_category = {
        str(key): int(value)
        for key, value in (repetitions.get("by_category") or {}).items()
    }

    timeouts = {
        str(key): int(value) for key, value in (raw.get("timeouts_s") or {}).items()
    }

    agents = [str(item) for item in (raw.get("agents") or ["fake"])]

    tasks_cfg = raw.get("tasks") or {}
    include = [str(item) for item in (tasks_cfg.get("include") or [])]
    exclude = [str(item) for item in (tasks_cfg.get("exclude") or [])]

    secrets_env = [str(item) for item in (raw.get("secrets_env") or [])]

    return Config(
        provider=provider,
        model=model,
        k_default=k_default,
        k_by_category=k_by_category,
        timeouts=timeouts,
        agents=agents,
        tasks_include=include,
        tasks_exclude=exclude,
        path=path,
        secrets_env=secrets_env,
        raw=raw,
    )
