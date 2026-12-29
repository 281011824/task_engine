from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest
from task_engine.core import platform_locks
from task_engine.core.platform_locks import (
    PlatformLockUnavailableError,
    lock_exclusive_nonblocking,
    open_lock_fd,
    supports_file_locks,
    unlock_exclusive,
)


def test_platform_lock_contention_and_release(tmp_path: Path) -> None:
    assert supports_file_locks()
    lock_path = tmp_path / "data.lock"
    fd1 = open_lock_fd(lock_path, 0o640)
    fd2 = open_lock_fd(lock_path, 0o640)
    try:
        lock_exclusive_nonblocking(fd1)
        with pytest.raises(OSError) as excinfo:
            lock_exclusive_nonblocking(fd2)
        assert excinfo.value.errno in (errno.EACCES, errno.EAGAIN)
        unlock_exclusive(fd1)
        lock_exclusive_nonblocking(fd2)
        unlock_exclusive(fd2)
    finally:
        os.close(fd1)
        os.close(fd2)


def test_platform_lock_backend_missing_fails_loud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "data.lock"
    fd = open_lock_fd(lock_path, 0o640)
    try:
        monkeypatch.setattr(platform_locks, "_fcntl", None)
        monkeypatch.setattr(platform_locks, "_msvcrt", None)
        assert supports_file_locks() is False
        with pytest.raises(PlatformLockUnavailableError, match="no file locking"):
            lock_exclusive_nonblocking(fd)
    finally:
        os.close(fd)
