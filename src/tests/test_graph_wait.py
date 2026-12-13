"""Тесты паузы графа: гейт ``wait``, состояние в ``turns.state``, ``resume``.

Пауза проверяется дважды:

- в одном процессе — раннер, гейт и снимок в ``state.db``;
- через границу процесса — подпроцесс :mod:`tests.fakes.graph_child` поднимает
  раннер заново, поэтому переживание перезапуска подтверждается фактом
  (SQLite-строка ``turns`` и ``gates``), а не памятью теста.

Инварианты:

- пауза → код возврата 3 и ``gate_id``;
- повторный вход в ``wait`` не создаёт второй гейт (идемпотентность ключа);
- ``approved`` → шаги после паузы исполняются, ``denied`` → нет;
- снимок помнит ``structure_hash``; чужой (изменённый) граф резюме не получает.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from prokop.gates.store import GateStore
from prokop.graph import Graph
from prokop.graph import step as make_step
from prokop.graph.runner import (
    DONE,
    EXIT_FAILED,
    EXIT_PAUSED,
    RUN_DENIED,
    RUN_DONE,
    RUN_PAUSED,
    GraphRunner,
)
from prokop.graph.state import ResumeRejected, load as load_snapshot
from prokop.runs.state import load as load_turn
from prokop.store.sessions import SessionStore
from prokop.subagents.model import SubagentResult

FIXTURES = Path(__file__).parent / "fixtures" / "graph"
#: Каталог пакета (для ``PYTHONPATH`` дочернего процесса).
SRC = Path(__file__).resolve().parents[1]
#: Фейковый процесс графа.
CHILD = Path(__file__).resolve().parent / "fakes" / "graph_child.py"
#: Имя профиля в ``PROKOP_HOME``.
PROFILE = "graph"
#: Предел ожидания дочернего процесса.
TIMEOUT = 180


def load_fixture(name: str) -> Graph:
    """Собрать граф из файла-фикстуры ``tests/fixtures/graph/<name>.py``."""
    path = FIXTURES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"graph_fixture_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.build()


class FakeEngine:
    """Движок: фиксирует делегирования и сразу отдаёт сводку."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.queue: asyncio.Queue[SubagentResult] = asyncio.Queue()

    async def delegate(
        self,
        *,
        goal: str | None = None,
        context: str = "",
        role: str = "leaf",
        tasks: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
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

    def __init__(self, engine: FakeEngine) -> None:
        from types import SimpleNamespace

        self.engine = engine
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
def store(home):
    session_store = SessionStore(home)
    yield session_store
    session_store.close()


@pytest.fixture()
def gates(store):
    return GateStore(store)


def make_runner(store, gates=None, *, run_id: str = "run-1", session_id: str = "sess-1"):
    """Раннер с фейковым runtime; возвращает раннер, движок и фабрику."""
    engine = FakeEngine()
    runtime = FakeRuntime(engine)
    runner = GraphRunner(
        lambda: runtime,
        store=store,
        gate_store=gates,
        run_id=run_id,
        session_id=session_id,
    )
    return runner, engine


def gate_count(gates: GateStore) -> int:
    row = gates.store.connection().execute("SELECT COUNT(*) FROM gates").fetchone()
    return int(row[0])


def different_graph() -> Graph:
    """Тот же граф по форме, но с другой целью шага после паузы."""
    return Graph(
        "wait-demo-other",
        [
            make_step("prepare", "Подготовить изменение"),
            make_step("ask", "Ждать человека"),
            make_step("apply", "Применить другое изменение"),
        ],
    )


# --- пауза в одном процессе ------------------------------------------------


def test_wait_pauses_with_gate_and_exit_code(store, gates):
    graph = load_fixture("wait")
    runner, engine = make_runner(store, gates)
    result = asyncio.run(runner.run(graph))

    assert result.status == RUN_PAUSED
    assert result.exit_code == EXIT_PAUSED == 3
    assert result.paused_at == "ask"
    assert result.gate_id
    assert result.steps == 1
    assert engine.calls == ["Подготовить изменение"], "шаг после паузы не исполнялся"

    gate = gates.get(result.gate_id)
    assert gate["status"] == "pending"
    assert gate["tool_name"] == "wait"
    assert gate["tool_call_id"] == "wait:ask"
    assert gate["trigger"] == "attention"
    assert gate["turn_id"] == "run-1"
    assert gate["subject"] == "человек"
    assert "подтверждение" in gate["reason"]

    turn = load_turn(store, "run-1")
    assert turn.status == "paused"
    assert turn.gate_id == result.gate_id
    snapshot = turn.state["graph"]
    assert snapshot["status"] == "paused"
    assert snapshot["paused_at"] == "ask"
    assert snapshot["gate_id"] == result.gate_id
    assert snapshot["structure_hash"] == graph.structure_hash()
    assert snapshot["steps"] == 1


def test_second_entry_into_wait_does_not_create_another_gate(store, gates):
    graph = load_fixture("wait")
    runner, engine = make_runner(store, gates)
    first = asyncio.run(runner.run(graph))
    assert first.status == RUN_PAUSED

    second = asyncio.run(make_runner(store, gates)[0].resume(graph))
    assert second.status == RUN_PAUSED
    assert second.gate_id == first.gate_id, "тот же гейт: ключ дедупликации не дал второго"
    assert gate_count(gates) == 1
    assert second.steps == 1, "шаги до паузы не пересчитываются"


def test_approved_gate_continues_after_pause(store, gates):
    graph = load_fixture("wait")
    runner, engine = make_runner(store, gates)
    first = asyncio.run(runner.run(graph))
    gates.answer(first.gate_id, True, by="тест")

    runner2, engine2 = make_runner(store, gates)
    result = asyncio.run(runner2.resume(graph))

    assert result.status == RUN_DONE
    assert result.exit_code == 0
    assert result.steps == 2
    assert engine2.calls == ["Применить подтверждённое изменение"], (
        "шаг до паузы повторно не делегируется"
    )
    assert gates.get(first.gate_id)["status"] == "approved"

    turn = load_turn(store, "run-1")
    assert turn.status == "completed"
    assert turn.state["graph"]["status"] == "done"


def test_denied_gate_stops_the_graph(store, gates):
    graph = load_fixture("wait")
    runner, engine = make_runner(store, gates)
    first = asyncio.run(runner.run(graph))
    gates.answer(first.gate_id, False, by="тест")

    runner2, engine2 = make_runner(store, gates)
    result = asyncio.run(runner2.resume(graph))

    assert result.status == RUN_DENIED
    assert result.exit_code == EXIT_FAILED
    assert engine2.calls == [], "после отказа ничего не исполняется"
    assert gates.get(first.gate_id)["status"] == "denied"
    assert load_turn(store, "run-1").state["graph"]["status"] == "denied"
    assert load_turn(store, "run-1").status == "failed"


def test_resume_rejects_changed_graph(store, gates):
    graph = load_fixture("wait")
    runner, _ = make_runner(store, gates)
    first = asyncio.run(runner.run(graph))
    before = load_turn(store, "run-1").state["graph"]

    runner2, _ = make_runner(store, gates)
    with pytest.raises(ResumeRejected) as excinfo:
        asyncio.run(runner2.resume(different_graph()))
    assert "structure_hash" in str(excinfo.value)

    after = load_turn(store, "run-1").state["graph"]
    assert after == before, "отказ не меняет снимок"
    assert gates.get(first.gate_id)["status"] == "pending"


def test_resume_without_snapshot_is_rejected(store, gates):
    runner, _ = make_runner(store, gates, run_id="no-such-run")
    with pytest.raises(ResumeRejected) as excinfo:
        asyncio.run(runner.resume(load_fixture("wait")))
    assert "нет состояния графа" in str(excinfo.value)


def test_resume_of_finished_run_is_rejected(store, gates):
    graph = load_fixture("wait")
    runner, _ = make_runner(store, gates)
    first = asyncio.run(runner.run(graph))
    gates.answer(first.gate_id, True, by="тест")
    assert asyncio.run(make_runner(store, gates)[0].resume(graph)).status == RUN_DONE

    with pytest.raises(ResumeRejected) as excinfo:
        asyncio.run(make_runner(store, gates)[0].resume(graph))
    assert "не на паузе" in str(excinfo.value)


def test_wait_without_gate_store_fails_closed():
    graph = load_fixture("wait")
    engine = FakeEngine()
    runtime = FakeRuntime(engine)
    runner = GraphRunner(lambda: runtime, run_id="run-x")
    result = asyncio.run(runner.run(graph))
    assert result.status != RUN_PAUSED
    assert "пауза недоступна" in result.error
    assert result.steps == 1


def test_snapshot_roundtrip_keeps_structure_hash(store, gates):
    graph = load_fixture("wait")
    runner, _ = make_runner(store, gates)
    asyncio.run(runner.run(graph))
    snapshot = load_snapshot(store, "run-1")
    assert snapshot is not None
    assert snapshot.paused is True
    assert snapshot.structure_hash == graph.structure_hash()
    assert snapshot.paused_at == "ask"
    assert sorted(snapshot.done) == ["prepare"]
    assert snapshot.results["prepare"]["status"] == DONE


# --- пауза через границу процесса -----------------------------------------


class ChildProfile:
    """Профиль на диске плюс окружение дочерних процессов."""

    def __init__(self, tmp_path: Path) -> None:
        self.home_root = tmp_path / "home"
        self.home = self.home_root / PROFILE
        self.workspace = tmp_path / "workspace"
        self.home.mkdir(parents=True)
        self.workspace.mkdir()
        self.env = {
            **os.environ,
            "PROKOP_HOME": str(self.home_root),
            "PROKOP_PROFILE": PROFILE,
            "PROKOP_WORKSPACE": str(self.workspace),
            "PYTHONPATH": str(SRC),
            "PYTHONIOENCODING": "utf-8",
        }

    def run_child(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CHILD), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.env,
            cwd=str(self.workspace),
            timeout=TIMEOUT,
        )

    def store(self) -> SessionStore:
        return SessionStore(self.home)

    def db_row(self, query: str, params: tuple[Any, ...]) -> dict[str, Any]:
        conn = sqlite3.connect(str(self.home / "state.db"))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(query, params).fetchone()
        finally:
            conn.close()
        assert row is not None, f"нет записи по запросу {query}"
        return dict(row)

    def gate_rows(self) -> list[dict[str, Any]]:
        conn = sqlite3.connect(str(self.home / "state.db"))
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute("SELECT * FROM gates ORDER BY rowid").fetchall()
        finally:
            conn.close()
        return [dict(row) for row in rows]


@pytest.fixture()
def profile(tmp_path: Path) -> ChildProfile:
    return ChildProfile(tmp_path)


def payload(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """JSON-вывод дочернего процесса."""
    assert result.stdout.strip(), f"пустой вывод, stderr: {result.stderr}"
    return json.loads(result.stdout)


def test_pause_survives_process_and_resume_completes(profile):
    # 1. Процесс A: пауза, код возврата 3, гейт в state.db.
    first = profile.run_child("run")
    assert first.returncode == EXIT_PAUSED, first.stderr
    paused = payload(first)
    assert paused["status"] == "paused"
    assert paused["exit_code"] == EXIT_PAUSED
    assert paused["steps"] == 1
    assert paused["delegated"] == ["Подготовить изменение"]
    run_id, gate_id = paused["run_id"], paused["gate_id"]
    assert gate_id

    turn = profile.db_row("SELECT * FROM turns WHERE id = ?", (run_id,))
    assert turn["status"] == "paused"
    snapshot = json.loads(turn["state"])["graph"]
    assert snapshot["status"] == "paused"
    assert snapshot["gate_id"] == gate_id
    assert snapshot["structure_hash"] == paused["structure_hash"]
    gates = profile.gate_rows()
    assert len(gates) == 1
    assert gates[0]["tool_call_id"] == "wait:ask"
    assert gates[0]["status"] == "pending"

    # 2. Процесс B: повторный вход в паузу — тот же гейт, второго нет.
    again = profile.run_child("resume", run_id)
    assert again.returncode == EXIT_PAUSED, again.stderr
    repeated = payload(again)
    assert repeated["gate_id"] == gate_id
    assert len(profile.gate_rows()) == 1, "второго гейта на повторный вход нет"

    # 3. Ответ на гейт из процесса теста, продолжение — процессом C.
    store = profile.store()
    try:
        GateStore(store).answer(gate_id, True, by="тест")
    finally:
        store.close()

    done = profile.run_child("resume", run_id)
    assert done.returncode == 0, done.stderr
    finished = payload(done)
    assert finished["status"] == "done"
    assert finished["steps"] == 2
    assert finished["delegated"] == ["Применить изменение"], (
        "шаг до паузы не делегируется повторно"
    )
    assert profile.db_row("SELECT * FROM gates WHERE id = ?", (gate_id,))["status"] == "approved"
    assert profile.db_row("SELECT * FROM turns WHERE id = ?", (run_id,))["status"] == "completed"

    # 4. Повторное продолжение: граф уже не на паузе — отказ без изменений.
    rejected = profile.run_child("resume", run_id)
    assert rejected.returncode == EXIT_FAILED
    assert payload(rejected)["status"] == "rejected"
    assert "не на паузе" in rejected.stderr


def test_denied_gate_in_another_process_does_not_run_steps(profile):
    paused = payload(profile.run_child("run"))
    store = profile.store()
    try:
        GateStore(store).answer(paused["gate_id"], False, by="тест")
    finally:
        store.close()

    result = profile.run_child("resume", paused["run_id"])
    assert result.returncode == EXIT_FAILED
    denied = payload(result)
    assert denied["status"] == "denied"
    assert denied["delegated"] == [], "после отказа шаги не исполняются"
    assert denied["steps"] == 1
    snapshot = json.loads(
        profile.db_row("SELECT * FROM turns WHERE id = ?", (paused["run_id"],))["state"]
    )["graph"]
    assert snapshot["status"] == "denied"
    assert profile.gate_rows()[0]["status"] == "denied"


def test_changed_graph_is_rejected_across_processes(profile):
    paused = payload(profile.run_child("run"))
    before = profile.db_row("SELECT * FROM turns WHERE id = ?", (paused["run_id"],))["state"]

    rejected = profile.run_child("resume", paused["run_id"], "--variant", "other")
    assert rejected.returncode == EXIT_FAILED
    assert payload(rejected)["status"] == "rejected"
    assert "structure_hash" in rejected.stderr

    after = profile.db_row("SELECT * FROM turns WHERE id = ?", (paused["run_id"],))["state"]
    assert after == before, "отказ по structure_hash не трогает снимок"
    assert profile.gate_rows()[0]["status"] == "pending"
