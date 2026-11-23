"""Детерминированный адаптер `fake` для тестов раннера без ключей.

Ответ берётся из фикстуры `fake.files` в `task.yaml`: адаптер просто создаёт
перечисленные файлы в рабочей директории. Дополнительно поддерживается
`fake.commands` — список shell-команд, которые выполняются в рабочей
директории (`subprocess`, `shell=True`) после записи файлов; в командах токен
`{python}` заменяется на путь текущего интерпретатора. Сети адаптер не
использует. Метрики, которых у заглушки нет (токены, итерации, вызовы
инструментов), остаются `None`.
"""

from __future__ import annotations

import subprocess
import sys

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

        commands = self._commands(env)
        logs: list[str] = []
        errors: list[str] = []
        exit_code = 0
        ran = 0
        for raw in commands:
            ran += 1
            command = self._expand(raw)
            proc = subprocess.run(
                command,
                cwd=str(env.work_dir),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
            )
            if proc.stdout:
                logs.append(proc.stdout)
            if proc.returncode != 0:
                exit_code = proc.returncode
                errors.append(
                    f"command failed ({proc.returncode}): {command}\n{proc.stderr or ''}"
                )
                break

        stdout = f"fake: wrote {written} file(s)"
        if commands:
            stdout += f"; ran {ran} command(s)"
        if logs:
            stdout += "\n" + "".join(logs)

        return RunResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr="".join(errors),
            wall_s=0.0,
            usage=None,
            iterations=None,
            tool_calls=None,
            trace_path=None,
        )

    def _commands(self, env: RunEnv) -> list[str]:
        task = env.task if env.task is not None else self.task
        fake = getattr(task, "fake", None)
        if not isinstance(fake, dict):
            return []
        raw = fake.get("commands") or []
        if not isinstance(raw, list):
            raise ValueError("fake.commands должен быть списком строк")
        return [str(item) for item in raw]

    @staticmethod
    def _expand(command: str) -> str:
        return command.replace("{python}", f'"{sys.executable}"')
