"""Тесты валидатора графа: коды ошибок, пути узлов, путь цикла.

Каждый тест подаёт ровно одну поломку и проверяет конкретный код: если
валидатор ошибётся в другую сторону, тест назовёт код, которого не ждали.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from prokop.graph import (
    AUTO_NEEDS,
    CODES,
    FanOutOp,
    Graph,
    Issue,
    LoopOp,
    StepOp,
    ValidationError,
    fan_out,
    format_issue,
    loop,
    step,
    validate,
    validate_codes,
    validate_or_raise,
    wait,
    when,
)

FIXTURES = Path(__file__).parent / "fixtures" / "graph"

#: Все коды, которые валидатор вправе вернуть.
EXPECTED_CODES = (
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


def load_fixture(name: str) -> Graph:
    """Собрать граф из файла-фикстуры ``tests/fixtures/graph/<name>.py``."""
    path = FIXTURES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"graph_fixture_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


def codes_of(graph: Graph) -> list[str]:
    return [issue.code for issue in validate(graph)]


# --- контракт валидатора --------------------------------------------------


def test_codes_are_exactly_the_documented_ones():
    assert CODES == EXPECTED_CODES


def test_validate_returns_issue_objects():
    issues = validate(Graph("g", [step("a", "Шаг", needs=("ghost",))]))
    assert issues and all(isinstance(issue, Issue) for issue in issues)


def test_clean_graph_returns_empty_list():
    assert validate(Graph("g", [step("a", "Шаг"), step("b", "Шаг")])) == []
    assert validate_codes(Graph("g", [step("a", "Шаг")])) == []


@pytest.mark.parametrize("name", ["linear", "fanout", "when", "wait", "loop"])
def test_clean_fixtures_have_no_issues(name: str):
    assert validate(load_fixture(name)) == []


def test_bad_cycle_fixture_reports_cycle_with_path():
    issues = validate(load_fixture("bad_cycle"))
    assert [issue.code for issue in issues] == ["cycle"]
    assert issues[0].path == ("a", "b", "a")


# --- идентификаторы -------------------------------------------------------


def test_dup_id():
    graph = Graph(
        "g",
        [step("a", "Первый"), step("a", "Второй", needs=())],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["dup_id"]
    assert issues[0].path == ("a",)


def test_dup_id_inside_branch():
    graph = Graph(
        "g",
        [fan_out("split", [[step("a", "Шаг")], [step("a", "Шаг")]])],
    )
    assert codes_of(graph) == ["dup_id"]


@pytest.mark.parametrize("bad_id", ["Bad", "", "with space", "a" * 65, "-lead", "кириллица", 42])
def test_bad_id(bad_id):
    graph = Graph("g", [StepOp(id=bad_id, goal="Шаг", needs=())])
    assert codes_of(graph) == ["bad_id"]


@pytest.mark.parametrize("good_id", ["a", "step-1", "step_2", "0start", "a" * 64])
def test_good_ids_pass(good_id):
    assert codes_of(Graph("g", [StepOp(id=good_id, goal="Шаг", needs=())])) == []


# --- зависимости ----------------------------------------------------------


def test_unknown_need():
    graph = Graph("g", [step("a", "Шаг"), step("b", "Шаг", needs=("ghost",))])
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["unknown_need"]
    assert issues[0].path == ("b",)


def test_self_need():
    graph = Graph("g", [step("a", "Шаг", needs=("a",))])
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["self_need"]
    assert issues[0].path == ("a",)


def test_cycle_of_three_nodes():
    graph = Graph(
        "g",
        [
            step("a", "Шаг", needs=("c",)),
            step("b", "Шаг", needs=("a",)),
            step("c", "Шаг", needs=("b",)),
        ],
        max_steps=10,
    )
    issues = [issue for issue in validate(graph) if issue.code == "cycle"]
    assert len(issues) == 1
    assert issues[0].path[0] == issues[0].path[-1]
    assert set(issues[0].path) == {"a", "b", "c"}


def test_cycle_between_parent_and_child():
    graph = Graph(
        "g",
        [
            fan_out("split", [[step("a", "Шаг", needs=("split",))]], needs=("a",)),
        ],
    )
    assert "cycle" in codes_of(graph)


def test_need_on_container_is_allowed():
    graph = Graph("g", [step("a", "Шаг"), fan_out("split", [[step("b", "Шаг")]], needs=("a",))])
    assert validate(graph) == []


# --- достижимость ---------------------------------------------------------


def test_second_root_is_unreachable():
    graph = Graph("g", [step("a", "Шаг"), step("b", "Шаг", needs=())])
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["unreachable"]
    assert issues[0].path == ("b",)


def test_unreachable_cluster_inside_graph():
    graph = Graph(
        "g",
        [
            step("a", "Шаг"),
            step("x", "Отдельный корень", needs=()),
            step("y", "Продолжение корня", needs=("x",)),
        ],
    )
    issues = [issue for issue in validate(graph) if issue.code == "unreachable"]
    assert [issue.path for issue in issues] == [("x",), ("y",)]


def test_unreachable_reports_nested_path():
    graph = Graph(
        "g",
        [
            step("a", "Шаг"),
            when("choice", "x", then=[step("inner", "Шаг", needs=())]),
        ],
    )
    issues = [issue for issue in validate(graph) if issue.code == "unreachable"]
    assert [issue.path for issue in issues] == [("choice", "inner")]


# --- context_from ---------------------------------------------------------


def test_orphan_context_from():
    graph = Graph(
        "g",
        [step("a", "Шаг", context_from=("ghost",))],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["orphan_context_from"]
    assert issues[0].path == ("a",)


def test_context_from_to_declared_node_passes():
    graph = Graph(
        "g",
        [step("a", "Шаг"), step("b", "Шаг", context_from=("a",))],
    )
    assert validate(graph) == []


# --- fan_out --------------------------------------------------------------


def test_fan_out_limit_too_big():
    graph = Graph(
        "g",
        [
            FanOutOp(
                id="split",
                branches=((step("a", "Шаг", needs=("split",)),),),
                limit=9,
                needs=(),
            )
        ],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["fan_out_limit"]
    assert issues[0].path == ("split",)


def test_fan_out_limit_zero():
    graph = Graph(
        "g",
        [
            FanOutOp(
                id="split",
                branches=((step("a", "Шаг", needs=("split",)),),),
                limit=0,
                needs=(),
            )
        ],
    )
    assert codes_of(graph) == ["fan_out_limit"]


@pytest.mark.parametrize("limit", ["3", 3.5, True, None])
def test_fan_out_limit_wrong_type_is_reported_not_crash(limit):
    graph = Graph(
        "g",
        [
            FanOutOp(
                id="split",
                branches=((step("a", "Шаг", needs=("split",)),),),
                limit=limit,
                needs=(),
            )
        ],
    )
    assert codes_of(graph) == ["fan_out_limit"]


@pytest.mark.parametrize("limit", [1, 8])
def test_fan_out_limit_bounds_pass(limit: int):
    graph = Graph(
        "g",
        [
            FanOutOp(
                id="split",
                branches=((step("a", "Шаг", needs=("split",)),),),
                limit=limit,
                needs=(),
            )
        ],
    )
    assert validate(graph) == []


def test_fan_out_empty_branch():
    graph = Graph(
        "g",
        [
            fan_out(
                "split",
                [[step("a", "Шаг")], []],
            )
        ],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["fan_out_empty_branch"]
    assert issues[0].path == ("split",)


# --- loop -----------------------------------------------------------------


def test_loop_needs_condition():
    graph = Graph("g", [LoopOp(id="cycle", body=(step("a", "Шаг", needs=("cycle",)),))])
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["loop_needs_condition"]
    assert issues[0].path == ("cycle",)


@pytest.mark.parametrize("iterations", [0, -1, 101, "10", True])
def test_loop_bounds(iterations):
    graph = Graph(
        "g",
        [
            LoopOp(
                id="cycle",
                body=(step("a", "Шаг", needs=("cycle",)),),
                until_bash="true",
                max_iterations=iterations,
            )
        ],
    )
    assert codes_of(graph) == ["loop_bounds"]


@pytest.mark.parametrize("iterations", [1, 100])
def test_loop_bounds_pass(iterations: int):
    graph = Graph(
        "g",
        [
            LoopOp(
                id="cycle",
                body=(step("a", "Шаг", needs=("cycle",)),),
                until="checks passed",
                max_iterations=iterations,
            )
        ],
    )
    assert validate(graph) == []


def test_loop_with_until_only_passes():
    graph = Graph(
        "g",
        [loop("cycle", [step("a", "Шаг")], until="checks passed")],
    )
    assert validate(graph) == []


def test_nested_loop():
    graph = Graph(
        "g",
        [
            loop(
                "outer",
                [loop("inner", [step("a", "Шаг")], until="done")],
                until="done",
            )
        ],
    )
    assert codes_of(graph) == ["nested_loop"]


def test_nested_loop_through_fan_out():
    graph = Graph(
        "g",
        [
            loop(
                "outer",
                [fan_out("split", [[loop("inner", [step("a", "Шаг")], until="done")]])],
                until="done",
            )
        ],
    )
    assert codes_of(graph) == ["nested_loop"]


# --- wait -----------------------------------------------------------------


def test_wait_in_fan_out():
    graph = Graph(
        "g",
        [fan_out("split", [[step("a", "Шаг")], [wait("ask")]])],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["wait_in_fan_out"]
    assert issues[0].path == ("split", "ask")


def test_wait_in_loop_inside_fan_out():
    graph = Graph(
        "g",
        [fan_out("split", [[loop("cycle", [wait("ask")], until="done")]])],
    )
    codes = codes_of(graph)
    assert "wait_in_fan_out" in codes
    assert "wait_in_loop" in codes


def test_wait_in_loop_body_is_rejected():
    """Пауза в теле цикла повторила бы шаги на продолжении — запрещено."""
    graph = Graph(
        "g",
        [
            loop(
                "cycle",
                [step("attempt", "Правка"), wait("ask", attention="человек")],
                until="done",
            )
        ],
    )
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["wait_in_loop"]
    assert issues[0].path == ("cycle", "ask")


def test_wait_in_nested_loop_body_is_rejected():
    graph = Graph(
        "g",
        [loop("cycle", [fan_out("split", [[wait("ask")]])], until="done")],
    )
    assert "wait_in_loop" in codes_of(graph)


def test_wait_outside_fan_out_passes():
    graph = Graph("g", [step("a", "Шаг"), wait("ask"), step("b", "Шаг")])
    assert validate(graph) == []


# --- max_steps ------------------------------------------------------------


def test_max_steps_too_small():
    graph = Graph("g", [step("a", "Шаг"), step("b", "Шаг"), step("c", "Шаг")], max_steps=2)
    issues = validate(graph)
    assert [issue.code for issue in issues] == ["max_steps_too_small"]
    assert issues[0].path == ()


def test_max_steps_equal_to_step_count_passes():
    graph = Graph("g", [step("a", "Шаг"), step("b", "Шаг")], max_steps=2)
    assert validate(graph) == []


def test_max_steps_counts_nested_steps():
    graph = Graph(
        "g",
        [fan_out("split", [[step("a", "Шаг")], [step("b", "Шаг")]])],
        max_steps=1,
    )
    assert codes_of(graph) == ["max_steps_too_small"]


# --- несколько замечаний и исключение -------------------------------------


def test_several_issues_are_reported_together():
    graph = Graph(
        "g",
        [
            step("a", "Шаг", needs=("ghost",)),
            step("a", "Дубль", needs=()),
        ],
        max_steps=0,
    )
    codes = set(codes_of(graph))
    assert {"dup_id", "unknown_need", "max_steps_too_small"} <= codes


def test_validate_or_raise_raises_validation_error():
    graph = load_fixture("bad_cycle")
    with pytest.raises(ValidationError) as excinfo:
        validate_or_raise(graph)
    assert excinfo.value.codes == ["cycle"]
    assert "code=cycle" in str(excinfo.value)
    assert "a -> b -> a" in str(excinfo.value)


def test_validate_or_raise_returns_empty_list_for_clean_graph():
    assert validate_or_raise(load_fixture("linear")) == []


def test_format_issue_has_code_and_path():
    issue = Issue("cycle", ("a", "b", "a"), "зависимости замыкаются в цикл")
    text = format_issue(issue)
    assert text.startswith("code=cycle path=a -> b -> a")
    assert str(issue) == text


def test_format_issue_without_path():
    assert format_issue(Issue("max_steps_too_small")) == "code=max_steps_too_small path=-"


# --- валидатор не меняет граф --------------------------------------------


def test_validate_does_not_change_graph():
    graph = load_fixture("bad_cycle")
    before = graph.structure_hash()
    validate(graph)
    assert graph.structure_hash() == before


def test_auto_needs_marker_does_not_break_validation_of_hand_built_op():
    # Даже если узел собран в обход Graph, валидатор не падает: маркер
    # читается как «зависимостей нет».
    graph = Graph("g", [])
    op = StepOp(id="a", goal="Шаг", needs=AUTO_NEEDS)
    assert op.needs is AUTO_NEEDS
    assert validate(graph) == []
