"""Регресс на потерю задач/строк при конкуренции (вердикт G4, блокер 2).

Восемь процессов пишут одновременно: каждый заводит 20 задач в
``orchestrator/tasks.json`` и 20 строк в ``tasks.md``. Ожидание — 160 записей
там и там, без ``ACQUIRE_FAILED`` и без дублей: блокировка обязана
отрабатывать до дедлайна, а не молча пропускать тело.

Тест медленный (процессы + импорт пакета), поэтому вынесен отдельным файлом.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path


from prokop.orchestrator.reporter import _ID_SUFFIX_RE, _TRACKER_LINE_RE

#: Сколько процессов пишут одновременно.
PROCESSES = 8
#: Сколько записей делает каждый процесс.
PER_PROCESS = 20
#: Ожидаемое число записей (160).
EXPECTED = PROCESSES * PER_PROCESS

SRC = Path(__file__).resolve().parents[1] / "src"

RECORDER = '''
import json
import sys

sys.path.insert(0, r"__SRC__")

from pathlib import Path

from prokop.orchestrator import tasks as reg
from prokop.orchestrator.reporter import report_task

registry = Path(r"__REGISTRY__")
project = Path(r"__PROJECT__")
index = sys.argv[1]
failures = []

for step in range(__PER__):
    task_id = f"p{index}-{step}"
    try:
        reg.create(project=str(project), prompt="задача", task_id=task_id, path=registry)
        result = report_task(
            mode="file",
            project=str(project),
            description=f"задача {task_id}",
            allow_local_ids=True,
        )
        if not result.written:
            failures.append(f"{task_id}: {result.status} {result.reason}")
    except Exception as exc:  # noqa: BLE001 - нужен любой сбой записи
        failures.append(f"{task_id}: {type(exc).__name__}: {exc}")

print(json.dumps({"index": index, "failures": failures}, ensure_ascii=False))
sys.exit(1 if failures else 0)
'''


def test_cross_process_writes_keep_all_records(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    (project / ".prokop").mkdir(parents=True)
    tracker = project / ".prokop" / "tasks.md"
    tracker.write_text("", encoding="utf-8")
    registry = tmp_path / "orchestrator" / "tasks.json"

    script = tmp_path / "recorder.py"
    script.write_text(
        RECORDER.replace("__SRC__", str(SRC))
        .replace("__REGISTRY__", str(registry))
        .replace("__PROJECT__", str(project))
        .replace("__PER__", str(PER_PROCESS)),
        encoding="utf-8",
    )
    env = {
        **os.environ,
        "PROKOP_HOME": str(tmp_path / "home"),
        "PROKOP_PROFILE": "concurrency",
        "PYTHONIOENCODING": "utf-8",
    }
    processes = [
        subprocess.Popen(
            [sys.executable, str(script), str(index)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
        for index in range(PROCESSES)
    ]
    outputs = [process.communicate(timeout=240) for process in processes]

    combined = "\n".join(out + err for out, err in outputs)
    for process in processes:
        assert process.returncode == 0, combined
    assert "ACQUIRE_FAILED" not in combined
    assert "Traceback" not in combined

    tasks = json.loads(registry.read_text(encoding="utf-8"))["tasks"]
    assert len(tasks) == EXPECTED, f"в реестре {len(tasks)} из {EXPECTED}"
    assert len({task["task_id"] for task in tasks}) == EXPECTED

    lines = tracker.read_text(encoding="utf-8").splitlines()
    assert len(lines) == EXPECTED, f"в трекере {len(lines)} из {EXPECTED}"
    assert all(_TRACKER_LINE_RE.match(line) for line in lines)
    ids = [int(_ID_SUFFIX_RE.search(line).group("id")) for line in lines]
    assert len(set(ids)) == EXPECTED, "id в трекере продублировались"
    assert sorted(ids) == list(range(1, EXPECTED + 1))
    assert not list(tracker.parent.glob("*.tmp"))
