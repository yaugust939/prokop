"""Граф шагов: модель, DSL и валидатор.

Слои:

- :mod:`prokop.graph.model` — узлы (``StepOp``, ``FanOutOp``, ``WhenOp``,
  ``WaitOp``, ``LoopOp``), ``Graph`` со структурным хешем;
- :mod:`prokop.graph.dsl` — конструкторы узлов (``step``, ``fan_out``, ``when``,
  ``wait``, ``loop``), без побочных эффектов;
- :mod:`prokop.graph.validate` — статическая проверка до запуска: коды ошибок,
  путь узла, для цикла — путь цикла;
- :mod:`prokop.graph.runner` — исполнение: порядок узлов, шаг, ветки, условие,
  цикл и пауза на гейте;
- :mod:`prokop.graph.state` — снимок прогона в ``turns.state['graph']`` и
  правила резюме (``structure_hash`` защищает от чужого графа).

Сборка, проверка и исполнение не трогают окружение за спиной: граф собирается
чистыми конструкторами, проверяется валидатором и только потом исполняется
раннером, который получает уже проверенный :class:`Graph`.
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
from prokop.graph.runner import (
    DENIED,
    DONE,
    EXIT_FAILED,
    EXIT_PAUSED,
    FAILED,
    PAUSED,
    RUN_DENIED,
    RUN_DONE,
    RUN_FAILED,
    RUN_PAUSED,
    RUN_RUNNING,
    SKIPPED,
    GraphContext,
    GraphResult,
    GraphRunError,
    GraphRunner,
    NodeResult,
    Unit,
    compile_predicate,
    plan,
)
from prokop.graph.state import (
    GRAPH_KEY,
    GraphSnapshot,
    ResumeRejected,
    require_match,
    require_resumable,
)
from prokop.graph.state import (
    load as load_snapshot,
)
from prokop.graph.state import (
    save as save_snapshot,
)
from prokop.graph.validate import (
    CODES,
    Issue,
    ValidationError,
    format_issue,
    validate,
    validate_codes,
    validate_or_raise,
)

__all__ = [
    "AUTO_NEEDS",
    "CODES",
    "DENIED",
    "DONE",
    "EXIT_FAILED",
    "EXIT_PAUSED",
    "FAILED",
    "GRAPH_KEY",
    "PAUSED",
    "RUN_DENIED",
    "RUN_DONE",
    "RUN_FAILED",
    "RUN_PAUSED",
    "RUN_RUNNING",
    "SKIPPED",
    "STATUSES",
    "FanOutOp",
    "Graph",
    "GraphContext",
    "GraphResult",
    "GraphRunError",
    "GraphRunner",
    "GraphSnapshot",
    "Issue",
    "LoopOp",
    "NodeOp",
    "NodeResult",
    "ResumeRejected",
    "StepOp",
    "Unit",
    "ValidationError",
    "WaitOp",
    "WhenOp",
    "children_of",
    "compile_predicate",
    "fan_out",
    "format_issue",
    "iter_steps",
    "load_snapshot",
    "loop",
    "plan",
    "require_match",
    "require_resumable",
    "save_snapshot",
    "step",
    "validate",
    "validate_codes",
    "validate_or_raise",
    "wait",
    "walk",
    "when",
]
