"""Детерминированный адаптер `fake` для тестов раннера без ключей.

Ответ берётся из фикстуры `fake.files` в `task.yaml`: адаптер просто создаёт
перечисленные файлы в рабочей директории. Метрики, которых у заглушки нет
(токены, итерации, вызовы инструментов), остаются `None`.
"""

from __future__ import annotations

from .base import BaseAdapter, RunEnv, RunResult


class FakeAdapter(BaseAdapter):
    name = "fake"

    def __init__(self, task=None) -> None:
        self.task = task

    def version(self) -> str:
        return "fake-1"

    def run(self, prompt: str, env: RunEnv, timeout_s: int) -> RunResult:
        files = {}
        if env.task is not None and hasattr(env.task, "fake_files"):
            files = env.task.fake_files()
        written = 0
        for rel_path, content in files.items():
            target = env.work_dir / rel_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
            written += 1
        return RunResult(
            exit_code=0,
            stdout=f"fake: wrote {written} file(s)",
            stderr="",
            wall_s=0.0,
            usage=None,
            iterations=None,
            tool_calls=None,
            trace_path=None,
        )
