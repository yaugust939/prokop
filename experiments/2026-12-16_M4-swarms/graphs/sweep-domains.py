#!/usr/bin/env python3
"""Граф-рой ``sweep-domains`` (M4, 0.7.0): 13 хостов реестра → досье → свод → отчёт.

Форма графа::

    fan_out("sweep", 13 веток по одному шагу, limit=3)   # 13 шагов
      → step("consolidate", context_from=13 id)          # 1 шаг
        → step("report")                                 # 1 шаг

Итого 15 шагов при ``max_steps=32``: запас на повторы и на будущие ветки, но
больше 32 шагов прогон не сделает даже при ошибке сборки.

Что важно:

* ветка — один хост, порядок веток = порядок ``data/domains.yaml`` (реестр
  SERV_WEB, 11 строк + ``n8n.aiartel.ru`` и ``www.aiartel.ru``);
* ``context`` шага — досье хоста из ``work/probe.json``: DNS, TLS, HTTP,
  флаги и заметка реестра. Сборка читает только файлы входа, поэтому
  ``structure_hash`` — отпечаток структуры, а не времени запуска;
* цель шага и его контекст не содержат абсолютных путей: граф переносим;
* ответ шага — сводка по контракту ``VERDICT=OK|WARN|FAIL;EVIDENCE=…``,
  по ней сведение и отчёт собирают картину.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Первая строка работы: без этого `import _common` из файла графа не находится.
# (в sys.path нужен именно str — объект Path импорт не видит)
sys.path.insert(0, str(Path(__file__).parent))

from _common import (
    CONSOLIDATE_GOAL,
    CONSOLIDATE_RULES,
    DOSSIER_RULES,
    REPORT_GOAL,
    REPORT_RULES,
    SUMMARY_CONTRACT,
    host_dossier,
    load_domains,
    load_probe,
    probe_index,
    slug,
)

from prokop.graph import Graph, fan_out, step

#: Имя графа (оно же — первая часть имени прогона).
GRAPH_NAME = "sweep-domains"
#: Потолок шагов: 15 по структуре + запас.
MAX_STEPS = 32
#: Сколько веток работают одновременно.
FAN_OUT_LIMIT = 3
#: Идентификатор контейнера веток.
SWEEP_ID = "sweep"

#: Цель шага-ветки: одна формулировка на все хосты, различие — в досье.
BRANCH_GOAL = (
    "Разбери хост {host} по досье: что с DNS, сертификатом и ответом сайта, "
    "что из этого красное и что делать вебмастеру. Ответь сводкой по контракту "
    f"{SUMMARY_CONTRACT}."
)


def build() -> Graph:
    """Собрать граф: 13 веток-хостов, сведение и отчёт. Функция чистая."""
    hosts = load_domains()
    probes = probe_index(load_probe())

    branch_ids: list[str] = []
    branches: list[list[object]] = []
    for host in hosts:
        node_id = slug(host.get("slug"))
        branch_ids.append(node_id)
        branches.append(
            [
                step(
                    node_id,
                    BRANCH_GOAL.format(host=host.get("host", "")),
                    role="leaf",
                    context=f"{DOSSIER_RULES}\n\n{host_dossier(host, probes.get(host.get('host', '')))}",
                )
            ]
        )

    nodes = [
        fan_out(SWEEP_ID, branches, limit=FAN_OUT_LIMIT),
        step(
            "consolidate",
            CONSOLIDATE_GOAL,
            role="leaf",
            context=CONSOLIDATE_RULES,
            context_from=branch_ids,
        ),
        step(
            "report",
            REPORT_GOAL,
            role="leaf",
            context=REPORT_RULES,
            context_from=("consolidate",),
        ),
    ]
    return Graph(
        GRAPH_NAME,
        nodes,
        max_steps=MAX_STEPS,
        description="13 хостов реестра доменов: досье → сведение → отчёт вебмастеру",
    )


if __name__ == "__main__":  # pragma: no cover - ручная проверка из консоли
    graph = build()
    print(
        f"{graph.name}: веток {len(graph.nodes[0].branches)}, шагов {graph.step_count()}"
    )
    print(f"structure_hash={graph.structure_hash()}")
