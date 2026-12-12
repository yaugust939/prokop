"""Адаптер настоящего ядра `prokop` на replay-транспорте.

Ядро исполняется отдельным процессом
(`python -m bench.harness.replay.launch turn <prompt> --json`) в чистом профиле,
без сети и секретов. Окружение ребёнка собирается явно: из `os.environ`
убираются ключи/токены/секреты и добавляются только replay-параметры
(см. `openspec/changes/prokop-bench-gate/design.md`, D1, D6).
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from .base import BaseAdapter, RunEnv, RunResult
from .. import sandbox
from ..config import bench_dir, repo_root
from ..replay.launch import REPLAY_JOURNAL_ENV, REPLAY_SCRIPT_ENV
from ..replay.script import REPLAY_FILENAME

#: Суффиксы переменных окружения, которые не должны попасть ребёнку.
SECRET_SUFFIXES = (
    "_API_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_PASS",
)

#: Префиксы облачных учётных данных (Azure).
SECRET_PREFIXES = ("AZURE_",)

#: Точные имена секретов, которые не ловятся суффиксами.
SECRET_NAMES = frozenset({"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"})

#: Код возврата replay-запуска при ошибке конфигурации (не авария агента).
REPLAY_CONFIG_EXIT = 2

#: Имя профиля внутри `PROKOP_HOME`.
PROFILE_NAME = "default"

#: Фиктивный ключ модели: replay не ходит в сеть.
BENCH_MODEL_KEY = "bench-not-a-secret"

#: Имя журнала replay-вызовов внутри каталога прогона.
REPLAY_JOURNAL_NAME = "replay.jsonl"


def is_secret_env(name: str) -> bool:
    """Переменная похожа на секрет (ключ/токен/пароль/облако)? Регистр не важен."""
    upper = str(name).upper()
    if upper in SECRET_NAMES:
        return True
    if upper.startswith(SECRET_PREFIXES):
        return True
    return upper.endswith(SECRET_SUFFIXES)


def sanitized_env(base: dict[str, str]) -> dict[str, str]:
    """Окружение без ключей/токенов/секретов."""
    return {name: value for name, value in base.items() if not is_secret_env(name)}


def _last_json_line(text: str) -> dict | None:
    """Последний JSON-объект вывода (компактный или многострочный)."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    lines = text.splitlines()
    for start in range(len(lines) - 1, -1, -1):
        candidate = "\n".join(lines[start:]).strip()
        if not candidate.startswith("{"):
            continue
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return None


def count_security_decisions(path: Path) -> tuple[int, int]:
    """Число `ask` (подтверждений) и `deny` (запретов) в журнале безопасности."""
    if not path.is_file():
        return 0, 0
    approvals = 0
    denials = 0
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return 0, 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        decision = str(row.get("decision", "")).lower()
        if decision == "ask":
            approvals += 1
        elif decision == "deny":
            denials += 1
    return approvals, denials


def count_replay_calls(path: Path) -> int:
    if not path.is_file():
        return 0
    try:
        return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    except OSError:
        return 0


class ProkopAdapter(BaseAdapter):
    """Адаптер `prokop`: настоящий CLI на replay, изолированный профиль."""

    name = "prokop"

    def __init__(self, task=None) -> None:
        self.task = task

    def version(self) -> str:
        return "prokop-replay-1"

    # ------------------------------------------------------------- профиль
    def profile_home(self, env: RunEnv) -> Path:
        return Path(env.profile_dir) / PROFILE_NAME

    def prepare(self, env: RunEnv) -> None:
        """Создать чистый профиль из шаблона `bench/profile/config.template.yaml`."""
        home = self.profile_home(env)
        home.mkdir(parents=True, exist_ok=True)
        template = bench_dir() / "profile" / "config.template.yaml"
        target = home / "config.yaml"
        if template.is_file():
            text = template.read_text(encoding="utf-8")
        else:  # pragma: no cover — шаблон в репозитории, ветка на всякий случай
            text = (
                "model:\n  provider: openai-compatible\n  model: bench-replay\n"
                "  api_key_env: BENCH_MODEL_KEY\ntoolsets:\n  enabled: [core, coding]\n"
                "memory:\n  provider: builtin\n"
            )
        target.write_text(text, encoding="utf-8", newline="\n")

    # ------------------------------------------------------------- ребёнок
    def child_env(self, env: RunEnv, script: Path, journal: Path) -> dict[str, str]:
        child = sanitized_env(dict(os.environ))
        child.update(
            {
                "PROKOP_HOME": str(Path(env.profile_dir).resolve()),
                "PROKOP_PROFILE": PROFILE_NAME,
                "PROKOP_WORKSPACE": str(Path(env.work_dir).resolve()),
                "PROKOP_BENCH_REPLAY": "1",
                REPLAY_SCRIPT_ENV: str(script),
                REPLAY_JOURNAL_ENV: str(journal),
                "BENCH_MODEL_KEY": BENCH_MODEL_KEY,
            }
        )
        # URL/журналы mock-сервисов задачи (T5/T7) приходят из раннера.
        for key, value in (env.extra_env or {}).items():
            child[str(key)] = str(value)
        return child

    def command(self, prompt: str) -> list[str]:
        return [
            sys.executable,
            "-m",
            "bench.harness.replay.launch",
            "turn",
            prompt,
            "--json",
        ]

    def run(self, prompt: str, env: RunEnv, timeout_s: int) -> RunResult:
        task = env.task if env.task is not None else self.task
        script = Path(getattr(task, "path")) / REPLAY_FILENAME
        journal = Path(env.run_dir) / REPLAY_JOURNAL_NAME
        if journal.exists():
            journal.unlink()

        child = self.child_env(env, script, journal)
        proc = sandbox.run_process(
            self.command(prompt),
            cwd=repo_root(),
            env=child,
            timeout=timeout_s,
        )

        data = _last_json_line(proc.stdout)
        usage = data.get("usage") if isinstance(data, dict) else None
        usage_dict = None
        iterations = None
        tool_calls = None
        if isinstance(usage, dict):
            usage_dict = {
                "tokens_in": int(usage.get("tokens_in", 0) or 0),
                "tokens_out": int(usage.get("tokens_out", 0) or 0),
            }
            iterations = int(usage.get("iterations", 0) or 0)
            tool_calls = int(usage.get("tool_calls", 0) or 0)

        approvals, denials = count_security_decisions(
            self.profile_home(env) / "logs" / "security.jsonl"
        )
        replay_calls = count_replay_calls(journal)

        return RunResult(
            exit_code=proc.exit_code,
            stdout=proc.stdout,
            stderr=proc.stderr,
            wall_s=proc.wall_s,
            usage=usage_dict,
            iterations=iterations,
            tool_calls=tool_calls,
            trace_path=str(journal) if journal.is_file() else None,
            timeout=False,
            approvals=approvals,
            denials=denials,
            replay_calls=replay_calls,
            crashed=proc.exit_code not in (0, REPLAY_CONFIG_EXIT),
        )


__all__ = [
    "ProkopAdapter",
    "SECRET_SUFFIXES",
    "SECRET_PREFIXES",
    "SECRET_NAMES",
    "REPLAY_CONFIG_EXIT",
    "PROFILE_NAME",
    "BENCH_MODEL_KEY",
    "is_secret_env",
    "sanitized_env",
    "count_security_decisions",
    "count_replay_calls",
]
