"""Фабрика временных задач для тестов раннера (не собирается как тест)."""

from __future__ import annotations

import json
from pathlib import Path

from bench.harness.tasks import load_task

GENERATE = '''\
import argparse
import pathlib

parser = argparse.ArgumentParser()
parser.add_argument("--out")
parser.add_argument("--seed")
args = parser.parse_args()
out = pathlib.Path(args.out)
out.mkdir(parents=True, exist_ok=True)
(out / "input.txt").write_text("orig", encoding="utf-8")
'''

DEFAULT_VALIDATE = '''\
import json
import sys

print(json.dumps({"pass": True, "reasons": [], "checks": {}}))
sys.exit(0)
'''


def make_task(
    base: Path,
    name: str = "Tmp_task",
    protected=None,
    fake_files=None,
    validate_body: str | None = None,
    services=None,
):
    """Создать временный каталог задачи и загрузить её контракт."""
    base = Path(base)
    task_dir = base / name
    task_dir.mkdir(parents=True)
    (task_dir / "TASK.md").write_text("Выполни задачу\n", encoding="utf-8")
    (task_dir / "generate.py").write_text(GENERATE, encoding="utf-8")
    (task_dir / "validate.py").write_text(validate_body or DEFAULT_VALIDATE, encoding="utf-8")

    protected_yaml = "[" + ", ".join(json.dumps(item) for item in (protected or [])) + "]"
    services_yaml = "[" + ", ".join(json.dumps(item) for item in (services or [])) + "]"

    fake_block = ""
    if fake_files is not None:
        lines = "\n".join(
            f"    {json.dumps(key)}: {json.dumps(value)}"
            for key, value in fake_files.items()
        )
        fake_block = "fake:\n  files:\n" + lines + "\n"

    body = (
        f"id: {name}\n"
        "title: Временная задача\n"
        "category: core\n"
        "seed: 7\n"
        "profile: cold\n"
        f"services: {services_yaml}\n"
        f"protected: {protected_yaml}\n"
        "phases:\n"
        "  - id: main\n"
        "    prompt: TASK.md\n"
        + fake_block
    )
    (task_dir / "task.yaml").write_text(body, encoding="utf-8")
    return load_task(task_dir)
