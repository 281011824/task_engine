"""Outbox 中继：把本地已登记的意图按同一 ``message_id`` 发布出去。

职责边界：只搬运「台账里已经存在的意图」，不构造业务内容、不判定是否该发。
发布成功才标记 ``sent``；失败按退避重试并让状态可见。

at-least-once：发布成功到标记 ``sent`` 之间崩溃，下次启动会用同一
``message_id`` 重发一次，这是刻意保留的语义（见 journal 模块与台账 §8）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import Any

from task_engine.core.delivery.journal import DeliveryJournal

log = logging.getLogger(__name__)

# topic, payload, message_id —— 与 MessageBus.publish 的调用形状一致
Publish = Callable[[str, dict[str, Any], str], None]


class OutboxRelay:
    """单线程中继；``start()`` 起一个 daemon 线程，``stop()`` 保证退出。

    关闭台账之前必须先 ``stop()``，否则循环会读到已关闭的连接。
    """

    def __init__(
        self,
        journal: DeliveryJournal,
        publish: Publish,
        *,
        interval: float = 0.5,
        batch: int = 50,
        name: str = "delivery-outbox",
    ) -> None:
        if interval <= 0:
            raise ValueError(f"interval must be > 0, got {interval}")
        if not 1 <= batch <= 500:
            raise ValueError(f"batch must be in [1, 500], got {batch}")
        self._journal = journal
        self._publish = publish
        self._interval = float(interval)
        self._batch = batch
        self._name = name
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._sent = 0
        self._failed = 0
        self._last_error = ""

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name=self._name, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(2.0)
            self._thread = None

    def wake(self) -> None:
        """有新意图登记时唤醒，避免等满一个轮询间隔。"""
        self._wake.set()

    def run_once(self) -> int:
        """发布一批到期意图，返回本轮成功条数；失败逐条记录且不中断其余条目。"""
        published = 0
        for row in self._journal.pending_intents(self._batch):
            if self._stop.is_set():
                break
            message_id = str(row["message_id"])
            try:
                self._publish(row["topic"], row["payload"], message_id)
            except Exception as exc:
                self._failed += 1
                self._last_error = f"{type(exc).__name__}: {exc}"
                state = self._journal.mark_failed(message_id, self._last_error)
                log.error(
                    "outbox publish failed: %s -> %s (%s)",
                    message_id,
                    state,
                    self._last_error,
                )
                continue
            if not self._journal.mark_sent(message_id):
                # 状态已被别处改变：不谎报成功，也不回滚已发生的发布
                log.warning("outbox %s published but no longer pending", message_id)
                continue
            self._sent += 1
            published += 1
        return published

    def status(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "sent": self._sent,
            "failed": self._failed,
            "last_error": self._last_error,
        }

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                published = self.run_once()
            except Exception:
                # 台账读写失败必须留下证据，但不让中继线程静默退出
                log.exception("outbox relay loop failed")
                published = 0
            if published >= self._batch:
                continue
            self._wake.wait(self._interval)
            self._wake.clear()
