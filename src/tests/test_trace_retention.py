"""Тесты ретеншна трасс: возраст, размер, защита активного файла."""

from __future__ import annotations

import os
import time

from prokop.trace.config import TraceConfig
from prokop.trace.retention import apply_retention

DAY = 86400.0


def _make(path, size: int = 10, mtime: float | None = None):
    path.write_bytes(b"x" * size)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_retention_deletes_old_files_keeps_fresh(tmp_path):
    now = 2_000_000_000.0
    old = _make(tmp_path / "old.jsonl", mtime=now - 40 * DAY)
    fresh = _make(tmp_path / "fresh.jsonl", mtime=now - 5 * DAY)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=1000)
    deleted = apply_retention(tmp_path, config, now=now)
    assert deleted == [old]
    assert not old.exists()
    assert fresh.exists()


def test_retention_protects_active_file_even_if_old(tmp_path):
    now = 2_000_000_000.0
    old = _make(tmp_path / "old.jsonl", mtime=now - 50 * DAY)
    active = _make(tmp_path / "active.jsonl", mtime=now - 60 * DAY)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=1000)
    deleted = apply_retention(tmp_path, config, now=now, active_path=active)
    assert deleted == [old]
    assert active.exists()
    assert not old.exists()


def test_retention_keeps_newest_when_active_not_passed(tmp_path):
    now = 2_000_000_000.0
    _make(tmp_path / "old.jsonl", mtime=now - 50 * DAY)
    newest = _make(tmp_path / "newest.jsonl", mtime=now - 45 * DAY)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=1000)
    apply_retention(tmp_path, config, now=now)
    assert newest.exists()


def test_retention_by_size_deletes_oldest_until_limit(tmp_path):
    now = 2_000_000_000.0
    # 0.5 МБ лимит; три файла по 300 КБ = 900 КБ.
    size = 300 * 1024
    first = _make(tmp_path / "first.jsonl", size=size, mtime=now - 300)
    second = _make(tmp_path / "second.jsonl", size=size, mtime=now - 200)
    active = _make(tmp_path / "active.jsonl", size=size, mtime=now - 100)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=0.5)
    deleted = apply_retention(tmp_path, config, now=now, active_path=active)
    assert deleted == [first, second]
    assert not first.exists()
    assert not second.exists()
    assert active.exists()


def test_retention_size_never_deletes_active(tmp_path):
    now = 2_000_000_000.0
    active = _make(tmp_path / "active.jsonl", size=1024 * 1024, mtime=now - 100)
    old = _make(tmp_path / "old.jsonl", size=10, mtime=now - 200)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=0.5)
    deleted = apply_retention(tmp_path, config, now=now, active_path=active)
    assert old in deleted
    assert active.exists()


def test_retention_missing_dir_returns_empty_and_does_not_create(tmp_path):
    missing = tmp_path / "traces"
    assert apply_retention(missing, TraceConfig(enabled=True), now=time.time()) == []
    assert not missing.exists()


def test_retention_accepts_keep_path_and_active_aliases(tmp_path):
    now = 2_000_000_000.0
    active = _make(tmp_path / "active.jsonl", mtime=now - 60 * DAY)
    old = _make(tmp_path / "old.jsonl", mtime=now - 61 * DAY)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=1000)
    deleted = apply_retention(tmp_path, config, now=now, keep_path=active)
    assert deleted == [old]
    assert active.exists()

    active2 = _make(tmp_path / "active2.jsonl", mtime=now - 60 * DAY)
    old2 = _make(tmp_path / "old2.jsonl", mtime=now - 62 * DAY)
    deleted = apply_retention(tmp_path, config, now=now, active=active2)
    assert old2 in deleted
    assert active2.exists()


def test_retention_protects_all_active_paths(tmp_path):
    now = 2_000_000_000.0
    active_one = _make(tmp_path / "active-1.jsonl", mtime=now - 60 * DAY)
    active_two = _make(tmp_path / "active-2.jsonl", mtime=now - 61 * DAY)
    old = _make(tmp_path / "old.jsonl", mtime=now - 62 * DAY)
    config = TraceConfig(enabled=True, retention_days=30, max_mb=1000)
    deleted = apply_retention(
        tmp_path, config, now=now, active_paths={active_one, active_two}
    )
    assert deleted == [old]
    assert active_one.exists() and active_two.exists()
