"""Исполнение графа шагов: порядок, шаг, ветки, условие, цикл.

Что здесь считается контрактом рантайма:

- **порядок** — топологическая сортировка узлов верхнего уровня (алгоритм
  Кана, тай-брейк по индексу объявления): зависимость ``needs`` между
  единицами работы уважается, а среди готовых узлов первым идёт объявленный
  раньше;
- **fail-closed** — первый узел в статусе ``failed`` (или ``denied``/``paused``
  на паузе) останавливает граф: дальше ничего не запускается, а результат
  графа содержит ошибку и путь к виновному узлу;
- **max_steps** — счётчик растёт по фактически запущенным шагам (шаг внутри
  ветки и внутри итерации цикла считается отдельно); лимит графа проверяется
  до запуска шага;
- **персистенция** — после каждой единицы работы снимок графа пишется в
  ``turns.state["graph"]`` через :mod:`prokop.runs.state` (``save``/``load``):
  прогон можно прочитать из другого процесса и продолжить;
- **ленивый runtime** — ``runtime_factory`` вызывается на первом шаге; граф из
  ``when``/``wait`` без шагов работает без модели.

Шаг делегируется одним вызовом ``runtime.engine.delegate``, затем рантайм
ждёт завершения **конкретного** ``subagent_id``: сводки других детей
складываются в буфер и переиспользуются, порядок веток ``fan_out`` сохраняется.
Пауза (``wait``) и продолжение (``resume``) — отдельный слой
(:mod:`prokop.graph.state`).
"""

from __future__ import annotations

import asyncio
import heapq
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from prokop.graph.model import (
    FanOutOp,
    Graph,
    LoopOp,
    NodeOp,
    StepOp,
    WaitOp,
    WhenOp,
    children_of,
)
from prokop.graph.state import (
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
from prokop.graph.validate import validate_or_raise
from prokop.logging_setup import get_logger
from prokop.subagents.config import SubagentsConfig
from prokop.subagents.tree import TREE_EXHAUSTED_MESSAGE
from prokop.subagents.verify import VerifyVerdict, format_verify_block

log = get_logger("graph.runner")

#: Статусы узла.
DONE = "done"
FAILED = "failed"
SKIPPED = "skipped"
PAUSED = "paused"
DENIED = "denied"
NODE_STATUSES = (DONE, FAILED, SKIPPED, PAUSED, DENIED)

#: Статусы графа.
RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_FAILED = "failed"
RUN_PAUSED = "paused"
RUN_DENIED = "denied"
RUN_STATUSES = (RUN_RUNNING, RUN_DONE, RUN_FAILED, RUN_PAUSED, RUN_DENIED)

#: Код возврата процесса, когда граф встал на паузу (совпадает с CLI).
EXIT_PAUSED = 3
#: Код возврата при ошибке графа.
EXIT_FAILED = 1

#: Имена, доступные предикату ``when``/``loop`` кроме ``ctx``.
_PREDICATE_NAMES: dict[str, Any] = {
    "all": all,
    "any": any,
    "bool": bool,
    "float": float,
    "int": int,
    "len": len,
    "max": max,
    "min": min,
    "str": str,
    "sum": sum,
}


class GraphRunError(RuntimeError):
    """Граф нельзя исполнить: нет рантайма, порядок не определён."""


class BashConditionError(RuntimeError):
    """Условие ``until_bash`` не исполнено: политика, сборка или запуск команды."""


def _command_text(command: Any) -> str:
    """Текст команды условия для политики и журнала (argv → строка)."""
    if isinstance(command, str):
        return command.strip()
    if isinstance(command, (list, tuple)):
        return " ".join(str(part) for part in command)
    return str(command)


class _Completions:
    """Сводки детей одного прогона: один насос, адресация по ``subagent_id``.

    Очередь завершений у runtime общая, а шаг ждёт **свою** сводку. Насос
    забирает всё, что приходит, и раскладывает по идентификаторам; ожидающие
    просыпаются по событию, а не по таймауту — поэтому параллельные ветки не
    «съедают» сводки друг друга.

    Если движок прислал сводку без идентификатора (старый движок или сторонний
    runtime), она попадает в список «сирот» и выдаётся ожидающему шагу по паре
    (цель, контекст): у графа эти значения уникальны для шага. Основной путь —
    по id, страховка нужна, чтобы прогон не вставал намертво.
    """

    def __init__(self, runtime: Any, clock: Callable[[], float]) -> None:
        self._runtime = runtime
        self._clock = clock
        self._items: dict[str, list[Any]] = {}
        self._orphans: list[Any] = []
        self._event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._closed = False

    def start(self) -> None:
        """Запустить насос (один раз на прогон)."""
        if self._task is None and not self._closed:
            self._task = asyncio.create_task(self._pump())

    async def _pump(self) -> None:
        while not self._closed:
            completion = await self._runtime.wait_completion(None)
            if completion is None:
                continue
            key = str(getattr(completion, "subagent_id", "") or "")
            if key:
                self._items.setdefault(key, []).append(completion)
            else:
                self._orphans.append(completion)
            self._event.set()

    def _take_orphan(self, goal: str, context: str) -> Any | None:
        """Сводка без id: ищем по паре (цель, контекст), затем единственную безадресную."""
        if goal:
            for index, item in enumerate(self._orphans):
                if str(getattr(item, "goal", "") or "") != goal:
                    continue
                if str(getattr(item, "context", "") or "") != context:
                    continue
                return self._orphans.pop(index)
        if len(self._orphans) == 1:
            return self._orphans.pop(0)
        return None

    async def get(
        self,
        subagent_id: str,
        deadline: float | None,
        *,
        goal: str = "",
        context: str = "",
    ) -> Any:
        """Дождаться сводки ребёнка; ``None`` — истёк срок или прогон закрыт."""
        while True:
            bucket = self._items.get(subagent_id)
            if bucket:
                return bucket.pop(0)
            orphan = self._take_orphan(goal, context)
            if orphan is not None:
                # Адресуем найденную сводку ожидаемому id: снимок и логи сходятся.
                try:
                    orphan.subagent_id = subagent_id
                except AttributeError:  # чужой неизменяемый объект — id остаётся его
                    log.debug("сводка без subagent_id: объект не изменяем")
                return orphan
            if self._closed:
                return None
            timeout = None if deadline is None else max(0.0, deadline - self._clock())
            if timeout is not None and timeout <= 0:
                return None
            self._event.clear()
            try:
                await asyncio.wait_for(self._event.wait(), timeout)
            except TimeoutError:
                return None

    async def close(self) -> None:
        """Остановить насос: прогон закончен, новые сводки не нужны."""
        self._closed = True
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # noqa: BLE001 — закрытие не должно ронять прогон
                log.debug("насос сводок завершился с ошибкой: %s", exc)


@dataclass
class NodeResult:
    """Результат узла: статус, сводка, ошибка и вложенные ветки."""

    id: str
    kind: str
    status: str = DONE
    summary: str = ""
    error: str = ""
    subagent_id: str = ""
    elapsed: float = 0.0
    iterations: int = 0
    branches: tuple[NodeResult, ...] = ()
    #: Вердикт проверки сводки; ``None`` — проверки не было (режим ``off``).
    verified: bool | None = None
    #: Режим вердикта (``self``/``reviewer``); пусто — проверки не было.
    verify_mode: str = ""
    #: Замечания проверяющего.
    verify_issues: tuple[str, ...] = ()
    #: Предложенная проверяющим правка.
    verify_correction: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Плоский снимок для ``turns.state`` (ветки — рекурсивно)."""
        data: dict[str, Any] = {
            "id": self.id,
            "kind": self.kind,
            "status": self.status,
            "summary": self.summary,
            "error": self.error,
            "subagent_id": self.subagent_id,
            "iterations": self.iterations,
            "branches": [branch.to_dict() for branch in self.branches],
        }
        if self.verified is not None:
            data["verified"] = self.verified
            data["verify_mode"] = self.verify_mode
            data["verify_issues"] = list(self.verify_issues)
            data["verify_correction"] = self.verify_correction
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NodeResult:
        raw_verified = data.get("verified")
        return cls(
            id=str(data.get("id", "")),
            kind=str(data.get("kind", "")),
            status=str(data.get("status", DONE)),
            summary=str(data.get("summary") or ""),
            error=str(data.get("error") or ""),
            subagent_id=str(data.get("subagent_id") or ""),
            iterations=int(data.get("iterations") or 0),
            branches=tuple(
                cls.from_dict(item)
                for item in data.get("branches") or []
                if isinstance(item, dict)
            ),
            verified=None if raw_verified is None else bool(raw_verified),
            verify_mode=str(data.get("verify_mode") or ""),
            verify_issues=tuple(
                str(issue) for issue in data.get("verify_issues") or []
            ),
            verify_correction=str(data.get("verify_correction") or ""),
        )


@dataclass
class GraphContext:
    """Видимое предикатам состояние прогона: результаты узлов и переменные."""

    graph_name: str = ""
    run_id: str = ""
    results: dict[str, NodeResult] = field(default_factory=dict)
    vars: dict[str, Any] = field(default_factory=dict)

    def result(self, node_id: str) -> NodeResult | None:
        """Результат узла (``None`` — узел ещё не исполнялся)."""
        return self.results.get(node_id)

    def status(self, node_id: str) -> str:
        """Статус узла; неисполненный узел — ``skipped``."""
        node = self.results.get(node_id)
        return node.status if node is not None else SKIPPED

    def done(self, node_id: str) -> bool:
        """Узел завершился успешно."""
        return self.status(node_id) == DONE

    def summary(self, node_id: str) -> str:
        """Сводка узла (пустая, если узла ещё не было)."""
        node = self.results.get(node_id)
        return node.summary if node is not None else ""


@dataclass
class GraphResult:
    """Итог прогона: статус, счётчики, результаты узлов и гейт паузы."""

    status: str
    run_id: str
    graph_name: str
    structure_hash: str
    steps: int = 0
    nodes: tuple[NodeResult, ...] = ()
    gate_id: str | None = None
    paused_at: str = ""
    error: str = ""

    @property
    def exit_code(self) -> int:
        """Код возврата процесса: 0 — успех, 3 — пауза, 1 — ошибка."""
        if self.status == RUN_PAUSED:
            return EXIT_PAUSED
        if self.status == RUN_DONE:
            return 0
        return EXIT_FAILED

    @property
    def node_statuses(self) -> dict[str, str]:
        """Статусы всех исполненных узлов (для отчёта)."""
        return {node.id: node.status for node in self.nodes}


@dataclass(frozen=True)
class Unit:
    """Единица плана: узел верхнего уровня и его индекс объявления."""

    index: int
    op: NodeOp


def _walk(nodes: Iterable[NodeOp]) -> Iterable[NodeOp]:
    """Обойти узлы, спускаясь в контейнеры."""
    for op in nodes:
        yield op
        yield from _walk(children_of(op))


def plan(graph: Graph) -> tuple[Unit, ...]:
    """Порядок исполнения: Кан по ``needs``, тай-брейк по индексу объявления."""
    ops = tuple(graph.nodes)
    owner: dict[str, int] = {}
    for index, op in enumerate(ops):
        for node in _walk((op,)):
            owner.setdefault(node.id, index)

    deps: dict[int, set[int]] = {i: set() for i in range(len(ops))}
    dependents: dict[int, set[int]] = {i: set() for i in range(len(ops))}
    for index, op in enumerate(ops):
        for node in _walk((op,)):
            needs = node.needs if isinstance(node.needs, tuple) else ()
            for need in needs:
                source = owner.get(need)
                if source is None or source == index:
                    continue
                deps[index].add(source)
                dependents[source].add(index)

    ready = [index for index in range(len(ops)) if not deps[index]]
    heapq.heapify(ready)
    order: list[int] = []
    while ready:
        index = heapq.heappop(ready)
        order.append(index)
        for dependent in sorted(dependents[index]):
            deps[dependent].discard(index)
            if not deps[dependent]:
                heapq.heappush(ready, dependent)
    if len(order) != len(ops):
        raise GraphRunError("цикл зависимостей верхнего уровня: порядок не определён")
    return tuple(Unit(index=index, op=ops[index]) for index in order)


def compile_predicate(value: Any, *, where: str) -> Callable[[GraphContext], bool]:
    """Предикат ``when``/``loop``: функция или выражение над ``ctx``.

    Строка вычисляется в ограниченном пространстве имён: доступны только
    ``ctx`` и несколько безопасных встроенных функций. Граф — это код проекта,
    поэтому выражение не опаснее самого файла графа, но лишние имена не нужны.
    """
    if callable(value):
        return value
    if isinstance(value, str) and value.strip():
        code = compile(value, f"<{where}>", "eval")

        def predicate(ctx: GraphContext) -> bool:
            return bool(eval(code, {"__builtins__": {}, **_PREDICATE_NAMES}, {"ctx": ctx}))

        return predicate
    raise ValueError(f"{where}: предикат должен быть строкой или функцией, получено {value!r}")


class GraphRunner:
    """Исполнитель графа поверх ``runtime`` (делегирование) и ``state.db``."""

    def __init__(
        self,
        runtime_factory: Callable[[], Any] | None = None,
        *,
        store: Any | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        gate_store: Any | None = None,
        config: Any | None = None,
        source: str = "",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runtime_factory = runtime_factory
        self._runtime: Any | None = None
        self.store = store
        self.run_id = run_id or uuid.uuid4().hex
        self.session_id = session_id
        self._gate_store = gate_store
        self.config = config
        #: Откуда граф взят (путь к файлу) — попадает в снимок для ``resume``.
        self.source = source
        self.clock = clock
        self._graph: Graph | None = None
        self._steps = 0
        self._done: set[str] = set()
        self._saved_results: dict[str, NodeResult] = {}
        self._results: list[NodeResult] = []
        self._ctx = GraphContext(run_id=self.run_id)
        self._completions: _Completions | None = None
        self._completions_runtime: Any | None = None
        #: Общий семафор прогона: пик детей ограничен и для вложенных ``fan_out``.
        self._semaphore: asyncio.Semaphore | None = None
        self._paused_gate: str | None = None
        self._pause_node = ""

    # --- публичное API -------------------------------------------------------

    async def run(self, graph: Graph) -> GraphResult:
        """Исполнить граф с начала; вернуть итог прогона."""
        validate_or_raise(graph)
        self._prepare(graph)
        return await self._run_plan(graph)

    async def resume(self, graph: Graph, run_id: str | None = None) -> GraphResult:
        """Продолжить паузу: снимок, сверка ``structure_hash``, доигрывание плана."""
        validate_or_raise(graph)
        target = run_id or self.run_id
        if self.store is None:
            raise ResumeRejected("нет хранилища состояния: продолжение невозможно")
        snapshot = load_snapshot(self.store, target)
        if snapshot is None:
            raise ResumeRejected(f"нет состояния графа: {target}")
        require_match(snapshot, graph)
        require_resumable(snapshot)
        self.run_id = snapshot.run_id or target
        if snapshot.session_id:
            self.session_id = snapshot.session_id
        if snapshot.source:
            self.source = snapshot.source
        self._prepare(graph)
        self._restore(snapshot)
        return await self._run_plan(graph)

    # --- подготовка ----------------------------------------------------------

    def _prepare(self, graph: Graph) -> None:
        """Сбросить состояние прогона под конкретный граф."""
        self._graph = graph
        self._steps = 0
        self._done = set()
        self._saved_results = {}
        self._results = []
        self._completions = None
        self._completions_runtime = None
        self._semaphore = None
        self._paused_gate = None
        self._pause_node = ""
        self._ctx = GraphContext(graph_name=graph.name, run_id=self.run_id)

    def _runtime_instance(self) -> Any:
        """Runtime по требованию: на первом шаге, а не при создании раннера."""
        if self._runtime is None:
            if self._runtime_factory is None:
                raise GraphRunError("рантайм не задан: граф содержит шаги")
            self._runtime = self._runtime_factory()
        return self._runtime

    def _max_children(self) -> int:
        """Потолок детей из конфигурации (секция ``subagents``)."""
        section: Any = self.config
        if section is not None and not hasattr(section, "max_children"):
            section = getattr(section, "subagents", None)
        if section is None and self._runtime is not None:
            runtime_config = getattr(self._runtime, "config", None)
            section = getattr(runtime_config, "subagents", None)
        if section is None:
            return SubagentsConfig().max_children
        try:
            return max(1, int(getattr(section, "max_children", 4) or 4))
        except (TypeError, ValueError):
            return SubagentsConfig().max_children

    def _effective_limit(self, limit: int) -> int:
        """Сколько веток ``fan_out`` идёт одновременно: ``min(limit, max_children)``."""
        try:
            value = int(limit)
        except (TypeError, ValueError):
            value = 1
        return max(1, min(value, self._max_children()))

    # --- исполнение ----------------------------------------------------------

    async def _run_plan(self, graph: Graph) -> GraphResult:
        """Пройти план до первой остановки (успех, ошибка, пауза, отказ)."""
        try:
            for unit in plan(graph):
                op = unit.op
                if op.id in self._done:
                    result = self._saved_results.get(op.id)
                    if result is not None and result.status == DONE:
                        continue
                result = await self._execute(op)
                if result.status == PAUSED:
                    return self._finish(
                        graph,
                        RUN_PAUSED,
                        paused_at=op.id,
                        gate_id=self._paused_gate,
                    )
                if result.status == DENIED:
                    return self._finish(graph, RUN_DENIED, error=result.error or "отклонено")
                if result.status == FAILED:
                    return self._finish(graph, RUN_FAILED, error=result.error or "шаг не выполнен")
                self._persist(graph, RUN_RUNNING)
            return self._finish(graph, RUN_DONE)
        finally:
            await self._close_completions()

    async def _close_completions(self) -> None:
        """Остановить насос сводок: прогон закончился."""
        if self._completions is not None:
            await self._completions.close()
            self._completions = None
            self._completions_runtime = None

    async def _execute(
        self,
        op: NodeOp,
        *,
        semaphore: asyncio.Semaphore | None = None,
        mark_done: bool = True,
    ) -> NodeResult:
        """Исполнить один узел и запомнить результат в контексте."""
        if mark_done and op.id in self._done:
            saved = self._saved_results.get(op.id)
            if saved is not None:
                return saved

        started = self.clock()
        if isinstance(op, StepOp):
            result = await self._run_step(op, semaphore=semaphore)
        elif isinstance(op, FanOutOp):
            result = await self._run_fan_out(op)
        elif isinstance(op, WhenOp):
            result = await self._run_when(op)
        elif isinstance(op, LoopOp):
            result = await self._run_loop(op)
        elif isinstance(op, WaitOp):
            result = await self._run_wait(op)
        else:  # pragma: no cover — все типы узлов покрыты
            result = NodeResult(op.id, "unknown", FAILED, error="неизвестный узел")
        result.elapsed = max(0.0, self.clock() - started)

        self._ctx.results[result.id] = result
        self._saved_results[result.id] = result
        # Повторное исполнение узла (продолжение, итерация цикла) заменяет
        # прошлую запись, а не добавляет вторую с тем же id.
        for index, existing in enumerate(self._results):
            if existing.id == result.id:
                self._results[index] = result
                break
        else:
            self._results.append(result)
        if mark_done and result.status == DONE:
            self._done.add(result.id)
        return result

    # --- шаг -----------------------------------------------------------------

    def _step_context(self, node: StepOp) -> str:
        """Контекст шага: собственный текст плюс сводки ``context_from``.

        К сводке зависимого шага добавляется блок проверки, если у него есть
        вердикт: отказ виден следующему шагу, но сам шаг не падает и его статус
        остаётся ``done``.
        """
        parts: list[str] = []
        if node.context:
            parts.append(node.context)
        for source in node.context_from:
            source_result = self._ctx.result(source)
            if source_result is None:
                continue
            if source_result.summary:
                parts.append(f"[{source}] {source_result.summary}")
            if source_result.verified is not None:
                verdict = VerifyVerdict(
                    ok=bool(source_result.verified),
                    issues=tuple(source_result.verify_issues),
                    corrected=(source_result.verify_correction or None),
                )
                block = format_verify_block(
                    source_result.verify_mode or "reviewer", verdict
                )
                if block:
                    parts.append(f"[{source}] {block}")
        return "\n\n".join(parts)

    async def _run_step(
        self, node: StepOp, *, semaphore: asyncio.Semaphore | None = None
    ) -> NodeResult:
        """Шаг: один ``delegate`` и ожидание именно его ``subagent_id``."""
        graph = self._graph
        limit = graph.max_steps if graph is not None else 0
        if self._steps >= limit:
            self._persist(graph, RUN_RUNNING)
            return NodeResult(
                node.id,
                "step",
                FAILED,
                error=f"исчерпан max_steps ({limit}): шаг не запускался",
            )
        self._steps += 1
        try:
            runtime = self._runtime_instance()
        except GraphRunError as exc:
            return NodeResult(node.id, "step", FAILED, error=str(exc))

        context = self._step_context(node)
        if semaphore is None:
            return await self._delegate_step(node, runtime, context)
        async with semaphore:
            return await self._delegate_step(node, runtime, context)

    async def _delegate_step(self, node: StepOp, runtime: Any, context: str) -> NodeResult:
        """Вызвать делегирование и дождаться сводки конкретного ребёнка."""
        try:
            receipt = await runtime.engine.delegate(
                goal=node.goal, context=context, role=node.role
            )
        except Exception as exc:  # noqa: BLE001 — сбой движка останавливает граф
            return self._failed(node, f"делегирование отклонено: {exc}")

        if not isinstance(receipt, dict) or not receipt.get("ok"):
            error = ""
            if isinstance(receipt, dict):
                error = str(receipt.get("error") or "")
            return self._failed(node, error or "делегирование отклонено")

        ids = receipt.get("subagent_ids")
        if not ids and receipt.get("delegation_id"):
            ids = [receipt.get("delegation_id")]
        subagent_id = str(ids[0]) if ids else ""
        if not subagent_id:
            return self._failed(node, "движок не вернул subagent_id")

        completion = await self._await_subagent(runtime, subagent_id, node, context)
        if completion is None:
            return self._failed(node, f"субагент {subagent_id} не ответил вовремя")

        status = str(getattr(completion, "status", "") or "")
        summary = str(getattr(completion, "summary", "") or "")
        error = str(getattr(completion, "error", "") or "")
        if status == DONE:
            return NodeResult(
                node.id,
                "step",
                DONE,
                summary=summary,
                subagent_id=subagent_id,
                verified=getattr(completion, "verified", None),
                verify_mode=str(getattr(completion, "verify_mode", "") or ""),
                verify_issues=tuple(
                    getattr(completion, "verify_issues", ()) or ()
                ),
                verify_correction=str(
                    getattr(completion, "verify_correction", "") or ""
                ),
            )
        if status == "truncated":
            return self._failed(node, TREE_EXHAUSTED_MESSAGE, subagent_id=subagent_id)
        return self._failed(
            node, error or f"субагент {subagent_id} в статусе {status or 'unknown'}",
            subagent_id=subagent_id,
        )

    async def _await_subagent(
        self, runtime: Any, subagent_id: str, node: NodeOp, context: str = ""
    ) -> Any:
        """Дождаться сводки конкретного ребёнка (насос — общий на прогон).

        ``goal``/``context`` нужны только для страховки: если движок прислал
        сводку без ``subagent_id``, насос найдёт её по паре (цель, контекст).
        """
        timeout = getattr(node, "timeout", None)
        deadline = None if timeout is None else self.clock() + float(timeout)
        return await self._completion_box(runtime).get(
            subagent_id,
            deadline,
            goal=str(getattr(node, "goal", "") or ""),
            context=context,
        )

    def _completion_box(self, runtime: Any) -> _Completions:
        """Насос сводок для текущего runtime (создаётся лениво)."""
        if self._completions is None or self._completions_runtime is not runtime:
            self._completions = _Completions(runtime, self.clock)
            self._completions_runtime = runtime
        self._completions.start()
        return self._completions

    def _failed(self, node: NodeOp, error: str, *, subagent_id: str = "") -> NodeResult:
        """Узел ``failed``: исчерпанный бюджет дерева важнее текста ошибки."""
        tree = getattr(self._runtime, "tree", None)
        if tree is not None and getattr(tree, "exhausted", False):
            error = TREE_EXHAUSTED_MESSAGE
        return NodeResult(node.id, "step", FAILED, error=error, subagent_id=subagent_id)

    # --- ветки ---------------------------------------------------------------

    async def _run_fan_out(self, node: FanOutOp) -> NodeResult:
        """Ветки параллельно под общим семафором прогона; порядок — как объявлено.

        Семафор один на прогон: его ёмкость задаёт первый ``fan_out``
        (``min(limit, max_children)``), поэтому вложенный ``fan_out`` не
        поднимает пик детей выше потолка. Свой ``limit`` узла соблюдается
        нарезкой веток на партии: одновременно стартует не больше ``limit``
        веток этого узла.
        """
        limit = self._effective_limit(node.limit)
        semaphore = self._run_semaphore(limit)

        async def run_branch(index: int, branch: tuple[NodeOp, ...]) -> NodeResult:
            results: list[NodeResult] = []
            for op in branch:
                result = await self._execute(op, semaphore=semaphore)
                results.append(result)
                if result.status != DONE:
                    break
            status = DONE if all(item.status == DONE for item in results) else FAILED
            error = next((item.error for item in results if item.error), "")
            return NodeResult(
                id=f"{node.id}#{index}",
                kind="branch",
                status=status,
                summary="; ".join(f"{item.id}: {item.status}" for item in results),
                error=error,
                branches=tuple(results),
            )

        branches: list[NodeResult] = []
        for start in range(0, len(node.branches), limit):
            batch = node.branches[start : start + limit]
            branches.extend(
                await asyncio.gather(
                    *(
                        run_branch(start + offset, branch)
                        for offset, branch in enumerate(batch)
                    )
                )
            )
        failed = [branch for branch in branches if branch.status != DONE]
        return NodeResult(
            node.id,
            "fan_out",
            FAILED if failed else DONE,
            summary=f"веток: {len(branches)}, лимит: {limit}",
            error=failed[0].error if failed else "",
            branches=tuple(branches),
        )

    def _run_semaphore(self, limit: int) -> asyncio.Semaphore:
        """Семафор прогона: создаётся первым ``fan_out``, дальше общий."""
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(max(1, limit))
        return self._semaphore

    async def _run_when(self, node: WhenOp) -> NodeResult:
        """Ветвление по предикату; исключение в предикате — узел ``failed``."""
        try:
            predicate = compile_predicate(node.pred, where=f"when:{node.id}")
            verdict = bool(predicate(self._ctx))
        except Exception as exc:  # noqa: BLE001 — ошибка предиката останавливает граф
            return NodeResult(
                node.id, "when", FAILED, error=f"предикат не вычислен: {exc}"
            )

        branch = node.then if verdict else node.else_
        results: list[NodeResult] = []
        for op in branch:
            result = await self._execute(op)
            results.append(result)
            if result.status != DONE:
                break
        status = DONE if all(item.status == DONE for item in results) else results[-1].status
        error = next((item.error for item in results if item.error), "")
        return NodeResult(
            node.id,
            "when",
            status,
            summary=f"{'then' if verdict else 'else_'} ({node.pred})",
            error=error,
            branches=tuple(results),
        )

    # --- цикл ----------------------------------------------------------------

    async def _run_loop(self, node: LoopOp) -> NodeResult:
        """Тело цепочкой до ``until``/``until_bash`` или исчерпания итераций."""
        graph = self._graph
        iterations = 0
        history: list[NodeResult] = []
        while iterations < node.max_iterations:
            iterations += 1
            for op in node.body:
                result = await self._execute(op, mark_done=False)
                history.append(result)
                if result.status != DONE:
                    return NodeResult(
                        node.id,
                        "loop",
                        result.status,
                        summary=f"итерация {iterations}",
                        error=result.error,
                        iterations=iterations,
                        branches=tuple(history),
                    )
            if node.until_bash:
                try:
                    code, _output = await self._run_bash(node.until_bash)
                except BashConditionError as exc:
                    return NodeResult(
                        node.id,
                        "loop",
                        FAILED,
                        error=str(exc),
                        iterations=iterations,
                        branches=tuple(history),
                    )
                if code == 0:
                    return NodeResult(
                        node.id,
                        "loop",
                        DONE,
                        summary=f"until_bash: {node.until_bash} (итерация {iterations})",
                        iterations=iterations,
                        branches=tuple(history),
                    )
                continue
            if node.until:
                try:
                    predicate = compile_predicate(node.until, where=f"loop:{node.id}")
                    verdict = bool(predicate(self._ctx))
                except Exception as exc:  # noqa: BLE001 — ошибка условия останавливает граф
                    return NodeResult(
                        node.id,
                        "loop",
                        FAILED,
                        error=f"условие не вычислено: {exc}",
                        iterations=iterations,
                        branches=tuple(history),
                    )
                if verdict:
                    return NodeResult(
                        node.id,
                        "loop",
                        DONE,
                        summary=f"until: {node.until} (итерация {iterations})",
                        iterations=iterations,
                        branches=tuple(history),
                    )
                continue
            # Условия нет — граф не должен был дойти сюда (валидатор), но
            # fail-closed важнее: цикл без условия не исполняется.
            return NodeResult(
                node.id,
                "loop",
                FAILED,
                error="loop_needs_condition: у цикла нет until/until_bash",
                iterations=iterations,
                branches=tuple(history),
            )
        if graph is not None:
            self._persist(graph, RUN_RUNNING)
        return NodeResult(
            node.id,
            "loop",
            FAILED,
            error="loop.exhausted",
            summary=f"итераций: {iterations}, условие не выполнено",
            iterations=iterations,
            branches=tuple(history),
        )

    async def _run_bash(self, command: Any) -> tuple[int, str]:
        """Условие ``until_bash``: команда без оболочки, только код возврата.

        Команда проходит ту же политику, что и инструмент ``run_command``:
        решение пишется в журнал безопасности (с замаскированным предметом),
        ``DENY`` и ``ASK`` не исполняются — условие не вычислено.
        """
        text = _command_text(command)
        from dataclasses import replace as dataclass_replace

        from prokop.security.audit import get_audit
        from prokop.security.policy import Decision, get_policy
        from prokop.security.redact import mask_text

        decision = get_policy().check_command(text)
        get_audit().record(
            dataclass_replace(decision, subject=mask_text(decision.subject)),
            source="graph:until_bash",
        )
        if decision.decision is Decision.DENY:
            raise BashConditionError(
                f"команда условия запрещена политикой: {decision.reason}"
            )
        if decision.decision is Decision.ASK:
            raise BashConditionError(
                "команда условия требует подтверждения и не исполняется в условии цикла"
            )

        try:
            from prokop.backends import resolve_backend
            from prokop.backends.config import backend_config_from_dict
            from prokop.tools.command import parse_argv, resolve_cwd

            argv = parse_argv(command)
            directory = resolve_cwd(None)
        except Exception as exc:  # noqa: BLE001 — команда условия не собралась
            raise BashConditionError(f"условие не собирается: {exc}") from exc

        def execute() -> tuple[int, str]:
            backend = resolve_backend(
                backend_config_from_dict({"workdir": str(directory), "timeout": 60.0})
            )
            result = backend.run_argv(argv, cwd=str(directory), timeout=60.0)
            return int(result.exit_code), str(result.output or "")

        try:
            return await asyncio.to_thread(execute)
        except Exception as exc:  # noqa: BLE001 — бэкенд не смог запустить команду
            raise BashConditionError(f"условие не исполнилось: {exc}") from exc

    # --- пауза ---------------------------------------------------------------

    async def _run_wait(self, node: WaitOp) -> NodeResult:
        """Пауза до ответа человека (гейт ``wait:<id>``, продолжение — ``resume``)."""
        gate_store = self._gate_store_for_wait()
        if gate_store is None:
            return NodeResult(
                node.id,
                "wait",
                FAILED,
                error="пауза недоступна: не задано хранилище гейтов",
            )
        gate_id = gate_store.create(
            turn_id=self.run_id,
            session_id=self.session_id,
            tool_name="wait",
            tool_call_id=f"wait:{node.id}",
            subject=node.attention,
            reason=node.reason,
            trigger="attention",
        )
        gate = gate_store.get(gate_id) or {}
        status = str(gate.get("status") or "")
        if status == "approved":
            return NodeResult(node.id, "wait", DONE, summary=f"одобрено: {gate_id}")
        if status == "denied":
            return NodeResult(node.id, "wait", DENIED, error=f"пауза отклонена: {gate_id}")
        if status in ("cancelled", "expired"):
            return NodeResult(node.id, "wait", FAILED, error=f"гейт {status}: {gate_id}")
        self._paused_gate = gate_id
        self._pause_node = node.id
        return NodeResult(
            node.id,
            "wait",
            PAUSED,
            summary=f"ожидает ответа: {node.attention or 'человек'}",
            error="",
            subagent_id=gate_id,
        )

    def _gate_store_for_wait(self) -> Any | None:
        """Хранилище гейтов: явное или поверх того же ``state.db``."""
        if self._gate_store is not None:
            return self._gate_store
        if self.store is None:
            return None
        from prokop.gates.store import GateStore

        self._gate_store = GateStore(self.store)
        return self._gate_store

    # --- состояние -----------------------------------------------------------

    def _snapshot(
        self, graph: Graph, status: str, *, gate_id: str = "", paused_at: str = ""
    ) -> GraphSnapshot:
        """Снимок прогона под запись в ``turns.state['graph']``."""
        return GraphSnapshot(
            run_id=self.run_id,
            name=graph.name,
            structure_hash=graph.structure_hash(),
            status=status,
            steps=self._steps,
            done=tuple(sorted(self._done)),
            results={
                node_id: result.to_dict()
                for node_id, result in self._saved_results.items()
            },
            gate_id=gate_id,
            paused_at=paused_at,
            session_id=self.session_id,
            source=self.source,
        )

    def _persist(
        self, graph: Graph | None, status: str, *, gate_id: str = "", paused_at: str = ""
    ) -> None:
        """Записать снимок графа в ``turns.state`` (если задан ``store``)."""
        if self.store is None or graph is None:
            return
        save_snapshot(
            self.store, self._snapshot(graph, status, gate_id=gate_id, paused_at=paused_at)
        )

    def _restore(self, snapshot: GraphSnapshot) -> None:
        """Поднять счётчики и результаты узлов из снимка (продолжение)."""
        self._steps = int(snapshot.steps)
        self._done = set(snapshot.done)
        self._saved_results = {
            node_id: NodeResult.from_dict(data)
            for node_id, data in snapshot.results.items()
            if isinstance(data, dict)
        }
        self._results = list(self._saved_results.values())
        self._ctx = GraphContext(graph_name=self._graph.name if self._graph else "",
                                 run_id=self.run_id)
        self._ctx.results.update(self._saved_results)
        self._paused_gate = None
        self._pause_node = ""

    def _finish(
        self,
        graph: Graph,
        status: str,
        *,
        error: str = "",
        gate_id: str | None = None,
        paused_at: str = "",
    ) -> GraphResult:
        """Собрать итог прогона и записать финальный снимок."""
        gate_id = gate_id or (self._paused_gate if status == RUN_PAUSED else None)
        self._persist(graph, status, gate_id=gate_id or "", paused_at=paused_at)
        return GraphResult(
            status=status,
            run_id=self.run_id,
            graph_name=graph.name,
            structure_hash=graph.structure_hash(),
            steps=self._steps,
            nodes=tuple(self._results),
            gate_id=gate_id,
            paused_at=paused_at,
            error=error,
        )


__all__ = [
    "DENIED",
    "DONE",
    "EXIT_FAILED",
    "EXIT_PAUSED",
    "FAILED",
    "PAUSED",
    "RUN_DENIED",
    "RUN_DONE",
    "RUN_FAILED",
    "RUN_PAUSED",
    "RUN_RUNNING",
    "RUN_STATUSES",
    "SKIPPED",
    "GraphContext",
    "GraphResult",
    "GraphRunError",
    "GraphRunner",
    "NodeResult",
    "Unit",
    "compile_predicate",
    "plan",
]
