"""Граф шагов: модель и DSL.

Слои:

- :mod:`prokop.graph.model` — узлы (``StepOp``, ``FanOutOp``, ``WhenOp``,
  ``WaitOp``, ``LoopOp``), ``Graph`` со структурным хешем;
- :mod:`prokop.graph.dsl` — конструкторы узлов (``step``, ``fan_out``, ``when``,
  ``wait``, ``loop``), без побочных эффектов.

Сборка не трогает окружение; проверка графа и исполнение — отдельные слои.
"""

from __future__ import annotations

from prokop.graph.dsl import fan_out, loop, step, wait, when
from prokop.graph.model import (
    AUTO_NEEDS,
    STATUSES,
    FanOutOp,
    Graph,
    LoopOp,
    NodeOp,
    StepOp,
    WaitOp,
    WhenOp,
    children_of,
    iter_steps,
    walk,
)

__all__ = [
    "AUTO_NEEDS",
    "STATUSES",
    "FanOutOp",
    "Graph",
    "LoopOp",
    "NodeOp",
    "StepOp",
    "WaitOp",
    "WhenOp",
    "children_of",
    "fan_out",
    "iter_steps",
    "loop",
    "step",
    "wait",
    "walk",
    "when",
]
