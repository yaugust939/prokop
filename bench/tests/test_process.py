"""Остановка дерева процессов и общий помощник `run_process`."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from bench.harness import sandbox


def _spawn_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def test_kill_process_tree_stops_child(tmp_path: Path):
    marker = tmp_path / "beat.txt"
    grandchild = tmp_path / "grandchild.py"
    grandchild.write_text(
        "import sys, time\n"
        "marker = sys.argv[1]\n"
        "while True:\n"
        "    with open(marker, 'a', encoding='utf-8') as fh:\n"
        "        fh.write('x')\n"
        "    time.sleep(0.05)\n",
        encoding="utf-8",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [sys.executable, str(parent), str(grandchild), str(marker)],
        **_spawn_kwargs(),
    )
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            if marker.is_file() and marker.stat().st_size > 3:
                break
            time.sleep(0.05)
        assert marker.is_file() and marker.stat().st_size > 0

        sandbox.kill_process_tree(proc.pid)
        proc.wait(timeout=10)

        size_after = marker.stat().st_size
        time.sleep(0.7)
        assert marker.stat().st_size == size_after, "дочерний процесс продолжал писать"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_run_process_returns_run_result():
    result = sandbox.run_process(
        [sys.executable, "-c", "print('hello')"],
        timeout=30,
    )

    assert result.exit_code == 0
    assert "hello" in result.stdout
    assert result.stderr == ""
    assert result.wall_s >= 0


def test_run_process_timeout_raises_after_killing():
    with pytest.raises(subprocess.TimeoutExpired):
        sandbox.run_process(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=0.5,
        )
