"""Модель графа шагов: узлы, статусы и структурный хеш.

Граф — неизменяемая декларация работы: узлы собираются DSL
(:mod:`prokop.graph.dsl`), проверяются валидатором
(:mod:`prokop.graph.validate`) и только потом исполняются рантаймом.

Правила модели:

- все узлы — ``dataclass(frozen=True)``: граф нельзя изменить после сборки;
- ``needs`` — зависимости узла (DAG): узел стартует, когда завершены все,
  на кого он ссылается;
- ``needs=AUTO_NEEDS`` (значение DSL ``needs=None``) означает «зависимость
  от предыдущего объявленного узла в том же списке»; маркер разрешается
  один раз при сборке :class:`Graph`, поэтому в готовом графе ``needs`` —
  всегда кортеж идентификаторов. Для первого узла списка такой зависимостью
  становится ближайший внешний контейнер (``fan_out``/``when``/``loop``),
  а для первого узла графа — пустой кортеж;
- структурный хеш (:meth:`Graph.structure_hash`) — sha256 канонического JSON
  без таймстампов и без текста описания: два одинаково устроенных графа дают
  одинаковый хеш в любом прогоне, и по нему можно сравнивать прогоны и
  переиспользовать решения.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from typing import Any

#: Допустимые статусы узла после исполнения.
STATUSES = ("done", "failed", "skipped", "paused", "denied")


class _AutoNeeds:
    """Маркер «зависимость от предыдущего объявленного узла» (DSL ``needs=None``)."""

    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover - только для отладки
        return "AUTO_NEEDS"

    def __bool__(self) -> bool:
        return False


#: Значение ``needs`` до сборки :class:`Graph`; заполняется предыдущим узлом.
AUTO_NEEDS = _AutoNeeds()

#: Тип поля ``needs``: кортеж идентификаторов или ещё не разрешённый маркер.
Needs = tuple[str, ...] | _AutoNeeds


def _as_ids(value: Any) -> tuple[str, ...]:
    """Привести список зависимостей к кортежу (строка — один идентификатор)."""
    if isinstance(value, _AutoNeeds):
        return value  # type: ignore[return-value]
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def _as_nodes(value: Any) -> tuple[Any, ...]:
    """Привести последовательность узлов к кортежу."""
    if value is None:
        return ()
    if isinstance(value, (StepOp, FanOutOp, WhenOp, WaitOp, LoopOp)):
        return (value,)
    return tuple(value)


@dataclass(frozen=True)
class StepOp:
    """Один шаг: цель для исполнителя роли ``role``."""

    id: str
    goal: str
    role: str = "leaf"
    context: str = ""
    context_from: tuple[str, ...] = ()
    timeout: float | None = None
    needs: Needs = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "context_from", _as_ids(self.context_from))
        object.__setattr__(self, "needs", _as_ids(self.needs))


@dataclass(frozen=True)
class FanOutOp:
    """Параллельные ветки: каждая ветка — своя последовательность узлов."""

    id: str
    branches: tuple[tuple[Any, ...], ...] = ()
    limit: int = 3
    needs: Needs = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "branches",
            tuple(_as_nodes(branch) for branch in self.branches),
        )
        object.__setattr__(self, "needs", _as_ids(self.needs))


@dataclass(frozen=True)
class WhenOp:
    """Ветвление по условию ``pred``: ``then`` или ``else_``.

    ``pred`` — выражение над ``ctx`` (строка) или функция ``pred(ctx) -> bool``.
    """

    id: str
    pred: Any
    then: tuple[Any, ...] = ()
    else_: tuple[Any, ...] = ()
    needs: Needs = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "then", _as_nodes(self.then))
        object.__setattr__(self, "else_", _as_nodes(self.else_))
        object.__setattr__(self, "needs", _as_ids(self.needs))


@dataclass(frozen=True)
class WaitOp:
    """Ожидание внимания человека: ``attention`` — кого звать, ``reason`` — почему."""

    id: str
    attention: str = ""
    reason: str = ""
    needs: Needs = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "needs", _as_ids(self.needs))


@dataclass(frozen=True)
class LoopOp:
    """Цикл по телу ``body`` до условия ``until`` или успеха ``until_bash``.

    ``until`` — выражение над ``ctx`` (строка) или функция ``until(ctx) -> bool``;
    ``until_bash`` — команда по правилам ``run_command`` (argv без оболочки).
    """

    id: str
    body: tuple[Any, ...] = ()
    until: Any = None
    until_bash: Any = None
    max_iterations: int = 10
    needs: Needs = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "body", _as_nodes(self.body))
        object.__setattr__(self, "needs", _as_ids(self.needs))


#: Любой узел графа.
NodeOp = StepOp | FanOutOp | WhenOp | WaitOp | LoopOp

#: Типы-контейнеры: узлы, у которых есть вложенные узлы.
CONTAINER_TYPES = (FanOutOp, WhenOp, LoopOp)


def children_of(op: NodeOp) -> tuple[NodeOp, ...]:
    """Дочерние узлы контейнера в порядке объявления; для листьев — пусто."""
    if isinstance(op, FanOutOp):
        return tuple(child for branch in op.branches for child in branch)
    if isinstance(op, WhenOp):
        return tuple(op.then) + tuple(op.else_)
    if isinstance(op, LoopOp):
        return tuple(op.body)
    return ()


def walk(nodes: Iterable[NodeOp]) -> Iterator[NodeOp]:
    """Обойти узлы в порядке объявления, спускаясь в контейнеры."""
    for op in nodes:
        yield op
        yield from walk(children_of(op))


def iter_steps(nodes: Iterable[NodeOp]) -> Iterator[StepOp]:
    """Только шаги (``StepOp``) дерева узлов."""
    for op in walk(nodes):
        if isinstance(op, StepOp):
            yield op


def _resolve_node(op: NodeOp) -> NodeOp:
    """Разрешить ``AUTO_NEEDS`` во вложенных узлах контейнера."""
    if isinstance(op, FanOutOp):
        return replace(
            op,
            branches=tuple(_resolve_scope(branch, (op.id,)) for branch in op.branches),
        )
    if isinstance(op, WhenOp):
        return replace(
            op,
            then=_resolve_scope(op.then, (op.id,)),
            else_=_resolve_scope(op.else_, (op.id,)),
        )
    if isinstance(op, LoopOp):
        return replace(op, body=_resolve_scope(op.body, (op.id,)))
    return op


def _resolve_scope(nodes: tuple[NodeOp, ...], fallback: tuple[str, ...]) -> tuple[NodeOp, ...]:
    """Разрешить ``AUTO_NEEDS`` в одном списке узлов.

    ``fallback`` — зависимость для первого узла списка (родитель-контейнер
    или пустой кортеж для вершины графа).
    """
    resolved: list[NodeOp] = []
    previous = fallback
    for op in nodes:
        needs = op.needs
        if isinstance(needs, _AutoNeeds):
            needs = previous
        op = _resolve_node(replace(op, needs=needs))
        resolved.append(op)
        previous = (op.id,)
    return tuple(resolved)


def _const_fingerprint(value: Any) -> Any:
    """Стабильный отпечаток константы кода — без ``repr`` и адресов объектов.

    Строки, числа и ``None`` остаются собой; кортежи, ``bytes``, ``frozenset``,
    типы и вложенные коды объектов представляются структурно, чтобы два
    процесса давали одинаковый результат.
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return {"bytes": value.hex()}
    if isinstance(value, tuple):
        return {"tuple": [_const_fingerprint(item) for item in value]}
    if isinstance(value, frozenset):
        items = [_const_fingerprint(item) for item in value]
        return {
            "frozenset": sorted(
                items,
                key=lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False, default=str),
            )
        }
    if isinstance(value, type):
        return {
            "type": f"{getattr(value, '__module__', '')}.{getattr(value, '__qualname__', getattr(value, '__name__', ''))}"
        }
    if hasattr(value, "co_code"):
        return {"code": _code_fingerprint(value)}
    return {"object": type(value).__qualname__}


def _code_fingerprint(code: Any) -> dict[str, Any]:
    """Отпечаток кода функции: байткод, константы и имена."""
    return {
        "code": code.co_code.hex(),
        "consts": [_const_fingerprint(item) for item in code.co_consts],
        "names": list(code.co_names),
    }


def _json_safe(value: Any) -> Any:
    """Значение для канонического JSON: функции — отпечатком кода.

    Предикат ``when``/``loop`` может быть функцией; в структурном хеше он
    представляется именем, байткодом, константами и ``co_names``, поэтому две
    разные функции дают разные хеши, а одинаковые — один и тот же в любом
    процессе.
    """
    if isinstance(value, _AutoNeeds):
        return "<auto>"
    if callable(value):
        code = getattr(value, "__code__", None)
        fingerprint: dict[str, Any] = {
            "callable": getattr(value, "__qualname__", type(value).__qualname__)
        }
        if code is not None:
            fingerprint.update(_code_fingerprint(code))
        return fingerprint
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    return _const_fingerprint(value)


@dataclass(frozen=True)
class Graph:
    """Готовый граф: имя, узлы, лимит шагов и необязательное описание."""

    name: str
    nodes: tuple[NodeOp, ...] = ()
    max_steps: int = 200
    description: str = ""

    def __post_init__(self) -> None:
        nodes = _as_nodes(self.nodes)
        object.__setattr__(self, "nodes", _resolve_scope(nodes, ()))

    def structure_hash(self) -> str:
        """sha256 канонического JSON структуры (без таймстампов и описания)."""
        payload = {
            "name": self.name,
            "max_steps": self.max_steps,
            "nodes": [_json_safe(asdict(op)) for op in self.nodes],
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def step_count(self) -> int:
        """Число шагов (``StepOp``) во всех ветках и циклах."""
        return sum(1 for _ in iter_steps(self.nodes))
