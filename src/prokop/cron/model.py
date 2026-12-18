"""Модель задания планировщика и валидация."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field, asdict
from typing import Any, Optional

from prokop.cron.schedule import ScheduleSpec


class JobError(Exception):
    """Ошибка задания планировщика."""


#: Допустимые локальные имена цели доставки.
LOCAL_DELIVERY_TARGETS = frozenset({"локально", "local"})

#: Префикс цели доставки «поставить задачу оркестратору».
OPENCODE_TARGET_PREFIX = "opencode"


def is_opencode_target(target: Optional[str]) -> bool:
    """Цель доставки означает постановку задачи в оркестратор."""
    return (target or "").strip().lower().startswith(OPENCODE_TARGET_PREFIX)


def is_supported_delivery_target(target: Optional[str]) -> bool:
    """Поддерживаемая цель доставки: локальная или ``opencode…``."""
    normalized = (target or "").strip().lower()
    return normalized in LOCAL_DELIVERY_TARGETS or is_opencode_target(normalized)


@dataclass
class Job:
    """Задание планировщика."""

    id: str
    name: str
    prompt: Optional[str] = None
    schedule: Optional[ScheduleSpec] = None
    next_run: Optional[str] = None          # ISO-время
    repeat_count: int = 1                   # -1 = бесконечно
    delivery_target: str = "локально"
    source: Optional[str] = None
    no_agent: bool = False
    script: Optional[str] = None
    paused: bool = False
    error_count: int = 0
    created_at: Optional[str] = None
    last_run_at: Optional[str] = None
    # Состояние запуска (обратно совместимо: старые jobs.json читаются как idle).
    run_id: Optional[str] = None
    run_state: str = "idle"                  # idle | running | done | failed
    run_started_at: Optional[str] = None
    run_error: Optional[str] = None
    # Аренда запуска (обратно совместимо: старые jobs.json читаются без неё).
    run_owner: Optional[str] = None
    lease_until: Optional[str] = None        # ISO-время истечения аренды

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["schedule"] = self.schedule.to_dict() if self.schedule else None
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Job":
        schedule = None
        if data.get("schedule"):
            schedule = ScheduleSpec.from_dict(data["schedule"])
        known = {f for f in cls.__dataclass_fields__}
        filtered = {k: v for k, v in data.items() if k in known}
        return cls(**{**filtered, "schedule": schedule})


def new_job_id() -> str:
    """Короткое шестнадцатеричное имя задания."""
    return secrets.token_hex(4)


def validate_job(job: Job) -> None:
    """Валидация при создании.

    Пустой полезный груз запрещён; «без агента» требует скрипт; задание
    должно иметь расписание; цель доставки должна быть исполнимой (локально
    или ``opencode…``), а промпт без скрипта — ставиться в оркестратор.
    """
    if not job.prompt and not job.script:
        raise JobError("Пустой полезный груз: нужен промпт или скрипт")
    if job.no_agent and not job.script:
        raise JobError("Режим «без агента» требует скрипт")
    if not is_supported_delivery_target(job.delivery_target):
        raise JobError(
            f"Неподдерживаемая цель доставки: {job.delivery_target!r}. "
            "Разрешены «локально» (local) и «opencode…»"
        )
    if job.prompt and not job.script and not is_opencode_target(job.delivery_target):
        raise JobError(
            "Задание с промптом без скрипта требует цели доставки «opencode…»: "
            "иначе результат некому выполнить и доставить"
        )
    if job.schedule is None:
        raise JobError("Задание должно иметь расписание")
