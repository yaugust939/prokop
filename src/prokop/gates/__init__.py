"""Гейты подтверждения: устойчивая пауза хода.

- :mod:`prokop.gates.store` — таблица ``gates`` в ``state.db`` (создание
  идемпотентно по ``dedupe_key``, ответ только из ``pending``);
- :mod:`prokop.gates.decide` — решение «нужен ли гейт» по политике и секции
  ``gates`` конфигурации, рантайм-хук хода и аудит паузы/ответа.

Гейт — это запись, а не процесс: при паузе ход завершается, а продолжение
читает ожидающий гейт из базы. Поэтому пауза переживает перезапуск.
"""

from __future__ import annotations

from prokop.gates.decide import GateRequest, GateRuntime, decide, request
from prokop.gates.store import Gate, GateAnswer, GateStore, dedupe_key

__all__ = [
    "Gate",
    "GateAnswer",
    "GateRequest",
    "GateRuntime",
    "GateStore",
    "decide",
    "dedupe_key",
    "request",
]
