#!/usr/bin/env python3
"""Граф-рой ``legal-deadlines`` (M4, 0.7.0): сроки картотеки DL → триаж → развилка → отчёт.

Форма графа (режим только чтения)::

    step("triage")                    # дайджест сроков, сводка OPEN/OVERDUE/P0
      → when("escalate")              # есть просрочка?
          then → step("escalation_note")
          else → step("routine_note")
      → step("report")                # needs escalate, читает сводки всех трёх

Режим записи (``M4_WRITE=1`` или ``build(write=True)``) добавляет после отчёта::

      → wait("approve_write")         # гейт: юрист / человек
      → step("write_request")         # только payload записи, без исполнения

Почему так:

* ветвление идёт по сводке триажа: ``OVERDUE=0`` — рутина, иначе эскалация;
  пустая сводка (шаг не отработал) считается поводом для эскалации, а не для тишины;
* запись в чужой контур (``SERV_URIST``) не выполняется графом вообще: шаг
  ``write_request`` формирует payload, а гейт ``approve_write`` ждёт человека —
  это и есть граница «только чтение», пока её не откроют явно;
* из карточек в контекст идут только ``id/title(≤120)/date/days_left/owner/case``:
  тел карточек и лишних персональных данных в графе нет;
* ``build()`` без аргумента читает режим из ``M4_WRITE`` (0/1), поэтому
  ``prokop graph validate`` и ``graph run`` видят один и тот же граф.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Первая строка работы: без этого `import _common` из файла графа не находится.
# (в sys.path нужен именно str — объект Path импорт не видит)
sys.path.insert(0, str(Path(__file__).parent))

from _common import (
    DEADLINE_REPORT_GOAL,
    ESCALATE_MARK,
    ESCALATION_NOTE,
    REPORT_RULES,
    ROUTINE_NOTE,
    SUMMARY_CONTRACT,
    TRIAGE_GOAL,
    TRIAGE_RULES,
    WRITE_GOAL,
    WRITE_RULES,
    WRITE_WAIT_ATTENTION,
    WRITE_WAIT_REASON,
    deadlines_digest,
    load_deadlines,
    write_enabled,
)

from prokop.graph import Graph, step, wait, when

#: Имя графа.
GRAPH_NAME = "legal-deadlines"
#: Потолок шагов: 4 в режиме чтения, 6 с записью, запас до 20.
MAX_STEPS = 20
#: Идентификатор узла триажа (по нему ветвление читает сводку).
TRIAGE_ID = "triage"
#: Идентификатор развилки.
ESCALATE_ID = "escalate"
#: Идентификатор гейта записи.
WRITE_WAIT_ID = "approve_write"
#: Идентификатор шага-заявки.
WRITE_STEP_ID = "write_request"

#: Цель шага эскалации.
ESCALATION_GOAL = (
    "Разбери просроченные сроки: последствия пропуска и очередность разбора."
)
#: Цель шага рутины.
ROUTINE_GOAL = (
    "Подтверди, что просрочек нет: ближайший срок, владелец, плановая проверка."
)


def escalation_needed(ctx) -> bool:
    """Просрочка есть, если в сводке триажа нет ``OVERDUE=0`` (пустая сводка — тоже «есть»)."""
    return ESCALATE_MARK not in ctx.summary(TRIAGE_ID)


def build(write: bool | None = None) -> Graph:
    """Собрать граф сроков; ``write`` по умолчанию берётся из ``M4_WRITE``."""
    enabled = write_enabled(write)
    digest = deadlines_digest(load_deadlines())

    nodes: list[object] = [
        step(
            TRIAGE_ID, TRIAGE_GOAL, role="leaf", context=f"{TRIAGE_RULES}\n\n{digest}"
        ),
        when(
            ESCALATE_ID,
            escalation_needed,
            then=[
                step(
                    "escalation_note",
                    ESCALATION_GOAL,
                    role="leaf",
                    context=f"{ESCALATION_NOTE}\n\nСводка по контракту: {SUMMARY_CONTRACT}",
                )
            ],
            else_=[
                step(
                    "routine_note",
                    ROUTINE_GOAL,
                    role="leaf",
                    context=f"{ROUTINE_NOTE}\n\nСводка по контракту: {SUMMARY_CONTRACT}",
                )
            ],
        ),
        step(
            "report",
            DEADLINE_REPORT_GOAL,
            role="leaf",
            context=REPORT_RULES,
            context_from=(TRIAGE_ID, "escalation_note", "routine_note"),
        ),
    ]

    if enabled:
        nodes.append(
            wait(
                WRITE_WAIT_ID,
                attention=WRITE_WAIT_ATTENTION,
                reason=WRITE_WAIT_REASON,
            )
        )
        nodes.append(
            step(
                WRITE_STEP_ID,
                WRITE_GOAL,
                role="leaf",
                context=WRITE_RULES,
                context_from=("report",),
            )
        )

    return Graph(
        GRAPH_NAME,
        nodes,
        max_steps=MAX_STEPS,
        description=(
            "Сроки картотеки DL: триаж → эскалация/рутина → отчёт"
            + (" + гейт записи" if enabled else "")
        ),
    )


if __name__ == "__main__":  # pragma: no cover - ручная проверка из консоли
    graph = build()
    print(
        f"{graph.name}: узлы {[op.id for op in graph.nodes]}, шагов {graph.step_count()}"
    )
    print(f"structure_hash={graph.structure_hash()}")
