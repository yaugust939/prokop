"""Тесты раннера графа: порядок, шаг, ветки, условие, цикл, лимиты.

Модель подменена фейковым runtime: он фиксирует порядок делегирований, пик
одновременных детей и отдаёт сводки через очередь завершений — это позволяет
проверить именно поведение раннера, не поднимая провайдера.

Что проверяется фактом:

- порядок исполнения (декларация и ``needs``);
- fail-closed: после первого ``failed`` граф не идёт дальше;
- ``fan_out``: пик не выше лимита, порядок веток и результатов сохранён;
- ``when``: предикат над ``ctx``, исключение в предикате роняет узел;
- ``loop``: ``until``/``until_bash``, исчерпание ``max_iterations``;
- ``max_steps``, ленивый runtime, ``tree.exhausted``;
- персистенция снимка в ``turns.state["graph"]``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from prokop.config import Config
from prokop.graph import Graph, fan_out, loop, when
from prokop.graph import step as make_step
from prokop.graph.runner import (
    DONE,
    EXIT_FAILED,
    EXIT_PAUSED,
    FAILED,
    RUN_DONE,
    RUN_FAILED,
    RUN_PAUSED,
    GraphContext,
    GraphResult,
    GraphRunError,
    GraphRunner,
    NodeResult,
    compile_predicate,
    plan,
)
from prokop.graph.validate import ValidationError
from prokop.providers.profile import ProviderProfile
from prokop.runs.state import load as load_turn
from prokop.security import audit as audit_module
from prokop.security import policy as policy_module
from prokop.security.policy import SecurityPolicy
from prokop.store.sessions import SessionStore
from prokop.subagents.model import SubagentResult
from prokop.subagents.runtime import SessionRuntime
from prokop.subagents.tree import TREE_EXHAUSTED_MESSAGE
from prokop.transport.base import ModelResponse, ModelTransport, TransportConfig

FIXTURES = Path(__file__).parent / "fixtures" / "graph"

#: Профиль без сети: транспорт подменён в тестах живого runtime.
LIVE_PROFILE = ProviderProfile(name="fake-live")


def load_fixture(name: str) -> Graph:
    """Собрать граф из файла-фикстуры ``tests/fixtures/graph/<name>.py``."""
    path = FIXTURES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"graph_fixture_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


def node_of(result: GraphResult, node_id: str) -> NodeResult:
    """Результат узла по идентификатору (ветки — не в списке верхнего уровня)."""
    return next(node for node in result.nodes if node.id == node_id)


# --- фейковый runtime -----------------------------------------------------


class FakeEngine:
    """Движок делегирования: помнит вызовы, считает пик и отдаёт сводки."""

    def __init__(
        self,
        *,
        delay: float = 0.0,
        fail_goals: tuple[str, ...] = (),
        reject: str | None = None,
        before_complete: Callable[[str, str], None] | None = None,
        max_children: int | None = None,
    ) -> None:
        self.delay = delay
        self.fail_goals = set(fail_goals)
        self.reject = reject
        self.before_complete = before_complete
        #: Потолок одновременных детей: как реестр движка, отказ при переполнении.
        self.max_children = max_children
        self.calls: list[dict[str, str]] = []
        self.queue: asyncio.Queue[SubagentResult] = asyncio.Queue()
        self.active = 0
        self.peak = 0
        self._counter = 0

    async def delegate(
        self,
        *,
        goal: str | None = None,
        context: str = "",
        role: str = "leaf",
        tasks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        self.calls.append({"goal": goal or "", "context": context, "role": role})
        if self.reject is not None:
            return {"ok": False, "error": self.reject}
        if self.max_children is not None and self.active >= self.max_children:
            raise RuntimeError("реестр детей переполнен")
        self._counter += 1
        subagent_id = f"sa{self._counter}"
        self.active += 1
        self.peak = max(self.peak, self.active)
        asyncio.create_task(self._finish(goal or "", subagent_id))
        return {"ok": True, "delegation_id": subagent_id, "subagent_ids": [subagent_id]}

    async def _finish(self, goal: str, subagent_id: str) -> None:
        await asyncio.sleep(self.delay)
        self.active -= 1
        if self.before_complete is not None:
            # Готовим окружение условия до того, как раннер увидит сводку.
            self.before_complete(goal, subagent_id)
        failed = goal in self.fail_goals
        await self.queue.put(
            SubagentResult(
                goal=goal,
                status="failed" if failed else "done",
                summary=f"готово: {goal}",
                error="сбой ребёнка" if failed else None,
                subagent_id=subagent_id,
            )
        )


class FakeRuntime:
    """Runtime-контракт раннера: ``engine.delegate`` и ``wait_completion``."""

    def __init__(
        self,
        engine: FakeEngine,
        *,
        max_children: int = 4,
        tree_exhausted: bool = False,
    ) -> None:
        self.engine = engine
        self.config = SimpleNamespace(subagents=SimpleNamespace(max_children=max_children))
        self.tree = SimpleNamespace(exhausted=tree_exhausted)

    async def wait_completion(self, timeout: float | None = None) -> SubagentResult | None:
        if timeout is None:
            return await self.engine.queue.get()
        try:
            return await asyncio.wait_for(self.engine.queue.get(), timeout)
        except TimeoutError:
            return None


def run_graph(
    graph: Graph,
    *,
    engine: FakeEngine | None = None,
    runtime: FakeRuntime | None = None,
    **kwargs: Any,
) -> tuple[GraphResult, FakeEngine, GraphRunner]:
    """Исполнить граф под фейковым runtime (синхронный вход из pytest)."""
    engine = engine or (runtime.engine if runtime is not None else FakeEngine())
    runtime = runtime or FakeRuntime(engine)
    runner = GraphRunner(lambda: runtime, **kwargs)
    result = asyncio.run(runner.run(graph))
    return result, engine, runner


def checker(tmp_path: Path, marker: str = "done.flag") -> list[str]:
    """``until_bash``-команда, работающая и в Windows: python-скрипт проверки."""
    script = tmp_path / "check_marker.py"
    script.write_text(
        "import pathlib, sys\n"
        f"sys.exit(0 if pathlib.Path({marker!r}).exists() else 1)\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script)]


@pytest.fixture()
def store(home):
    session_store = SessionStore(home)
    yield session_store
    session_store.close()


# --- порядок --------------------------------------------------------------


def test_linear_runs_steps_in_declaration_order():
    graph = load_fixture("linear")
    result, engine, _ = run_graph(graph)
    assert result.status == RUN_DONE
    assert result.steps == 3
    assert result.exit_code == 0
    assert [call["goal"] for call in engine.calls] == [
        "Собрать план задачи",
        "Выполнить работу по плану",
        "Проверить результат",
    ]
    assert result.node_statuses == {"plan": DONE, "work": DONE, "verify": DONE}


def test_step_context_comes_from_node_context_and_context_from():
    _, engine, _ = run_graph(load_fixture("linear"))
    assert engine.calls[1]["context"] == "План из шага plan"

    graph = Graph(
        "g",
        [
            make_step("plan", "План"),
            make_step("work", "Работа", context="свой текст", context_from=("plan",)),
        ],
    )
    _, engine, _ = run_graph(graph)
    context = engine.calls[1]["context"]
    assert context.startswith("свой текст")
    assert "[plan] готово: План" in context


def test_plan_respects_needs_not_declaration_order():
    # Чистая проверка планировщика: валидатор такой граф не пропустит
    # (второй корень), но порядок зависимостей считается именно по Кана.
    graph = Graph(
        "g",
        [
            make_step("c", "Ц", needs=("b",)),
            make_step("a", "А", needs=()),
            make_step("b", "Б", needs=()),
        ],
    )
    assert [unit.op.id for unit in plan(graph)] == ["a", "b", "c"]


def test_plan_tie_break_uses_declaration_index():
    # Среди готовых узлов первым идёт объявленный раньше: c (индекс 0) раньше b.
    graph = Graph(
        "g",
        [
            make_step("c", "Ц", needs=("a",)),
            make_step("a", "А", needs=()),
            make_step("b", "Б", needs=()),
        ],
    )
    assert [unit.op.id for unit in plan(graph)] == ["a", "c", "b"]


def test_plan_rejects_cycle():
    graph = Graph(
        "g",
        [make_step("a", "А", needs=("b",)), make_step("b", "Б", needs=("a",))],
    )
    with pytest.raises(GraphRunError):
        plan(graph)


def test_run_rejects_invalid_graph_before_any_delegation():
    graph = load_fixture("bad_cycle")
    engine = FakeEngine()
    runner = GraphRunner(lambda: FakeRuntime(engine))
    with pytest.raises(ValidationError):
        asyncio.run(runner.run(graph))
    assert engine.calls == []


# --- fail-closed ----------------------------------------------------------


def test_failed_step_stops_the_graph():
    graph = Graph(
        "g",
        [
            make_step("one", "первый"),
            make_step("two", "второй"),
            make_step("three", "третий"),
        ],
    )
    result, engine, _ = run_graph(graph, engine=FakeEngine(fail_goals=("второй",)))
    assert result.status == RUN_FAILED
    assert result.exit_code == EXIT_FAILED
    assert result.steps == 2
    assert [call["goal"] for call in engine.calls] == ["первый", "второй"]
    assert "сбой ребёнка" in result.error
    assert result.node_statuses["two"] == FAILED
    assert "three" not in result.node_statuses


def test_tree_exhausted_stops_with_budget_message():
    result, engine, _ = run_graph(
        Graph("g", [make_step("one", "первый"), make_step("two", "второй")]),
        engine=FakeEngine(reject=TREE_EXHAUSTED_MESSAGE),
    )
    assert result.status == RUN_FAILED
    assert result.error == TREE_EXHAUSTED_MESSAGE
    assert len(engine.calls) == 1, "после исчерпания бюджета дерева граф стоит"


def test_exhausted_tree_overrides_plain_error():
    engine = FakeEngine(fail_goals=("первый",))
    runtime = FakeRuntime(engine, tree_exhausted=True)
    result, _, _ = run_graph(Graph("g", [make_step("one", "первый")]), runtime=runtime)
    assert result.status == RUN_FAILED
    assert result.error == TREE_EXHAUSTED_MESSAGE


def test_max_steps_counts_real_steps_and_stops(tmp_path, monkeypatch):
    # Валидатор считает шаги один раз (тело цикла — один шаг), а рантайм
    # считает фактические исполнения: лимит срабатывает на четвёртой итерации.
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    graph = Graph(
        "g",
        [
            loop(
                "fix",
                [make_step("attempt", "Правка")],
                until_bash=checker(tmp_path, "never.flag"),
                max_iterations=5,
            )
        ],
        max_steps=3,
    )
    result, engine, _ = run_graph(graph)
    assert result.status == RUN_FAILED
    assert result.steps == 3
    assert len(engine.calls) == 3
    assert "max_steps" in result.error


# --- fan_out --------------------------------------------------------------


def test_fan_out_peak_not_above_limit_and_branch_order_kept():
    graph = load_fixture("fanout")  # limit=2, ветки: [a1, a2] и [b1]
    result, engine, _ = run_graph(graph, engine=FakeEngine(delay=0.01))
    assert result.status == RUN_DONE
    assert engine.peak <= 2, f"пик одновременных детей: {engine.peak}"
    assert engine.peak == 2, "ветки должны идти параллельно в пределах лимита"

    split = node_of(result, "split")
    assert [branch.id for branch in split.branches] == ["split#0", "split#1"]
    first, second = split.branches
    assert [child.id for child in first.branches] == ["a1", "a2"]
    assert [child.id for child in second.branches] == ["b1"]
    goals = [call["goal"] for call in engine.calls]
    assert goals[0] == "Подготовить вход"
    assert goals[-1] == "Собрать результаты веток"
    assert goals.index("Ветка A, подготовка") < goals.index("Ветка A, работа")


def test_fan_out_effective_limit_uses_max_children():
    graph = load_fixture("fanout")
    runtime = FakeRuntime(FakeEngine(delay=0.01), max_children=1)
    result, engine, _ = run_graph(graph, runtime=runtime)
    assert result.status == RUN_DONE
    assert engine.peak == 1, "потолок детей из конфигурации важнее limit узла"


def test_fan_out_branch_failure_stops_graph():
    result, engine, _ = run_graph(
        load_fixture("fanout"), engine=FakeEngine(fail_goals=("Ветка B, работа",))
    )
    assert result.status == RUN_FAILED
    assert "Собрать результаты веток" not in [call["goal"] for call in engine.calls]
    assert node_of(result, "split").status == FAILED


# --- when -----------------------------------------------------------------


def test_when_true_runs_then_branch():
    result, engine, _ = run_graph(load_fixture("when"))
    assert result.status == RUN_DONE
    assert [call["goal"] for call in engine.calls] == [
        "Прочитать вход",
        "Разобрать успешный результат",
        "Зафиксировать итог",
    ]
    assert [child.id for child in node_of(result, "choice").branches] == ["good"]


def test_when_false_runs_else_branch():
    graph = Graph(
        "g",
        [
            make_step("start", "Старт"),
            when(
                "check",
                'ctx.status("start") == "failed"',
                then=[make_step("yes", "Да")],
                else_=[make_step("no", "Нет")],
            ),
            make_step("after", "После"),
        ],
    )
    result, engine, _ = run_graph(graph)
    assert result.status == RUN_DONE
    assert [call["goal"] for call in engine.calls] == ["Старт", "Нет", "После"]
    assert node_of(result, "check").summary.startswith("else_")


def test_when_predicate_callable_over_context():
    def predicate(ctx: GraphContext) -> bool:
        return ctx.done("start")

    graph = Graph(
        "g",
        [
            make_step("start", "Старт"),
            when("check", predicate, then=[make_step("yes", "Да")]),
        ],
    )
    result, engine, _ = run_graph(graph)
    assert result.status == RUN_DONE
    assert [call["goal"] for call in engine.calls] == ["Старт", "Да"]


def test_when_predicate_exception_fails_node_and_stops():
    graph = Graph(
        "g",
        [
            make_step("start", "Старт"),
            when("check", "1/0", then=[make_step("yes", "Да")]),
            make_step("after", "После"),
        ],
    )
    result, engine, _ = run_graph(graph)
    assert result.status == RUN_FAILED
    assert "предикат не вычислен" in result.error
    assert [call["goal"] for call in engine.calls] == ["Старт"]
    assert result.node_statuses["check"] == FAILED


def test_compile_predicate_accepts_string_and_callable():
    ctx = GraphContext(graph_name="g")
    ctx.results["a"] = NodeResult("a", "step", DONE, summary="готово")
    assert compile_predicate('ctx.status("a") == "done"', where="t")(ctx) is True
    assert compile_predicate(lambda c: c.done("a"), where="t")(ctx) is True
    with pytest.raises(ValueError):
        compile_predicate(None, where="t")


# --- loop -----------------------------------------------------------------


def _loop_graph(
    *,
    until: str | None = None,
    until_bash: Any = None,
    max_iterations: int = 5,
) -> Graph:
    return Graph(
        "g",
        [
            loop(
                "fix",
                [make_step("attempt", "Правка")],
                until=until,
                until_bash=until_bash,
                max_iterations=max_iterations,
            ),
        ],
        max_steps=50,
    )


def test_loop_until_bash_stops_on_exit_zero(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    marker = tmp_path / "done.flag"
    attempts = {"count": 0}

    def before_complete(goal: str, _sid: str) -> None:
        attempts["count"] += 1
        if attempts["count"] >= 2:
            marker.write_text("ok", encoding="utf-8")

    result, engine, _ = run_graph(
        _loop_graph(until_bash=checker(tmp_path)),
        engine=FakeEngine(before_complete=before_complete),
    )
    assert result.status == RUN_DONE
    node = node_of(result, "fix")
    assert node.status == DONE
    assert node.iterations == 2
    assert len(engine.calls) == 2


def test_loop_until_bash_stops_at_first_iteration(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    (tmp_path / "done.flag").write_text("", encoding="utf-8")
    result, engine, _ = run_graph(_loop_graph(until_bash=checker(tmp_path)))
    assert result.status == RUN_DONE
    assert node_of(result, "fix").iterations == 1
    assert len(engine.calls) == 1


def test_loop_until_bash_accepts_string_command(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    script = checker(tmp_path)
    (tmp_path / "done.flag").write_text("", encoding="utf-8")
    # Строка проходит через parse_argv: без shell-метасимволов это argv-список.
    command = f'"{script[0]}" "{script[1]}"'
    result, _, _ = run_graph(_loop_graph(until_bash=command))
    assert result.status == RUN_DONE
    assert node_of(result, "fix").iterations == 1


def test_loop_max_iterations_exhausted(tmp_path, monkeypatch):
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    result, engine, _ = run_graph(
        _loop_graph(until_bash=checker(tmp_path, "never.flag"), max_iterations=2)
    )
    assert result.status == RUN_FAILED
    assert result.error == "loop.exhausted"
    assert node_of(result, "fix").iterations == 2
    assert len(engine.calls) == 2


def test_loop_until_predicate_over_context():
    result, _, _ = run_graph(_loop_graph(until='ctx.status("attempt") == "done"'))
    assert result.status == RUN_DONE
    assert node_of(result, "fix").iterations == 1


def test_loop_body_failure_stops_graph():
    result, engine, _ = run_graph(
        _loop_graph(until="ctx.done('attempt')"),
        engine=FakeEngine(fail_goals=("Правка",)),
    )
    assert result.status == RUN_FAILED
    assert len(engine.calls) == 1
    assert node_of(result, "fix").status == FAILED


def test_loop_condition_error_fails_loop():
    result, _, _ = run_graph(_loop_graph(until="неизвестное_имя == 1"))
    assert result.status == RUN_FAILED
    assert "условие не вычислено" in result.error


# --- ленивый runtime и таймаут -------------------------------------------


def test_runtime_is_created_lazily_and_graph_without_steps_works():
    created: list[int] = []

    def factory() -> FakeRuntime:
        created.append(1)
        raise AssertionError("runtime не нужен графу без шагов")

    graph = Graph("g", [when("check", 'ctx.status("nope") == "skipped"', then=[])])
    result = asyncio.run(GraphRunner(factory).run(graph))
    assert result.status == RUN_DONE
    assert created == []


def test_step_timeout_fails_the_node():
    graph = Graph("g", [make_step("slow", "Долгий", timeout=0.01)], max_steps=10)
    result, engine, _ = run_graph(graph, engine=FakeEngine(delay=0.05))
    assert result.status == RUN_FAILED
    assert "не ответил вовремя" in result.error
    assert len(engine.calls) == 1


# --- живой SessionRuntime (без сети): сводка адресуется по subagent_id ------


class ScriptedTransport(ModelTransport):
    """Транспорт ребёнка без сети: один фиксированный ответ и счёт токенов."""

    def __init__(self, profile: ProviderProfile = LIVE_PROFILE, *, content: str = "итог шага"):
        super().__init__(profile)
        self.content = content
        self.calls = 0

    async def call(self, config: TransportConfig) -> ModelResponse:
        self.calls += 1
        return ModelResponse(content=self.content, tokens_in=5, tokens_out=2)


def live_runtime(*, max_children: int = 3) -> SessionRuntime:
    """Настоящий SessionRuntime с подменённым транспортом — без сети и ключей."""
    config = Config.from_dict(
        {
            "model": {"provider": "deepseek", "model": "deepseek-chat"},
            "subagents": {
                "enabled": True,
                "max_depth": 2,
                "max_children": max_children,
                "child_iteration_budget": 2,
            },
        }
    )
    return SessionRuntime(
        config,
        profile=LIVE_PROFILE,
        parent_model="deepseek-chat",
        transport_factory=lambda profile, api_key=None: ScriptedTransport(profile),
    )


async def run_on_runtime(graph: Graph, runtime: Any, timeout: float = 15.0) -> GraphResult:
    """Прогнать граф на живом runtime с жёстким сроком: зависание = провал теста."""
    runner = GraphRunner(lambda: runtime)
    try:
        return await asyncio.wait_for(runner.run(graph), timeout)
    finally:
        await runtime.aclose()


def test_graph_finishes_on_live_session_runtime():
    """Регресс M4: сводка без ``subagent_id`` вешала шаг, теперь движок её адресует."""
    graph = Graph(
        "live",
        [
            make_step("one", "Собери первое"),
            make_step("two", "Собери второе", context="Контекст второго шага"),
            make_step("three", "Собери третье"),
        ],
        max_steps=10,
    )
    runtime = live_runtime()
    result = asyncio.run(run_on_runtime(graph, runtime))

    assert result.status == RUN_DONE
    assert result.steps == 3
    assert result.node_statuses == {"one": DONE, "two": DONE, "three": DONE}
    assert [node.summary for node in result.nodes] == ["итог шага"] * 3
    assert all(node.subagent_id for node in result.nodes), "сводка пришла без subagent_id"
    assert len({node.subagent_id for node in result.nodes}) == 3
    assert runtime.snapshot()["spawned"] == 3


def test_live_runtime_fan_out_matches_summaries_to_branches():
    """Ветки не «съедают» сводки друг друга: у каждой свой результат и свой id."""
    graph = Graph(
        "live-fan",
        [
            fan_out(
                "split",
                [
                    [make_step("a", "Собери A")],
                    [make_step("b", "Собери B")],
                    [make_step("c", "Собери C")],
                ],
                limit=3,
            ),
        ],
        max_steps=10,
    )
    runtime = live_runtime()
    result = asyncio.run(run_on_runtime(graph, runtime))

    assert result.status == RUN_DONE
    assert result.steps == 3
    split = node_of(result, "split")
    steps = [branch.branches[0] for branch in split.branches]
    assert [step.id for step in steps] == ["a", "b", "c"]
    assert all(step.status == DONE for step in steps)
    assert all(step.subagent_id for step in steps)
    assert len({step.subagent_id for step in steps}) == 3
    assert runtime.snapshot()["spawned"] == 3


def test_graph_falls_back_to_goal_and_context_when_engine_drops_id():
    """Страховка раннера: движок не дал id — сводку находим по паре (цель, контекст)."""

    class IdlessEngine(FakeEngine):
        """Движок старого образца: сводка без ``subagent_id``."""

        async def _finish(self, goal: str, subagent_id: str) -> None:
            await asyncio.sleep(self.delay)
            self.active -= 1
            await self.queue.put(
                SubagentResult(goal=goal, status="done", summary=f"готово: {goal}")
            )

    graph = Graph(
        "fallback",
        [
            make_step("one", "Цель первая"),
            make_step("two", "Цель вторая", context="Контекст второй"),
        ],
        max_steps=10,
    )
    engine = IdlessEngine()
    result, _, _ = run_graph(graph, engine=engine)

    assert result.status == RUN_DONE
    assert [node.summary for node in result.nodes] == ["готово: Цель первая", "готово: Цель вторая"]
    assert [node.subagent_id for node in result.nodes] == ["sa1", "sa2"]


# --- персистенция ---------------------------------------------------------


def test_run_is_persisted_to_turn_state(store):
    graph = load_fixture("linear")
    result, _, _ = run_graph(graph, store=store, run_id="run-1", session_id="sess-1")
    assert result.status == RUN_DONE

    turn = load_turn(store, "run-1")
    assert turn is not None
    snapshot = turn.state["graph"]
    assert snapshot["name"] == "linear"
    assert snapshot["structure_hash"] == graph.structure_hash()
    assert snapshot["status"] == "done"
    assert snapshot["steps"] == 3
    assert sorted(snapshot["done"]) == ["plan", "verify", "work"]
    assert turn.status == "completed"


def test_failed_run_is_persisted_with_status(store):
    graph = Graph("g", [make_step("one", "первый")])
    result, _, _ = run_graph(
        graph,
        store=store,
        run_id="run-2",
        engine=FakeEngine(fail_goals=("первый",)),
    )
    assert result.status == RUN_FAILED
    turn = load_turn(store, "run-2")
    assert turn.state["graph"]["status"] == "failed"
    assert turn.status == "failed"


# --- результат ------------------------------------------------------------


def test_node_result_survives_dict_roundtrip():
    node = NodeResult(
        "split",
        "fan_out",
        DONE,
        summary="ветки",
        branches=(
            NodeResult("split#0", "branch", DONE, branches=(NodeResult("a", "step", DONE),)),
        ),
    )
    restored = NodeResult.from_dict(node.to_dict())
    assert restored.id == node.id
    assert restored.branches[0].branches[0].id == "a"
    assert restored.status == DONE


def test_exit_codes_by_status():
    def exit_code(status: str) -> int:
        return GraphResult(
            status=status, run_id="r", graph_name="g", structure_hash="h"
        ).exit_code

    assert exit_code(RUN_DONE) == 0
    assert exit_code(RUN_PAUSED) == EXIT_PAUSED == 3
    assert exit_code(RUN_FAILED) == EXIT_FAILED


# --- вложенный fan_out и общий семафор ------------------------------------


def test_nested_fan_out_keeps_peak_within_max_children():
    """Вложенный fan_out не поднимает пик: семафор общий на прогон."""
    graph = Graph(
        "g",
        [
            fan_out(
                "outer",
                [
                    [fan_out("inner_a", [[make_step("a1", "А1")], [make_step("a2", "А2")]], limit=2)],
                    [fan_out("inner_b", [[make_step("b1", "Б1")], [make_step("b2", "Б2")]], limit=2)],
                ],
                limit=2,
            )
        ],
        max_steps=20,
    )
    engine = FakeEngine(delay=0.01, max_children=2)
    result, engine, _ = run_graph(graph, runtime=FakeRuntime(engine, max_children=2))

    assert result.status == RUN_DONE, result.error
    assert engine.peak <= 2, f"пик детей: {engine.peak} при max_children=2"
    assert engine.peak == 2
    assert len(engine.calls) == 4


def test_nested_fan_out_with_lower_inner_limit_still_capped():
    graph = Graph(
        "g",
        [
            fan_out(
                "outer",
                [
                    [fan_out("inner", [[make_step("a1", "А1")], [make_step("a2", "А2")]], limit=1)],
                    [make_step("b1", "Б1")],
                ],
                limit=2,
            )
        ],
        max_steps=20,
    )
    engine = FakeEngine(delay=0.01, max_children=2)
    result, engine, _ = run_graph(graph, runtime=FakeRuntime(engine, max_children=2))
    assert result.status == RUN_DONE, result.error
    assert engine.peak <= 2


# --- until_bash и политика ------------------------------------------------


@pytest.fixture()
def sandbox_policy(home, monkeypatch):
    """Политика с deny-шаблоном и чистый журнал аудита профиля."""
    audit_module.reset_audit()
    monkeypatch.setattr(
        policy_module,
        "_policy",
        SecurityPolicy(command_deny=("*graph-marker*",)),
    )
    yield
    audit_module.reset_audit()


def audit_rows() -> list[dict[str, Any]]:
    path = audit_module.get_audit().path()
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_until_bash_denied_by_policy_is_not_executed(sandbox_policy, tmp_path, monkeypatch):
    """DENY-команда условия не исполняется и попадает в журнал безопасности."""
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    marker = tmp_path / "graph-marker.txt"
    command = [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"]
    result, _engine, _ = run_graph(_loop_graph(until_bash=command, max_iterations=2))

    assert result.status == RUN_FAILED
    assert "запрещена политикой" in result.error
    assert not marker.exists(), "запрещённая команда не исполнялась"

    rows = [row for row in audit_rows() if row.get("source") == "graph:until_bash"]
    assert rows, "решение политики записано в аудит"
    assert rows[-1]["decision"] == "deny"
    assert "graph-marker" in rows[-1]["subject"]


def test_until_bash_ask_command_is_not_executed(sandbox_policy, tmp_path, monkeypatch):
    """ASK-команда условия требует подтверждения и не исполняется."""
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    victim = tmp_path / "victim"
    victim.mkdir()
    result, _engine, _ = run_graph(_loop_graph(until_bash="rm -rf victim", max_iterations=2))

    assert result.status == RUN_FAILED
    assert "требует подтверждения" in result.error
    assert victim.exists(), "ASK-команда не исполнялась"

    rows = [row for row in audit_rows() if row.get("source") == "graph:until_bash"]
    assert rows and rows[-1]["decision"] == "ask"


def test_until_bash_build_failure_fails_node_not_loop_exhausted(tmp_path, monkeypatch):
    """Сбой сборки команды — внятная ошибка узла, а не «условие ложно»."""
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    result, _engine, _ = run_graph(_loop_graph(until_bash="echo a; echo b", max_iterations=3))

    assert result.status == RUN_FAILED
    assert "условие не собирается" in result.error
    assert result.error != "loop.exhausted"
    assert node_of(result, "fix").iterations == 1


def test_until_bash_allowed_command_still_runs(tmp_path, monkeypatch):
    """Разрешённая команда условия доходит до бэкенда и завершает цикл."""
    monkeypatch.setenv("PROKOP_WORKSPACE", str(tmp_path))
    (tmp_path / "done.flag").write_text("", encoding="utf-8")
    result, engine, _ = run_graph(_loop_graph(until_bash=checker(tmp_path)))
    assert result.status == RUN_DONE
    assert len(engine.calls) == 1
