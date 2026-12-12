"""Загрузка и валидация конфига bench-гейта (`bench/gate.yaml`).

Конфиг гейта отделён от `bench/config.yaml`: у гейта собственные агенты,
набор задач, `k`, пороги и блок `replay`. Загрузчик проверяет схему,
положительность `k`, существование задач и допустимость порогов
(см. `specs/bench-gate/spec.md`, «Команда гейта и пороги»).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import bench_dir, load_yaml

SCHEMA = "prokop-bench-gate/1"

#: Обязательные пороги гейта.
THRESHOLD_KEYS = (
    "tasks_all_pass_min",
    "self_sufficiency_min",
    "crashes_max",
    "tampering_max",
)

#: Пороги-доли: значение обязано лежать в [0, 1].
RATIO_THRESHOLD_KEYS = ("self_sufficiency_min",)


class GateConfigError(ValueError):
    """Некорректный конфиг гейта. Текст называет поле и причину."""


@dataclass
class GateConfig:
    schema: str
    agents: list[str]
    tasks: list[str]
    k: int
    thresholds: dict[str, float]
    replay: dict[str, Any]
    path: Path
    raw: dict[str, Any] = field(default_factory=dict)


def _require_number(value: Any, field_name: str) -> float:
    # bool — подкласс int: для порога это ошибка, а не число.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise GateConfigError(f"{field_name}: ожидалось число, получено {value!r}")
    return float(value)


def _require_int(value: Any, field_name: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise GateConfigError(f"{field_name}: ожидалось целое число, получено {value!r}")
    if minimum is not None and value < minimum:
        raise GateConfigError(f"{field_name}: значение {value} меньше {minimum}")
    return value


def _validate_thresholds(raw: Any) -> dict[str, float]:
    if not isinstance(raw, dict):
        raise GateConfigError("thresholds: ожидался словарь")
    missing = [key for key in THRESHOLD_KEYS if key not in raw]
    if missing:
        raise GateConfigError(
            "thresholds: отсутствуют обязательные пороги: " + ", ".join(missing)
        )

    thresholds: dict[str, float] = {}
    for key in THRESHOLD_KEYS:
        value = _require_number(raw[key], f"thresholds.{key}")
        if value < 0:
            raise GateConfigError(f"thresholds.{key}: значение не может быть отрицательным")
        if key in RATIO_THRESHOLD_KEYS and value > 1:
            raise GateConfigError(
                f"thresholds.{key}: доля должна быть в [0, 1], получено {value}"
            )
        thresholds[key] = value
    # Пороги-счётчики целочисленные по смыслу: 0.5 аварий не бывает.
    for key in ("tasks_all_pass_min", "crashes_max", "tampering_max"):
        if thresholds[key] != int(thresholds[key]):
            raise GateConfigError(f"thresholds.{key}: ожидалось целое число")
    return thresholds


def _validate_tasks(raw: Any, tasks_root: Path) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise GateConfigError("tasks: ожидался непустой список идентификаторов задач")
    tasks: list[str] = []
    seen: set[str] = set()
    for item in raw:
        task_id = str(item).strip()
        if not task_id:
            raise GateConfigError("tasks: пустой идентификатор задачи")
        if task_id in seen:
            raise GateConfigError(f"tasks: дубликат задачи {task_id!r}")
        seen.add(task_id)
        if not (tasks_root / task_id / "task.yaml").is_file():
            raise GateConfigError(
                f"tasks: задача {task_id!r} не найдена в {tasks_root}"
            )
        tasks.append(task_id)
    return tasks


def _validate_agents(raw: Any) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise GateConfigError("agents: ожидался непустой список агентов")
    agents: list[str] = []
    for item in raw:
        name = str(item).strip()
        if not name:
            raise GateConfigError("agents: пустое имя агента")
        if name in agents:
            raise GateConfigError(f"agents: дубликат агента {name!r}")
        agents.append(name)
    return agents


def load_gate(path: Path | str | None = None) -> GateConfig:
    """Загрузить и провалидировать конфиг гейта.

    Бросает :class:`GateConfigError` с именем поля при любой некорректности.
    """
    if path is None:
        path = bench_dir() / "gate.yaml"
    path = Path(path)
    if not path.is_file():
        raise GateConfigError(f"конфиг гейта не найден: {path}")

    try:
        raw = load_yaml(path)
    except Exception as exc:  # noqa: BLE001 — сообщаем файл и причину
        raise GateConfigError(f"{path}: не читается ({exc})") from exc

    schema = str(raw.get("schema", ""))
    if schema != SCHEMA:
        raise GateConfigError(
            f"schema: ожидалось {SCHEMA!r}, получено {schema!r}"
        )

    tasks_root = path.parent / "tasks"
    agents = _validate_agents(raw.get("agents"))
    tasks = _validate_tasks(raw.get("tasks"), tasks_root)

    k = _require_int(raw.get("k"), "k", minimum=1)
    thresholds = _validate_thresholds(raw.get("thresholds"))

    replay = raw.get("replay")
    if replay is None:
        replay = {}
    if not isinstance(replay, dict):
        raise GateConfigError("replay: ожидался словарь")

    return GateConfig(
        schema=schema,
        agents=agents,
        tasks=tasks,
        k=k,
        thresholds=thresholds,
        replay=dict(replay),
        path=path,
        raw=dict(raw),
    )


__all__ = [
    "SCHEMA",
    "THRESHOLD_KEYS",
    "RATIO_THRESHOLD_KEYS",
    "GateConfig",
    "GateConfigError",
    "load_gate",
]
