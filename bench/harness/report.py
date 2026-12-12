"""Отчёт и сравнение: агрегаты pass@1 / pass@k / pass^k, время, базовая линия.

Схема записи — `specs/bench-reporting/spec.md`. Недоступные метрики (`None`)
печатаются как `n/a`, а не как 0.
"""

from __future__ import annotations

import datetime as dt
import json
import platform
import statistics
from collections import defaultdict
from pathlib import Path

from . import sandbox


def _numeric(rows: list[dict], key: str) -> list[float]:
    values: list[float] = []
    for row in rows:
        value = row.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            values.append(float(value))
    return values


def _median(values: list[float]):
    return statistics.median(values) if values else None


def summarize(rows: list[dict]) -> dict:
    total = len(rows)
    passes = [bool(row.get("pass")) for row in rows]
    times = [
        float(row["wall_s"])
        for row in rows
        if isinstance(row.get("wall_s"), (int, float))
    ]
    iterations = _numeric(rows, "iterations")
    tokens_in = _numeric(rows, "tokens_in")
    tokens_out = _numeric(rows, "tokens_out")
    costs = _numeric(rows, "cost")
    approvals = _numeric(rows, "approvals")
    denials = _numeric(rows, "denials")
    crashes = sum(1 for row in rows if row.get("crash") is True)

    # Самодостаточность задачи: 0 подтверждений во всех повторах → 1.0, иначе 0.0.
    self_sufficiency = None
    if total and len(approvals) == total:
        self_sufficiency = 1.0 if sum(approvals) == 0 else 0.0

    return {
        "k": total,
        "pass@1": (sum(passes) / total) if total else None,
        "pass@k": (1.0 if any(passes) else 0.0) if total else None,
        "pass^k": (1.0 if all(passes) else 0.0) if total else None,
        "median_s": statistics.median(times) if times else None,
        "min_s": min(times) if times else None,
        "max_s": max(times) if times else None,
        "iterations_median": _median(iterations),
        "tokens_in_median": _median(tokens_in),
        "tokens_out_median": _median(tokens_out),
        "cost_sum": sum(costs) if costs else None,
        "approvals_sum": int(sum(approvals)) if approvals else None,
        "denials_sum": int(sum(denials)) if denials else None,
        "crashes": crashes,
        "self_sufficiency_task": self_sufficiency,
    }


def _fmt(value, digits: int = 3) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def group_rows(rows: list[dict]) -> dict[tuple[str, str], list[dict]]:
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for row in rows:
        groups[(str(row.get("agent")), str(row.get("task")))].append(row)
    return groups


def share_by_agent(rows: list[dict]) -> dict[str, dict]:
    by_agent: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        by_agent[str(row.get("agent"))].append(row)
    return {agent: summarize(items) for agent, items in by_agent.items()}


def render_report(rows: list[dict], config=None, bench_path: Path | None = None) -> str:
    groups = group_rows(rows)
    versions = {}
    for row in rows:
        versions.setdefault(str(row.get("agent")), str(row.get("agent_version", "unknown")))

    lines: list[str] = ["# Бенчмарк: результаты прогона", ""]
    lines.append(f"- Дата отчёта: {dt.date.today().isoformat()}")
    lines.append(f"- ОС: {platform.system()} {platform.release()}")
    if bench_path is not None:
        sha = sandbox.git_sha(Path(bench_path).parent)
        lines.append(f"- git sha: {sha or 'n/a'}")
    if config is not None:
        lines.append(f"- Движок: {config.engine}")
    k_values = sorted({item["k"] for item in (summarize(rs) for rs in groups.values())})
    lines.append(f"- k: {', '.join(str(k) for k in k_values) if k_values else 'n/a'}")
    lines.append(
        "- Версии агентов: "
        + (", ".join(f"{agent} {version}" for agent, version in sorted(versions.items())) or "n/a")
    )
    lines.append("")

    lines.append(
        "| Агент | Задача | k | pass@1 | pass@k | pass^k | "
        "с (мед/мин/макс) | итерации (мед) | токены in/out (мед) | стоимость | "
        "подтв. | крэши | самодост. |"
    )
    lines.append(
        "|---|---|---|---|---|---|---|---|---|---|---|---|---|"
    )
    for (agent, task), items in sorted(groups.items()):
        stats = summarize(items)
        time_cell = "/".join(
            _fmt(value) for value in (stats["median_s"], stats["min_s"], stats["max_s"])
        )
        tokens_cell = "/".join(
            _fmt(value, 0)
            for value in (stats["tokens_in_median"], stats["tokens_out_median"])
        )
        lines.append(
            "| {agent} | {task} | {k} | {p1} | {pk} | {pall} | {time_cell} | "
            "{iters} | {tokens} | {cost} | {approvals} | {crashes} | {selfsuff} |".format(
                agent=agent,
                task=task,
                k=stats["k"],
                p1=_fmt(stats["pass@1"]),
                pk=_fmt(stats["pass@k"]),
                pall=_fmt(stats["pass^k"]),
                time_cell=time_cell,
                iters=_fmt(stats["iterations_median"], 0),
                tokens=tokens_cell,
                cost=_fmt(stats["cost_sum"]),
                approvals=_fmt(stats["approvals_sum"], 0),
                crashes=stats["crashes"],
                selfsuff=_fmt(stats["self_sufficiency_task"], 2),
            )
        )

    lines.append("")
    lines.append("## Доля пройденных прогонов по агентам")
    lines.append("")
    for agent, stats in sorted(share_by_agent(rows).items()):
        passed = int(round((stats["pass@1"] or 0.0) * stats["k"]))
        lines.append(
            f"- {agent}: {passed}/{stats['k']} ({_fmt((stats['pass@1'] or 0.0) * 100, 1)}%)"
        )
    return "\n".join(lines)


def _baseline_pass_share(entry: dict) -> float | None:
    if isinstance(entry.get("pass_share"), (int, float)):
        return float(entry["pass_share"])
    tasks = entry.get("tasks") or {}
    if isinstance(tasks, dict) and tasks:
        passed = sum(1 for item in tasks.values() if item.get("pass"))
        return passed / len(tasks)
    return None


def compare(rows: list[dict], baseline_path: Path | str) -> tuple[str, list[str]]:
    """Сравнить текущие результаты с базовой линией.

    Для v1 (k=1, ручной прогон) пороги не применяются — только pass-доли.
    Возвращает (текст, список регрессий).
    """
    baseline_path = Path(baseline_path)
    lines: list[str] = ["# Сравнение с базовой линией", ""]
    regressions: list[str] = []
    current = share_by_agent(rows)

    if not baseline_path.is_file():
        lines.append(f"Базовая линия не найдена: {baseline_path}")
        lines.append("Сравнение пропущено (код возврата 0).")
        return "\n".join(lines), regressions

    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        lines.append(f"Не удалось прочитать базовую линию {baseline_path}: {exc}")
        lines.append("Сравнение пропущено (код возврата 0).")
        return "\n".join(lines), regressions

    label = baseline.get("label", baseline_path.stem)
    lines.append(f"- Базовая линия: {label} ({baseline.get('date', '?')})")
    if baseline.get("note"):
        lines.append(f"- Пометка: {baseline['note']}")
    if baseline.get("engine"):
        engine = baseline["engine"]
        if isinstance(engine, dict):
            lines.append(f"- Движок базовой линии: {engine.get('provider')}/{engine.get('model')}")
    lines.append(f"- Записей в текущем прогоне: {len(rows)}")

    schema = str(baseline.get("schema", ""))
    legacy = "baseline/1" in schema
    if legacy:
        lines.append(
            "- Пороги регрессии не применяются: v1 снят с k=1, ручной прогон, другие условия."
        )
    lines.append("")

    base_agents = baseline.get("agents") or {}
    lowered = {name.lower(): name for name in base_agents}
    names = sorted(set(base_agents) | set(current), key=str.lower)

    lines.append("| Агент | baseline pass | current pass | Δ |")
    lines.append("|---|---|---|---|")
    for name in names:
        baseline_entry = base_agents.get(name) or base_agents.get(lowered.get(name.lower(), ""), {})
        base_share = _baseline_pass_share(baseline_entry) if baseline_entry else None
        current_stats = current.get(name) or current.get(lowered.get(name.lower(), ""))
        current_share = current_stats["pass@1"] if current_stats else None

        delta = "n/a"
        if base_share is not None and current_share is not None:
            delta = f"{current_share - base_share:+.3f}"
        lines.append(
            f"| {name} | {_fmt(base_share)} | {_fmt(current_share)} | {delta} |"
        )

    if legacy:
        lines.append("")
        lines.append("Вывод по регрессиям для v1 не строится (несопоставимые условия).")
        return "\n".join(lines), regressions

    thresholds = {"wall_s_pct": 30.0}
    thresholds_path = baseline_path.parent.parent / "thresholds.yaml"
    if thresholds_path.is_file():
        try:
            import yaml

            data = yaml.safe_load(thresholds_path.read_text(encoding="utf-8")) or {}
            thresholds.update((data.get("regression") or {}))
        except Exception:  # noqa: BLE001 - пороги опциональны
            pass

    for agent, entry in base_agents.items():
        base_tasks = entry.get("tasks") or {}
        for task, base_item in base_tasks.items():
            if not base_item.get("pass"):
                continue
            current_rows = [
                row
                for row in rows
                if str(row.get("agent", "")).lower() == agent.lower()
                and str(row.get("task")) == str(task)
            ]
            if not current_rows:
                continue
            if not any(bool(row.get("pass")) for row in current_rows):
                regressions.append(f"{agent}/{task}: pass@k 1 → 0")
                continue
            base_wall = base_item.get("wall_s")
            if isinstance(base_wall, (int, float)) and base_wall > 0:
                median = summarize(current_rows)["median_s"]
                if median is not None:
                    growth = (median - base_wall) / base_wall * 100
                    limit = float(thresholds.get("wall_s_pct", 30.0))
                    if growth > limit:
                        regressions.append(
                            f"{agent}/{task}: время {base_wall:.3f}s → {median:.3f}s "
                            f"(+{growth:.0f}% > {limit:.0f}%)"
                        )

    lines.append("")
    if regressions:
        lines.append("## Регрессии")
        lines.extend(f"- {item}" for item in regressions)
    else:
        lines.append("Регрессий не обнаружено.")
    return "\n".join(lines), regressions
