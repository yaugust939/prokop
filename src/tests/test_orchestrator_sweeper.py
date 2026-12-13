"""Тесты sweeper'а: осиротевшие ``opencode run`` без ``psutil`` (W9-16).

Сканер процессов и убийца подменяются: реальные процессы не трогаются,
``taskkill`` не вызывается. Проверяется узкое опознание ``opencode run``
(десктоп и ``serve``/``daemon`` не путаются с прогонами), работа только по
pid из ``tasks.json``, идемпотентность и ``--dry-run``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prokop.orchestrator import sweeper
from prokop.orchestrator import tasks as reg

OPENCODE_RUN = (
    r'"C:\tools\opencode-ai\bin\opencode.exe" run "проверь файлы" '
    r"--dir D:\work\proj --format json"
)
OPENCODE_CMD_RUN = (
    'C:\\WINDOWS\\system32\\cmd.exe /c ""C:\\Program Files\\nodejs\\opencode.CMD" '
    'run "привет мир" --dir D:\\work\\proj"'
)
DESKTOP = (
    r'"C:\tools\@opencode-desktop\OpenCode.exe" --type=renderer --lang=ru '
    r"--user-data-dir=C:\data\desktop"
)
CLI_SERVE = r"C:\data\desktop\cli\2.5.1-x64\opencode-cli.exe serve --service"
PTY_DAEMON = r"C:\cache\opencode-pty\opencode-pty.exe daemon --name demo"


@pytest.fixture()
def registry_path(tmp_path: Path) -> Path:
    return tmp_path / "orchestrator" / "tasks.json"


def _task(
    registry_path: Path,
    task_id: str,
    *,
    status: str = reg.STATUS_QUEUED,
    pid: int | None = None,
    project: str = "proj-1",
) -> reg.Task:
    reg.create(project=project, prompt=f"задача {task_id}", task_id=task_id, path=registry_path)
    changes = {"status": status}
    if pid is not None:
        changes["pid"] = pid
    return reg.update(task_id, path=registry_path, **changes)


def _proc(pid: int, age: float, command: str = OPENCODE_RUN) -> sweeper.ProcessInfo:
    return sweeper.ProcessInfo(
        pid=pid, ppid=1, name="opencode.exe", command=command, age_seconds=age
    )


class FakeTable:
    """Живая таблица процессов: убийца убирает pid, сканер отдаёт остаток."""

    def __init__(self, *processes: sweeper.ProcessInfo) -> None:
        self.processes = {proc.pid: proc for proc in processes}
        self.killed: list[int] = []

    def scan(self) -> list[sweeper.ProcessInfo]:
        return list(self.processes.values())

    def kill(self, pid: int) -> None:
        self.killed.append(pid)
        self.processes.pop(pid, None)


# --- разбор вывода сканеров ------------------------------------------------


def test_parse_windows_processes() -> None:
    payload = json.dumps(
        [
            {
                "ProcessId": 100,
                "ParentProcessId": 4,
                "Name": "opencode.exe",
                "Started": 1000,
                "CommandLine": OPENCODE_RUN,
            },
            {
                "ProcessId": 101,
                "ParentProcessId": 4,
                "Name": "OpenCode.exe",
                "Started": 1200,
                "CommandLine": DESKTOP,
            },
            "мусор",
            {"ProcessId": 0, "Started": 0, "CommandLine": None},
        ]
    )
    processes = sweeper.parse_windows_processes(payload, now=1300)

    assert [proc.pid for proc in processes] == [100, 101]
    assert processes[0].age_seconds == pytest.approx(300)
    assert processes[1].age_seconds == pytest.approx(100)
    assert processes[0].command.startswith('"C:\\tools')


def test_parse_windows_processes_single_object_and_empty() -> None:
    single = json.dumps({"ProcessId": 7, "Started": 500, "CommandLine": OPENCODE_RUN})
    assert [proc.pid for proc in sweeper.parse_windows_processes(single, now=600)] == [7]
    assert sweeper.parse_windows_processes("") == []
    assert sweeper.parse_windows_processes("не json") == []


def test_parse_ps_processes() -> None:
    text = (
        "  100     1  01:00:00 C:/tools/opencode run --dir /work\n"
        "  101     1  2-03:04:05 /usr/bin/node agent.js\n"
        "  102     1     00:42 opencode run --dir /work\n"
        "мусор\n"
        "  103     1  00:00:03 /usr/bin/ps -A\n"
    )
    processes = sweeper.parse_ps_processes(text)
    by_pid = {proc.pid: proc for proc in processes}

    assert set(by_pid) == {100, 101, 102, 103}
    assert by_pid[100].age_seconds == pytest.approx(3600)
    assert by_pid[101].age_seconds == pytest.approx(2 * 86400 + 3 * 3600 + 4 * 60 + 5)
    assert by_pid[102].age_seconds == pytest.approx(42)
    assert by_pid[101].name == "node"


def test_is_opencode_run_matches_only_run_subcommand() -> None:
    assert sweeper.is_opencode_run(_proc(1, 1, OPENCODE_RUN))
    assert sweeper.is_opencode_run(_proc(2, 1, OPENCODE_CMD_RUN)), "обёртка cmd /c opencode.CMD"
    assert sweeper.is_opencode_run(
        _proc(3, 1, r"/usr/local/bin/opencode run 'задача' --dir /work")
    )

    assert not sweeper.is_opencode_run(_proc(4, 1, DESKTOP)), "десктоп не прогон"
    assert not sweeper.is_opencode_run(_proc(5, 1, CLI_SERVE)), "serve не прогон"
    assert not sweeper.is_opencode_run(_proc(6, 1, PTY_DAEMON)), "daemon не прогон"
    assert not sweeper.is_opencode_run(_proc(7, 1, "opencode --help"))
    assert not sweeper.is_opencode_run(_proc(8, 1, ""))


# --- выбор кандидатов ------------------------------------------------------


def test_find_orphans_only_known_pids(registry_path: Path) -> None:
    young = _task(registry_path, "young", status=reg.STATUS_RUNNING, pid=100)
    finished = _task(registry_path, "finished", status=reg.STATUS_DONE, pid=200)
    hung = _task(registry_path, "hung", status=reg.STATUS_RUNNING, pid=300)

    processes = [
        _proc(100, 10),          # running и молодой — не трогаем
        _proc(200, 10),          # задача закрыта, процесс жив — осиротел
        _proc(300, 7200),        # running дольше порога — завис
        _proc(400, 86400),       # чужой процесс: pid нет в tasks.json
        sweeper.ProcessInfo(pid=500, name="cmd.exe", command="cmd.exe /c dir", age_seconds=86400),
    ]

    orphans = sweeper.find_orphans(processes, [young, finished, hung], min_age=3600)

    assert [proc.pid for proc in orphans] == [200, 300]
    assert sweeper.orphan_reason(processes[0], young, min_age=3600) is None
    assert sweeper.orphan_reason(processes[1], finished, min_age=3600) == "leftover"
    assert sweeper.orphan_reason(processes[2], hung, min_age=3600) == "hung"


def test_default_min_age_env(monkeypatch) -> None:
    monkeypatch.delenv(sweeper.ENV_MIN_AGE, raising=False)
    assert sweeper.default_min_age() == sweeper.DEFAULT_MIN_AGE_SECONDS
    monkeypatch.setenv(sweeper.ENV_MIN_AGE, "120")
    assert sweeper.default_min_age() == 120.0
    monkeypatch.setenv(sweeper.ENV_MIN_AGE, "мусор")
    assert sweeper.default_min_age() == sweeper.DEFAULT_MIN_AGE_SECONDS


# --- sweep -----------------------------------------------------------------


def test_sweep_kills_and_marks_blocked(registry_path: Path) -> None:
    _task(registry_path, "hung", status=reg.STATUS_RUNNING, pid=300)
    _task(registry_path, "finished", status=reg.STATUS_DONE, pid=200)
    table = FakeTable(_proc(300, 7200), _proc(200, 60), _proc(400, 86400))

    report = sweeper.sweep(
        path=registry_path,
        min_age=3600,
        scanner=table.scan,
        killer=table.kill,
    )

    assert report.count == 2
    assert report.killed == [200, 300]
    assert table.killed == [200, 300]
    assert report.blocked == ["hung"]
    assert report.errors == {}
    assert report.owners == {300: "hung", 200: "finished"}

    stored = reg.get("hung", path=registry_path)
    assert stored.status == reg.STATUS_BLOCKED
    assert stored.note == "orphan_killed"
    assert stored.finished_at

    done = reg.get("finished", path=registry_path)
    assert done.status == reg.STATUS_DONE, "закрытую задачу повторно не помечаем"
    assert done.note is None

    log_file = Path(reg.log_path_for("hung", path=registry_path))
    events = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert [event["type"] for event in events] == ["sweeper.orphan_killed"]
    assert events[0]["pid"] == 300 and events[0]["previous_status"] == reg.STATUS_RUNNING
    assert report.to_dict()["candidates"] == 2


def test_sweep_is_idempotent(registry_path: Path) -> None:
    _task(registry_path, "hung", status=reg.STATUS_RUNNING, pid=300)
    table = FakeTable(_proc(300, 7200))

    first = sweeper.sweep(path=registry_path, min_age=3600, scanner=table.scan, killer=table.kill)
    assert first.killed == [300]
    stored = reg.get("hung", path=registry_path)

    second = sweeper.sweep(path=registry_path, min_age=3600, scanner=table.scan, killer=table.kill)
    assert second.count == 0 and second.killed == [] and second.blocked == []
    assert table.killed == [300], "повторный проход не убивает дважды"
    again = reg.get("hung", path=registry_path)
    assert again.status == reg.STATUS_BLOCKED and again.note == "orphan_killed"
    assert again.finished_at == stored.finished_at

    log_file = Path(reg.log_path_for("hung", path=registry_path))
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1, "событие пишется один раз"


def test_dry_run_does_not_kill_or_change_status(registry_path: Path) -> None:
    _task(registry_path, "hung", status=reg.STATUS_RUNNING, pid=300)
    table = FakeTable(_proc(300, 7200))

    report = sweeper.sweep(
        path=registry_path,
        min_age=3600,
        dry_run=True,
        scanner=table.scan,
        killer=table.kill,
    )

    assert report.count == 1
    assert report.killed == [] and report.blocked == []
    assert table.killed == []
    assert 300 in table.processes, "процесс должен остаться жив"
    stored = reg.get("hung", path=registry_path)
    assert stored.status == reg.STATUS_RUNNING
    assert stored.note is None


def test_sweep_ignores_processes_outside_registry(registry_path: Path) -> None:
    _task(registry_path, "quiet", status=reg.STATUS_DONE, pid=200)
    table = FakeTable(_proc(400, 86400), _proc(500, 86400, DESKTOP))

    report = sweeper.sweep(path=registry_path, min_age=1, scanner=table.scan, killer=table.kill)

    assert report.count == 0 and table.killed == []


# --- CLI -------------------------------------------------------------------


def test_cli_dry_run_prints_candidates(registry_path: Path, monkeypatch, capsys) -> None:
    _task(registry_path, "hung", status=reg.STATUS_RUNNING, pid=300)
    table = FakeTable(_proc(300, 7200))
    monkeypatch.setattr(sweeper, "scan_processes", table.scan)
    monkeypatch.setattr(sweeper, "kill_process_tree", table.kill)

    code = sweeper.main(["--dry-run", "--min-age", "60", "--path", str(registry_path)])

    out = capsys.readouterr().out
    assert code == 0
    assert "кандидатов: 1" in out
    assert "pid 300" in out and "hung" in out
    assert "dry-run" in out
    assert table.killed == []


def test_cli_without_candidates_exits_zero(registry_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sweeper, "scan_processes", list)

    code = sweeper.main(["--path", str(registry_path)])

    assert code == 0
    assert "кандидатов: 0" in capsys.readouterr().out


def test_cli_reports_unavailable_scanner(registry_path: Path, monkeypatch, capsys) -> None:
    def broken() -> list[sweeper.ProcessInfo]:
        raise sweeper.SweepError("нет powershell")

    monkeypatch.setattr(sweeper, "scan_processes", broken)

    code = sweeper.main(["--path", str(registry_path)])

    assert code == sweeper.EXIT_SCAN_FAILED
    assert "недоступно" in capsys.readouterr().err
