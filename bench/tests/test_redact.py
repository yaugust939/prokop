"""Редакция секретов: точные значения env и типовые шаблоны ключей."""

from __future__ import annotations

import json

import bench.harness.runner as runner_module
from bench.harness import redact, sandbox
from bench.harness.adapters.base import BaseAdapter, RunResult
from bench.harness.config import bench_dir, load_config
from bench.harness.runner import Runner

from _taskfactory import make_task

SECRET = "s3cr3t-unique-value-9f8e7d"


def test_literal_secret_is_masked():
    assert redact.redact_text("token=" + SECRET, [SECRET]) == "token=***"


def test_key_patterns_are_masked():
    assert "***" in redact.redact_text("Authorization: Bearer abc.def.ghi")
    assert "sk-***" in redact.redact_text("ключ sk-abcdef123456")
    assert "ghp_***" in redact.redact_text("токен ghp_abcdef123456")
    assert "api_key=***" in redact.redact_text("https://x/?api_key=abcd1234")


def test_collect_secrets_reads_only_present_env():
    assert redact.collect_secrets(["A", "B"], {"A": "one"}) == ["one"]
    assert redact.collect_secrets(["MISSING"], {}) == []


def test_redact_obj_is_recursive():
    payload = {
        "reasons": ["leak " + SECRET],
        "checks": {"token": SECRET, "nested": [SECRET]},
        "count": 1,
    }

    cleaned = redact.redact_obj(payload, [SECRET])

    assert SECRET not in json.dumps(cleaned, ensure_ascii=False)
    assert cleaned["checks"]["token"] == "***"
    assert cleaned["checks"]["nested"] == ["***"]
    assert cleaned["count"] == 1


def test_scrub_tree_removes_all_secrets_incl_binary_and_names(tmp_path):
    first = "alpha-secret-value"
    second = "beta-secret-value"
    (tmp_path / "text.txt").write_text(f"{first} / {second}", encoding="utf-8")
    (tmp_path / "blob.bin").write_bytes(b"\x00\xff" + second.encode("utf-8") + b"\x00")
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested" / f"dump-{first}.log").write_text("x", encoding="utf-8")

    sandbox.scrub_tree(tmp_path, [first, second])

    assert first.encode() not in (tmp_path / "text.txt").read_bytes()
    assert second.encode() not in (tmp_path / "text.txt").read_bytes()
    assert second.encode() not in (tmp_path / "blob.bin").read_bytes()
    names = " ".join(path.name for path in tmp_path.rglob("*"))
    assert first not in names and second not in names


class _LeakyAdapter(BaseAdapter):
    name = "fake"

    def __init__(self, task=None) -> None:
        self.task = task

    def version(self) -> str:
        return "leaky-1"

    def run(self, prompt, env, timeout_s):
        return RunResult(
            exit_code=0,
            stdout=f"ключ={SECRET}",
            stderr=f"Authorization: Bearer {SECRET}",
        )


def test_runner_saved_fields_have_no_secret(tmp_path, monkeypatch):
    secret = "s3cr3t-unique-value-9f8e7d"
    monkeypatch.setenv("DEEPSEEK_API_KEY", secret)

    validate_body = (
        "import json, os, sys\n"
        "secret = os.environ.get('DEEPSEEK_API_KEY', '')\n"
        "print(json.dumps({'pass': True, 'reasons': ['leak ' + secret],"
        " 'checks': {'token': secret}}))\n"
        "sys.exit(0)\n"
    )
    task = make_task(
        tmp_path,
        protected=[],
        fake_files={"ok.txt": "1"},
        validate_body=validate_body,
    )
    config = load_config(bench_dir() / "config.yaml")
    runner = Runner(config, bench_dir=bench_dir(), results_dir=tmp_path / "results")
    monkeypatch.setattr(
        runner_module,
        "create_adapter",
        lambda name, task=None: _LeakyAdapter(task),
    )

    rows = runner.run(["fake"], [task], k=1, run_id="redact-run")

    row = rows[0]
    assert secret not in json.dumps(row, ensure_ascii=False)
    assert secret not in runner.results_file.read_text(encoding="utf-8")
    assert "***" in row["stdout"]
    assert "***" in row["stderr"]
    assert row["reasons"] == ["leak ***"]
    assert row["checks"]["token"] == "***"
