"""Состояние графа: снимок прогона в ``turns.state['graph']`` и правила резюме.

Пауза графа переживает процесс: снимок пишется в ту же ``state.db``, что и ход
(``runs.state.save``/``load``), и продолжение читает его из нового процесса.
Снимок хранит только то, что нужно для продолжения: статус, счётчик шагов,
завершённые узлы, их результаты и гейт паузы.

Резюме защищено структурой: ``structure_hash`` снимка сверяется с хешем графа,
который продолжают. Изменённый граф получает отказ (:class:`ResumeRejected`) —
иначе шаги исполнились бы с другим смыслом, чем были приостановлены.

Переходы статусов хода: ``paused`` → ``paused``, ``done`` → ``completed``,
``failed``/``denied`` → ``failed``, всё остальное — ``running``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from prokop.graph.model import Graph
from prokop.runs.state import TurnState
from prokop.runs.state import load as load_turn
from prokop.runs.state import save as save_turn
from prokop.timeutil import utcnow

#: Ключ снимка графа в ``TurnState.state``.
GRAPH_KEY = "graph"

#: Статусы прогона, которые понимает снимок.
RUN_RUNNING = "running"
RUN_DONE = "done"
RUN_FAILED = "failed"
RUN_PAUSED = "paused"
RUN_DENIED = "denied"

#: Статус хода (``turns.status``) по статусу прогона.
TURN_STATUS = {
    RUN_PAUSED: "paused",
    RUN_DONE: "completed",
    RUN_FAILED: "failed",
    RUN_DENIED: "failed",
}


class ResumeRejected(ValueError):
    """Продолжение невозможно: нет снимка, граф изменился или не на паузе."""


@dataclass
class GraphSnapshot:
    """Снимок прогона графа: что исполнено, чем закончилось и где пауза."""

    run_id: str
    name: str
    structure_hash: str
    status: str = RUN_RUNNING
    steps: int = 0
    done: tuple[str, ...] = ()
    results: dict[str, dict[str, Any]] = field(default_factory=dict)
    gate_id: str = ""
    paused_at: str = ""
    session_id: str | None = None
    updated_at: str = ""
    #: Откуда граф взят (путь к файлу) — чтобы ``resume`` собрал его заново.
    source: str = ""

    @property
    def paused(self) -> bool:
        """Прогон стоит на паузе и может быть продолжен."""
        return self.status == RUN_PAUSED

    def to_dict(self) -> dict[str, Any]:
        """Снимок для ``turns.state`` (JSON-совместимый)."""
        return {
            "run_id": self.run_id,
            "name": self.name,
            "structure_hash": self.structure_hash,
            "status": self.status,
            "steps": self.steps,
            "done": list(self.done),
            "results": {key: dict(value) for key, value in self.results.items()},
            "gate_id": self.gate_id,
            "paused_at": self.paused_at,
            "session_id": self.session_id,
            "updated_at": self.updated_at,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Any) -> GraphSnapshot:
        """Снимок из словаря; мусор приводится к пустым значениям."""
        if not isinstance(data, dict):
            raise ResumeRejected("снимок графа испорчен: ожидался объект")
        results = data.get("results")
        return cls(
            run_id=str(data.get("run_id") or ""),
            name=str(data.get("name") or ""),
            structure_hash=str(data.get("structure_hash") or ""),
            status=str(data.get("status") or RUN_RUNNING),
            steps=int(data.get("steps") or 0),
            done=tuple(str(item) for item in data.get("done") or ()),
            results={
                str(key): dict(value)
                for key, value in (results or {}).items()
                if isinstance(value, dict)
            },
            gate_id=str(data.get("gate_id") or ""),
            paused_at=str(data.get("paused_at") or ""),
            session_id=data.get("session_id"),
            updated_at=str(data.get("updated_at") or ""),
            source=str(data.get("source") or ""),
        )


def new_snapshot(graph: Graph, run_id: str, *, session_id: str | None = None) -> GraphSnapshot:
    """Пустой снимок под конкретный граф."""
    return GraphSnapshot(
        run_id=run_id,
        name=graph.name,
        structure_hash=graph.structure_hash(),
        session_id=session_id,
    )


def load(store: Any, run_id: str) -> GraphSnapshot | None:
    """Снимок графа из состояния хода (``None`` — граф в этом ходе не шёл)."""
    turn = load_turn(store, run_id)
    if turn is None:
        return None
    data = turn.state.get(GRAPH_KEY)
    if not isinstance(data, dict):
        return None
    return GraphSnapshot.from_dict(data)


def save(store: Any, snapshot: GraphSnapshot) -> GraphSnapshot:
    """Записать снимок в ``turns.state`` (и статус хода) без потери сообщений."""
    turn = load_turn(store, snapshot.run_id) or TurnState.new(
        snapshot.run_id, session_id=snapshot.session_id, run_id=snapshot.run_id
    )
    snapshot.updated_at = utcnow().isoformat()
    turn.state[GRAPH_KEY] = snapshot.to_dict()
    turn.status = TURN_STATUS.get(snapshot.status, "running")
    if snapshot.gate_id:
        turn.gate_id = snapshot.gate_id
    save_turn(store, turn)
    return snapshot


def require_match(snapshot: GraphSnapshot, graph: Graph) -> None:
    """Проверить, что снимок снят с этого графа (иначе — отказ)."""
    expected = graph.structure_hash()
    if snapshot.structure_hash != expected:
        raise ResumeRejected(
            "structure_hash: снимок снят с другого графа "
            f"({snapshot.structure_hash[:12] or '-'} ≠ {expected[:12]})"
        )
    if snapshot.name and snapshot.name != graph.name:
        raise ResumeRejected(
            f"имя графа в снимке ({snapshot.name!r}) не совпадает с {graph.name!r}"
        )


def require_resumable(snapshot: GraphSnapshot) -> None:
    """Продолжать можно только прогон на паузе."""
    if snapshot.status != RUN_PAUSED:
        raise ResumeRejected(f"граф не на паузе: {snapshot.status}")


__all__ = [
    "GRAPH_KEY",
    "RUN_DENIED",
    "RUN_DONE",
    "RUN_FAILED",
    "RUN_PAUSED",
    "RUN_RUNNING",
    "TURN_STATUS",
    "GraphSnapshot",
    "ResumeRejected",
    "load",
    "new_snapshot",
    "require_match",
    "require_resumable",
    "save",
]
