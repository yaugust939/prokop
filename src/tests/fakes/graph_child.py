"""Фейковый процесс графа: пауза и продолжение через границу процесса.

Запускается тестом как отдельный процесс (``python fakes/graph_child.py``) и
работает **только с настоящим хранилищем профиля** из ``PROKOP_HOME`` /
``PROKOP_PROFILE``: модель не нужна — рантайм подменён детерминированным
исполнителем, который сразу отдаёт сводку «сделано».

Команды:

- ``run [run_id] [--variant main|other]`` — исполнить граф с начала;
- ``resume <run_id> [--variant main|other]`` — продолжить паузу.

Вывод — одна JSON-строка: статус, ``run_id``, ``gate_id``, число шагов,
какие цели делегированы, ошибка. Код возврата — как у раннера: 0 — успех,
3 — пауза, 1 — ошибка/отказ. ``--variant other`` даёт граф с другой
структурой (для проверки отказа по ``structure_hash``).
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from prokop.graph import Graph, step, wait  # noqa: E402
from prokop.graph.runner import GraphRunner  # noqa: E402
from prokop.graph.state import ResumeRejected  # noqa: E402
from prokop.home import home_dir  # noqa: E402
from prokop.store.sessions import SessionStore  # noqa: E402
from prokop.subagents.model import SubagentResult  # noqa: E402

#: Цели шагов графа (для проверки порядка и набора делегирований).
PREPARE_GOAL = "Подготовить изменение"
APPLY_GOAL = "Применить изменение"
OTHER_APPLY_GOAL = "Применить другое изменение"
#: Идентификатор сессии процесса (нужен для ключа гейта).
SESSION_ID = "graph-child"


class ChildEngine:
    """Детерминированный движок: каждое делегирование сразу завершается."""

    def __init__(self) -> None:
        self.delegated: list[str] = []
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
        self.delegated.append(goal)
        subagent_id = f"sa{len(self.delegated):02d}"
        await self.queue.put(
            SubagentResult(
                goal=goal,
                status="done",
                summary=f"сделано: {goal}",
                subagent_id=subagent_id,
            )
        )
        return {"ok": True, "delegation_id": subagent_id, "subagent_ids": [subagent_id]}


class ChildRuntime:
    """Минимальный runtime-контракт: движок, конфигурация и очередь сводок."""

    def __init__(self) -> None:
        self.engine = ChildEngine()
        self.config = SimpleNamespace(subagents=SimpleNamespace(max_children=2))
        self.tree = SimpleNamespace(exhausted=False)

    async def wait_completion(self, timeout: float | None = None) -> SubagentResult | None:
        if timeout is None:
            return await self.engine.queue.get()
        try:
            return await asyncio.wait_for(self.engine.queue.get(), timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return None


def build_graph(variant: str) -> Graph:
    """Граф с паузой; ``other`` — другая структура для проверки отказа."""
    apply_goal = OTHER_APPLY_GOAL if variant == "other" else APPLY_GOAL
    return Graph(
        "wait-demo",
        [
            step("prepare", PREPARE_GOAL),
            wait("ask", attention="человек", reason="нужно подтверждение перед применением"),
            step("apply", apply_goal),
        ],
        description="пауза между подготовкой и применением",
    )


def parse_args(argv: list[str]) -> tuple[str, str | None, str]:
    """Команда, ``run_id`` и вариант графа из argv."""
    args = list(argv)
    command = args.pop(0) if args else "run"
    variant = "main"
    if "--variant" in args:
        index = args.index("--variant")
        variant = args[index + 1] if index + 1 < len(args) else "main"
        del args[index : index + 2]
    run_id = args[0] if args else None
    return command, run_id, variant


def main(argv: list[str]) -> int:
    command, run_id, variant = parse_args(argv)
    store = SessionStore(home_dir())
    runtime = ChildRuntime()
    runner = GraphRunner(
        lambda: runtime,
        store=store,
        run_id=run_id,
        session_id=SESSION_ID,
    )
    graph = build_graph(variant)
    try:
        if command == "resume":
            result = asyncio.run(runner.resume(graph, run_id))
        else:
            result = asyncio.run(runner.run(graph))
    except ResumeRejected as exc:
        print(json.dumps({"status": "rejected", "error": str(exc)}, ensure_ascii=False))
        print(f"продолжение отклонено: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()

    print(
        json.dumps(
            {
                "status": result.status,
                "run_id": result.run_id,
                "gate_id": result.gate_id,
                "paused_at": result.paused_at,
                "steps": result.steps,
                "delegated": runtime.engine.delegated,
                "structure_hash": result.structure_hash,
                "error": result.error,
                "exit_code": result.exit_code,
            },
            ensure_ascii=False,
        )
    )
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
