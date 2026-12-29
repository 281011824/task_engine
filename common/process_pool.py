"""通用进程池封装（面向可 pickle 的一次性/无状态任务）。

与 ``core.worker_pool.WorkerPool`` 的边界：后者是引擎常驻任务的多进程宿主
（长生命周期 service、注册表/租约/迁移），本模块只封装标准库
``ProcessPoolExecutor``，服务于 CPU 密集或需进程隔离的短任务批处理。
"""

from __future__ import annotations

import multiprocessing
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ProcessPoolExecutor
from typing import Any, Generic, TypeVar

R = TypeVar("R")


class ProcessPoolError(RuntimeError):
    """进程池生命周期/参数错误。"""


class BoundedProcessPool(Generic[R]):
    """有界进程池封装，带显式生命周期与可观测统计。"""

    def __init__(
        self,
        max_workers: int,
        *,
        mp_context: multiprocessing.context.BaseContext | None = None,
    ) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int):
            raise TypeError(
                f"max_workers must be int, got {type(max_workers).__name__}"
            )
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        self._max_workers = max_workers
        self._mp_context = mp_context
        self._lock = threading.RLock()
        self._executor: ProcessPoolExecutor | None = None
        self._closed = False
        self._submitted = 0
        self._completed = 0
        self._failed = 0
        self._last_error: str | None = None

    @property
    def max_workers(self) -> int:
        return self._max_workers

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def start(self) -> None:
        """创建底层进程池；重复调用幂等。"""
        with self._lock:
            if self._closed:
                raise ProcessPoolError("process pool is closed")
            if self._executor is not None:
                return
            executor: ProcessPoolExecutor
            if self._mp_context is None:
                executor = ProcessPoolExecutor(max_workers=self._max_workers)
            else:
                executor = ProcessPoolExecutor(
                    max_workers=self._max_workers,
                    mp_context=self._mp_context,
                )
            self._executor = executor

    def submit(self, fn: Callable[..., R], *args: Any, **kwargs: Any) -> Future[R]:
        """提交可 pickle 任务；未 start/已关闭 fail-loud。"""
        with self._lock:
            if self._closed:
                raise ProcessPoolError("process pool is closed")
            if self._executor is None:
                raise ProcessPoolError("process pool is not started")
            self._submitted += 1
            future = self._executor.submit(fn, *args, **kwargs)
        future.add_done_callback(self._on_done)
        return future

    def map(
        self,
        fn: Callable[[Any], R],
        iterable: Iterable[Any],
        *,
        timeout: float | None = None,
    ) -> list[R]:
        """按输入顺序返回结果；任一任务异常向上抛出。"""
        futures = [self.submit(fn, item) for item in iterable]
        return [future.result(timeout=timeout) for future in futures]

    def shutdown(self, *, wait: bool = True, cancel_futures: bool = False) -> None:
        """关闭进程池；可重复调用。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            executor = self._executor
            self._executor = None
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=cancel_futures)

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "max_workers": self._max_workers,
                "started": self._executor is not None,
                "closed": self._closed,
                "submitted": self._submitted,
                "completed": self._completed,
                "failed": self._failed,
                "last_error": self._last_error,
            }

    def _on_done(self, future: Future[R]) -> None:
        try:
            future.result()
        except BaseException as exc:
            with self._lock:
                self._failed += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
        else:
            with self._lock:
                self._completed += 1

    def __enter__(self) -> BoundedProcessPool[R]:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.shutdown(wait=True)


__all__ = ["BoundedProcessPool", "ProcessPoolError"]
