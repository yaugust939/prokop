"""Тесты CLI графа: validate, run, resume, show и защита `turns resume`.

Граф берётся из настоящего python-файла (как у пользователя: ``build() ->
Graph``), runtime подменён фейком через шов ``Context.graph_runtime_factory``,
поэтому проверяется именно CLI: коды возврата, JSON-вывод и записи в
``state.db``.
"""

from __future__ import annotations

import asyncio
import io
import json
import textwrap
from pathlib import Path

import pytest

from prokop.cli import commands
from prokop.cli.commands import EXIT_PAUSED, EXIT_USAGE, Context
from prokop.cli.main import main
from prokop.config import Config
from prokop.graph.runner import EXIT_PAUSED as RUNNER_EXIT_PAUSED
from prokop.graph.state import load as load_snapshot
from prokop.store.sessions import SessionStore
from prokop.subagents.model import SubagentResult

# --- файлы графов ---------------------------------------------------------

LINEAR = """
    from prokop.graph import Graph, step

    def build():
        return Graph("linear", [
            step("plan", "План"),
            step("work", "Работа"),
        ], max_steps=10)
"""

WAIT = """
    from prokop.graph import Graph, step, wait

    def build():
        return Graph("wait-demo", [
            step("prepare", "Подготовить изменение"),
            wait("ask", attention="человек", reason="нужно подтверждение"),
            step("apply", "Применить изменение"),
        ], max_steps=10)
"""

WAIT_OTHER = """
    from prokop.graph import Graph, step, wait

    def build():
        return Graph("wait-demo", [
            step("prepare", "Подготовить изменение"),
            wait("ask", attention="человек", reason="нужно подтверждение"),
            step("apply", "Применить другое изменение"),
        ], max_steps=10)
"""

BAD_CYCLE = """
    from prokop.graph import Graph, step

    def build():
        return Graph("bad_cycle", [
            step("a", "Шаг А", needs=("b",)),
            step("b", "Шаг Б", needs=("a",)),
        ], max_steps=10)
"""

FANOUT = """
    from prokop.graph import Graph, fan_out, step

    def build():
        return Graph("fanout", [
            fan_out("split", [
                [step("a1", "А1"), step("a2", "А2")],
                [step("b1", "Б1")],
            ], limit=2),
        ], max_steps=10)
"""

GRAPH_VARIABLE = """
    from prokop.graph import Graph, step

    graph = Graph("from-variable", [step("only", "Один шаг")], max_steps=5)
"""


def write_graph(tmp_path: Path, name: str, body: str) -> Path:
    """Записать файл графа и вернуть путь."""
    path = tmp_path / f"{name}.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


# --- фейковый runtime -----------------------------------------------------


class FakeEngine:
    """Движок: запоминает цели и сразу отдаёт успешную сводку."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.queue: asyncio.Queue[SubagentResult] = asyncio.Queue()

    async def delegate(
        self,
        *,
        goal: str | None = None,
        context: str = "",
        role: str = "leaf",
        tasks: list[dict] | None = None,
    ) -> dict:
        goal = goal or ""
        self.calls.append(goal)
        subagent_id = f"sa{len(self.calls):02d}"
        await self.queue.put(
            SubagentResult(
                goal=goal,
                status="done",
                summary=f"сделано: {goal}",
                subagent_id=subagent_id,
            )
        )
        return {"ok": True, "delegation_id": subagent_id, "subagent_ids": [subagent_id]}


class FakeRuntime:
    """Runtime-контракт раннера без провайдера."""

    def __init__(self) -> None:
        from types import SimpleNamespace

        self.engine = FakeEngine()
        self.config = SimpleNamespace(subagents=SimpleNamespace(max_children=2))
        self.tree = SimpleNamespace(exhausted=False)

    async def wait_completion(self, timeout: float | None = None) -> SubagentResult | None:
        if timeout is None:
            return await self.engine.queue.get()
        try:
            return await asyncio.wait_for(self.engine.queue.get(), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return None


@pytest.fixture()
def runtime() -> FakeRuntime:
    return FakeRuntime()


@pytest.fixture()
def ctx(tmp_path: Path, runtime: FakeRuntime) -> Context:
    """Контекст CLI с фейковым runtime графа и настоящим state.db."""
    return Context(
        home=tmp_path / "home",
        profile="test",
        env={},
        stdin=io.StringIO(""),
        stdout=io.StringIO(),
        stderr=io.StringIO(),
        config_loader=lambda home: Config(),
        graph_runtime_factory=lambda: runtime,
    )


def out(ctx: Context) -> str:
    return ctx.stdout.getvalue()


def err(ctx: Context) -> str:
    return ctx.stderr.getvalue()


def payload(ctx: Context) -> dict:
    """JSON последней команды (stdout содержит ровно один объект)."""
    return json.loads(out(ctx))


def reset(ctx: Context) -> None:
    """Очистить буферы между командами одного теста."""
    ctx.stdout = io.StringIO()  # type: ignore[assignment]
    ctx.stderr = io.StringIO()  # type: ignore[assignment]


def run_cli(ctx: Context, *args: str) -> int:
    reset(ctx)
    return main(list(args), context=ctx)


def store_of(ctx: Context) -> SessionStore:
    return SessionStore(ctx.home)


# --- validate -------------------------------------------------------------


def test_validate_ok_returns_zero(ctx, tmp_path):
    path = write_graph(tmp_path, "linear", LINEAR)
    code = run_cli(ctx, "--json", "graph", "validate", str(path))
    assert code == 0
    data = payload(ctx)
    assert data["ok"] is True
    assert data["codes"] == []
    assert data["graph"] == "linear"
    assert len(data["structure_hash"]) == 64


def test_validate_bad_cycle_reports_code_and_path(ctx, tmp_path):
    path = write_graph(tmp_path, "bad_cycle", BAD_CYCLE)
    code = run_cli(ctx, "graph", "validate", str(path))
    assert code == EXIT_USAGE == 1
    assert "code=cycle" in out(ctx)
    assert "a -> b -> a" in out(ctx)


def test_validate_json_has_codes(ctx, tmp_path):
    path = write_graph(tmp_path, "bad_cycle", BAD_CYCLE)
    code = run_cli(ctx, "--json", "graph", "validate", str(path))
    assert code == 1
    data = payload(ctx)
    assert data["ok"] is False
    assert data["codes"] == ["cycle"]
    assert data["issues"][0]["path"] == ["a", "b", "a"]


def test_validate_accepts_graph_variable(ctx, tmp_path):
    path = write_graph(tmp_path, "var", GRAPH_VARIABLE)
    assert run_cli(ctx, "graph", "validate", str(path)) == 0


def test_validate_missing_file_is_usage_error(ctx, tmp_path):
    code = run_cli(ctx, "graph", "validate", str(tmp_path / "nope.py"))
    assert code == 1
    assert "не найден" in err(ctx)


def test_validate_file_without_build_is_usage_error(ctx, tmp_path):
    path = tmp_path / "empty.py"
    path.write_text("x = 1\n", encoding="utf-8")
    assert run_cli(ctx, "graph", "validate", str(path)) == 1
    assert "build() -> Graph" in err(ctx)


# --- run ------------------------------------------------------------------


def test_run_completes_with_status_done(ctx, tmp_path, runtime):
    path = write_graph(tmp_path, "linear", LINEAR)
    code = run_cli(ctx, "--json", "graph", "run", str(path))
    assert code == 0
    data = payload(ctx)
    assert data["status"] == "done"
    assert data["steps"] == 2
    assert data["graph"] == "linear"
    assert data["gate_id"] is None
    assert data["exit_code"] == 0
    assert [node["status"] for node in data["nodes"]] == ["done", "done"]
    assert runtime.engine.calls == ["План", "Работа"]


def test_run_pauses_on_wait_with_exit_three(ctx, tmp_path, runtime):
    path = write_graph(tmp_path, "wait", WAIT)
    code = run_cli(ctx, "--json", "graph", "run", str(path))
    assert code == EXIT_PAUSED == 3
    data = payload(ctx)
    assert data["status"] == "paused"
    assert data["paused_at"] == "ask"
    assert data["gate_id"]
    assert data["steps"] == 1
    assert runtime.engine.calls == ["Подготовить изменение"]

    store = store_of(ctx)
    try:
        snapshot = load_snapshot(store, data["run_id"])
    finally:
        store.close()
    assert snapshot is not None
    assert snapshot.paused is True
    assert snapshot.source.endswith("wait.py"), "путь к файлу сохранён для resume"


def test_run_text_mentions_resume_command(ctx, tmp_path):
    path = write_graph(tmp_path, "wait", WAIT)
    assert run_cli(ctx, "graph", "run", str(path)) == 3
    assert "prokop graph resume" in out(ctx)


def test_run_invalid_graph_does_not_execute_steps(ctx, tmp_path, runtime):
    path = write_graph(tmp_path, "bad_cycle", BAD_CYCLE)
    code = run_cli(ctx, "--json", "graph", "run", str(path))
    assert code == 1
    data = payload(ctx)
    assert data["status"] == "invalid"
    assert data["codes"] == ["cycle"]
    assert runtime.engine.calls == []


def test_run_honours_explicit_run_id(ctx, tmp_path):
    path = write_graph(tmp_path, "linear", LINEAR)
    assert run_cli(ctx, "--json", "graph", "run", str(path), "--run", "run-fixed") == 0
    assert payload(ctx)["run_id"] == "run-fixed"


# --- gates + resume -------------------------------------------------------


def test_approved_gate_then_resume_completes(ctx, tmp_path, runtime):
    path = write_graph(tmp_path, "wait", WAIT)
    assert run_cli(ctx, "--json", "graph", "run", str(path)) == 3
    paused = payload(ctx)

    assert run_cli(ctx, "--json", "gates", "answer", paused["gate_id"]) == 0
    assert json.loads(out(ctx))["status"] == "approved"

    code = run_cli(ctx, "--json", "graph", "resume", paused["run_id"])
    assert code == 0
    resumed = payload(ctx)
    assert resumed["status"] == "done"
    assert resumed["steps"] == 2
    assert runtime.engine.calls == ["Подготовить изменение", "Применить изменение"]

    store = store_of(ctx)
    try:
        snapshot = load_snapshot(store, paused["run_id"])
    finally:
        store.close()
    assert snapshot is not None and snapshot.status == "done"


def test_denied_gate_then_resume_is_denied(ctx, tmp_path, runtime):
    path = write_graph(tmp_path, "wait", WAIT)
    assert run_cli(ctx, "--json", "graph", "run", str(path)) == 3
    paused = payload(ctx)

    assert run_cli(ctx, "--json", "gates", "answer", paused["gate_id"], "--deny") == 0

    code = run_cli(ctx, "--json", "graph", "resume", paused["run_id"])
    assert code == 1
    data = payload(ctx)
    assert data["status"] == "denied"
    assert runtime.engine.calls == ["Подготовить изменение"], "после отказа шаги не идут"


def test_resume_rejects_changed_graph(ctx, tmp_path, runtime):
    first = write_graph(tmp_path, "wait", WAIT)
    other = write_graph(tmp_path, "wait_other", WAIT_OTHER)
    assert run_cli(ctx, "--json", "graph", "run", str(first)) == 3
    paused = payload(ctx)

    code = run_cli(ctx, "graph", "resume", paused["run_id"], str(other))
    assert code == 1
    assert "structure_hash" in err(ctx)
    assert runtime.engine.calls == ["Подготовить изменение"], "чужой граф не исполняется"


def test_resume_unknown_run_is_usage_error(ctx):
    assert run_cli(ctx, "graph", "resume", "no-such-run") == 1
    assert "нет состояния графа" in err(ctx)


def test_resume_after_done_is_rejected(ctx, tmp_path):
    path = write_graph(tmp_path, "linear", LINEAR)
    assert run_cli(ctx, "--json", "graph", "run", str(path), "--run", "done-1") == 0
    code = run_cli(ctx, "graph", "resume", "done-1")
    assert code == 1
    assert "не на паузе" in err(ctx)


# --- show -----------------------------------------------------------------


def test_show_renders_nodes_and_pause(ctx, tmp_path):
    path = write_graph(tmp_path, "wait", WAIT)
    assert run_cli(ctx, "--json", "graph", "run", str(path)) == 3
    run_id = payload(ctx)["run_id"]

    code = run_cli(ctx, "--json", "graph", "show", run_id)
    assert code == 0
    data = payload(ctx)
    assert data["run_id"] == run_id
    assert data["status"] == "paused"
    assert data["paused_at"] == "ask"
    assert data["gate_id"]
    assert data["steps"] == 1
    statuses = {node["id"]: node["status"] for node in data["nodes"]}
    assert statuses["prepare"] == "done"
    assert statuses["ask"] == "paused"

    assert run_cli(ctx, "graph", "show", run_id) == 0
    text = out(ctx)
    assert "статус: paused" in text
    assert "prepare" in text and "ask" in text


def test_show_unknown_run_is_usage_error(ctx):
    assert run_cli(ctx, "graph", "show", "nope") == 1
    assert "нет состояния графа" in err(ctx)


def flatten_ids(nodes: list[dict]) -> list[str]:
    ids: list[str] = []

    def collect(node: dict) -> None:
        ids.append(node["id"])
        for branch in node.get("branches") or []:
            collect(branch)

    for node in nodes:
        collect(node)
    return ids


def test_graph_run_and_show_do_not_repeat_nested_nodes(ctx, tmp_path):
    """Вложенный узел печатается один раз: внутри ветки, а не плоским списком."""
    path = write_graph(tmp_path, "fanout", FANOUT)
    assert run_cli(ctx, "--json", "graph", "run", str(path), "--run", "fan-1") == 0
    data = payload(ctx)

    assert [node["id"] for node in data["nodes"]] == ["split"], "верхний уровень — только fan_out"
    ids = flatten_ids(data["nodes"])
    assert len(ids) == len(set(ids)), "ни один узел не повторяется"
    # Служебные строки веток (``split#0``) — агрегаты, не узлы графа.
    node_ids = [item for item in ids if "#" not in item]
    assert sorted(node_ids) == ["a1", "a2", "b1", "split"]

    assert run_cli(ctx, "--json", "graph", "show", "fan-1") == 0
    rows = payload(ctx)["nodes"]
    row_ids = [row["id"] for row in rows]
    assert row_ids[0] == "split"
    assert len(row_ids) == len(set(row_ids)), "ни один узел не повторяется в show"
    assert sorted(item for item in row_ids if "#" not in item) == ["a1", "a2", "b1", "split"]


# --- turns resume на граф-записи ------------------------------------------


def test_turns_resume_on_graph_record_explains_graph_command(ctx, tmp_path):
    path = write_graph(tmp_path, "wait", WAIT)
    assert run_cli(ctx, "--json", "graph", "run", str(path)) == 3
    run_id = payload(ctx)["run_id"]

    code = run_cli(ctx, "turns", "resume", run_id)
    assert code == EXIT_USAGE == 1
    assert "prokop graph resume" in err(ctx), "ошибка называет правильную команду"
    assert "Traceback" not in err(ctx), "падения нет — только внятная ошибка"


# --- константы ------------------------------------------------------------


def test_exit_paused_constant_matches_runner():
    assert EXIT_PAUSED == RUNNER_EXIT_PAUSED == 3
    assert commands.EXIT_PAUSED == 3
