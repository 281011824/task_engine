"""任务 5 — 文件读写 + 日志轮转 + 跨平台文件锁。

演示场景：
  ① 每 3 秒往 JSONL 文件追加一行（写入要原子化）
  ② 文件超过 max_bytes 时自动轮转（events.jsonl → events.log.1）
  ③ 复用 ``core.platform_locks`` 做跨平台锁，避免多进程写坏或重复实现锁语义

零外部依赖（只用 pathlib / json / 平台锁适配层）。
"""

from __future__ import annotations

import json
import os
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from task_engine import ThreadService
from task_engine.core.platform_locks import (
    apply_lock_file_mode,
    lock_exclusive_blocking,
    open_lock_fd,
    unlock_exclusive,
)


class _FileLock:
    """跨平台文件锁包装：生产语义由 platform_locks 统一维护。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def __enter__(self) -> int:
        fd = open_lock_fd(self._path, 0o600)
        try:
            apply_lock_file_mode(fd, 0o600)
            lock_exclusive_blocking(fd)
        except OSError:
            os.close(fd)
            raise
        self._fd = fd
        return fd

    def __exit__(self, *exc: object) -> None:
        if self._fd is not None:
            try:
                unlock_exclusive(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None


class FileIOTask(ThreadService):
    """每 3 秒写一条 JSON 日志，超过阈值自动轮转。"""

    name = "file_io"

    def __init__(
        self,
        *,
        log_dir: str = "./task_io_logs",
        max_bytes: int = 1024 * 1024,  # 1MB 轮转
        **kwargs: Any,
    ) -> None:
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 1
        ):
            raise ValueError(f"max_bytes must be a positive int, got {max_bytes!r}")
        super().__init__(**kwargs)
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = self._log_dir / "events.jsonl"
        self._lock_file = self._log_dir / ".events.lock"
        self._max_bytes = max_bytes
        self._seq = 0  # 进程内序号（单实例保证递增；跨实例唯一性由业务/文件锁保证）
        self._start_time = time.time()

    def _rotate_if_needed(self) -> None:
        """文件超阈值时做轮转（由调用方持锁保护）。"""
        try:
            size = self._log_file.stat().st_size
        except FileNotFoundError:
            self.logger.debug("file_io: log file not created yet, skip rotation")
            return
        if size >= self._max_bytes:
            rotated = self._log_file.with_suffix(".log.1")
            # 先删旧的 rotated（Windows 上 rename 目标存在会报错）
            if rotated.exists():
                rotated.unlink()
            self._log_file.replace(rotated)
            self.logger.info("file_io: rotated → %s (%d bytes)", rotated.name, size)

    def run_once(self) -> None:
        """追加一条 JSON 记录，带锁 + 轮转。"""
        self._seq += 1
        record = {
            "seq": self._seq,
            "timestamp": (
                datetime.now(timezone.utc)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            ),
            "host": platform.node(),
            "pid": os.getpid(),
            "uptime_since_start": round(time.time() - self._start_time, 2),
        }

        with _FileLock(self._lock_file):
            self._rotate_if_needed()
            with open(self._log_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())

        self.last_result = {
            "seq": self._seq,
            "file": str(self._log_file),
            "size": self._log_file.stat().st_size if self._log_file.exists() else 0,
        }
        self.logger.info(
            "file_io: wrote seq=%d → %s (%d bytes)",
            self._seq,
            self._log_file.name,
            self.last_result["size"],
        )

    def idle_seconds(self) -> float:
        return 3.0
