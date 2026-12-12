"""Тесты replay-транспорта бенчмарка (`bench/harness/replay/`)."""

from __future__ import annotations

import json
import sys

import pytest

from bench.harness.replay import (
    ENV_FLAG,
    EXHAUSTED,
    ReplayError,
    ReplayRefused,
    ReplayScript,
    install,
    load_script,
)
from bench.harness.replay.script import SCHEMA
from bench.harness.replay.shim import JOURNAL_NAME, ReplayShim


def _script_dict() -> dict:
    return {
        "schema": SCHEMA,
        "model": "bench-replay",
        "responses": [
            {
                "tool_calls": [
                    {
                        "id": "c1",
                        "name": "run_command",
                        "arguments": {
                            "command": ["{python}", "-c", "print(1)"],
                        },
                    }
                ]
            },
            {"content": "готово"},
        ],
        "usage": {"tokens_in": 120, "tokens_out": 40},
    }


def _write_script(tmp_path, data: dict):
    path = tmp_path / "replay.json"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_load_and_validate(tmp_path):
    path = _write_script(tmp_path, _script_dict())
    script = load_script(path)

    assert script.model == "bench-replay"
    assert len(script.responses) == 2
    assert script.usage == {"tokens_in": 120, "tokens_out": 40}
    assert script.responses[0]["tool_calls"][0]["name"] == "run_command"

    bad_schema = _script_dict()
    bad_schema["schema"] = "prokop-bench-replay/999"
    with pytest.raises(ReplayError):
        ReplayScript.from_dict(bad_schema)

    no_responses = _script_dict()
    no_responses["responses"] = []
    with pytest.raises(ReplayError):
        ReplayScript.from_dict(no_responses)


def test_substitutions(tmp_path):
    data = _script_dict()
    data["responses"][0]["tool_calls"][0]["arguments"] = {
        "command": ["{python}", "-c", "print({{ENV:MY_SERVICE_URL}})"],
    }
    script = ReplayScript.from_dict(data)

    prepared = script.prepared_response(
        0, environ={"MY_SERVICE_URL": "http://127.0.0.1:9"}
    )
    command = prepared["tool_calls"][0]["arguments"]["command"]
    assert command[0] == sys.executable
    assert command[2] == "print(http://127.0.0.1:9)"

    empty = script.prepared_response(0, environ={})
    assert empty["tool_calls"][0]["arguments"]["command"][2] == "print()"


def test_exhaustion_returns_marker(tmp_path):
    data = _script_dict()
    data["responses"] = [{"content": "единственный ответ"}]
    script = ReplayScript.from_dict(data)

    assert script.response(0) == {"content": "единственный ответ"}
    assert script.response(1) == {"content": EXHAUSTED}
    assert script.response(99) == {"content": EXHAUSTED}


def test_usage_to_model_response(tmp_path):
    from prokop.transport.base import ModelResponse

    script = ReplayScript.from_dict(_script_dict())
    entry = script.prepared_response(0)
    response = script.to_model_response(entry)

    assert isinstance(response, ModelResponse)
    assert response.tool_calls[0]["name"] == "run_command"
    assert response.tool_calls[0]["arguments"]["command"] == [
        sys.executable,
        "-c",
        "print(1)",
    ]
    assert response.tokens_in == 120
    assert response.tokens_out == 40
    assert response.finish_reason == "tool_calls"


def test_install_refused_without_flag(monkeypatch):
    monkeypatch.delenv(ENV_FLAG, raising=False)
    script = ReplayScript.from_dict(_script_dict())

    with pytest.raises(ReplayRefused):
        install(script)

    from prokop.transport.http_transport import ChatCompletionsTransport

    # Обычный транспорт не подменён: это настоящий метод класса.
    assert getattr(ChatCompletionsTransport.call, "__name__", "") == "call"


def test_determinism(tmp_path):
    script = ReplayScript.from_dict(_script_dict())
    environ = {"MY_SERVICE_URL": "http://example.invalid"}

    first = ReplayShim(script, environ=environ)
    second = ReplayShim(script, environ=environ)
    sequence_a = [first.next_entry() for _ in range(3)]
    sequence_b = [second.next_entry() for _ in range(3)]

    assert sequence_a == sequence_b
    assert sequence_a[-1] == {"content": EXHAUSTED}


def test_journal_written(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_FLAG, "1")
    script = ReplayScript.from_dict(_script_dict())
    shim_obj = install(script, run_dir=tmp_path)
    try:
        first = shim_obj.call(None)
        second = shim_obj.call(None)
    finally:
        shim_obj.uninstall()

    journal = tmp_path / JOURNAL_NAME
    assert journal.is_file()
    lines = [
        json.loads(line)
        for line in journal.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert [row["seq"] for row in lines] == [1, 2]
    assert lines[0]["tool_calls"][0]["name"] == "run_command"
    assert lines[1]["content"] == "готово"
    assert first.tool_calls[0]["name"] == "run_command"
    assert second.content == "готово"


def test_shim_canary_transport_factory(tmp_path, monkeypatch):
    """Канарейка: фабрика контекста должна быть той же, что подменена."""
    monkeypatch.setenv(ENV_FLAG, "1")
    from prokop.cli.commands import Context
    from prokop.transport.http_transport import ChatCompletionsTransport

    assert Context.__dataclass_fields__["transport_factory"].default is ChatCompletionsTransport

    script = ReplayScript.from_dict(_script_dict())
    shim_obj = install(script, run_dir=tmp_path)
    try:
        shim_obj.assert_factory(ChatCompletionsTransport)
        with pytest.raises(ReplayRefused):
            shim_obj.assert_factory(object())
    finally:
        shim_obj.uninstall()

    with pytest.raises(ReplayRefused):
        shim_obj.assert_factory(ChatCompletionsTransport)
