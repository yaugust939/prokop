"""Тесты файловой блокировки (публичная копия блокировки планировщика).

Проверяется главное: второй держатель не проходит, после освобождения —
проходит, без блокировки тело не выполняется (``LockError``), разные профили
не мешают друг другу, маркер упавшего процесса на Windows снимается по
``mtime``, а на POSIX lock-файл не удаляется.
"""

from __future__ import annotations

import os
import time

import pytest

from prokop import paths
from prokop.gateway.state import lock_path, state_path
from prokop.lockfile import (
    DEFAULT_STALE_SECONDS,
    LOCK_TIMEOUT_SECONDS,
    FileLock,
    LockError,
)


def test_second_lock_is_refused(tmp_path):
    path = tmp_path / "gateway.lock"
    first = FileLock(path, timeout=1.0)
    second = FileLock(path, timeout=0.2)

    assert first.acquire() is True
    assert second.acquire() is False
    assert second.held is False

    first.release()
    assert second.acquire() is True
    second.release()


def test_release_allows_next_holder(tmp_path):
    path = tmp_path / "x.lock"
    with FileLock(path, timeout=1.0):
        pass
    with FileLock(path, timeout=0.2):
        pass


def test_context_manager_raises_lock_error_and_skips_body(tmp_path):
    path = tmp_path / "x.lock"
    holder = FileLock(path, timeout=1.0)
    assert holder.acquire() is True

    executed: list[int] = []
    with pytest.raises(LockError) as excinfo:
        with FileLock(path, timeout=0.1):
            executed.append(1)

    assert executed == []
    assert "ACQUIRE_FAILED" in str(excinfo.value)
    holder.release()


def test_locked_helper_raises_lock_error(tmp_path):
    path = tmp_path / "x.lock"
    holder = FileLock(path, timeout=1.0)
    assert holder.acquire() is True

    try:
        with pytest.raises(LockError):
            with FileLock(path, timeout=0.1).locked():
                pass
    finally:
        holder.release()


def test_release_twice_is_safe(tmp_path):
    path = tmp_path / "x.lock"
    lock = FileLock(path, timeout=1.0)
    assert lock.acquire() is True
    lock.release()
    lock.release()
    assert lock.held is False


def test_default_timeout_is_named():
    assert LOCK_TIMEOUT_SECONDS > 0
    assert FileLock("x.lock").timeout == LOCK_TIMEOUT_SECONDS


def test_stale_threshold_is_independent_of_wait_timeout():
    """Порог устаревания не равен таймауту: живой держатель не «устаревает»."""
    lock = FileLock("x.lock", timeout=0.2)
    assert lock.timeout == 0.2
    assert lock.stale_seconds == DEFAULT_STALE_SECONDS
    assert lock.stale_seconds > lock.timeout
    assert FileLock("x.lock", stale_seconds=1.5).stale_seconds == 1.5


def test_different_profiles_do_not_share_lock(home):
    first = FileLock(lock_path("alpha"), timeout=0.2)
    second = FileLock(lock_path("beta"), timeout=0.2)

    assert lock_path("alpha") != lock_path("beta")
    assert first.acquire() is True
    try:
        assert second.acquire() is True
        second.release()
    finally:
        first.release()


def test_state_files_of_profiles_are_separate(home):
    """Блокировка и состояние одного профиля не пересекаются с другим."""
    assert lock_path("alpha") == paths.resolve_gateway_path("alpha") / "gateway.lock"
    assert state_path("alpha") != state_path("beta")


def test_stale_marker_is_taken_over_windows(tmp_path):
    """Маркер старше порога — хвост упавшего процесса и снимается."""
    if os.name != "nt":
        pytest.skip("ветка маркера проверяется на Windows")

    path = tmp_path / "x.lock"
    path.write_text("", encoding="utf-8")
    old = time.time() - 60
    os.utime(path, (old, old))

    lock = FileLock(path, timeout=1.0, stale_seconds=0.5)
    assert lock.acquire() is True
    lock.release()
    assert not path.exists()


def test_fresh_marker_is_respected_windows(tmp_path):
    if os.name != "nt":
        pytest.skip("ветка маркера проверяется на Windows")

    path = tmp_path / "x.lock"
    path.write_text("", encoding="utf-8")

    assert FileLock(path, timeout=0.2, stale_seconds=60.0).acquire() is False


def test_live_holder_is_not_evicted_by_mtime(tmp_path):
    """Живой держатель старше порога устаревания всё равно не вытесняется.

    Механизм Windows опирается на NTFS: открытый файл не удаляется, пока его
    держат, поэтому `unlink` падает и маркер остаётся за держателем.
    """
    if os.name != "nt":
        pytest.skip("механизм маркера проверяется на Windows")

    path = tmp_path / "x.lock"
    holder = FileLock(path, timeout=1.0)
    assert holder.acquire() is True
    try:
        # Состариваем маркер: по mtime он «просрочен», но файл открыт.
        old = time.time() - 3600
        os.utime(path, (old, old))

        rival = FileLock(path, timeout=0.2, stale_seconds=1.0)
        assert rival.acquire() is False
        assert rival.held is False
        assert holder.held is True
    finally:
        holder.release()


def test_marker_kept_on_posix(tmp_path):
    """На POSIX lock-файл не удаляем: иначе flock на удалённом inode."""
    if os.name == "nt":
        pytest.skip("на Windows маркер обязан исчезать")

    path = tmp_path / "x.lock"
    lock = FileLock(path, timeout=1.0)
    assert lock.acquire() is True
    lock.release()
    assert path.exists()


def test_lock_for_state_file_of_gateway(tmp_path):
    """Реальный сценарий: единственный писатель state.json профиля."""
    path = tmp_path / "gateway" / "gateway.lock"
    path.parent.mkdir(parents=True)
    with FileLock(path, timeout=1.0):
        assert path.exists()
