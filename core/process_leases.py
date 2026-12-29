"""跨实例同名进程租约：基于 POSIX ``flock`` 锁文件的互斥。

与 ``storage_guard`` 不同，这里**同进程不同实例也必须互斥**：
每个租约都独立 ``os.open``，``flock`` 绑定到打开文件描述，
同一进程内再次 ``LOCK_EX | LOCK_NB`` 同样会被内核拒绝。

约束：
- 租约目录默认取环境变量 ``TASK_ENGINE_PROCESS_LEASE_DIR``；
  未设置时使用相对 cwd 的 ``task_io_logs/process_leases``（解析为绝对路径）；
- 文件名对 service name 做安全编码并附加 sha256 短后缀，避免路径穿越与碰撞；
- 锁文件不删除、不覆盖他人内容；持有者进程死亡后由内核自动释放锁。
"""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import re
import threading
import time
from pathlib import Path

from task_engine.core.platform_locks import (
    apply_lock_file_mode,
    lock_exclusive_nonblocking,
    open_lock_fd,
    unlock_exclusive,
)

logger = logging.getLogger(__name__)

LEASE_DIR_ENV = "TASK_ENGINE_PROCESS_LEASE_DIR"
_DEFAULT_RELATIVE_DIR = Path("task_io_logs") / "process_leases"
_UNSAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_READABLE_NAME_LIMIT = 64
_HASH_SUFFIX_LEN = 16
_LOCK_FILE_MODE = 0o640


class ProcessLeaseError(RuntimeError):
    """进程租约被占用或租约元数据不可用。"""

    def __init__(self, *, name: str, lock_path: str, holder: str, detail: str) -> None:
        self.name = name
        self.lock_path = lock_path
        self.holder = holder
        super().__init__(detail)


def resolve_lease_dir(lease_dir: str | Path | None = None) -> Path:
    """解析租约目录为绝对路径；显式参数优先于环境变量，默认相对 cwd。"""
    if lease_dir is not None:
        raw = str(lease_dir).strip()
        if not raw:
            raise ValueError("lease_dir must be a non-empty path when provided")
        candidate = Path(raw)
    else:
        env_value = os.environ.get(LEASE_DIR_ENV, "").strip()
        if env_value:
            candidate = Path(env_value)
        else:
            candidate = Path.cwd() / _DEFAULT_RELATIVE_DIR
    return candidate.expanduser().resolve()


def lease_filename(service_name: str) -> str:
    """把 service name 编码成安全且无碰撞的锁文件名。"""
    if not isinstance(service_name, str) or not service_name:
        raise ValueError("service name must be a non-empty string")
    readable = _UNSAFE_FILENAME_RE.sub("_", service_name)
    readable = readable.strip("._-") or "service"
    readable = readable[:_READABLE_NAME_LIMIT]
    digest = hashlib.sha256(service_name.encode("utf-8")).hexdigest()[:_HASH_SUFFIX_LEN]
    return f"{readable}-{digest}.lock"


def lease_path_for(service_name: str, lease_dir: str | Path | None = None) -> Path:
    """返回指定服务名的锁文件绝对路径（不创建目录/文件）。"""
    return resolve_lease_dir(lease_dir) / lease_filename(service_name)


def _read_holder(lock_path: str) -> str:
    try:
        raw = Path(lock_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        logger.warning("读取进程租约持有者信息失败：%s（%s）", lock_path, exc)
        return "unknown"
    return raw.replace("\n", " ")[:300] or "unknown"


def _close_fd(fd: int, lock_path: str) -> None:
    try:
        os.close(fd)
    except OSError as exc:
        logger.error("关闭进程租约文件描述符失败：%s（%s）", lock_path, exc)


class ProcessLease:
    """已获取的进程租约句柄；``release`` 幂等。"""

    def __init__(self, *, name: str, lock_path: str, fd: int, pid: int) -> None:
        self.name = name
        self.lock_path = lock_path
        self.pid = pid
        self._fd = fd
        self._released = False
        self._lock = threading.Lock()

    @property
    def held(self) -> bool:
        with self._lock:
            return not self._released

    def release(self) -> None:
        """释放租约并关闭 fd；重复调用无副作用。"""
        with self._lock:
            if self._released:
                return
            self._released = True
            fd = self._fd
            self._fd = -1
        if fd < 0:
            return
        unlock_error: OSError | None = None
        try:
            unlock_exclusive(fd)
        except OSError as exc:
            unlock_error = exc
        os.close(fd)
        if unlock_error is not None:
            raise unlock_error


def acquire(name: str, lease_dir: str | Path | None = None) -> ProcessLease:
    """获取同名进程租约；被占用时抛 :class:`ProcessLeaseError`。"""
    if not isinstance(name, str) or not name:
        raise ValueError("process lease requires a non-empty name")
    directory = resolve_lease_dir(lease_dir)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / lease_filename(name)
    lock_path_str = str(lock_path)

    fd = open_lock_fd(lock_path, _LOCK_FILE_MODE)
    try:
        lock_exclusive_nonblocking(fd)
    except OSError as exc:
        _close_fd(fd, lock_path_str)
        if exc.errno not in (errno.EACCES, errno.EAGAIN):
            raise
        holder = _read_holder(lock_path_str)
        raise ProcessLeaseError(
            name=name,
            lock_path=lock_path_str,
            holder=holder,
            detail=(
                f"进程租约 (lease) 已被占用：name={name} "
                f"lock_path={lock_path_str} holder={holder}；"
                "同一服务在进程内或跨进程只允许一个持有者"
            ),
        ) from exc

    try:
        apply_lock_file_mode(fd, _LOCK_FILE_MODE)
        metadata = (
            f"pid={os.getpid()} name={name} acquired_at={time.time():.6f}\n"
        ).encode()
        os.ftruncate(fd, 0)
        os.write(fd, metadata)
    except OSError as exc:
        try:
            unlock_exclusive(fd)
        except OSError as unlock_exc:
            logger.error(
                "回滚未完成租约时解锁失败：%s（%s）", lock_path_str, unlock_exc
            )
        _close_fd(fd, lock_path_str)
        raise ProcessLeaseError(
            name=name,
            lock_path=lock_path_str,
            holder=_read_holder(lock_path_str),
            detail=(
                f"写入进程租约元数据失败：name={name} lock_path={lock_path_str} "
                f"（{type(exc).__name__}: {exc}）"
            ),
        ) from exc

    return ProcessLease(
        name=name,
        lock_path=lock_path_str,
        fd=fd,
        pid=os.getpid(),
    )


acquire_process_lease = acquire

__all__ = [
    "LEASE_DIR_ENV",
    "ProcessLease",
    "ProcessLeaseError",
    "acquire",
    "acquire_process_lease",
    "lease_filename",
    "lease_path_for",
    "resolve_lease_dir",
]
