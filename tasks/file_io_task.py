"""任务 5 — 文件读写 + 日志轮转 + 文件锁。

演示场景：
  ① 每 3 秒往 JSONL 文件追加一行（写入要原子化）
  ② 文件超过 max_bytes 时自动轮转（file.log → file.log.1）
  ③ 用 msvcrt / fcntl 做跨平台文件锁，防止多进程写坏

零外部依赖（只用 pathlib / json / msvcrt）。
"""

from __future__ import annotations

import json
import os
import platform
import time
from datetime import datetime
from pathlib import Path

from task_engine import ThreadService


class _FileLock:
    """跨平台文件锁（msvcrt on Windows, fcntl on Unix）。"""

    def __init__(self, path: Path):
        self._path = path
        self._fd = None

    def __enter__(self):
        self._fd = open(self._path, "a+")
        try:
            if platform.system() == "Windows":
                import msvcrt

                msvcrt.locking(self._fd.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fd.fileno(), fcntl.LOCK_EX)
        except OSError:
            self._fd.close()
            self._fd = None
            raise
        return self._fd

    def __exit__(self, *exc):
        if self._fd is not None:
            try:
                if platform.system() == "Windows":
                    import msvcrt

                    msvcrt.locking(self._fd.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(self._fd.fileno(), fcntl.LOCK_UN)
            finally:
                self._fd.close()
                self._fd = None


class FileIOTask(ThreadService):
    """每 3 秒写一条 JSON 日志，超过阈值自动轮转。"""

    name = "file_io"

    def __init__(
        self,
        *,
        log_dir: str = "./task_io_logs",
        max_bytes: int = 1024 * 1024,  # 1MB 轮转
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._log_dir = Path(log_dir)
        self._log_dir.mkdir(parents=True, exist_ok=True)
        self._log_file = self._log_dir / "events.jsonl"
        self._lock_file = self._log_dir / ".events.lock"
        self._max_bytes = max_bytes
        self._seq = 0  # 进程内序号（单实例保证递增）

    def _rotate_if_needed(self) -> None:
        """文件超阈值时做轮转。Windows 下 replace() 会覆盖目标。"""
        try:
            size = self._log_file.stat().st_size
        except FileNotFoundError:
            return
        if size >= self._max_bytes:
            rotated = self._log_file.with_suffix(".log.1")
            # 先删旧的 rotated（Windows 上 rename 目标存在会报错）
            if rotated.exists():
                rotated.unlink()
            self._log_file.replace(rotated)
            self.logger.info("file_io: rotated → %s (%d bytes)", rotated.name, size)

    def run_once(self):
        """追加一条 JSON 记录，带锁 + 轮转。"""
        self._seq += 1
        record = {
            "seq": self._seq,
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "host": platform.node(),
            "pid": os.getpid(),
            "uptime_since_start": round(time.time() - self._start_time, 2)
            if hasattr(self, "_start_time")
            else 0,
        }

        # double-check: first call sets start_time
        if not hasattr(self, "_start_time"):
            self._start_time = time.time()
            record["uptime_since_start"] = 0.0

        # 文件锁保护写入（多进程/多实例安全）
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
