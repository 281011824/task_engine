"""配置同步循环：把运行中的服务变化持续写回配置目录。

独立守护线程（不是 ThreadService）：它本身不该出现在任务列表里，
也不应占用任务槽位；异常只记录，绝不把引擎拖垮。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from .store import ConfigStore

log = logging.getLogger(__name__)


class ConfigSyncLoop:
    """按固定周期调用 ``ConfigStore.sync``。"""

    def __init__(
        self,
        store: ConfigStore,
        services_provider: Callable[[], Iterable[Any]],
        *,
        descriptors_provider: Callable[[], Iterable[Any]] | None = None,
        interval: float = 2.0,
    ) -> None:
        if interval <= 0:
            raise ValueError(f"interval 必须 > 0，实际为 {interval}")
        self._store = store
        self._services_provider = services_provider
        self._descriptors_provider = descriptors_provider
        self._interval = float(interval)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_error: str = ""

    def start(self) -> None:
        # 启动即同步一次：让配置文件在引擎起来后立刻反映真实任务集
        self.sync_once()
        self._thread = threading.Thread(
            target=self._run, name="config-sync", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def sync_once(self) -> None:
        try:
            descriptors = (
                list(self._descriptors_provider())
                if self._descriptors_provider is not None
                else []
            )
            self._store.sync(list(self._services_provider()), descriptors=descriptors)
        except Exception as exc:  # 配置目录不可写不应导致任务停止
            message = f"{type(exc).__name__}: {exc}"
            if message != self._last_error:
                log.error("配置同步失败：%s", message)
                self._last_error = message

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            started = time.monotonic()
            self.sync_once()
            # 同步耗时超过周期时不再额外等待，避免堆积
            if time.monotonic() - started > self._interval:
                log.warning("配置同步耗时超过周期（%ss）", self._interval)


__all__ = ["ConfigSyncLoop"]
