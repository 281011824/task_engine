"""通用队列组件：有锁有界队列与 SPSC 队列。

说明：
- ``LockedQueue`` 使用 ``threading.Condition`` 实现线程安全的有界阻塞队列，
  支持超时与关闭，语义清晰，适合跨线程任务分发。
- ``SPSCQueue`` 是单生产者/单消费者队列，依赖 CPython 下 ``deque.append`` /
  ``popleft`` 的原子性，不使用显式锁；它**不是**跨解释器或自由线程下的通用
  无锁 MPMC 队列。
- moodycamel 是 C++ 头文件库，当前项目/环境没有可用的 Python 绑定，且核心
  零第三方依赖。``create_queue("moodycamel")`` 会显式失败，绝不静默回退或用
  Python 队列冒充 C++ 无锁实现；接入 native 绑定后再扩展此工厂。
"""

from __future__ import annotations

import importlib.util
import threading
import time
from collections import deque
from typing import Any, Generic, TypeVar

T = TypeVar("T")


class QueueError(RuntimeError):
    """队列基础异常。"""


class QueueClosed(QueueError):
    """队列已关闭。"""


class QueueFull(QueueError):
    """队列已满。"""


class QueueEmpty(QueueError):
    """队列为空。"""


class QueueBackendUnavailable(QueueError):
    """请求的队列后端在当前环境不可用。"""


class LockedQueue(Generic[T]):
    """有锁有界阻塞队列（``maxsize <= 0`` 表示无界）。"""

    def __init__(self, maxsize: int = 0) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int):
            raise TypeError(f"maxsize must be int, got {type(maxsize).__name__}")
        if maxsize < 0:
            raise ValueError(f"maxsize must be >= 0, got {maxsize}")
        self._maxsize = maxsize
        self._items: deque[T] = deque()
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self._not_full = threading.Condition(self._lock)
        self._closed = False
        self._puts = 0
        self._gets = 0

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def qsize(self) -> int:
        with self._lock:
            return len(self._items)

    def empty(self) -> bool:
        with self._lock:
            return not self._items

    def full(self) -> bool:
        with self._lock:
            return self._maxsize > 0 and len(self._items) >= self._maxsize

    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def put(self, item: T, timeout: float | None = None) -> None:
        if timeout is not None and timeout < 0:
            raise ValueError(f"timeout must be >= 0, got {timeout}")
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while self._maxsize > 0 and len(self._items) >= self._maxsize:
                if self._closed:
                    raise QueueClosed("queue is closed")
                if deadline is None:
                    self._not_full.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise QueueFull("queue is full")
                    self._not_full.wait(remaining)
            if self._closed:
                raise QueueClosed("queue is closed")
            self._items.append(item)
            self._puts += 1
            self._not_empty.notify()

    def put_nowait(self, item: T) -> None:
        self.put(item, timeout=0)

    def get(self, timeout: float | None = None) -> T:
        if timeout is not None and timeout < 0:
            raise ValueError(f"timeout must be >= 0, got {timeout}")
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while not self._items:
                if self._closed:
                    raise QueueClosed("queue is closed")
                if deadline is None:
                    self._not_empty.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise QueueEmpty("queue is empty")
                    self._not_empty.wait(remaining)
            item = self._items.popleft()
            self._gets += 1
            self._not_full.notify()
            return item

    def get_nowait(self) -> T:
        return self.get(timeout=0)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._not_empty.notify_all()
            self._not_full.notify_all()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "maxsize": self._maxsize,
                "size": len(self._items),
                "puts": self._puts,
                "gets": self._gets,
                "closed": self._closed,
            }


class SPSCQueue(Generic[T]):
    """单生产者/单消费者无显式锁队列（CPython GIL 原子性前提）。"""

    def __init__(self, maxsize: int = 0) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int):
            raise TypeError(f"maxsize must be int, got {type(maxsize).__name__}")
        if maxsize < 0:
            raise ValueError(f"maxsize must be >= 0, got {maxsize}")
        self._maxsize = maxsize
        self._items: deque[T] = deque()
        self._closed = False
        self._pushes = 0
        self._pops = 0

    @property
    def maxsize(self) -> int:
        return self._maxsize

    def qsize(self) -> int:
        return len(self._items)

    def empty(self) -> bool:
        return not self._items

    def full(self) -> bool:
        return self._maxsize > 0 and len(self._items) >= self._maxsize

    def closed(self) -> bool:
        return self._closed

    def try_push(self, item: T) -> bool:
        if self._closed:
            raise QueueClosed("queue is closed")
        if self.full():
            return False
        self._items.append(item)
        self._pushes += 1
        return True

    def try_pop(self) -> T:
        if not self._items:
            if self._closed:
                raise QueueClosed("queue is closed")
            raise QueueEmpty("queue is empty")
        item = self._items.popleft()
        self._pops += 1
        return item

    def close(self) -> None:
        self._closed = True

    def stats(self) -> dict[str, Any]:
        return {
            "maxsize": self._maxsize,
            "size": len(self._items),
            "pushes": self._pushes,
            "pops": self._pops,
            "closed": self._closed,
            "backend": "spsc-deque-gil",
        }


def moodycamel_available() -> bool:
    """当前环境是否安装了可导入的 moodycamel Python 绑定。"""
    try:
        return importlib.util.find_spec("moodycamel") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def create_queue(
    backend: str = "locked", maxsize: int = 0
) -> LockedQueue[Any] | SPSCQueue[Any]:
    """按名称创建队列；不支持的/不可用的后端 fail-loud。"""
    if backend == "locked":
        return LockedQueue(maxsize)
    if backend == "spsc":
        return SPSCQueue(maxsize)
    if backend == "moodycamel":
        if not moodycamel_available():
            raise QueueBackendUnavailable(
                "moodycamel 是 C++ 库且当前环境无 Python 绑定；请先构建/安装 "
                "native 绑定后再使用该后端，或显式选择 locked/spsc"
            )
        raise QueueBackendUnavailable(
            "moodycamel Python 绑定适配器尚未定义（当前无稳定绑定 API）；"
            "请接入 native 绑定并补充适配测试后再启用"
        )
    raise ValueError(f"unknown queue backend: {backend!r}")


__all__ = [
    "LockedQueue",
    "QueueBackendUnavailable",
    "QueueClosed",
    "QueueEmpty",
    "QueueError",
    "QueueFull",
    "SPSCQueue",
    "create_queue",
    "moodycamel_available",
]
