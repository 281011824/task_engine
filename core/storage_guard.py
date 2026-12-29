"""SQLite 本地存储守卫：拒绝网络文件系统并强制单写者锁。

金融生产前提是本地块存储上的单机单写者 SQLite：
- NFS/CIFS/SMB 等网络文件系统上的 POSIX 锁与 WAL 语义不可靠，默认拒绝启动；
  仅在显式设置 ``TASK_ENGINE_ALLOW_NETWORK_FS=1``（需审批留证）时放行并告警；
- 同一数据库文件在进程生命周期内持有非阻塞独占锁（POSIX 为 ``fcntl.flock``，
  Windows 仅为开发兼容后端），第二个进程写者立即 fail-loud；同进程多实例按
  引用计数共享同一把锁，以兼容同进程重开/测试，不会绕过跨进程互斥。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
from pathlib import Path

from task_engine.core.platform_locks import (
    lock_exclusive_nonblocking,
    open_lock_fd,
    unlock_exclusive,
)

logger = logging.getLogger(__name__)

ALLOW_NETWORK_FS_ENV = "TASK_ENGINE_ALLOW_NETWORK_FS"
_NETWORK_FS_TYPES = frozenset({"nfs", "nfs4", "cifs", "smb3", "smbfs"})
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_MOUNTINFO_PATH = "/proc/self/mountinfo"

_LOCKS_LOCK = threading.Lock()
_LOCKS: dict[str, _LockState] = {}


class StorageGuardError(RuntimeError):
    """存储位置不安全或 SQLite 写者锁被其他进程占用。"""


class _LockState:
    __slots__ = ("fd", "refs")

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self.refs = 1


def _unescape_mountinfo(value: str) -> str:
    """还原 /proc/self/mountinfo 的八进制转义（空格/制表符等）。"""
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def parse_mountinfo(text: str) -> list[tuple[str, str]]:
    """解析 mountinfo 文本，返回 ``(挂载点, 文件系统类型)`` 列表。"""
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        left, sep, right = line.partition(" - ")
        if not sep:
            continue
        left_fields = left.split()
        right_fields = right.split()
        if len(left_fields) < 5 or not right_fields:
            continue
        mount_point = _unescape_mountinfo(left_fields[4])
        entries.append((mount_point, right_fields[0]))
    return entries


def detect_filesystem_type(
    path: str | Path,
    *,
    mountinfo_text: str | None = None,
    mountinfo_path: str = _MOUNTINFO_PATH,
) -> str:
    """返回 ``path`` 所在文件系统类型；无法判定时返回 ``unknown``。

    采用最长挂载点前缀匹配，确保嵌套挂载（如 /data 下的 NFS 子挂载）不被根挂载遮蔽。
    """
    if mountinfo_text is None:
        try:
            mountinfo_text = Path(mountinfo_path).read_text(encoding="utf-8")
        except OSError:
            return "unknown"
    resolved = os.path.realpath(os.path.expanduser(str(path)))
    best_mount = ""
    best_type = ""
    for mount_point, fs_type in parse_mountinfo(mountinfo_text):
        normalized = mount_point.rstrip("/") or "/"
        if normalized == "/":
            matches = resolved.startswith("/")
        else:
            matches = resolved == normalized or resolved.startswith(normalized + "/")
        if matches and len(normalized) >= len(best_mount):
            best_mount = normalized
            best_type = fs_type
    return best_type or "unknown"


def _allow_network_fs(override: bool | None) -> bool:
    if override is not None:
        return bool(override)
    raw = os.environ.get(ALLOW_NETWORK_FS_ENV, "").strip().lower()
    return raw in _TRUTHY


def _read_lock_holder(lock_path: str) -> str:
    try:
        raw = Path(lock_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return raw.replace("\n", " ")[:200]


class StorageGuard:
    """单个存储实例的守卫句柄；``close`` 可重复调用。"""

    def __init__(self, db_path: str, lock_path: str, fs_type: str) -> None:
        self.path = db_path
        self.lock_path = lock_path
        self.fs_type = fs_type
        self._released = False

    def release(self) -> None:
        with _LOCKS_LOCK:
            if self._released:
                return
            self._released = True
            state = _LOCKS.get(self.path)
            if state is None:
                return
            state.refs -= 1
            if state.refs > 0:
                return
            del _LOCKS[self.path]
            try:
                unlock_exclusive(state.fd)
            except OSError:
                logger.warning("释放 SQLite 写者锁失败：%s", self.lock_path)
            try:
                os.close(state.fd)
            except OSError:
                pass

    def close(self) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def acquire_storage_guard(
    db_path: str | Path,
    *,
    mountinfo_text: str | None = None,
    mountinfo_path: str = _MOUNTINFO_PATH,
    allow_network_fs: bool | None = None,
) -> StorageGuard:
    """校验文件系统并获取进程级单写者锁；失败时抛 :class:`StorageGuardError`。"""
    resolved = str(Path(db_path).expanduser().resolve())
    fs_type = detect_filesystem_type(
        resolved, mountinfo_text=mountinfo_text, mountinfo_path=mountinfo_path
    )
    if fs_type in _NETWORK_FS_TYPES:
        if not _allow_network_fs(allow_network_fs):
            raise StorageGuardError(
                f"拒绝在网络文件系统 {fs_type!r} 上打开 SQLite 台账：{resolved}；"
                "SQLite WAL/单写者语义依赖本地块存储（禁止 NFS/CIFS/SMB 与共享卷）。"
                f"如确需冒险运行，必须经过审批并显式设置 {ALLOW_NETWORK_FS_ENV}=1，"
                "同时保留备份与故障演练记录。"
            )
        logger.error(
            "显式危险开关 %s=1 已启用：允许在 %s 文件系统（%s）上使用 SQLite；"
            "该模式不受支持，须审批留证并接受损坏风险",
            ALLOW_NETWORK_FS_ENV,
            fs_type,
            resolved,
        )

    lock_path = f"{resolved}.lock"
    with _LOCKS_LOCK:
        existing = _LOCKS.get(resolved)
        if existing is not None:
            existing.refs += 1
            return StorageGuard(resolved, lock_path, fs_type)

        Path(resolved).parent.mkdir(parents=True, exist_ok=True)
        fd = open_lock_fd(lock_path, 0o640)
        try:
            lock_exclusive_nonblocking(fd)
        except OSError as exc:
            holder = _read_lock_holder(lock_path)
            try:
                os.close(fd)
            except OSError:
                pass
            raise StorageGuardError(
                f"SQLite 单写者锁已被其他进程占用：{lock_path}（db={resolved}，"
                f"持有信息：{holder or 'unknown'}）；禁止多 PID 写者/多实例共享 SQLite，"
                "请保持单写者部署或通过协调层 leader/epoch fencing 约束。"
            ) from exc
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"pid={os.getpid()} db={resolved}\n".encode())
        except OSError:
            logger.warning("写入 SQLite 锁文件属主信息失败：%s", lock_path)
        _LOCKS[resolved] = _LockState(fd)
    return StorageGuard(resolved, lock_path, fs_type)


def open_guarded_sqlite(
    db_path: str | Path,
    *,
    timeout: float = 5.0,
    mountinfo_text: str | None = None,
    mountinfo_path: str = _MOUNTINFO_PATH,
    allow_network_fs: bool | None = None,
) -> tuple[sqlite3.Connection, StorageGuard]:
    """获取写者锁后打开 SQLite 连接；连接打开失败时释放锁。"""
    resolved = str(Path(db_path).expanduser().resolve())
    guard = acquire_storage_guard(
        resolved,
        mountinfo_text=mountinfo_text,
        mountinfo_path=mountinfo_path,
        allow_network_fs=allow_network_fs,
    )
    try:
        conn = sqlite3.connect(resolved, check_same_thread=False, timeout=timeout)
    except BaseException:
        guard.close()
        raise
    return conn, guard


__all__ = [
    "ALLOW_NETWORK_FS_ENV",
    "StorageGuard",
    "StorageGuardError",
    "acquire_storage_guard",
    "detect_filesystem_type",
    "open_guarded_sqlite",
    "parse_mountinfo",
]
