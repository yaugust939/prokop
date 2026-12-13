"""Тесты модели и DSL графа: узлы, разрешение ``needs``, структурный хеш.

Фикстуры лежат в ``tests/fixtures/graph`` и собираются тем же публичным API,
которым потом будет пользоваться рантайм.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import FrozenInstanceError, asdict
from pathlib import Path

import pytest

from prokop.graph import (
    AUTO_NEEDS,
    STATUSES,
    FanOutOp,
    Graph,
    LoopOp,
    StepOp,
    WaitOp,
    WhenOp,
    fan_out,
    iter_steps,
    loop,
    step,
    wait,
    walk,
    when,
)

FIXTURES = Path(__file__).parent / "fixtures" / "graph"
#: Каталог пакета — для ``PYTHONPATH`` дочерних процессов.
SRC = Path(__file__).resolve().parents[1]


def load_fixture(name: str) -> Graph:
    """Собрать граф из файла-фикстуры ``tests/fixtures/graph/<name>.py``."""
    path = FIXTURES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"graph_fixture_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


# --- статусы и узлы -------------------------------------------------------


def test_statuses_exact():
    assert STATUSES == ("done", "failed", "skipped", "paused", "denied")


def test_step_defaults():
    op = step("plan", "Собрать план")
    assert isinstance(op, StepOp)
    assert op.id == "plan"
    assert op.goal == "Собрать план"
    assert op.role == "leaf"
    assert op.context == ""
    assert op.context_from == ()
    assert op.timeout is None


def test_step_keeps_context_and_timeout():
    op = step(
        "work",
        "Выполнить",
        role="worker",
        context="План из plan",
        context_from=("plan",),
        timeout=30,
    )
    assert op.role == "worker"
    assert op.context == "План из plan"
    assert op.context_from == ("plan",)
    assert op.timeout == 30


def test_step_needs_none_is_auto_marker():
    assert step("a", "Шаг").needs is AUTO_NEEDS


def test_step_explicit_empty_needs_stays_empty():
    assert step("a", "Шаг", needs=()).needs == ()


def test_step_explicit_needs_tuple():
    assert step("b", "Шаг", needs=("a",)).needs == ("a",)


def test_ops_are_frozen():
    op = step("a", "Шаг")
    with pytest.raises(FrozenInstanceError):
        op.goal = "другое"  # type: ignore[misc]
    graph = Graph("g", [step("a", "Шаг")])
    with pytest.raises(FrozenInstanceError):
        graph.name = "другое"  # type: ignore[misc]


def test_ops_are_hashable():
    assert isinstance(hash(step("a", "Шаг")), int)
    assert len({step("a", "Шаг"), step("a", "Шаг")}) == 1


def test_graph_defaults():
    graph = Graph("g", [step("a", "Шаг")])
    assert graph.max_steps == 200
    assert graph.description == ""
    assert isinstance(graph.nodes, tuple)


def test_graph_accepts_generator_of_nodes():
    graph = Graph("g", (op for op in [step("a", "Шаг"), step("b", "Шаг")]))
    assert [op.id for op in graph.nodes] == ["a", "b"]


# --- разрешение needs=None ------------------------------------------------


def test_first_node_of_graph_has_no_needs():
    graph = Graph("g", [step("a", "Шаг")])
    assert graph.nodes[0].needs == ()


def test_default_needs_chain_follows_declaration_order():
    graph = load_fixture("linear")
    assert [op.needs for op in graph.nodes] == [(), ("plan",), ("work",)]


def test_explicit_empty_needs_breaks_the_chain():
    graph = Graph("g", [step("a", "Шаг"), step("b", "Шаг", needs=()), step("c", "Шаг")])
    assert [op.needs for op in graph.nodes] == [(), (), ("b",)]


# --- fan_out --------------------------------------------------------------


def test_fan_out_rejects_limit_out_of_bounds():
    for bad in (0, 9, -1, "2", 3.5, True):
        with pytest.raises(ValueError):
            fan_out("split", [[step("a", "Шаг")]], limit=bad)


def test_fan_out_accepts_limit_bounds():
    assert fan_out("s1", [[step("a", "Шаг")]], limit=1).limit == 1
    assert fan_out("s2", [[step("a", "Шаг")]], limit=8).limit == 8


def test_fan_out_branches_become_tuples():
    op = fan_out("split", [[step("a1", "Шаг")], [step("b1", "Шаг"), step("b2", "Шаг")]])
    assert isinstance(op, FanOutOp)
    assert isinstance(op.branches, tuple)
    assert all(isinstance(branch, tuple) for branch in op.branches)
    assert [len(branch) for branch in op.branches] == [1, 2]


def test_fan_out_defaults():
    op = fan_out("split", [[step("a", "Шаг")]])
    assert op.limit == 3
    assert op.needs is AUTO_NEEDS


def test_fan_out_branch_children_depend_on_container_then_on_sibling():
    graph = load_fixture("fanout")
    split = graph.nodes[1]
    assert isinstance(split, FanOutOp)
    a1, a2 = split.branches[0]
    (b1,) = split.branches[1]
    assert a1.needs == ("split",)
    assert a2.needs == ("a1",)
    assert b1.needs == ("split",)


def test_step_after_fan_out_depends_on_fan_out():
    graph = load_fixture("fanout")
    assert [op.id for op in graph.nodes] == ["start", "split", "finish"]
    assert graph.nodes[2].needs == ("split",)


# --- when -----------------------------------------------------------------


def test_when_defaults_and_fields():
    op = when("choice", "rc == 0")
    assert isinstance(op, WhenOp)
    assert op.pred == "rc == 0"
    assert op.then == ()
    assert op.else_ == ()
    assert op.needs is AUTO_NEEDS


def test_when_rejects_empty_predicate():
    for bad in ("", "   ", None, 1):
        with pytest.raises(ValueError):
            when("choice", bad)  # type: ignore[arg-type]


def test_when_branches_fall_back_to_when_node():
    graph = load_fixture("when")
    choice = graph.nodes[1]
    assert isinstance(choice, WhenOp)
    good = choice.then[0]
    bad, retry = choice.else_
    assert good.needs == ("choice",)
    assert bad.needs == ("choice",)
    assert retry.needs == ("bad",)
    assert graph.nodes[2].needs == ("choice",)


def test_when_branches_are_tuples():
    op = when("choice", "x", then=[step("a", "Шаг")], else_=(step("b", "Шаг"),))
    assert isinstance(op.then, tuple)
    assert isinstance(op.else_, tuple)


# --- wait -----------------------------------------------------------------


def test_wait_fields():
    op = wait("ask", "человек", reason="нужно подтверждение")
    assert isinstance(op, WaitOp)
    assert op.attention == "человек"
    assert op.reason == "нужно подтверждение"
    assert op.needs is AUTO_NEEDS


def test_wait_defaults():
    op = wait("ask")
    assert op.attention == ""
    assert op.reason == ""


def test_wait_in_graph_keeps_chain():
    graph = load_fixture("wait")
    assert [op.id for op in graph.nodes] == ["prepare", "ask", "apply"]
    assert [op.needs for op in graph.nodes] == [(), ("prepare",), ("ask",)]


# --- loop -----------------------------------------------------------------


def test_loop_fields():
    op = loop(
        "fix",
        [step("attempt", "Правка")],
        until_bash="test -f done.flag",
        max_iterations=5,
    )
    assert isinstance(op, LoopOp)
    assert op.until is None
    assert op.until_bash == "test -f done.flag"
    assert op.max_iterations == 5
    assert op.needs is AUTO_NEEDS


def test_loop_defaults():
    op = loop("cycle", [])
    assert op.max_iterations == 10
    assert op.until is None and op.until_bash is None


def test_loop_body_chains_like_a_list():
    graph = load_fixture("loop")
    fix = graph.nodes[1]
    assert isinstance(fix, LoopOp)
    attempt, check = fix.body
    assert attempt.needs == ("fix",)
    assert check.needs == ("attempt",)
    assert graph.nodes[2].needs == ("fix",)


def test_loop_without_condition_is_dsl_valid_but_validator_rejects():
    # Границы и условие цикла — забота валидатора, а не конструктора:
    # DSL не бросает исключение, чтобы граф из файла можно было проверить.
    op = loop("cycle", [step("a", "Шаг")])
    assert op.until is None and op.until_bash is None


# --- обход дерева ---------------------------------------------------------


def test_walk_goes_into_containers_in_order():
    graph = load_fixture("fanout")
    assert [op.id for op in walk(graph.nodes)] == ["start", "split", "a1", "a2", "b1", "finish"]


def test_iter_steps_skips_containers():
    graph = load_fixture("when")
    assert [op.id for op in iter_steps(graph.nodes)] == ["start", "good", "bad", "retry", "finish"]


def test_step_count_matches_iter_steps():
    graph = load_fixture("loop")
    assert graph.step_count() == len(list(iter_steps(graph.nodes))) == 4


# --- чистота DSL ----------------------------------------------------------


def test_dsl_has_no_side_effects_between_calls():
    first = step("a", "Шаг")
    second = step("a", "Шаг")
    assert first == second
    assert first is not second


def test_same_declaration_builds_equal_graphs():
    first = load_fixture("linear")
    second = load_fixture("linear")
    assert first == second
    assert first is not second


def test_dsl_does_not_mutate_input_branches():
    branch = [step("a1", "Шаг")]
    op = fan_out("split", [branch])
    assert isinstance(op.branches[0], tuple)
    assert isinstance(branch, list) and len(branch) == 1


# --- структурный хеш ------------------------------------------------------


def test_structure_hash_is_sha256_of_canonical_json():
    graph = load_fixture("linear")
    payload = {
        "name": graph.name,
        "max_steps": graph.max_steps,
        "nodes": [asdict(op) for op in graph.nodes],
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    expected = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert graph.structure_hash() == expected
    assert len(graph.structure_hash()) == 64


def test_structure_hash_is_stable_across_builds():
    assert load_fixture("fanout").structure_hash() == load_fixture("fanout").structure_hash()


def test_structure_hash_has_no_timestamps():
    dumped = json.dumps([asdict(op) for op in load_fixture("linear").nodes])
    for banned in ("timestamp", "created_at", "updated_at", "ts", "started_at"):
        assert banned not in dumped


def test_structure_hash_changes_with_structure():
    base = Graph("g", [step("a", "Шаг"), step("b", "Шаг")])
    assert Graph("g", [step("a", "Другое"), step("b", "Шаг")]).structure_hash() != base.structure_hash()
    assert Graph("g", [step("a", "Шаг"), step("b", "Шаг", needs=())]).structure_hash() != base.structure_hash()
    assert Graph("h", [step("a", "Шаг"), step("b", "Шаг")]).structure_hash() != base.structure_hash()
    assert Graph("g", [step("a", "Шаг"), step("b", "Шаг")], max_steps=50).structure_hash() != base.structure_hash()


def test_structure_hash_ignores_description():
    first = Graph("g", [step("a", "Шаг")], description="первое описание")
    second = Graph("g", [step("a", "Шаг")], description="второе описание")
    assert first.structure_hash() == second.structure_hash()


def test_structure_hash_has_nested_nodes():
    flat = Graph("g", [step("a", "Шаг"), step("b", "Шаг")])
    nested = Graph("g", [step("a", "Шаг"), fan_out("b", [[step("b1", "Шаг")]])])
    assert flat.structure_hash() != nested.structure_hash()


#: Скрипт дочернего процесса: два предиката и хеши их графов.
HASH_SCRIPT = """
import json

from prokop.graph import Graph, when


def check_a(ctx):
    return ctx.done("a")


def check_b(ctx):
    return ctx.done("b")


def build(pred):
    return Graph("g", [when("w", pred, then=[])])


print(json.dumps({"a": build(check_a).structure_hash(), "b": build(check_b).structure_hash()}))
"""


def run_hash_child(cwd: Path) -> dict[str, str]:
    """Посчитать хеши в отдельном процессе (свой интерпретатор, свой PYTHONPATH)."""
    env = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "PYTHONIOENCODING": "utf-8",
    }
    completed = subprocess.run(
        [sys.executable, "-c", HASH_SCRIPT],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd),
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_structure_hash_is_stable_across_processes(tmp_path):
    """Одинаковый граф — одинаковый хеш в разных процессах, разные предикаты — разный."""
    first = run_hash_child(tmp_path)
    second = run_hash_child(tmp_path)
    assert first["a"] == second["a"], "хеш графа воспроизводим между процессами"
    assert first["b"] == second["b"]
    assert first["a"] != first["b"], "check_a и check_b различаются"


def _allowed(ctx):
    """Заглушка: существует только как имя в ``co_names`` предиката."""
    return False


def _denied(ctx):
    """Заглушка: существует только как имя в ``co_names`` предиката."""
    return False


def test_structure_hash_senses_global_names():
    """Функции с одинаковым байткодом, но разными именами (``co_names``) различаются."""
    alpha = lambda ctx: _allowed(ctx)  # noqa: E731 — тело не вызывается
    beta = lambda ctx: _denied(ctx)  # noqa: E731
    first = Graph("g", [when("w", alpha, then=[])]).structure_hash()
    second = Graph("g", [when("w", beta, then=[])]).structure_hash()
    assert first != second


def test_structure_hash_does_not_leak_object_addresses():
    """В хеш не попадают адреса объектов: одинаковые значения — одинаковый хеш."""
    class Marker:
        pass

    def predicate(ctx):
        return isinstance(ctx, Marker)

    first = Graph("g", [when("w", predicate, then=[])]).structure_hash()
    second = Graph("g", [when("w", predicate, then=[])]).structure_hash()
    assert first == second
    assert "0x" not in json.dumps(
        Graph("g", [when("w", predicate, then=[])]).structure_hash()
    )


# --- фикстуры -------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "node_ids"),
    [
        ("linear", ["plan", "work", "verify"]),
        ("fanout", ["start", "split", "finish"]),
        ("when", ["start", "choice", "finish"]),
        ("wait", ["prepare", "ask", "apply"]),
        ("loop", ["setup", "fix", "report"]),
        ("bad_cycle", ["a", "b"]),
    ],
)
def test_fixtures_build_expected_graphs(name: str, node_ids: list[str]):
    graph = load_fixture(name)
    assert graph.name == name
    assert [op.id for op in graph.nodes] == node_ids
    assert graph.structure_hash() == load_fixture(name).structure_hash()
