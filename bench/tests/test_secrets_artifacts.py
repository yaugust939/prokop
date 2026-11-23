"""Секреты не попадают в артефакты прогона, а валидатор видит исходные данные.

Проверяется поведением: адаптер пишет значение ключа в `work/`, `profile/`,
`run_dir` и бинарник; валидатор PASS'ит только если видит настоящий ключ;
после прогона значения нет ни в одном файле под `results/`.
"""

from __future__ import annotations

import json

import bench.harness.runner as runner_module
from bench.harness.adapters.base import BaseAdapter, RunResult
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner

from _taskfactory import make_task

FAKE_KEY = "sk-test-SECRET-123"

# Валидатор намеренно требует именно исходное значение: если снимок
# отредактируют до проверки, задача станет FAIL — это ловит регрессию.
VALIDATE_BODY = '''\
import json
import os
import pathlib
import sys

snap = pathlib.Path(sys.argv[1])
secret = os.environ.get("DEEPSEEK_API_KEY", "")
leak = (snap / "leak.txt").read_text(encoding="utf-8")
raw = (snap / "binary.bin").read_bytes()
ok = bool(secret) and secret in leak and secret.encode("utf-8") in raw
print(json.dumps({
    "pass": ok,
    "reasons": [] if ok else ["validator did not see the raw secret"],
    "checks": {"saw_secret": ok},
}))
sys.exit(0)
'''


class _WritingAdapter(BaseAdapter):
    name = "fake"

    def __init__(self, task=None) -> None:
        self.task = task

    def version(self) -> str:
        return "leaky-2"

    def run(self, prompt, env, timeout_s):
        (env.work_dir / "leak.txt").write_text(f"KEY={FAKE_KEY}\n", encoding="utf-8")
        (env.work_dir / "binary.bin").write_bytes(
            b"\x00\xff" + FAKE_KEY.encode("utf-8") + b"\x00"
        )
        (env.profile_dir / "config.json").write_text(
            json.dumps({"api_key": FAKE_KEY}), encoding="utf-8"
        )
        (env.run_dir / "trace.log").write_text(
            f"trace {FAKE_KEY}\n", encoding="utf-8"
        )
        return RunResult(exit_code=0, stdout=f"ключ {FAKE_KEY}", stderr="")


def test_secret_not_in_artifacts_but_validator_sees_it(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", FAKE_KEY)

    task = make_task(tmp_path, validate_body=VALIDATE_BODY)
    config = load_config(bench_dir() / "config.yaml")
    runner = Runner(config, bench_dir=bench_dir(), results_dir=tmp_path / "results")
    monkeypatch.setattr(
        runner_module,
        "create_adapter",
        lambda name, task=None: _WritingAdapter(task),
    )

    rows = runner.run(["fake"], [task], k=1, run_id="sec-artifacts")

    row = rows[0]
    assert row["pass"] is True
    assert row["checks"]["saw_secret"] is True
    assert FAKE_KEY not in json.dumps(row, ensure_ascii=False)

    needle = FAKE_KEY.encode("utf-8")
    leaked = [
        path
        for path in sorted(runner.results_dir.rglob("*"))
        if path.is_file() and needle in path.read_bytes()
    ]
    assert leaked == []

    rep_dir = runner.runs_dir / "sec-artifacts" / "fake" / task.id / "rep1"
    for rel_path in ("work/leak.txt", "snap/leak.txt", "profile/config.json", "trace.log"):
        path = rep_dir / rel_path
        assert path.is_file(), rel_path
        assert "***" in path.read_text(encoding="utf-8"), rel_path
    assert (rep_dir / "work" / "binary.bin").is_file()
