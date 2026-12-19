"""Ротация журнала аудита, счётчик пропусков и предупреждение в CLI."""

from __future__ import annotations

import io
import json
import threading

from prokop.cli.commands import Context
from prokop.cli.main import EXIT_OK, main
from prokop.security.audit import (
    AuditLog,
    DROPPED_FILENAME,
    MAX_RECORD_BYTES,
)
from prokop.security.policy import (
    DEFAULT_AUDIT_BACKUP_COUNT,
    DEFAULT_AUDIT_MAX_BYTES,
    SecurityPolicy,
)


def _rows(rows):
    return [row for row in rows]


def test_rotation_is_bounded_and_tail_reads_archives(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=260, backup_count=2)
    for index in range(40):
        audit.record_action("act", subject=f"event-{index:02d}")

    target = audit.path()
    assert target.is_file()
    assert audit.backup_path(1).is_file()
    assert audit.backup_path(2).is_file()
    assert not audit.backup_path(3).exists()
    for path in (target, audit.backup_path(1), audit.backup_path(2)):
        assert path.stat().st_size <= 260

    recent = audit.tail(2)
    assert [row["subject"] for row in recent] == ["event-39", "event-38"]
    history = audit.tail(100)
    subjects = [row["subject"] for row in history]
    assert subjects[0] == "event-39"
    assert len(subjects) >= 3
    assert subjects == sorted(subjects, reverse=True)
    assert len(set(subjects)) == len(subjects)
    # Часть истории пришла из архивной копии, а не только из текущего файла.
    current_lines = target.read_text(encoding="utf-8").splitlines()
    current_subjects = {json.loads(line)["subject"] for line in current_lines}
    assert any(subject not in current_subjects for subject in subjects)
    for path in (target, audit.backup_path(1), audit.backup_path(2)):
        for line in path.read_text(encoding="utf-8").splitlines():
            assert isinstance(json.loads(line), dict)


def test_zero_backup_count_keeps_only_current_file(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=200, backup_count=0)
    for index in range(10):
        audit.record_action("act", subject=f"event-{index}")
    assert audit.path().is_file()
    assert not audit.backup_path(1).exists()
    assert len(audit.tail(100)) <= 2


def test_zero_max_bytes_disables_rotation(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=0, backup_count=3)
    for index in range(30):
        audit.record_action("act", subject=f"event-{index}")
    assert audit.path().stat().st_size > 1000
    assert not audit.backup_path(1).exists()
    assert audit.tail(3)[0]["subject"] == "event-29"


def test_policy_reads_rotation_options_and_falls_back():
    policy = SecurityPolicy.from_config(
        {"audit": {"enabled": True, "max_bytes": 1234, "backup_count": 2}}
    )
    assert policy.audit_max_bytes == 1234
    assert policy.audit_backup_count == 2
    described = policy.describe()
    assert described["audit"]["max_bytes"] == 1234
    assert described["audit"]["backup_count"] == 2

    defaults = SecurityPolicy.from_config(
        {"audit": {"max_bytes": -5, "backup_count": True}}
    )
    assert defaults.audit_max_bytes == DEFAULT_AUDIT_MAX_BYTES
    assert defaults.audit_backup_count == DEFAULT_AUDIT_BACKUP_COUNT
    zero = SecurityPolicy.from_config({"audit": {"max_bytes": 0, "backup_count": 0}})
    assert zero.audit_max_bytes == 0
    assert zero.audit_backup_count == 0


def test_dropped_counter_persists_and_cli_warns(tmp_path):
    # max_bytes=1: на POSIX размер каталога больше лимита, поэтому без явной
    # проверки «журнал — обычный файл» ротация переименовала бы каталог в .1
    # и запись прошла бы в новый файл (регрессия ловится и на Linux).
    audit = AuditLog(tmp_path, max_bytes=1, backup_count=3)
    audit.path().mkdir(parents=True, exist_ok=True)
    audit.record_action("first")
    audit.record_action("second")
    assert audit.dropped_path().name == DROPPED_FILENAME
    stats = audit.failure_stats()
    assert stats["count"] == 2
    assert stats["last_error"] == "OSError"
    assert stats["last_at"]
    assert audit.path().is_dir()
    assert not audit.backup_path(1).exists()
    assert not audit.backup_path(3).exists()
    assert AuditLog(tmp_path).failure_stats()["count"] == 2

    audit.path().rmdir()
    audit.record_action("ok")
    assert audit.tail(5)[0]["action"] == "ok"

    def ctx():
        return Context(
            home=tmp_path,
            profile="test",
            env={},
            stdin=io.StringIO(),
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    reader = ctx()
    assert main(["--json", "security", "audit"], context=reader) == EXIT_OK
    payload = json.loads(reader.stdout.getvalue())
    assert payload["count"] == 1
    assert payload["records"][0]["action"] == "ok"
    assert payload["dropped"]["count"] == 2

    text_reader = ctx()
    assert main(["security", "audit"], context=text_reader) == EXIT_OK
    assert "пропущено записей аудита: 2" in text_reader.stdout.getvalue()


def test_dropped_counter_in_memory_when_logs_dir_unwritable(tmp_path):
    (tmp_path / "logs").write_text("не каталог", encoding="utf-8")
    audit = AuditLog(tmp_path)
    audit.record_action("lost-1")
    audit.record_action("lost-2")
    stats = audit.failure_stats()
    assert stats["count"] == 2
    assert stats["last_error"] in ("FileExistsError", "NotADirectoryError", "OSError")


def test_oversized_record_counts_as_dropped(tmp_path):
    audit = AuditLog(tmp_path)
    audit.record_action("huge", subject="x" * (MAX_RECORD_BYTES + 10))
    assert audit.path().exists() is False
    assert audit.failure_stats()["count"] == 1
    assert audit.failure_stats()["last_error"] == "ValueError"
    audit.record_action("ok")
    assert audit.tail(2)[0]["action"] == "ok"


def test_stale_archives_trimmed_when_backup_count_reduced(tmp_path):
    audit = AuditLog(tmp_path, max_bytes=260, backup_count=2)
    audit.path().parent.mkdir(parents=True, exist_ok=True)
    for index in range(3, 6):
        audit.backup_path(index).write_text('{"old": true}\n', encoding="utf-8")
    audit.record_action("act", subject="fresh")
    assert not audit.backup_path(3).exists()
    assert not audit.backup_path(4).exists()
    assert not audit.backup_path(5).exists()
    assert [row["subject"] for row in audit.tail(10)] == ["fresh"]


def test_concurrent_writers_keep_journal_valid(tmp_path):
    errors: list[BaseException] = []

    def writer(worker: int) -> None:
        try:
            audit = AuditLog(tmp_path, max_bytes=700, backup_count=4)
            for index in range(10):
                audit.record_action("act", subject=f"w{worker}-{index}")
        except BaseException as exc:  # pragma: no cover - диагностика
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(n,)) for n in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert errors == []
    audit = AuditLog(tmp_path, max_bytes=700, backup_count=4)
    paths = [audit.path()] + [audit.backup_path(i) for i in range(1, 5)]
    seen = set()
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            record = json.loads(line)
            seen.add(record["subject"])
    assert len(seen) >= 10
