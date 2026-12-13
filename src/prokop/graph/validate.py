"""Статическая проверка графа до запуска.

Проверка дешёвая и не трогает окружение: рантайм получает либо пустой список
замечаний, либо точный код и путь узла, где ошибка.

Коды ошибок (ровно эти, других нет):

=====================  =====================================================
``dup_id``             идентификатор объявлен больше одного раза
``bad_id``             идентификатор не по правилу ``^[a-z0-9][a-z0-9_-]{0,63}$``
``unknown_need``       ``needs`` ссылается на узел, которого нет в графе
``self_need``          узел зависит сам от себя
``cycle``              зависимости образуют цикл (путь цикла — в ``path``)
``unreachable``        узел не достижим от первого узла по зависимостям
``orphan_context_from`` ``context_from`` ссылается на узел, которого нет
``fan_out_limit``      ``fan_out.limit`` вне диапазона 1..8
``fan_out_empty_branch`` ветка ``fan_out`` без узлов
``loop_needs_condition`` ``loop`` без ``until`` и без ``until_bash``
``loop_bounds``        ``loop.max_iterations`` вне диапазона 1..100
``nested_loop``        ``loop`` внутри другого ``loop``
``wait_in_fan_out``    ``wait`` внутри ветки ``fan_out``
``wait_in_loop``       ``wait`` внутри тела ``loop`` (пауза повторила бы шаги)
``max_steps_too_small`` ``max_steps`` меньше числа шагов графа
=====================  =====================================================

Достижимость считается по зависимостям (``needs``): от первого узла графа
вперёд к тем, кто на него опирается. Поэтому второй корень (узел с явным
``needs=()``) помечается ``unreachable`` — рантайм не знает, когда его
запускать.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from prokop.graph.model import (
    FanOutOp,
    Graph,
    LoopOp,
    NodeOp,
    StepOp,
    WaitOp,
    children_of,
)

#: Правило идентификатора узла: строчные латинские буквы/цифры, ``_`` и ``-``.
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: Недопустимый параллелизм ``fan_out`` (диапазон 1..8).
FAN_OUT_MIN_LIMIT = 1
FAN_OUT_MAX_LIMIT = 8

#: Недопустимые границы ``loop`` (диапазон 1..100).
LOOP_MIN_ITERATIONS = 1
LOOP_MAX_ITERATIONS = 100

#: Полный список кодов ошибок валидатора.
CODES = (
    "dup_id",
    "bad_id",
    "unknown_need",
    "self_need",
    "cycle",
    "unreachable",
    "orphan_context_from",
    "fan_out_limit",
    "fan_out_empty_branch",
    "loop_needs_condition",
    "loop_bounds",
    "nested_loop",
    "wait_in_fan_out",
    "wait_in_loop",
    "max_steps_too_small",
)


@dataclass(frozen=True)
class Issue:
    """Одно замечание: код, путь узла (для ``cycle`` — путь цикла) и текст."""

    code: str
    path: tuple[str, ...] = ()
    message: str = ""

    def __str__(self) -> str:
        return format_issue(self)


class ValidationError(ValueError):
    """Ошибки валидатора одним исключением (для CLI и рантайма)."""

    def __init__(self, issues: Iterable[Issue]) -> None:
        self.issues = list(issues)
        super().__init__("; ".join(format_issue(issue) for issue in self.issues))

    @property
    def codes(self) -> list[str]:
        """Коды всех замечаний в порядке обнаружения."""
        return [issue.code for issue in self.issues]

    def __str__(self) -> str:  # pragma: no cover - наследует текст из ValueError
        return super().__str__()


def format_issue(issue: Issue) -> str:
    """Строка замечания: ``code=<код> path=<путь> message=<текст>``."""
    path = " -> ".join(issue.path) if issue.path else "-"
    text = f"code={issue.code} path={path}"
    if issue.message:
        text += f" message={issue.message}"
    return text


@dataclass(frozen=True)
class _Site:
    """Узел с местом в дереве: путь из идентификаторов и список контейнеров."""

    op: NodeOp
    path: tuple[str, ...]
    containers: tuple[NodeOp, ...]


def _id_text(value: Any) -> str:
    """Идентификатор как строка (для путей и сообщений)."""
    return value if isinstance(value, str) else str(value)


def _needs_of(op: NodeOp) -> tuple[Any, ...]:
    """Зависимости узла: у собранного графа это кортеж идентификаторов."""
    needs = getattr(op, "needs", ())
    return tuple(needs) if isinstance(needs, tuple) else ()


def _sites(nodes: Sequence[NodeOp], ancestors: tuple[NodeOp, ...] = ()) -> Iterator[_Site]:
    """Обойти все узлы дерева, сохраняя путь и цепочку контейнеров."""
    for op in nodes:
        path = tuple(_id_text(item.id) for item in ancestors) + (_id_text(op.id),)
        yield _Site(op=op, path=path, containers=ancestors)
        for child in children_of(op):
            yield from _sites((child,), ancestors + (op,))


def _check_node(site: _Site) -> list[Issue]:
    """Проверки одного узла (без межсетевых: циклы, достижимость)."""
    op = site.op
    path = site.path
    issues: list[Issue] = []

    if not isinstance(op.id, str) or not ID_PATTERN.match(op.id):
        issues.append(Issue("bad_id", path, f"id={op.id!r} не по правилу {ID_PATTERN.pattern}"))

    if isinstance(op, FanOutOp):
        if (
            not isinstance(op.limit, int)
            or isinstance(op.limit, bool)
            or not FAN_OUT_MIN_LIMIT <= op.limit <= FAN_OUT_MAX_LIMIT
        ):
            issues.append(
                Issue("fan_out_limit", path, f"limit={op.limit!r}, допустимо 1..{FAN_OUT_MAX_LIMIT}")
            )
        for index, branch in enumerate(op.branches):
            if not branch:
                issues.append(Issue("fan_out_empty_branch", path, f"ветка #{index} пуста"))

    if isinstance(op, LoopOp):
        if not op.until and not op.until_bash:
            issues.append(Issue("loop_needs_condition", path, "нужен until или until_bash"))
        if not isinstance(op.max_iterations, int) or isinstance(op.max_iterations, bool) or not (
            LOOP_MIN_ITERATIONS <= op.max_iterations <= LOOP_MAX_ITERATIONS
        ):
            issues.append(
                Issue(
                    "loop_bounds",
                    path,
                    f"max_iterations={op.max_iterations!r}, допустимо "
                    f"{LOOP_MIN_ITERATIONS}..{LOOP_MAX_ITERATIONS}",
                )
            )
        if any(isinstance(container, LoopOp) for container in site.containers):
            issues.append(Issue("nested_loop", path, "цикл внутри цикла запрещён"))

    if isinstance(op, WaitOp) and any(
        isinstance(container, FanOutOp) for container in site.containers
    ):
        issues.append(Issue("wait_in_fan_out", path, "ветка не может ждать человека"))

    if isinstance(op, WaitOp) and any(
        isinstance(container, LoopOp) for container in site.containers
    ):
        issues.append(
            Issue(
                "wait_in_loop",
                path,
                "цикл не может ждать человека: на продолжении тело повторит шаги",
            )
        )

    return issues


def _duplicates(sites: Sequence[_Site]) -> list[Issue]:
    """``dup_id``: идентификатор объявлен больше одного раза."""
    seen: dict[str, int] = {}
    for site in sites:
        key = _id_text(site.op.id)
        seen[key] = seen.get(key, 0) + 1
    issues: list[Issue] = []
    reported: set[str] = set()
    for site in sites:
        key = _id_text(site.op.id)
        if seen[key] > 1 and key not in reported:
            reported.add(key)
            issues.append(Issue("dup_id", (key,), f"объявлен {seen[key]} раза"))
    return issues


def _need_issues(sites: Sequence[_Site], ids: dict[str, _Site]) -> list[Issue]:
    """``unknown_need``, ``self_need`` и ``orphan_context_from``."""
    issues: list[Issue] = []
    for site in sites:
        op = site.op
        for need in _needs_of(op):
            key = _id_text(need)
            if key == _id_text(op.id):
                issues.append(Issue("self_need", site.path, f"needs={key}"))
            elif key not in ids:
                issues.append(Issue("unknown_need", site.path, f"needs={key} не объявлен"))
        if isinstance(op, StepOp):
            for source in op.context_from:
                key = _id_text(source)
                if key not in ids:
                    issues.append(
                        Issue("orphan_context_from", site.path, f"context_from={key} не объявлен")
                    )
    return issues


def _cycles(ids: dict[str, _Site], dependents: dict[str, set[str]]) -> list[Issue]:
    """``cycle``: циклы в зависимостях с путём обхода."""
    color: dict[str, int] = {}
    stack: list[str] = []
    found: list[Issue] = []
    reported: set[frozenset[str]] = set()

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for need in sorted(dependents.get(node, ())):
            state = color.get(need, 0)
            if state == 0:
                visit(need)
            elif state == 1:
                cycle = tuple(stack[stack.index(need) :]) + (need,)
                key = frozenset(cycle[:-1])
                if key not in reported:
                    reported.add(key)
                    found.append(Issue("cycle", cycle, "зависимости замыкаются в цикл"))
        stack.pop()
        color[node] = 2

    for node in ids:
        if color.get(node, 0) == 0:
            visit(node)
    return found


def _unreachable(
    ids: dict[str, _Site],
    dependents: dict[str, set[str]],
    entry: str,
    unresolved: set[str],
) -> list[Issue]:
    """``unreachable``: узлы вне цепочки от первого узла графа.

    Узел с неизвестной зависимостью не проверяется на достижимость: порядок
    запуска по такому узлу всё равно не определить, и одного ``unknown_need``
    достаточно, чтобы граф не прошёл проверку.
    """
    reachable: set[str] = set()
    pending = [entry]
    while pending:
        node = pending.pop()
        if node in reachable:
            continue
        reachable.add(node)
        pending.extend(sorted(dependents.get(node, ())))
    issues: list[Issue] = []
    for key, site in ids.items():
        if key not in reachable and key not in unresolved:
            issues.append(Issue("unreachable", site.path, "узел не достижим от первого узла"))
    return issues


def validate(graph: Graph) -> list[Issue]:
    """Проверить граф; вернуть список замечаний (пустой — граф корректен)."""
    sites = list(_sites(tuple(graph.nodes)))
    issues: list[Issue] = []
    issues.extend(_duplicates(sites))

    ids: dict[str, _Site] = {}
    for site in sites:
        ids.setdefault(_id_text(site.op.id), site)

    for site in sites:
        issues.extend(_check_node(site))
    issues.extend(_need_issues(sites, ids))

    # Граф зависимостей: узел → те, кто на него опирается.
    dependents: dict[str, set[str]] = {key: set() for key in ids}
    for site in sites:
        key = _id_text(site.op.id)
        for need in _needs_of(site.op):
            source = _id_text(need)
            if source in ids and source != key:
                dependents[source].add(key)

    issues.extend(_cycles(ids, dependents))

    if sites:
        unresolved = {
            _id_text(site.op.id)
            for site in sites
            if any(_id_text(need) not in ids for need in _needs_of(site.op))
        }
        issues.extend(_unreachable(ids, dependents, _id_text(sites[0].op.id), unresolved))

    steps = sum(1 for site in sites if isinstance(site.op, StepOp))
    max_steps = graph.max_steps
    if not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < steps:
        issues.append(
            Issue(
                "max_steps_too_small",
                (),
                f"max_steps={max_steps!r}, шагов в графе {steps}",
            )
        )
    return issues


def validate_codes(graph: Graph) -> list[str]:
    """Только коды замечаний — удобно для тестов и CLI."""
    return [issue.code for issue in validate(graph)]


def validate_or_raise(graph: Graph) -> list[Issue]:
    """Проверить граф и бросить :class:`ValidationError`, если есть замечания."""
    issues = validate(graph)
    if issues:
        raise ValidationError(issues)
    return issues


__all__ = [
    "CODES",
    "FAN_OUT_MAX_LIMIT",
    "FAN_OUT_MIN_LIMIT",
    "ID_PATTERN",
    "LOOP_MAX_ITERATIONS",
    "LOOP_MIN_ITERATIONS",
    "Issue",
    "ValidationError",
    "format_issue",
    "validate",
    "validate_codes",
    "validate_or_raise",
]
