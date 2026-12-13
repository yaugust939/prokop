#!/usr/bin/env python3
"""M4, волна 3 · T7 — машинная проверка ``report.md`` против данных прогона.

Отчёт — текст для человека, но числа в нём обязаны совпадать с машинным срезом.
Этот чекер читает ``report.md`` и сверяет его с ``work/probe.json`` /
``work/deadlines.json``:

* маркер ``<!-- m4:graph=… -->`` — отчёт принадлежит нужному графу;
* ``sweep-domains``: ровно 13 строк таблицы, в каждой — значения из пробы
  (``dns:ok|dns:fail``, ``tls:<ошибка>|tls:ok``, ``http:<код>|http:нет``, дата срока),
  вердикт и приоритет по правилу, счёт ``Проверено/Красных/P0/P1`` = пересчёт,
  у хоста с ошибкой DNS или TLS **не** стоит ``OK``, задачи P0/P1 перечисляют всех;
* ``legal-deadlines``: ``В области/Просрочек/В пределах N дней`` = пересчёт по
  ``deadlines.json``, строки таблицы совпадают с ближайшими сроками.

Код возврата: 0 — отчёт сходится с данными, 1 — есть расхождения, 2 — нет входа.

Правило вердикта дублировано здесь намеренно: проверяющий не должен доверять
генератору отчёта.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

EXPERIMENT_DIR = Path(__file__).resolve().parent.parent
WORK_DIR = EXPERIMENT_DIR / "work"
NEAR_LIMIT = 30

MARKER_RE = re.compile(r"<!--\s*m4:graph=([a-z0-9-]+)\s*-->")
ROW_RE = re.compile(r"^\|\s*(.+?)\s*\|\s*$")


def _count_line(report: str, name: str) -> int | None:
    """Число из строки «- <Имя>: N»."""
    match = re.search(rf"^-\s*{re.escape(name)}:\s*(\d+)\s*$", report, re.MULTILINE)
    return int(match.group(1)) if match else None


def _rows(report: str, columns: int) -> list[list[str]]:
    """Строки markdown-таблицы с нужным числом колонок (шапка и разделитель отбрасываются)."""
    rows: list[list[str]] = []
    for line in report.splitlines():
        match = ROW_RE.match(line.strip())
        if not match:
            continue
        cells = [cell.strip() for cell in match.group(1).split("|")]
        if len(cells) != columns:
            continue
        if all(set(cell) <= set("-: ") for cell in cells):  # разделитель
            continue
        rows.append(cells)
    return rows[1:] if rows else []  # первая — шапка


def host_verdict(record: dict[str, Any]) -> tuple[str, str]:
    """Правило вердикта: (VERDICT, P0|P1|—)."""
    if not record.get("dns_ok") or record.get("tls_error"):
        return "FAIL", "P0"
    status = record.get("http_status")
    if (status is not None and int(status) >= 400) or record.get("http_error"):
        return "WARN", "P1"
    return "OK", "—"


def _check_sweep(report: str, probe: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    records = [dict(item) for item in probe.get("hosts") or []]
    by_host = {str(item.get("host") or ""): item for item in records}
    rows = _rows(report, 9)

    if len(records) != 13:
        issues.append(f"probe.json: записей {len(records)}, ожидалось 13")
    if len(rows) != 13:
        issues.append(f"таблица: строк {len(rows)}, ожидалось 13")
        return issues

    seen: dict[str, list[str]] = {}
    for cells in rows:
        seen[cells[1]] = cells
    missing = sorted(set(by_host) - set(seen))
    extra = sorted(set(seen) - set(by_host))
    if missing:
        issues.append(f"в таблице нет хостов: {', '.join(missing)}")
    if extra:
        issues.append(f"в таблице лишние хосты: {', '.join(extra)}")

    verdicts: dict[str, str] = {}
    priorities: dict[str, str] = {}
    for host, record in by_host.items():
        cells = seen.get(host)
        if cells is None:
            continue
        verdict, priority = host_verdict(record)
        verdicts[host] = verdict
        priorities[host] = priority

        expected_dns = "dns:ok" if record.get("dns_ok") else "dns:fail"
        expected_tls = f"tls:{record.get('tls_error') or 'ok'}"
        status = record.get("http_status")
        expected_http = "http:нет" if status is None else f"http:{int(status)}"
        not_after = str(record.get("not_after") or "")
        expected_date = not_after[:10] if not_after else "—"

        for label, got, want in (
            ("DNS", cells[2], expected_dns),
            ("TLS", cells[3], expected_tls),
            ("HTTP", cells[4], expected_http),
            ("Срок", cells[5], expected_date),
            ("Вердикт", cells[6], verdict),
            ("Приоритет", cells[7], priority),
        ):
            if got != want:
                issues.append(f"{host}: {label} в отчёте {got!r}, в пробе {want!r}")

        if (not record.get("dns_ok") or record.get("tls_error")) and cells[6] == "OK":
            issues.append(f"{host}: «OK» при ошибке DNS/TLS — так нельзя")

    red = [host for host, verdict in verdicts.items() if verdict != "OK"]
    p0 = [host for host, priority in priorities.items() if priority == "P0"]
    p1 = [host for host, priority in priorities.items() if priority == "P1"]

    for name, expected, got in (
        ("Проверено", len(records), _count_line(report, "Проверено")),
        ("Красных", len(red), _count_line(report, "Красных")),
        ("P0", len(p0), _count_line(report, "P0")),
        ("P1", len(p1), _count_line(report, "P1")),
    ):
        if got is None:
            issues.append(f"в отчёте нет строки «- {name}: N»")
        elif got != expected:
            issues.append(f"{name}: в отчёте {got}, пересчёт по probe.json {expected}")

    # Задачи: каждый P0/P1 хост должен быть назван в своей строке раздела «Задачи».
    tasks = re.split(r"^##\s*Задачи\s*$", report, maxsplit=1, flags=re.MULTILINE)
    body = tasks[1] if len(tasks) > 1 else ""
    task_p0 = re.search(r"^-\s*P0\b[^:]*:\s*(.+)$", body, re.MULTILINE)
    if p0 and not task_p0:
        issues.append("в отчёте нет раздела задач P0")
    elif p0 and task_p0:
        for host in p0:
            if host not in task_p0.group(1):
                issues.append(f"задачи P0 не называют {host}")
    task_p1 = re.search(r"^-\s*P1\b[^:]*:\s*(.+)$", body, re.MULTILINE)
    if p1 and not task_p1:
        issues.append("в отчёте нет раздела задач P1")
    elif p1 and task_p1:
        for host in p1:
            if host not in task_p1.group(1):
                issues.append(f"задачи P1 не называют {host}")
    return issues


def _check_legal(report: str, deadlines: dict[str, Any]) -> list[str]:
    issues: list[str] = []
    items = [
        dict(item) for item in deadlines.get("items") or [] if isinstance(item, dict)
    ]
    ordered = sorted(
        items,
        key=lambda item: (int(item.get("days_left") or 0), str(item.get("id") or "")),
    )
    near = ordered[:NEAR_LIMIT]
    overdue = [item for item in items if int(item.get("days_left") or 0) < 0]
    horizon = int(deadlines.get("horizon_days") or 30)
    in_horizon = [
        item for item in items if 0 <= int(item.get("days_left") or 0) <= horizon
    ]

    for name, expected in (
        ("В области", len(items)),
        ("Просрочек", len(overdue)),
        (f"В пределах {horizon} дней", len(in_horizon)),
    ):
        got = _count_line(report, name)
        if got is None:
            issues.append(f"в отчёте нет строки «- {name}: N»")
        elif got != expected:
            issues.append(
                f"{name}: в отчёте {got}, пересчёт по deadlines.json {expected}"
            )

    rows = _rows(report, 5)
    if len(rows) != len(near):
        issues.append(
            f"таблица: строк {len(rows)}, ожидалось {len(near)} (ближайшие {NEAR_LIMIT})"
        )
        return issues
    for cells, item in zip(rows, near):
        expected = [
            str(item.get("id") or "—"),
            str(item.get("date") or "—"),
            f"{int(item.get('days_left') or 0):+d}",
            str(item.get("owner") or "—"),
            str(item.get("case") or "—"),
        ]
        for column, (got, want) in enumerate(zip(cells, expected)):
            if got != want:
                issues.append(
                    f"строка {item.get('id')}: колонка {column + 1} {got!r}, в срезе {want!r}"
                )
    return issues


def verify_report(
    graph: str, report_path: Path, *, experiment_dir: Path = EXPERIMENT_DIR
) -> list[str]:
    """Сверить отчёт с машинным срезом; пустой список — всё сходится."""
    work = Path(experiment_dir) / "work"
    if not report_path.is_file():
        return [f"нет отчёта: {report_path}"]
    report = report_path.read_text(encoding="utf-8")

    marker = MARKER_RE.search(report)
    if marker is None:
        return ["в отчёте нет маркера <!-- m4:graph=… -->"]
    if marker.group(1) != graph:
        return [f"отчёт принадлежит графу {marker.group(1)}, а проверяем {graph}"]

    if graph == "sweep-domains":
        probe_path = work / "probe.json"
        if not probe_path.is_file():
            return [f"нет данных пробы: {probe_path}"]
        return _check_sweep(report, json.loads(probe_path.read_text(encoding="utf-8")))

    if graph == "legal-deadlines":
        deadlines_path = work / "deadlines.json"
        if not deadlines_path.is_file():
            return [f"нет данных сроков: {deadlines_path}"]
        return _check_legal(
            report, json.loads(deadlines_path.read_text(encoding="utf-8"))
        )

    return [f"неизвестный граф: {graph}"]


def _resolve_report(graph: str, report: Path | None, experiment_dir: Path) -> Path:
    """Какой отчёт проверять: явный путь, иначе корневой, иначе архив ``work/<граф>/report.md``."""
    if report is not None:
        return report
    root = Path(experiment_dir) / "report.md"
    if root.is_file():
        marker = MARKER_RE.search(root.read_text(encoding="utf-8"))
        if marker is not None and marker.group(1) == graph:
            return root
    archived = Path(experiment_dir) / "work" / graph / "report.md"
    return archived if archived.is_file() else root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="проверить report.md против данных прогона"
    )
    parser.add_argument(
        "--graph", required=True, choices=["sweep-domains", "legal-deadlines"]
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="путь к отчёту (по умолчанию report.md в корне эксперимента, "
        "а если он от другого графа — архив work/<граф>/report.md)",
    )
    args = parser.parse_args(argv)

    report_path = _resolve_report(args.graph, args.report, EXPERIMENT_DIR)
    issues = verify_report(args.graph, report_path)
    if issues:
        print(f"[check_report] FAIL: {report_path} ({len(issues)} расхождений)")
        for issue in issues:
            print(f"  - {issue}")
        return 1
    print(f"[check_report] OK: {report_path} сходится с данными графа {args.graph}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
