"""平台文件锁适配：生产 POSIX 使用 ``flock``，Windows 仅提供开发兼容锁。

生产部署契约仍是 POSIX（Linux）单机单写者；Windows 后端只用于恢复开发机
``import``/``pytest``/``mypy`` 验证回路，不改变生产 fail-closed 语义，也不对
跨平台锁字节范围/继承/网络盘行为做等价承诺。
"""

from __future__ import annotations

import errno
import importlib
import logging
import os
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_fcntl_module: Any | None
try:
    import fcntl as _fcntl_module
except ImportError:  # pragma: no cover - Windows 开发机
    logger.debug("platform_locks: fcntl unavailable on this platform")
    _fcntl_module = None

_fcntl: Any | None = _fcntl_module


def _load_msvcrt() -> Any | None:
    if sys.platform != "win32":
        return None
    try:
        return importlib.import_module("msvcrt")
    except ImportError:  # pragma: no cover - 非标准 Windows Python
        logger.debug("platform_locks: msvcrt unavailable on this Windows Python")
        return None


_msvcrt: Any | None = _load_msvcrt()


class PlatformLockUnavailableError(RuntimeError):
    """当前平台没有可用的文件锁后端。"""


def supports_file_locks() -> bool:
    """返回当前进程是否具备至少一个文件锁后端。"""
    return _fcntl is not None or _msvcrt is not None


def open_lock_fd(path: str | os.PathLike[str], mode: int) -> int:
    """以非阻塞独占锁所需的最小旗标打开锁文件。"""
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_BINARY", 0)
    )
    return os.open(Path(path), flags, mode)


def lock_exclusive_nonblocking(fd: int) -> None:
    """尝试获取非阻塞独占锁；竞争时抛出 ``OSError``（EACCES/EAGAIN）。"""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows 开发机
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise OSError(errno.EACCES, f"Windows file lock busy: {exc}") from exc
        return
    raise PlatformLockUnavailableError(
        "no file locking backend available on this platform (need POSIX fcntl)"
    )


def lock_exclusive_blocking(fd: int) -> None:
    """阻塞获取独占锁；用于需要等待持锁者的文件任务。"""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows 开发机
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
        return
    raise PlatformLockUnavailableError(
        "no file locking backend available on this platform (need POSIX fcntl)"
    )


def unlock_exclusive(fd: int) -> None:
    """释放独占锁；仅释放已持有的锁，不关闭 fd。"""
    if _fcntl is not None:
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows 开发机
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        return
    raise PlatformLockUnavailableError(
        "no file locking backend available on this platform (need POSIX fcntl)"
    )


def apply_lock_file_mode(fd: int, mode: int) -> None:
    """在支持 fchmod 的平台收紧锁文件权限；Windows 无该调用时跳过。"""
    fchmod = getattr(os, "fchmod", None)
    if fchmod is not None:
        fchmod(fd, mode)


__all__ = [
    "PlatformLockUnavailableError",
    "apply_lock_file_mode",
    "lock_exclusive_blocking",
    "lock_exclusive_nonblocking",
    "open_lock_fd",
    "supports_file_locks",
    "unlock_exclusive",
]
