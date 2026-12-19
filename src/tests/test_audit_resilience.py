import json
import os
import stat
from pathlib import Path

from prokop.security.audit import AuditLog
from prokop.security.policy import SecurityPolicy
from prokop.security.redact import mask_text


def test_direct_decision_and_nested_action(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_AUDIT_TOKEN", "opaque-example")
    audit = AuditLog(tmp_path)
    cmd = 'deploy --password "private phrase" ENV_TOKEN=private1'
    decision = SecurityPolicy.from_config({}).check_command(cmd)
    audit.record(decision, source="Bearer private2")
    details = {
        "items": [{"apiKey": "private3", "key_id": 17}],
        "note": "opaque-example",
    }
    audit.record_action(
        "grant",
        actor="operator",
        subject="Authorization: Basic private4",
        details=details,
    )
    raw = audit.path().read_text(encoding="utf-8")
    assert not any(word in raw for word in ("private", "phrase", "opaque-example"))
    action, row = map(json.loads, reversed(raw.splitlines()))
    assert action["details"]["items"] == [{"apiKey": "***", "key_id": 17}]
    assert (
        row["subject"].startswith("deploy ")
        and row["decision"] == decision.decision.value
    )
    assert decision.subject == cmd and details["items"][0]["apiKey"] == "private3"
    if os.name == "posix":
        assert stat.S_IMODE(audit.path().stat().st_mode) & 0o077 == 0


def test_legacy_tail_is_masked_in_memory_only(tmp_path):
    audit = AuditLog(tmp_path)
    audit.path().parent.mkdir()
    raw = b'{"subject":"--token private","details":{"password":"private"}}\n'
    audit.path().write_bytes(raw)
    assert "private" not in str(audit.tail())
    assert audit.path().read_bytes() == raw


def test_tail_reads_blocks_and_skips_corruption(tmp_path, monkeypatch):
    audit = AuditLog(tmp_path)
    audit.path().parent.mkdir()
    text = "Я" * 40000
    audit.path().write_bytes(
        b'{"n":1}\r\n'
        + b"x" * 1200000
        + b"\n\xff\n[]\n"
        + json.dumps({"text": text}, ensure_ascii=False).encode()
        + b'\n{"n":2}\n{"broken":'
    )
    monkeypatch.setattr(
        Path, "read_text", lambda *a, **k: (_ for _ in ()).throw(AssertionError())
    )
    assert audit.tail(3) == [{"n": 2}, {"text": text}, {"n": 1}]


def test_bad_event_does_not_break_next_write(tmp_path):
    audit = AuditLog(tmp_path)
    audit.record_action("bad", details={"bad": object()})
    audit.record_action("ok")
    assert [row["action"] for row in audit.tail()] == ["ok"]


def test_quoted_secrets_survive_no_partial_masking():
    assert (
        mask_text("run --token \"one two\" KEY='three four' next")
        == "run --token *** KEY=*** next"
    )
    assert mask_text('run --token "unfinished text') == "run --token ***"


def test_oversized_record_does_not_leave_partial_json(tmp_path):
    audit = AuditLog(tmp_path)
    audit.record_action("oversized", subject="x" * 1100000)
    audit.record_action("ok")
    assert json.loads(audit.path().read_bytes())["action"] == "ok"
