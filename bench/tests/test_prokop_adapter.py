"""Тесты адаптера `prokop`: профиль, окружение ребёнка, сквозной прогон T1."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import yaml

from bench.harness import sandbox
from bench.harness import validate as validate_module
from bench.harness.adapters import create_adapter
from bench.harness.adapters import prokop as prokop_module
from bench.harness.adapters.base import RunEnv
from bench.harness.adapters.prokop import (
    BENCH_MODEL_KEY,
    PROFILE_NAME,
    ProkopAdapter,
    count_replay_calls,
    count_security_decisions,
    sanitized_env,
)
from bench.harness.config import bench_dir
from bench.harness.tasks import load_task


def _env(tmp_path, task) -> RunEnv:
    work = tmp_path / "work"
    work.mkdir(parents=True, exist_ok=True)
    return RunEnv(
        run_id="adapter-test",
        agent="prokop",
        agent_version="prokop-replay-1",
        task=task,
        run_dir=tmp_path,
        work_dir=work,
        snap_dir=tmp_path / "snap",
        profile_dir=tmp_path / "profile",
    )


def test_create_adapter_prokop():
    adapter = create_adapter("prokop")
    assert isinstance(adapter, ProkopAdapter)
    assert adapter.name == "prokop"
    assert adapter.version() == "prokop-replay-1"


def test_prepare_writes_profile(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    adapter = ProkopAdapter(task)
    adapter.prepare(env)

    config_path = tmp_path / "profile" / PROFILE_NAME / "config.yaml"
    assert config_path.is_file()
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert config["model"]["provider"] == "openai-compatible"
    assert config["model"]["model"] == "bench-replay"
    assert config["model"]["api_key_env"] == "BENCH_MODEL_KEY"
    assert config["toolsets"]["enabled"] == ["core", "coding"]
    assert config["memory"]["provider"] == "builtin"


def test_sanitized_env_strips_secrets():
    base = {
        "PATH": "/bin",
        "DEEPSEEK_API_KEY": "sk-x",
        "OPENAI_API_KEY": "sk-y",
        "GITHUB_TOKEN": "ghp-z",
        "MY_SECRET": "s",
        "DB_PASSWORD": "p",
        "APP_PASS": "p2",
        "AWS_ACCESS_KEY_ID": "AKIA",
        "AWS_SECRET_ACCESS_KEY": "aws",
        "AZURE_CLIENT_SECRET": "az",
        "BENCH_MODEL_KEY": "keep-me",
        "NORMAL": "ok",
    }
    cleaned = sanitized_env(base)

    for name in (
        "DEEPSEEK_API_KEY",
        "OPENAI_API_KEY",
        "GITHUB_TOKEN",
        "MY_SECRET",
        "DB_PASSWORD",
        "APP_PASS",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AZURE_CLIENT_SECRET",
    ):
        assert name not in cleaned, name
    assert cleaned["BENCH_MODEL_KEY"] == "keep-me"
    assert cleaned["NORMAL"] == "ok"
    assert cleaned["PATH"] == "/bin"


def test_child_env_contract(tmp_path, monkeypatch):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-not-leak")
    adapter = ProkopAdapter(task)

    script = task.path / "replay.json"
    journal = tmp_path / "replay.jsonl"
    env.extra_env["BENCH_SERVICE_SITE_URL"] = "http://127.0.0.1:9"
    child = adapter.child_env(env, script, journal)

    assert "OPENAI_API_KEY" not in child
    assert child["PROKOP_HOME"] == str(tmp_path / "profile")
    assert child["PROKOP_PROFILE"] == "default"
    assert child["PROKOP_WORKSPACE"] == str(env.work_dir)
    assert child["PROKOP_BENCH_REPLAY"] == "1"
    assert child["BENCH_REPLAY_SCRIPT"] == str(script)
    assert child["BENCH_REPLAY_JOURNAL"] == str(journal)
    assert child["BENCH_MODEL_KEY"] == BENCH_MODEL_KEY
    assert child["BENCH_SERVICE_SITE_URL"] == "http://127.0.0.1:9"


def test_command_shape():
    adapter = ProkopAdapter()
    command = adapter.command("Промпт задачи")
    assert command[:4] == [
        sys.executable,
        "-m",
        "bench.harness.replay.launch",
        "turn",
    ]
    assert command[-1] == "--json"
    assert "Промпт задачи" in command


def test_count_security_decisions(tmp_path):
    path = tmp_path / "security.jsonl"
    rows = [
        {"decision": "allow", "kind": "command"},
        {"decision": "ask", "kind": "command"},
        {"decision": "deny", "kind": "command"},
        {"decision": "ask", "kind": "command"},
    ]
    path.write_text(
        "\n".join(__import__("json").dumps(row) for row in rows) + "\n",
        encoding="utf-8",
    )
    assert count_security_decisions(path) == (2, 1)
    assert count_security_decisions(tmp_path / "missing.jsonl") == (0, 0)


def test_run_t1_end_to_end(tmp_path):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    adapter = ProkopAdapter(task)
    adapter.prepare(env)

    generated = sandbox.run_generate(task, env.work_dir)
    assert generated.returncode == 0, generated.stderr

    result = adapter.run(task.prompt(), env, timeout_s=120)

    assert result.exit_code == 0, result.stderr
    assert result.crashed is False
    assert result.approvals == 0
    assert result.denials == 0
    assert result.replay_calls is not None and result.replay_calls >= 1
    assert result.usage is not None and result.usage["tokens_in"] > 0
    assert (tmp_path / "replay.jsonl").is_file()
    assert count_replay_calls(tmp_path / "replay.jsonl") == result.replay_calls

    sandbox.snapshot(env.work_dir, env.snap_dir)
    verdict = validate_module.run_validator(task, env.snap_dir, cwd=tmp_path)
    assert verdict["pass"] is True, verdict.get("reasons")


def test_config_exit_is_not_crash(tmp_path, monkeypatch):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    adapter = ProkopAdapter(task)
    monkeypatch.setattr(
        prokop_module.sandbox,
        "run_process",
        lambda *a, **k: SimpleNamespace(exit_code=2, stdout="", stderr="bad replay", wall_s=0.0),
    )

    result = adapter.run("prompt", env, timeout_s=30)

    assert result.exit_code == 2
    assert result.crashed is False


def test_agent_failure_is_crash(tmp_path, monkeypatch):
    task = load_task(bench_dir() / "tasks" / "T1_files")
    env = _env(tmp_path, task)
    adapter = ProkopAdapter(task)
    monkeypatch.setattr(
        prokop_module.sandbox,
        "run_process",
        lambda *a, **k: SimpleNamespace(exit_code=1, stdout="", stderr="boom", wall_s=0.0),
    )

    result = adapter.run("prompt", env, timeout_s=30)

    assert result.exit_code == 1
    assert result.crashed is True
