"""有界可复用守护线程池。

JobRunner 用它承载一次性 job 的执行线程，避免每个 job 都新建线程；固定
``max_workers`` 与 ``jobs.concurrency`` 保持一致，超过并发上限的任务留在
内部队列中等待。

不直接使用 ``concurrent.futures.ThreadPoolExecutor``：其工作线程不是 daemon，
解释器退出时会等待未完成线程，而 JobRunner 在 drain 超时后必须允许进程退出
（租约保留、重启按 at-least-once 恢复）。这里的工作线程全部是 daemon。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from task_engine.common.queue import LockedQueue

logger = logging.getLogger(__name__)

PoolTask = Callable[[], None]


class ThreadPoolClosed(RuntimeError):
    """线程池已关闭，不再接受新任务。"""


class BoundedDaemonThreadPool:
    """固定大小的可复用 daemon 线程池。"""

    def __init__(self, max_workers: int, *, name_prefix: str = "pool-worker") -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int):
            raise TypeError(
                f"max_workers must be int, got {type(max_workers).__name__}"
            )
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        if not isinstance(name_prefix, str) or not name_prefix.strip():
            raise ValueError("name_prefix must be a non-empty string")
        self.max_workers = max_workers
        self._name_prefix = name_prefix.strip()
        self._queue: LockedQueue[tuple[str, PoolTask] | None] = LockedQueue()
        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._started = False
        self._closed = False
        self._active = 0
        self._queued = 0
        self._completed = 0
        self._failed = 0
        self._last_error: str | None = None

    @property
    def started(self) -> bool:
        with self._lock:
            return self._started

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def start(self) -> None:
        """启动固定数量的工作线程；重复调用幂等。"""
        with self._lock:
            if self._closed:
                raise ThreadPoolClosed("thread pool is closed")
            if self._started:
                return
            self._started = True
            for index in range(self.max_workers):
                thread = threading.Thread(
                    target=self._worker_loop,
                    name=f"{self._name_prefix}-{index + 1}",
                    daemon=True,
                )
                self._threads.append(thread)
                thread.start()

    def submit(self, task: PoolTask, *, name: str = "") -> None:
        """提交一个无参可调用对象；失败立即可见（未启动/已关闭/非 callable）。"""
        if not callable(task):
            raise TypeError(f"task must be callable, got {type(task).__name__}")
        task_name = name.strip() if isinstance(name, str) and name.strip() else "task"
        with self._lock:
            if self._closed:
                raise ThreadPoolClosed("thread pool is closed")
            if not self._started:
                raise RuntimeError("thread pool is not started")
            self._queued += 1
            self._queue.put_nowait((task_name, task))

    def shutdown(self, *, wait: bool = False, timeout: float | None = None) -> bool:
        """停止接收新任务；返回是否所有工作线程都已退出。"""
        if timeout is not None and timeout < 0:
            raise ValueError(f"timeout must be >= 0, got {timeout}")
        with self._lock:
            if not self._started:
                self._closed = True
                return True
            if not self._closed:
                self._closed = True
                for _ in self._threads:
                    self._queue.put_nowait(None)
            threads = list(self._threads)
        if not wait:
            return all(not thread.is_alive() for thread in threads)
        deadline = None if timeout is None else time.monotonic() + timeout
        current = threading.current_thread()
        for thread in threads:
            if thread is current:
                continue
            if deadline is None:
                thread.join()
            else:
                remaining = max(0.0, deadline - time.monotonic())
                thread.join(remaining)
        return all(not thread.is_alive() for thread in threads)

    def stats(self) -> dict[str, Any]:
        """返回可观测快照（线程是否存活、排队/在跑/完成/失败计数）。"""
        with self._lock:
            threads = list(self._threads)
            return {
                "max_workers": self.max_workers,
                "workers": len(threads),
                "alive_workers": sum(1 for thread in threads if thread.is_alive()),
                "active": self._active,
                "queued": self._queued,
                "completed": self._completed,
                "failed": self._failed,
                "started": self._started,
                "closed": self._closed,
                "last_error": self._last_error,
            }

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            name, task = item
            with self._lock:
                self._queued -= 1
                self._active += 1
            try:
                task()
            except Exception as exc:
                with self._lock:
                    self._failed += 1
                    self._last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("thread pool task %s failed", name)
            else:
                with self._lock:
                    self._completed += 1
            finally:
                with self._lock:
                    self._active -= 1


__all__ = ["BoundedDaemonThreadPool", "PoolTask", "ThreadPoolClosed"]
