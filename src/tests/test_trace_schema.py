"""Тесты схемы трассы, редакции и чтения/экспорта (без сети)."""

from __future__ import annotations

import json

import pytest

from prokop.security.redact import MASK, make_scrubber
from prokop.trace.reader import export_trace, iter_events, read_events
from prokop.trace.schema import (
    COMMON_FIELDS,
    EVENT_TYPES,
    REQUIRED_FIELDS_BY_TYPE,
    TRACE_VERSION,
    TraceValidationError,
    TraceVersionError,
    make_event,
    validate_event,
)

SECRET = "sk-trace-canary-schema-123456"


def _base(event_type: str = "turn_start", **extra):
    event = {
        "v": TRACE_VERSION,
        "ts": "2026-12-15T10:00:00+00:00",
        "session_id": "sess-1",
        "turn_id": "turn-1",
        "parent_turn_id": None,
        "depth": 0,
        "seq": 0,
        "type": event_type,
    }
    event.update(extra)
    return event


def _valid_payload(event_type: str) -> dict:
    return {
        "turn_start": {"source": "cli", "provider": "deepseek", "model": "deepseek-chat"},
        "model_call": {
            "provider": "deepseek",
            "model": "deepseek-chat",
            "key_id": "abcd1234",
            "attempt": 1,
            "latency_ms": 12.5,
            "tokens_in": 10,
            "tokens_out": 20,
            "finish_reason": "stop",
            "error_category": None,
        },
        "retry": {"category": "transient", "delay_s": 0.5, "attempt": 2},
        "provider_switch": {
            "from_provider": "deepseek",
            "to_provider": "backup",
            "reason": "transient",
        },
        "tool_call": {
            "tool": "run_command",
            "decision": "allow",
            "duration_ms": 5,
            "outcome": "ok",
            "result_size": 3,
            "result_sha256": "abc",
            "message_id": 2,
        },
        "compression": {"messages_before": 10, "messages_after": 4, "tokens": 100},
        "hook_error": {"hook": "my_hook", "event": "on_turn_end", "error": "timeout"},
        "turn_end": {
            "status": "ok",
            "iterations": 2,
            "wall_s": 1.5,
            "tokens_in": 10,
            "tokens_out": 20,
            "tool_calls": 1,
            "retries": 0,
            "provider_switches": 0,
        },
    }[event_type]


# --- схема -----------------------------------------------------------------


def test_schema_constants():
    assert TRACE_VERSION == 1
    assert set(EVENT_TYPES) == {
        "turn_start",
        "model_call",
        "retry",
        "provider_switch",
        "tool_call",
        "compression",
        "hook_error",
        "turn_end",
    }
    assert set(COMMON_FIELDS) == {
        "v",
        "ts",
        "session_id",
        "turn_id",
        "parent_turn_id",
        "depth",
        "seq",
        "type",
    }
    assert set(REQUIRED_FIELDS_BY_TYPE) == set(EVENT_TYPES)


@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_each_event_type_validates(event_type):
    event = _base(event_type, **_valid_payload(event_type))
    assert validate_event(event) == event


@pytest.mark.parametrize("event_type", EVENT_TYPES)
def test_each_event_type_requires_its_fields(event_type):
    event = _base(event_type)
    with pytest.raises(TraceValidationError):
        validate_event(event)


def test_version_mismatch_raises_trace_version_error():
    event = _base(**_valid_payload("turn_start"))
    event["v"] = 2
    with pytest.raises(TraceVersionError) as excinfo:
        validate_event(event)
    assert excinfo.value.version == 2


def test_missing_version_raises_trace_version_error():
    event = _base(**_valid_payload("turn_start"))
    del event["v"]
    with pytest.raises(TraceVersionError):
        validate_event(event)


def test_unknown_type_raises_validation_error():
    event = _base("mystery", **_valid_payload("turn_start"))
    with pytest.raises(TraceValidationError):
        validate_event(event)


def test_missing_common_field_raises_validation_error():
    for field in ("ts", "session_id", "turn_id", "parent_turn_id", "depth", "seq"):
        event = _base(**_valid_payload("turn_start"))
        del event[field]
        with pytest.raises(TraceValidationError):
            validate_event(event)


def test_missing_payload_field_raises_validation_error():
    event = _base("model_call", **_valid_payload("model_call"))
    del event["provider"]
    with pytest.raises(TraceValidationError):
        validate_event(event)

    event = _base("tool_call", **_valid_payload("tool_call"))
    del event["outcome"]
    with pytest.raises(TraceValidationError):
        validate_event(event)


def test_non_mapping_event_raises():
    with pytest.raises(TraceValidationError):
        validate_event(["не словарь"])


@pytest.mark.parametrize("seq", [-1, "0", 1.5, True])
def test_seq_must_be_non_negative_int(seq):
    event = _base(**_valid_payload("turn_start"))
    event["seq"] = seq
    with pytest.raises(TraceValidationError):
        validate_event(event)


def test_make_event_builds_valid_event():
    event = make_event(
        "turn_start",
        session_id="s1",
        turn_id="t1",
        source="cli",
        provider="deepseek",
        model="deepseek-chat",
        seq=3,
    )
    assert event["v"] == 1
    assert event["seq"] == 3
    assert validate_event(event) == event


def test_validate_event_allows_null_payload_values():
    event = _base(
        "model_call",
        provider="deepseek",
        model="deepseek-chat",
        key_id=None,
        attempt=1,
        latency_ms=None,
        tokens_in=None,
        tokens_out=None,
        finish_reason=None,
        error_category=None,
    )
    assert validate_event(event)["tokens_in"] is None


# --- make_scrubber ---------------------------------------------------------


def test_make_scrubber_masks_known_secret_and_patterns():
    scrub = make_scrubber([SECRET])
    text = (
        f"ключ {SECRET}; Authorization: Bearer abcdef123456; "
        "sk-abcdefgh12345; api_key=supervalue; password: hunter2"
    )
    cleaned = scrub(text)
    assert SECRET not in cleaned
    assert "abcdef123456" not in cleaned
    assert "sk-abcdefgh12345" not in cleaned
    assert "supervalue" not in cleaned
    assert "hunter2" not in cleaned
    assert MASK in cleaned


def test_make_scrubber_handles_none_and_empty_secrets():
    scrub = make_scrubber([])
    assert scrub(None) == ""
    assert scrub("обычный текст") == "обычный текст"
    assert scrub("Authorization: secret-token") == "Authorization: ***"


def test_make_scrubber_json_style_field():
    scrub = make_scrubber([SECRET])
    payload = json.dumps({"api_key": SECRET, "note": SECRET}, ensure_ascii=False)
    cleaned = scrub(payload)
    assert SECRET not in cleaned
    assert "***" in cleaned


# --- читатель и экспорт ----------------------------------------------------


def _write_lines(path, events):
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in events) + "\n",
        encoding="utf-8",
    )


def test_reader_filters_by_type_and_turn(tmp_path):
    events = [
        _base("turn_start", seq=0, **_valid_payload("turn_start")),
        _base(
            "tool_call",
            seq=1,
            turn_id="turn-2",
            **_valid_payload("tool_call"),
        ),
        _base("tool_call", seq=2, **_valid_payload("tool_call")),
        _base("turn_end", seq=3, **_valid_payload("turn_end")),
    ]
    path = tmp_path / "sess-1.jsonl"
    _write_lines(path, events)

    all_events = read_events(path)
    assert [item["seq"] for item in all_events] == [0, 1, 2, 3]
    tools = read_events(path, event_type="tool_call")
    assert [item["seq"] for item in tools] == [1, 2]
    turn2 = read_events(path, turn_id="turn-2")
    assert [item["type"] for item in turn2] == ["tool_call"]
    combined = read_events(path, event_type={"tool_call"}, turn_id="turn-1")
    assert [item["seq"] for item in combined] == [2]
    assert len(list(iter_events(path))) == 4


def test_reader_raises_version_error_for_v2(tmp_path):
    path = tmp_path / "sess-1.jsonl"
    event = _base("turn_start", **_valid_payload("turn_start"))
    event["v"] = 2
    _write_lines(path, [event])
    with pytest.raises(TraceVersionError):
        read_events(path)


def test_reader_raises_on_corrupt_json(tmp_path):
    path = tmp_path / "sess-1.jsonl"
    path.write_text("{не json}\n", encoding="utf-8")
    with pytest.raises(TraceValidationError):
        read_events(path)


def test_reader_missing_file(tmp_path):
    missing = tmp_path / "missing.jsonl"
    with pytest.raises(FileNotFoundError):
        read_events(missing)
    assert read_events(missing, missing_ok=True) == []


def test_export_jsonl_and_markdown(tmp_path):
    events = [
        _base("turn_start", seq=0, **_valid_payload("turn_start")),
        _base("turn_end", seq=1, **_valid_payload("turn_end")),
    ]
    path = tmp_path / "sess-1.jsonl"
    _write_lines(path, events)

    raw = export_trace(path, "jsonl")
    lines = [json.loads(line) for line in raw.strip().splitlines()]
    assert [item["seq"] for item in lines] == [0, 1]

    md = export_trace(path, format="md")
    assert "# Трасса sess-1" in md
    assert "turn_start" in md
    assert "turn_end" in md

    only_end = export_trace(path, "jsonl", event_type="turn_end")
    assert [json.loads(line)["type"] for line in only_end.strip().splitlines()] == [
        "turn_end"
    ]

    with pytest.raises(ValueError):
        export_trace(path, "pdf")
