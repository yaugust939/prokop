"""Тесты писателя трассы: seq, режимы захвата, редакция, усечение, ошибки."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from prokop.trace.config import TraceConfig
from prokop.trace.reader import read_events
from prokop.trace.schema import TraceValidationError, TraceVersionError
from prokop.trace.writer import TraceWriter

CANARY = "sk-trace-canary-writer-123456789"


def _turn_start(**extra):
    payload = {"source": "cli", "provider": "deepseek", "model": "deepseek-chat"}
    payload.update(extra)
    return payload


def _tool_call(**extra):
    payload = {
        "tool": "run_command",
        "decision": "allow",
        "duration_ms": 5,
        "outcome": "ok",
        "result_size": 10,
        "result_sha256": "deadbeef",
        "message_id": 1,
        "arguments": {"command": f"echo {CANARY}", "api_key": CANARY},
        "result": f"вывод: {CANARY}",
    }
    payload.update(extra)
    return payload


def _raw_lines(path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_writer_seq_strictly_grows_and_common_fields(tmp_path):
    writer = TraceWriter(tmp_path, "sess-1", secrets=[CANARY])
    first = writer.emit("turn_start", **_turn_start())
    second = writer.emit(
        "model_call",
        provider="deepseek",
        model="deepseek-chat",
        key_id="abcd1234",
        attempt=1,
        latency_ms=12.0,
        tokens_in=10,
        tokens_out=4,
        finish_reason="stop",
        error_category=None,
    )
    third = writer.emit("turn_end", **{
        "status": "ok",
        "iterations": 1,
        "wall_s": 0.1,
        "tokens_in": 10,
        "tokens_out": 4,
        "tool_calls": 0,
        "retries": 0,
        "provider_switches": 0,
    })
    writer.close()

    path = tmp_path / "sess-1.jsonl"
    assert writer.path == path
    events = _raw_lines(path)
    assert [item["seq"] for item in events] == [0, 1, 2]
    assert [item["type"] for item in events] == ["turn_start", "model_call", "turn_end"]
    for item in events:
        assert item["v"] == 1
        assert item["session_id"] == "sess-1"
        assert item["parent_turn_id"] is None
        assert item["depth"] == 0
        assert isinstance(item["ts"], str)
    assert first["seq"] == 0
    assert second["seq"] == 1
    assert third["seq"] == 2
    assert writer.trace_write_errors == 0
    # Файл валиден для reader.
    assert len(read_events(path)) == 3


def test_once_turn_uses_turn_filename_and_injected_clock(tmp_path):
    fixed = datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc)
    writer = TraceWriter(tmp_path, turn_id="turn-abc", now_fn=lambda: fixed)
    writer.write({"type": "turn_start", **_turn_start()})
    writer.close()
    path = tmp_path / "turn-turn-abc.jsonl"
    assert path.exists()
    events = _raw_lines(path)
    assert events[0]["ts"] == fixed.isoformat()
    assert events[0]["turn_id"] == "turn-abc"


def test_metadata_mode_drops_arguments_texts_and_results(tmp_path):
    writer = TraceWriter(tmp_path, "sess-meta", capture="metadata", secrets=[CANARY])
    writer.emit("turn_start", **_turn_start())
    writer.emit("tool_call", **_tool_call())
    writer.close()

    raw = (tmp_path / "sess-meta.jsonl").read_text(encoding="utf-8")
    assert CANARY not in raw
    events = _raw_lines(tmp_path / "sess-meta.jsonl")
    tool = events[1]
    assert tool["type"] == "tool_call"
    assert tool["tool"] == "run_command"
    assert tool["outcome"] == "ok"
    assert tool["result_size"] == 10
    assert tool["result_sha256"] == "deadbeef"
    assert "arguments" not in tool
    assert "result" not in tool
    assert "echo " not in raw


def test_redacted_mode_masks_secrets_and_truncates_large_values(tmp_path):
    big = "x" * 5000
    config = TraceConfig(enabled=True, capture="redacted", max_value_bytes=100)
    writer = TraceWriter(tmp_path, "sess-red", config=config, secrets=[CANARY])
    writer.emit("turn_start", **_turn_start())
    writer.emit(
        "tool_call",
        **_tool_call(
            result=big,
            arguments={"command": f"echo {CANARY}", "api_key": CANARY},
        ),
    )
    writer.close()

    path = tmp_path / "sess-red.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert CANARY not in raw
    event = _raw_lines(path)[1]
    # Секрет в аргументах замаскирован.
    assert CANARY not in json.dumps(event, ensure_ascii=False)
    assert "***" in event["arguments"]["command"]
    # api_key — поле-секрет, значение целиком скрыто.
    assert event["arguments"]["api_key"] == "***"
    # Большой результат усечён с len/sha256 полного значения.
    truncated = event["result"]
    assert truncated["truncated"] is True
    assert truncated["len"] == len(big)
    assert truncated["sha256"] == hashlib.sha256(big.encode("utf-8")).hexdigest()
    assert len(truncated["preview"]) <= 100
    assert big not in raw


def test_full_mode_keeps_full_text_but_masks_secrets(tmp_path):
    big = "y" * 5000
    writer = TraceWriter(tmp_path, "sess-full", capture="full", max_value_bytes=100, secrets=[CANARY])
    writer.emit("turn_start", **_turn_start())
    writer.emit(
        "tool_call",
        **_tool_call(
            result=f"{big} {CANARY}",
            arguments={"command": f"echo {CANARY}", "api_key": CANARY},
        ),
    )
    writer.close()

    path = tmp_path / "sess-full.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert CANARY not in raw
    assert "***" in raw
    event = _raw_lines(path)[1]
    assert event["result"].startswith(big), "full не усекает"
    assert CANARY not in event["result"]
    assert event["arguments"]["api_key"] == "***"


def test_canary_absent_in_all_modes(tmp_path):
    for mode in ("metadata", "redacted", "full"):
        writer = TraceWriter(tmp_path / mode, f"sess-{mode}", capture=mode, secrets=[CANARY])
        writer.emit("turn_start", **_turn_start())
        writer.emit("tool_call", **_tool_call())
        writer.close()
        for file in (tmp_path / mode).glob("*.jsonl"):
            assert CANARY not in file.read_text(encoding="utf-8"), mode


def test_write_error_does_not_raise_and_counts_errors(tmp_path):
    blocked = tmp_path / "blocked"
    blocked.write_text("это файл, а не каталог", encoding="utf-8")
    writer = TraceWriter(blocked, "sess-err", secrets=[CANARY])
    result = writer.emit("turn_start", **_turn_start())
    assert result is None
    assert writer.trace_write_errors == 1
    assert writer.write_errors == 1
    assert writer.emit("turn_start", **_turn_start()) is None
    assert writer.trace_write_errors == 2
    writer.close()


def test_validation_error_propagates(tmp_path):
    writer = TraceWriter(tmp_path, "sess-val")
    with pytest.raises(TraceValidationError):
        writer.emit("model_call", provider="deepseek")
    assert writer.trace_write_errors == 0
    writer.close()


def test_version_mismatch_in_write_raises(tmp_path):
    writer = TraceWriter(tmp_path, "sess-v")
    event = {"v": 2, "type": "turn_start", **_turn_start()}
    with pytest.raises(TraceVersionError):
        writer.write(event)
    writer.close()


def test_unsupported_capture_raises(tmp_path):
    with pytest.raises(ValueError):
        TraceWriter(tmp_path, "sess-bad", capture="everything")


def test_session_id_is_sanitized_against_path_traversal(tmp_path):
    writer = TraceWriter(tmp_path, "../evil/id")
    writer.emit("turn_start", **_turn_start())
    writer.close()
    assert writer.path.parent == tmp_path
    assert ".." not in writer.path.name
    assert writer.path.name.endswith(".jsonl")
    assert writer.path.exists()


def test_write_alias_and_emit_payload(tmp_path):
    writer = TraceWriter(tmp_path, "sess-alias")
    writer.write_event({"type": "turn_start", **_turn_start()})
    writer.write({"type": "turn_end", **{
        "status": "ok",
        "iterations": 1,
        "wall_s": 0.0,
        "tokens_in": 0,
        "tokens_out": 0,
        "tool_calls": 0,
        "retries": 0,
        "provider_switches": 0,
    }})
    writer.close()
    assert [event["seq"] for event in read_events(tmp_path / "sess-alias.jsonl")] == [0, 1]


def _model_call_with_reasoning(reasoning, **extra):
    payload = {
        "provider": "deepseek",
        "model": "deepseek-reasoner",
        "key_id": "abcd1234",
        "attempt": 1,
        "latency_ms": 1.0,
        "tokens_in": 10,
        "tokens_out": 40,
        "finish_reason": "stop",
        "error_category": None,
        "response": {
            "content": "ответ модели",
            "tool_calls": [],
            "reasoning": reasoning,
            "finish_reason": "stop",
            "tokens_in": 10,
            "tokens_out": 40,
            "model": "deepseek-reasoner",
            "provider": "deepseek",
            "usage_present": True,
        },
    }
    payload.update(extra)
    return payload


def test_full_mode_masks_secret_in_reasoning(tmp_path):
    reasoning = f"сначала подумаю, ключ {CANARY}, потом отвечу"
    writer = TraceWriter(tmp_path, "sess-reason-full", capture="full", secrets=[CANARY])
    writer.emit("model_call", **_model_call_with_reasoning(reasoning))
    writer.close()

    path = tmp_path / "sess-reason-full.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert CANARY not in raw
    event = _raw_lines(path)[0]
    response = event["response"]
    assert response["content"] == "ответ модели"
    assert "***" in response["reasoning"]
    assert "сначала подумаю" in response["reasoning"]
    assert CANARY not in response["reasoning"]


def test_metadata_mode_drops_response_and_reasoning(tmp_path):
    reasoning = "секретные рассуждения модели"
    writer = TraceWriter(tmp_path, "sess-reason-meta", capture="metadata")
    payload = _model_call_with_reasoning(reasoning)
    payload["reasoning"] = reasoning
    writer.emit("model_call", **payload)
    writer.close()

    path = tmp_path / "sess-reason-meta.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert "секретные рассуждения" not in raw
    assert "ответ модели" not in raw
    event = _raw_lines(path)[0]
    assert event["type"] == "model_call"
    assert event["model"] == "deepseek-reasoner"
    assert "response" not in event
    assert "reasoning" not in event


def test_redacted_mode_truncates_long_reasoning_and_masks_secret(tmp_path):
    long_reasoning = "мысль " * 1000
    writer = TraceWriter(
        tmp_path,
        "sess-reason-red",
        capture="redacted",
        max_value_bytes=100,
        secrets=[CANARY],
    )
    writer.emit("model_call", **_model_call_with_reasoning(long_reasoning))
    writer.emit(
        "model_call",
        **_model_call_with_reasoning(f"рассуждение с ключом {CANARY}"),
    )
    writer.close()

    path = tmp_path / "sess-reason-red.jsonl"
    raw = path.read_text(encoding="utf-8")
    assert long_reasoning.strip() not in raw
    assert CANARY not in raw
    events = _raw_lines(path)
    truncated = events[0]["response"]["reasoning"]
    assert isinstance(truncated, dict)
    assert truncated["truncated"] is True
    assert truncated["len"] == len(long_reasoning)
    assert truncated["bytes"] == len(long_reasoning.encode("utf-8"))
    assert (
        truncated["sha256"]
        == hashlib.sha256(long_reasoning.encode("utf-8")).hexdigest()
    )
    assert len(truncated["preview"]) <= 100
    masked = events[1]["response"]["reasoning"]
    assert "***" in masked
    assert CANARY not in masked


def test_key_id_preserved_and_json_valid_in_all_capture_modes(tmp_path):
    for mode in ("metadata", "redacted", "full"):
        writer = TraceWriter(
            tmp_path / mode,
            f"sess-{mode}",
            capture=mode,
            secrets=[CANARY],
        )
        writer.emit("turn_start", **_turn_start())
        writer.emit(
            "model_call",
            provider="deepseek",
            model="deepseek-chat",
            key_id="abcd1234",
            attempt=1,
            latency_ms=1.0,
            tokens_in=10,
            tokens_out=4,
            finish_reason="stop",
            error_category=None,
            content=f'text with "tokens_in": 10 and key {CANARY}',
        )
        writer.close()
        raw_lines = (tmp_path / mode / f"sess-{mode}.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        events = [json.loads(line) for line in raw_lines if line.strip()]
        model_call = [item for item in events if item["type"] == "model_call"][0]
        assert model_call["key_id"] == "abcd1234", mode
        assert model_call["tokens_in"] == 10, mode
        assert CANARY not in json.dumps(model_call, ensure_ascii=False)
