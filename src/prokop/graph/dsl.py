"""DSL сборки графа: короткие конструкторы узлов.

Конструкторы чистые: они не пишут файлов, не трогают окружение и не заводят
глобального состояния — собрали узлы, передали их в :class:`~prokop.graph.Graph`
и получили снимок графа.

Зависимости:

- ``needs=None`` (по умолчанию) — «после предыдущего объявленного узла в том же
  списке»; маркер разрешается при сборке графа, поэтому в готовом графе
  ``needs`` — кортеж идентификаторов;
- ``needs=()`` — узел без зависимостей (корень);
- ``needs=("id", ...)`` — явные зависимости.

Пример линейного графа::

    graph = Graph("demo", [
        step("plan", "Собрать план"),
        step("work", "Выполнить работу"),
    ])

Пример ветвления и веток::

    graph = Graph("demo", [
        step("start", "Старт"),
        when("check", "rc == 0", then=[step("ok", "Готово")],
             else_=[step("fix", "Починить")]),
        fan_out("split", [
            [step("a1", "Ветка A, шаг 1"), step("a2", "Ветка A, шаг 2")],
            [step("b1", "Ветка B, шаг 1")],
        ], limit=2),
    ])
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from prokop.graph.model import (
    AUTO_NEEDS,
    FanOutOp,
    LoopOp,
    Needs,
    StepOp,
    WaitOp,
    WhenOp,
)

#: Допустимые границы параллелизма ``fan_out``.
FAN_OUT_MIN_LIMIT = 1
FAN_OUT_MAX_LIMIT = 8


def _needs(value: Iterable[str] | None) -> Needs:
    """``needs=None`` — зависимость от предыдущего узла, иначе явный список."""
    if value is None:
        return AUTO_NEEDS
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _check_limit(name: str, limit: Any) -> int:
    """Проверить лимит параллелизма ``fan_out`` (1..8)."""
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ValueError(f"fan_out «{name}»: limit должен быть целым 1..8, получено {limit!r}")
    if not FAN_OUT_MIN_LIMIT <= limit <= FAN_OUT_MAX_LIMIT:
        raise ValueError(
            f"fan_out «{name}»: limit должен быть 1..{FAN_OUT_MAX_LIMIT}, получено {limit}"
        )
    return limit


def _branches(branches: Iterable[Iterable[Any]]) -> tuple[tuple[Any, ...], ...]:
    """Ветки ``fan_out``: каждая — последовательность узлов."""
    return tuple(tuple(branch) for branch in branches)


def step(
    name: str,
    goal: str,
    *,
    role: str = "leaf",
    context: str = "",
    context_from: Iterable[str] = (),
    timeout: float | None = None,
    needs: Iterable[str] | None = None,
) -> StepOp:
    """Шаг: цель ``goal`` для исполнителя роли ``role``."""
    return StepOp(
        id=name,
        goal=goal,
        role=role,
        context=context,
        context_from=tuple(context_from),
        timeout=timeout,
        needs=_needs(needs),
    )


def fan_out(
    name: str,
    branches: Iterable[Iterable[Any]],
    *,
    limit: int = 3,
    needs: Iterable[str] | None = None,
) -> FanOutOp:
    """Параллельные ветки: ``limit`` одновременно работающих веток (1..8)."""
    limit = _check_limit(name, limit)
    return FanOutOp(id=name, branches=_branches(branches), limit=limit, needs=_needs(needs))


def when(
    name: str,
    pred: Any,
    *,
    then: Iterable[Any] = (),
    else_: Iterable[Any] = (),
    needs: Iterable[str] | None = None,
) -> WhenOp:
    """Ветвление по условию ``pred``: выражение над ``ctx`` или функция ``pred(ctx)``."""
    if not (callable(pred) or (isinstance(pred, str) and pred.strip())):
        raise ValueError(
            f"when «{name}»: pred должен быть непустой строкой или функцией, получено {pred!r}"
        )
    return WhenOp(
        id=name,
        pred=pred,
        then=tuple(then),
        else_=tuple(else_),
        needs=_needs(needs),
    )


def wait(
    name: str,
    attention: str = "",
    *,
    reason: str = "",
    needs: Iterable[str] | None = None,
) -> WaitOp:
    """Пауза до действия человека: ``attention`` — кого звать, ``reason`` — почему."""
    return WaitOp(id=name, attention=attention, reason=reason, needs=_needs(needs))


def loop(
    name: str,
    body: Iterable[Any],
    *,
    until: str | None = None,
    until_bash: str | None = None,
    max_iterations: int = 10,
    needs: Iterable[str] | None = None,
) -> LoopOp:
    """Цикл по телу ``body`` до условия ``until``/``until_bash``."""
    return LoopOp(
        id=name,
        body=tuple(body),
        until=until,
        until_bash=until_bash,
        max_iterations=max_iterations,
        needs=_needs(needs),
    )


__all__ = [
    "FAN_OUT_MAX_LIMIT",
    "FAN_OUT_MIN_LIMIT",
    "fan_out",
    "loop",
    "step",
    "wait",
    "when",
]
