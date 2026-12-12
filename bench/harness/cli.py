"""CLI `python -m bench`: list, run, report, compare."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import report as report_module
from .config import bench_dir, load_config
from .gate import render_verdict, run_gate
from .gateconfig import GateConfigError, load_gate
from .runner import Runner
from .tasks import load_tasks


def _tasks_dir(root: Path) -> Path:
    return root / "tasks"


def cmd_list(root: Path, config, args) -> int:
    tasks, errors = load_tasks(_tasks_dir(root))
    for task in tasks:
        print(f"{task.id}\t{task.category}\t{task.title}")
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    if not tasks:
        print("Задачи не найдены", file=sys.stderr)
        return 1
    return 0


def _select_tasks(tasks, config, raw: str | None):
    by_id = {task.id: task for task in tasks}
    if raw:
        wanted = [item.strip() for item in raw.split(",") if item.strip()]
        missing = [item for item in wanted if item not in by_id]
        if missing:
            raise SystemExit(f"неизвестные задачи: {', '.join(missing)}")
        return [by_id[item] for item in wanted]
    if config.tasks_include:
        selected = [by_id[item] for item in config.tasks_include if item in by_id]
    else:
        selected = list(tasks)
    excluded = set(config.tasks_exclude)
    return [task for task in selected if task.id not in excluded]


def cmd_run(root: Path, config, args) -> int:
    tasks, errors = load_tasks(_tasks_dir(root))
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print("Прогон не запущен: есть некорректные задачи", file=sys.stderr)
        return 1

    selected = _select_tasks(tasks, config, args.tasks)
    if not selected:
        print("Нет задач для прогона", file=sys.stderr)
        return 1

    agents = (
        [item.strip() for item in args.agent.split(",") if item.strip()]
        if args.agent
        else list(config.agents)
    )
    if args.k is not None and args.k <= 0:
        print(f"ERROR: k должен быть > 0, получено {args.k}", file=sys.stderr)
        return 2

    runner = Runner(config, bench_dir=root)
    rows = runner.run(agents, selected, k=args.k, run_id=args.run_id, resume=args.resume)

    for row in rows:
        state = "PASS" if row["pass"] else "FAIL"
        print(
            f"{row['agent']}\t{row['task']}\trep{row['rep']}\t{state}\t{row['wall_s']}s"
        )
    passed = sum(1 for row in rows if row["pass"])
    if rows:
        print(f"run_id={runner.last_run_id} новых записей={len(rows)} pass={passed}/{len(rows)}")
    else:
        print(f"run_id={runner.last_run_id} новых записей нет (всё уже выполнено)")
    print(f"results: {runner.results_file}")
    return 0


def cmd_report(root: Path, config, args) -> int:
    runner = Runner(config, bench_dir=root)
    run_id = getattr(args, "run", None)
    rows = runner.iter_rows(run_id=run_id) if run_id else runner.iter_rows()
    if not rows:
        where = f" для run_id={run_id}" if run_id else ""
        print(f"Нет записей в results.jsonl{where} — сначала выполните python -m bench run")
        return 0
    text = report_module.render_report(rows, config=config, bench_path=root)
    print(text)
    if run_id:
        output = runner.runs_dir / str(run_id) / "RESULTS.md"
    else:
        output = runner.results_dir / "RESULTS.md"
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(text + "\n", encoding="utf-8", newline="\n")
    print(f"\nОтчёт сохранён: {output}")
    return 0


def cmd_gate(root: Path, config, args) -> int:
    try:
        gate = load_gate(root / "gate.yaml")
    except GateConfigError as exc:
        print(f"ERROR: конфиг гейта: {exc}", file=sys.stderr)
        return 2

    agents = (
        [item.strip() for item in args.agent.split(",") if item.strip()]
        if args.agent
        else None
    )
    compare_path = None
    raw_compare = getattr(args, "compare_baseline", None)
    if raw_compare:
        compare_path = (
            root / "baselines" / "gate-v1.json"
            if raw_compare == "__default__"
            else Path(raw_compare)
        )
    try:
        result = run_gate(
            root,
            gate,
            config=config,
            agents=agents,
            k=args.k,
            run_id=args.run_id,
            resume=args.resume,
            publish=bool(args.publish),
            compare_baseline=compare_path,
        )
    except GateConfigError as exc:
        print(f"ERROR: конфиг гейта: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 — ошибка исполнения = код 2
        print(f"ERROR: исполнение гейта: {exc}", file=sys.stderr)
        return 2

    print(render_verdict(result))
    return result.exit_code


def cmd_compare(root: Path, config, args) -> int:
    runner = Runner(config, bench_dir=root)
    rows = runner.iter_rows()
    baseline = Path(args.baseline) if args.baseline else root / "baselines" / "v1.json"
    text, regressions = report_module.compare(rows, baseline)
    print(text)
    if regressions:
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m bench",
        description="Бенчмарк-набор prokop-bench-v2: задачи, прогоны, отчёты.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list", help="список задач и категорий")

    run_parser = subparsers.add_parser("run", help="прогон задач через адаптер агента")
    run_parser.add_argument("--agent", help="агент(ы) через запятую (по умолчанию из config)")
    run_parser.add_argument("--tasks", help="задачи через запятую (по умолчанию из config)")
    run_parser.add_argument("--k", type=int, help="переопределить число повторов")
    run_parser.add_argument("--run-id", help="идентификатор прогона")
    run_parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="не продолжать прерванный прогон, выполнять заново",
    )
    run_parser.set_defaults(resume=True)

    report_parser = subparsers.add_parser("report", help="таблица метрик прогона")
    report_parser.add_argument("--run", help="фильтр по run_id")

    gate_parser = subparsers.add_parser("gate", help="гейт: прогон по gate.yaml и вердикт")
    gate_parser.add_argument("--agent", help="агенты через запятую (по умолчанию из gate.yaml)")
    gate_parser.add_argument("--k", type=int, help="переопределить число повторов")
    gate_parser.add_argument("--run-id", help="идентификатор прогона гейта")
    gate_parser.add_argument(
        "--publish", action="store_true", help="опубликовать и обновить baseline gate-v1 (только при PASS)"
    )
    gate_parser.add_argument(
        "--compare-baseline",
        nargs="?",
        const="__default__",
        default=None,
        help="сверить с baseline (по умолчанию bench/baselines/gate-v1.json), не перезаписывая",
    )
    gate_parser.add_argument(
        "--no-resume",
        dest="resume",
        action="store_false",
        help="не продолжать прерванный прогон, выполнять заново",
    )
    gate_parser.set_defaults(resume=True)

    compare_parser = subparsers.add_parser("compare", help="сравнение с базовой линией")
    compare_parser.add_argument(
        "--baseline",
        help="путь к baseline JSON (по умолчанию bench/baselines/v1.json)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = bench_dir()
    try:
        config = load_config(root / "config.yaml")
    except Exception as exc:  # noqa: BLE001 - конфиг обязателен
        print(f"ERROR: не загружается config.yaml: {exc}", file=sys.stderr)
        return 2

    handlers = {
        "list": cmd_list,
        "run": cmd_run,
        "report": cmd_report,
        "gate": cmd_gate,
        "compare": cmd_compare,
    }
    return handlers[args.command](root, config, args)


if __name__ == "__main__":
    sys.exit(main())
