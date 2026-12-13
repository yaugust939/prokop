"""Sweeper: завершение осиротевших процессов ``opencode run``.

Кто такой «осиротевший» процесс: это ``opencode run``, **чей pid записан в
``orchestrator/tasks.json``**, но задача по нему уже не бежит нормально:

- задача закрыта (``done``/``blocked``/``failed``), а процесс жив — остаток
  после сбоя воркера или переиспользованный pid;
- задача в ``running`` дольше порога (по умолчанию 1 час) — процесс завис.

Процесс, не связанный ни с одной задачей реестра, **не трогается**: sweeper
работает только по своим pid. Осиротевший процесс убивается вместе с деревом
потомков (Windows — ``taskkill /T /F``, POSIX — ``killpg``, тот же приём, что
в ``collect._kill_process_tree``), а задача в ``running`` переводится в
``blocked`` с пометкой ``note: orphan_killed``; в NDJSON-лог задачи пишется
событие ``sweeper.orphan_killed``.

Без ``psutil``: Windows — ``Get-CimInstance Win32_Process`` через
``subprocess`` (полный перебор ~5 с на загруженной машине), POSIX — ``ps``.

CLI: ``python -m prokop.orchestrator.sweeper [--dry-run] [--min-age SECONDS]``
печатает «кандидатов: N» и возвращает 0 (2 — если сканер процессов недоступен).
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from prokop.orchestrator import tasks
from prokop.orchestrator.collect import _kill_process_tree
from prokop.orchestrator.tasks import STATUS_RUNNING, Task

#: Порог «завис» по умолчанию, секунды (1 час).
DEFAULT_MIN_AGE_SECONDS = 3600.0

#: Переменная окружения с порогом в секундах (переопределяет значение по умолчанию).
ENV_MIN_AGE = "PROKOP_ORCH_ORPHAN_AGE"

#: Пометка в реестре задач: процесс убит sweeper'ом как осиротевший.
NOTE_ORPHAN_KILLED = "orphan_killed"

#: Таймаут вызова сканера процессов, секунды.
SCAN_TIMEOUT_SECONDS = 60

#: Код возврата CLI: сканер процессов недоступен.
EXIT_SCAN_FAILED = 2

#: Имена исполняемых файлов opencode (с обёртками npm на Windows).
OPENCODE_BINARIES = frozenset(
    {"opencode", "opencode.exe", "opencode.cmd", "opencode.bat", "opencode.ps1"}
)

#: Скрипт сканера Windows: pid, родитель, имя, время старта (epoch), командная строка.
_WINDOWS_SCAN_SCRIPT = (
    "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,Name,"
    "@{n='Started';e={[int64]([DateTimeOffset]$_.CreationDate).ToUnixTimeSeconds()}},"
    "CommandLine | ConvertTo-Json -Compress"
)


class SweepError(Exception):
    """Сканер процессов недоступен (нет ``powershell``/``ps``, таймаут)."""


@dataclass(frozen=True)
class ProcessInfo:
    """Процесс глазами sweeper'а: кто, с какой командной строкой и сколько живёт."""

    pid: int
    ppid: int = 0
    name: str = ""
    command: str = ""
    age_seconds: float = 0.0


@dataclass
class SweepReport:
    """Итог прохода sweeper'а."""

    candidates: list[ProcessInfo] = field(default_factory=list)
    owners: dict[int, str] = field(default_factory=dict)  # pid → task_id
    killed: list[int] = field(default_factory=list)
    blocked: list[str] = field(default_factory=list)
    errors: dict[int, str] = field(default_factory=dict)
    scanned: int = 0
    dry_run: bool = False

    @property
    def count(self) -> int:
        """Сколько кандидатов найдено."""
        return len(self.candidates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "candidates": self.count,
            "killed": list(self.killed),
            "blocked": list(self.blocked),
            "errors": dict(self.errors),
            "dry_run": self.dry_run,
            "pids": [proc.pid for proc in self.candidates],
        }


# --- разбор процессов ------------------------------------------------------


def _clean_token(token: str) -> str:
    """Убрать кавычки вокруг аргумента (cmd.exe любит двойные)."""
    return token.strip().strip("\"'").strip()


def _tokens(command: str) -> list[str]:
    """Разбить командную строку на аргументы, не падая на битых кавычках."""
    if not command:
        return []
    try:
        raw = shlex.split(command, posix=False)
    except ValueError:
        raw = command.split()
    return [value for value in (_clean_token(token) for token in raw) if value]


def _basename(token: str) -> str:
    """Имя файла из пути любого вида (``\\`` и ``/``)."""
    return token.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower()


def is_opencode_run(proc: ProcessInfo) -> bool:
    """Это ``opencode run`` (а не desktop-приложение, ``serve`` или ``daemon``)?

    Проверяется не имя процесса, а командная строка: ``opencode``-бинарь,
    за которым сразу идёт подкоманда ``run``. Так находятся и вызовы через
    ``cmd /c "...opencode.CMD" run``, и прямые ``opencode.exe run``. Десктоп
    ``OpenCode.exe --type=renderer``, ``opencode-cli.exe serve`` и
    ``opencode-pty.exe daemon`` под правило не попадают.
    """
    tokens = _tokens(proc.command)
    for index, token in enumerate(tokens):
        if _basename(token) not in OPENCODE_BINARIES:
            continue
        if index + 1 < len(tokens) and tokens[index + 1].lower() == "run":
            return True
    return False


def _int(value: Any) -> Optional[int]:
    """Целое или ``None`` (строки из JSON тоже принимаются)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_windows_processes(text: str, *, now: Optional[float] = None) -> list[ProcessInfo]:
    """Разобрать вывод ``Get-CimInstance … | ConvertTo-Json``."""
    if not text or not text.strip():
        return []
    try:
        data = json.loads(text.lstrip("\ufeff"))
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = [data]
    if not isinstance(data, list):
        return []
    current = time.time() if now is None else now
    processes: list[ProcessInfo] = []
    for row in data:
        if not isinstance(row, dict):
            continue
        pid = _int(row.get("ProcessId"))
        if pid is None or pid <= 0:
            continue
        started = _int(row.get("Started"))
        age = max(0.0, current - started) if started else 0.0
        processes.append(
            ProcessInfo(
                pid=pid,
                ppid=_int(row.get("ParentProcessId")) or 0,
                name=str(row.get("Name") or ""),
                command=str(row.get("CommandLine") or ""),
                age_seconds=age,
            )
        )
    return processes


def _parse_elapsed(text: str) -> float:
    """``ps``-время жизни (``[[dd-]hh:]mm:ss``) в секунды."""
    value = (text or "").strip()
    if not value:
        return 0.0
    days = 0
    if "-" in value:
        head, value = value.split("-", 1)
        try:
            days = int(head)
        except ValueError:
            return 0.0
    parts = value.split(":")
    try:
        numbers = [int(part) for part in parts]
    except ValueError:
        return 0.0
    if len(numbers) == 3:
        hours, minutes, seconds = numbers
    elif len(numbers) == 2:
        hours, minutes, seconds = 0, numbers[0], numbers[1]
    elif len(numbers) == 1:
        hours, minutes, seconds = 0, 0, numbers[0]
    else:
        return 0.0
    return float(days * 86400 + hours * 3600 + minutes * 60 + seconds)


def parse_ps_processes(text: str, *, now: Optional[float] = None) -> list[ProcessInfo]:
    """Разобрать вывод ``ps -A -o pid=,ppid=,etime=,command=`` (``now`` не нужен)."""
    processes: list[ProcessInfo] = []
    for line in (text or "").splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        pid = _int(parts[0])
        if pid is None or pid <= 0:
            continue
        processes.append(
            ProcessInfo(
                pid=pid,
                ppid=_int(parts[1]) or 0,
                name=_basename(parts[3].split()[0]) if parts[3].split() else "",
                command=parts[3],
                age_seconds=_parse_elapsed(parts[2]),
            )
        )
    return processes


def scan_processes() -> list[ProcessInfo]:
    """Снять таблицу процессов средствами ОС (без ``psutil``)."""
    if os.name == "nt":
        command = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            _WINDOWS_SCAN_SCRIPT,
        ]
        parser = parse_windows_processes
    else:
        command = ["ps", "-A", "-o", "pid=,ppid=,etime=,command="]
        parser = parse_ps_processes
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SCAN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise SweepError(f"сканер процессов не запустился: {exc.__class__.__name__}") from None
    if completed.returncode != 0 and not completed.stdout.strip():
        raise SweepError(
            f"сканер процессов завершился с кодом {completed.returncode}"
        )
    return parser(completed.stdout)


# --- поиск осиротевших -----------------------------------------------------


def default_min_age() -> float:
    """Порог «завис», секунды: ``PROKOP_ORCH_ORPHAN_AGE`` → 1 час."""
    raw = os.environ.get(ENV_MIN_AGE)
    if raw:
        try:
            return max(0.0, float(raw.strip()))
        except ValueError:
            pass
    return DEFAULT_MIN_AGE_SECONDS


def known_pids(items: list[Task]) -> dict[int, Task]:
    """Карта ``pid → задача`` по реестру (только задачи с записанным pid)."""
    mapping: dict[int, Task] = {}
    for task in items:
        if task.pid is None:
            continue
        mapping.setdefault(int(task.pid), task)
    return mapping


def orphan_reason(
    proc: ProcessInfo, task: Task, *, min_age: float = DEFAULT_MIN_AGE_SECONDS
) -> Optional[str]:
    """Почему процесс считается осиротевшим (``hung``/``leftover``) или ``None``."""
    if task.status == STATUS_RUNNING:
        return "hung" if proc.age_seconds >= min_age else None
    return "leftover"


def find_orphans(
    processes: Sequence[ProcessInfo],
    items: Sequence[Task],
    *,
    min_age: float = DEFAULT_MIN_AGE_SECONDS,
) -> list[ProcessInfo]:
    """Отобрать ``opencode run``-процессы, привязанные к реестру и подлежащие снятию."""
    by_pid = known_pids(list(items))
    orphans: list[ProcessInfo] = []
    for proc in processes:
        task = by_pid.get(proc.pid)
        if task is None:
            continue
        if not is_opencode_run(proc):
            continue
        if orphan_reason(proc, task, min_age=min_age) is None:
            continue
        orphans.append(proc)
    return sorted(orphans, key=lambda item: item.pid)


def kill_process_tree(pid: int) -> None:
    """Убить процесс с деревом потомков (общий приём ``collect``)."""
    _kill_process_tree(int(pid))


def _log_event(task: Task, event: dict[str, Any], *, path: Optional[Path] = None) -> None:
    """Дописать событие sweeper'а в NDJSON-лог задачи (ошибки лога не фатальны)."""
    log_path = Path(task.log_path) if task.log_path else tasks.log_path_for(
        task.task_id, path=path
    )
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        return


def sweep(
    *,
    path: Optional[Path] = None,
    min_age: Optional[float] = None,
    dry_run: bool = False,
    scanner: Optional[Callable[[], list[ProcessInfo]]] = None,
    killer: Optional[Callable[[int], None]] = None,
) -> SweepReport:
    """Найти и снять осиротевшие процессы, отметив их задачи ``blocked``.

    ``scanner``/``killer`` подменяемы (тесты, чужая ОС). ``dry_run=True``
    только перечисляет кандидатов: ничего не убивает и не меняет в реестре.
    """
    threshold = default_min_age() if min_age is None else max(0.0, float(min_age))
    scan = scanner or scan_processes
    processes = list(scan())
    items = tasks.list(path=path)
    candidates = find_orphans(processes, items, min_age=threshold)
    by_pid = known_pids(items)
    report = SweepReport(
        candidates=candidates,
        owners={proc.pid: by_pid[proc.pid].task_id for proc in candidates},
        scanned=len(processes),
        dry_run=dry_run,
    )
    if dry_run or not candidates:
        return report

    kill = killer or kill_process_tree
    for proc in candidates:
        try:
            kill(proc.pid)
        except OSError as exc:
            report.errors[proc.pid] = exc.__class__.__name__
            continue
        report.killed.append(proc.pid)
        task = by_pid[proc.pid]
        _log_event(
            task,
            {
                "type": "sweeper.orphan_killed",
                "pid": proc.pid,
                "age_seconds": round(proc.age_seconds, 1),
                "previous_status": task.status,
                "reason": orphan_reason(proc, task, min_age=threshold),
            },
            path=path,
        )
        if task.status == STATUS_RUNNING:
            updated = tasks.mark_blocked(task.task_id, note=NOTE_ORPHAN_KILLED, path=path)
            if updated is not None:
                report.blocked.append(updated.task_id)
    return report


# --- CLI -------------------------------------------------------------------


def _utf8_stdio() -> None:
    """UTF-8 в stdout/stderr: иначе кириллица ломается в консоли Windows."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, LookupError, AttributeError):
            continue


def _fmt_age(seconds: float) -> str:
    """Человекочитаемый возраст процесса."""
    if seconds >= 86400:
        return f"{seconds / 86400:.1f} сут"
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} ч"
    return f"{seconds / 60:.0f} мин"


def build_parser() -> argparse.ArgumentParser:
    """Парсер аргументов sweeper'а."""
    parser = argparse.ArgumentParser(
        prog="prokop.orchestrator.sweeper",
        description=(
            "Снять осиротевшие процессы opencode run, привязанные к tasks.json: "
            "задача running дольше порога или уже закрытая, а процесс жив."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="только показать кандидатов, ничего не убивать",
    )
    parser.add_argument(
        "--min-age",
        type=float,
        default=None,
        metavar="SECONDS",
        help=f"порог «завис», секунды (по умолчанию {DEFAULT_MIN_AGE_SECONDS:.0f})",
    )
    parser.add_argument(
        "--path",
        default=None,
        metavar="FILE",
        help="путь к реестру задач (по умолчанию orchestrator/tasks.json профиля)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Точка входа ``python -m prokop.orchestrator.sweeper``."""
    _utf8_stdio()
    args = build_parser().parse_args(argv)
    path = Path(args.path) if args.path else None
    try:
        report = sweep(path=path, min_age=args.min_age, dry_run=bool(args.dry_run))
    except SweepError as exc:
        print(f"сканирование процессов недоступно: {exc}", file=sys.stderr)
        return EXIT_SCAN_FAILED

    print(f"кандидатов: {report.count}")
    for proc in report.candidates:
        owner = report.owners.get(proc.pid, "?")
        print(f"  pid {proc.pid} ({_fmt_age(proc.age_seconds)}) → задача {owner}")
    if report.dry_run:
        print("итог: dry-run, никто не убит")
    else:
        print(
            f"итог: убито {len(report.killed)}, "
            f"blocked/orphan_killed {len(report.blocked)}, "
            f"ошибок {len(report.errors)}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover - запуск как модуль
    sys.exit(main())
