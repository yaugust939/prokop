"""Доставка результата прогона планировщика.

Цель доставки — строка, разбираемая в стратегию. Фаза 1 реализует
«локально» (файл в каталоге выхода задания); остальные стратегии
(канал, адрес, веер) — интерфейс с заглушками для последующих фаз.

Цель ``opencode…`` (``opencode``, ``opencode:kladez``) — это постановка
задачи оркестратору: headless-сессию исполняет воркер оркестратора, поэтому
доставка здесь локальная — квитанция тика и итог прогона лежат в
``<home>/cron/outputs/<job.id>/<stamp>.txt``.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from pathlib import Path
from typing import Optional

from prokop.cron.model import Job

#: Префикс цели доставки «поставить задачу оркестратору».
OPENCODE_TARGET_PREFIX = "opencode"


class DeliveryError(Exception):
    """Ошибка доставки."""


class DeliveryStrategy(ABC):
    """Стратегия доставки результата."""

    name: str = "abstract"

    @abstractmethod
    def deliver(self, job: Job, payload: str, *, home: Path) -> Optional[str]:
        """Доставить результат; вернуть путь/идентификатор или ``None``."""


class LocalDelivery(DeliveryStrategy):
    """Локальная доставка: только файл выхода задания, без чата."""

    name = "локально"

    def deliver(self, job: Job, payload: str, *, home: Path) -> Optional[str]:
        output_dir = home / "cron" / "outputs" / job.id
        # Повтор доставки того же запуска (outbox) идемпотентен: имя файла
        # привязано к run_id и перезаписывается, а не плодит копии.
        stamp = job.run_id or datetime.now().strftime("%Y%m%d-%H%M%S")
        path = output_dir / f"{stamp}.txt"
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            path.write_text(payload, encoding="utf-8")
        except OSError as exc:
            raise DeliveryError(
                f"Не удалось записать файл выхода: {exc.__class__.__name__}"
            ) from exc
        return str(path)


class _NotImplementedDelivery(DeliveryStrategy):
    """Заглушка для стратегий последующих фаз."""

    def __init__(self, name: str) -> None:
        self.name = name

    def deliver(self, job: Job, payload: str, *, home: Path) -> Optional[str]:
        raise DeliveryError(
            f"Стратегия доставки «{self.name}» доступна с фазы гейтвея/платформ"
        )


#: Реестр стратегий по имени.
_STRATEGIES: dict[str, DeliveryStrategy] = {
    "локально": LocalDelivery(),
    "local": LocalDelivery(),
    "source": _NotImplementedDelivery("источник"),
    "источник": _NotImplementedDelivery("источник"),
    "all": _NotImplementedDelivery("все"),
    "все": _NotImplementedDelivery("все"),
}


def resolve_delivery(target: str) -> DeliveryStrategy:
    """Разобрать цель доставки в стратегию.

    ``opencode…`` — задача уходит в оркестратор, а результат кладётся локально
    (файл выхода задания). Неизвестная цель трактуется как адрес
    «платформа:чат» — заглушка до появления платформ.
    """
    target = (target or "").strip().lower()
    if target.startswith(OPENCODE_TARGET_PREFIX):
        return LocalDelivery()
    strategy = _STRATEGIES.get(target)
    if strategy is not None:
        return strategy
    return _NotImplementedDelivery(target or "адрес")


def deliver_result(job: Job, payload: str, *, home: Path) -> Optional[str]:
    """Доставить результат согласно цели задания."""
    strategy = resolve_delivery(job.delivery_target)
    return strategy.deliver(job, payload, home=home)
