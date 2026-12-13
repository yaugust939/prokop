"""M4: два графа-роя собираются офлайн — без сети, модели и живых контуров (T9).

Проверяется контракт сборки, а не качество ответов: вход — синтетические фикстуры
(``data/fixtures/probe.json`` и ``data/fixtures/deadlines.json``), переменные
``M4_DOMAINS``/``M4_PROBE``/``M4_DEADLINES`` переключают графы на них, поэтому
тест не читает ни ``SERV_WEB``, ни ``SERV_URIST`` и не тратит токены.

Что закреплено:

* ``sweep-domains``: 13 веток, ``fan_out(limit=3)``, 15 шагов, ``max_steps=32``,
  сведение читает все 13 веток;
* ``legal-deadlines``: режим чтения без гейта, режим записи — с ``WaitOp``
  ``approve_write``; шагов 4 и 5 соответственно;
* ``structure_hash`` одинаков у двух сборок одного режима и различается между режимами;
* ``max_steps`` не меньше числа шагов — иначе прогон остановится на середине.
"""

from __future__ import annotations

import importlib.util
import itertools
import sys
from pathlib import Path

import pytest

from prokop.graph import WaitOp, validate

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPERIMENT = REPO_ROOT / "experiments" / "2026-12-16_M4-swarms"
GRAPHS = EXPERIMENT / "graphs"
FIXTURES = EXPERIMENT / "data" / "fixtures"

EXPECTED_HOSTS = 13
COUNTER = itertools.count(1)


def _require_experiment() -> None:
    """Эксперимент M4 — часть репозитория: его отсутствие это провал, не пропуск.

    Молчаливый ``skip`` прятал бы поломку (например, переименованный каталог или
    потерянные графы), поэтому здесь жёсткий ``fail`` с перечнем того, чего нет.
    """
    required = [
        GRAPHS / "sweep-domains.py",
        GRAPHS / "legal-deadlines.py",
        GRAPHS / "_common.py",
        EXPERIMENT / "data" / "domains.yaml",
        FIXTURES / "probe.json",
        FIXTURES / "deadlines.json",
    ]
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        pytest.fail(
            "эксперимент M4 отсутствует в чекауте: нет "
            + ", ".join(missing)
            + " (графы-рои и фикстуры должны лежать в репозитории)",
            pytrace=False,
        )


def load_graph_module(name: str):
    """Импортировать файл графа по пути: графики живут вне пакета ``prokop``."""
    path = GRAPHS / f"{name}.py"
    module_name = f"m4_graph_{name.replace('-', '_')}_{next(COUNTER)}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(module_name, None)
    return module


@pytest.fixture()
def offline(monkeypatch) -> None:
    """Переключить оба графа на синтетические фикстуры (ни одного похода в сеть)."""
    _require_experiment()
    monkeypatch.setenv("M4_DOMAINS", str(EXPERIMENT / "data" / "domains.yaml"))
    monkeypatch.setenv("M4_PROBE", str(FIXTURES / "probe.json"))
    monkeypatch.setenv("M4_DEADLINES", str(FIXTURES / "deadlines.json"))
    monkeypatch.setenv("M4_WRITE", "0")


def test_experiment_present() -> None:
    """Графы и фикстуры эксперимента лежат в репозитории (иначе — провал, не skip)."""
    _require_experiment()


def branch_nodes(graph) -> list:
    """Ветки ``fan_out`` первого узла графа доменов."""
    from prokop.graph.model import FanOutOp

    fan = graph.nodes[0]
    assert isinstance(fan, FanOutOp)
    return list(fan.branches)


def test_sweep_domains_builds_valid_graph(offline):
    graph = load_graph_module("sweep-domains").build()
    assert graph.name == "sweep-domains"
    assert validate(graph) == []


def test_sweep_domains_shape(offline):
    graph = load_graph_module("sweep-domains").build()
    fan = graph.nodes[0]
    branches = branch_nodes(graph)
    assert len(branches) == EXPECTED_HOSTS
    assert fan.limit == 3
    assert graph.step_count() == 15
    assert graph.max_steps == 32
    assert graph.max_steps >= graph.step_count()
    assert [len(branch) for branch in branches] == [1] * EXPECTED_HOSTS

    consolidate = graph.nodes[1]
    assert consolidate.id == "consolidate"
    assert len(consolidate.context_from) == EXPECTED_HOSTS
    assert graph.nodes[2].needs == ("consolidate",)


def test_sweep_domains_branch_ids_follow_registry_order(offline):
    graph = load_graph_module("sweep-domains").build()
    ids = [branch[0].id for branch in branch_nodes(graph)]
    assert len(set(ids)) == EXPECTED_HOSTS
    assert ids[0] == "kgorn" and ids[-1] == "mikrodev"
    # Цель и контекст шага без абсолютных путей: граф переносим.
    for branch in branch_nodes(graph):
        step = branch[0]
        assert step.role == "leaf"
        assert "D:\\" not in step.goal and "D:/" not in step.goal
        assert "D:\\" not in step.context and "D:/" not in step.context


def test_sweep_domains_hash_is_stable(offline):
    first = load_graph_module("sweep-domains").build()
    second = load_graph_module("sweep-domains").build()
    assert first.structure_hash() == second.structure_hash()
    assert len(first.structure_hash()) == 64


def test_legal_deadlines_read_only_has_no_gate(offline):
    graph = load_graph_module("legal-deadlines").build(write=False)
    nodes = list(graph.nodes)
    assert validate(graph) == []
    assert [node.id for node in nodes] == ["triage", "escalate", "report"]
    assert not any(isinstance(node, WaitOp) for node in nodes)
    assert graph.step_count() == 4
    assert graph.max_steps >= graph.step_count()


def test_legal_deadlines_write_mode_adds_gate(offline):
    graph = load_graph_module("legal-deadlines").build(write=True)
    nodes = list(graph.nodes)
    assert validate(graph) == []
    waits = [node for node in nodes if isinstance(node, WaitOp)]
    assert [wait.id for wait in waits] == ["approve_write"]
    assert waits[0].attention == "юрист / человек"
    assert nodes[-1].id == "write_request"
    assert nodes[-1].needs == ("approve_write",)
    assert graph.step_count() == 5
    assert graph.max_steps >= graph.step_count()


def test_legal_deadlines_hash_differs_between_modes(offline):
    read_only = load_graph_module("legal-deadlines").build(write=False)
    write = load_graph_module("legal-deadlines").build(write=True)
    assert read_only.structure_hash() != write.structure_hash()
    assert load_graph_module("legal-deadlines").build(write=True).structure_hash() == (
        write.structure_hash()
    )
