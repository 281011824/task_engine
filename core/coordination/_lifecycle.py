"""协调层组件的通用生命周期基类。

:class:`BackgroundService` 为 :class:`InstanceAgent` / :class:`LeaderReconciler`
提供与 :class:`ProcessService` 同形的鸭子接口（start/stop/alive/snapshot/pause/resume），
但循环里同时支持 **stop 立即唤醒** 和 **事件提前唤醒**，让对账延迟低于轮询周期。

不继承 :class:`ThreadService`：协调组件需要自定义 wait（stop + wake 双事件），
且不参与 ``discover_services`` 自动发现。
"""

from __future__ import annotations

import logging
import threading
import time
from abc import abstractmethod


class BackgroundService:
    """自带守护线程的周期服务基类。"""

    name: str = ""

    def __init__(self, *, name: str = "", interval: float = 1.0) -> None:
        self.name = name or self.__class__.name
        self.logger = logging.getLogger(f"task_engine.coord.{self.name}")
        self._interval = max(0.1, float(interval))
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._pause_evt = threading.Event()
        self._pause_evt.set()  # set = 未暂停
        self._paused = False
        self._thread: threading.Thread | None = None
        self._lock = threading.RLock()
        self._alive = False
        self._last_error: str | None = None
        self._iterations = 0
        self._started_at = 0.0

    # ---------------------------------------------------------------- 生命周期
    def start(self) -> bool:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop_evt.clear()
            self._wake_evt.clear()
            self._alive = True
            self._started_at = time.time()
            self._thread = threading.Thread(
                target=self._loop,
                name=f"coord-{self.name}",
                daemon=True,
            )
            self._thread.start()
        self.logger.info("%s started", self.name)
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        self._wake_evt.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(5.0)
        with self._lock:
            self._alive = False
        self.logger.info("%s stopped", self.name)

    def wake(self) -> None:
        """事件到达时提前唤醒下一轮对账。"""
        self._wake_evt.set()

    # ---------------------------------------------------------------- 暂停
    def pause(self) -> None:
        self._pause_evt.clear()
        self._paused = True

    def resume(self) -> None:
        self._pause_evt.set()
        self._paused = False

    @property
    def alive(self) -> bool:
        return self._alive and self._thread is not None and self._thread.is_alive()

    # ---------------------------------------------------------------- 状态
    def snapshot(self) -> dict:
        return {
            "name": self.name,
            "alive": self.alive,
            "paused": self._paused,
            "iterations": self._iterations,
            "last_error": self._last_error,
            "started_at": self._started_at,
        }

    # ---------------------------------------------------------------- 子类实现
    @abstractmethod
    def run_once(self) -> None: ...

    # ---------------------------------------------------------------- 循环
    def _loop(self) -> None:
        while not self._stop_evt.is_set():
            if self._pause_evt.is_set():
                try:
                    self.run_once()
                    self._iterations += 1
                    self._last_error = None
                except Exception as exc:
                    self._last_error = f"{type(exc).__name__}: {exc}"
                    self.logger.exception("%s run_once failed", self.name)
            # 等待 interval 或被 stop / wake 提前唤醒
            self._wake_evt.wait(self._interval)
            self._wake_evt.clear()
