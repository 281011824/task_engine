"""订单出口：有界队列 + 独立发送线程 + 限速 + 幂等去重 + 失败即刹车。"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from typing import Any

from .models import OrderIntent

log = logging.getLogger(__name__)

_SENTINEL = None

# 进程内 intent_id 去重窗口；跨进程/跨重启由券商侧 client_order_id 兜底。
_MAX_SEEN_INTENTS = 4096


class OrderExecutor:
    def __init__(
        self,
        *,
        redis_url: str,
        stream: str = "trading:orders",
        dry_run: bool = True,
        publish: Callable[[str, dict[str, Any]], None],
        on_fatal: Callable[[str], None] | None = None,
        max_queue: int = 1000,
        max_per_second: float = 50.0,
    ) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        if max_per_second <= 0:
            raise ValueError("max_per_second must be > 0")
        self._redis_url = redis_url
        self._stream = stream
        self.dry_run = dry_run
        self._publish = publish
        self._on_fatal = on_fatal
        self._max_per_second = max_per_second
        self._queue: queue.Queue[OrderIntent | None] = queue.Queue(maxsize=max_queue)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: Any = None
        self._lock = threading.Lock()
        self._fatal_lock = threading.Lock()
        self._fatal_reported = False
        self._seen_lock = threading.Lock()
        self._seen: set[str] = set()
        self._seen_order: deque[str] = deque()
        self.sent = 0
        self.failed = 0
        self.deduped = 0

    # ------------------------------------------------------------ 外部
    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run, name="order-executor", daemon=True
        )
        self._thread.start()

    def submit(self, intent: OrderIntent) -> bool:
        """非阻塞入队；队列满返回 False，由调用方立即刹车。

        同一 intent_id 重复提交只入队一次：at-least-once 重放（崩溃恢复、
        规则重评估）不会产生第二笔订单，返回 True 以免调用方误判为刹车。
        """
        with self._seen_lock:
            if intent.intent_id in self._seen:
                self.deduped += 1
                log.warning(
                    "duplicate order intent suppressed: %s %s",
                    intent.intent_id,
                    intent.rule_id,
                )
                return True
        try:
            self._queue.put_nowait(intent)
        except queue.Full:
            return False
        with self._seen_lock:
            self._seen.add(intent.intent_id)
            self._seen_order.append(intent.intent_id)
            while len(self._seen_order) > _MAX_SEEN_INTENTS:
                self._seen.discard(self._seen_order.popleft())
        return True

    def rearm(self) -> None:
        """重新武装失败刹车。

        `_fatal_reported` 是一次性闩锁：不复位的话，运维 resume 之后通道再坏
        也不会二次刹车，交易会在失败中继续放行（fail-open）。
        """
        with self._fatal_lock:
            self._fatal_reported = False

    def _forget(self, intent_id: str) -> None:
        """发送失败时把 intent 从去重窗口摘掉。

        去重是为了挡 at-least-once 重放，不是挡真正的重试：一次发送失败说明
        订单根本没到券商，运维 rearm 之后必须允许同一个 intent_id 再发一次，
        否则规则复位了也永远发不出单。
        """
        with self._seen_lock:
            if intent_id in self._seen:
                self._seen.discard(intent_id)
                try:
                    self._seen_order.remove(intent_id)
                except ValueError:
                    pass

    @property
    def brake_armed(self) -> bool:
        """刹车是否处于可触发状态；False 表示已触发过且尚未 rearm。"""
        with self._fatal_lock:
            return not self._fatal_reported

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(_SENTINEL)
        except queue.Full:
            # 队列满时不能阻塞停机：消费线程的 get 已有 0.2s 超时且会看到 _stop。
            log.warning("order queue full at stop; sentinel skipped")
        if self._thread is not None:
            self._thread.join(2.0)
        cancelled = 0
        while True:
            try:
                intent = self._queue.get_nowait()
            except queue.Empty:
                break
            if intent is None:
                continue
            event = intent.to_dict(dry_run=self.dry_run)
            event["status"] = "canceled"
            self._publish(intent.account, event)
            cancelled += 1
        if cancelled:
            log.warning(
                "order executor stopped with %d queued intents canceled", cancelled
            )

    @property
    def queue_depth(self) -> int:
        return self._queue.qsize()

    # ------------------------------------------------------------ 内部
    def _run(self) -> None:
        interval = 1.0 / self._max_per_second
        next_allowed = 0.0
        while not self._stop.is_set():
            try:
                intent = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if intent is None:
                break
            wait = next_allowed - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            next_allowed = time.monotonic() + interval
            self._dispatch(intent)

    def _dispatch(self, intent: OrderIntent) -> None:
        event = intent.to_dict(dry_run=self.dry_run)
        if self.dry_run:
            event["status"] = "dry_run"
            self._publish(intent.account, event)
            self.sent += 1
            return
        try:
            self._xadd(event)
        except Exception as err:
            log.exception("order send failed")
            event["status"] = "failed"
            event["error"] = type(err).__name__
            self._publish(intent.account, event)
            self.failed += 1
            # 失败的单没到券商，放开去重窗口，rearm 后允许同一 intent 重发
            self._forget(intent.intent_id)
            self._fatal("order channel send failed")
            return
        event["status"] = "submitted"
        self._publish(intent.account, event)
        self.sent += 1

    def _xadd(self, event: dict[str, Any]) -> None:
        client = self._redis()
        body = json.dumps(event, ensure_ascii=False)
        client.xadd(self._stream, {"payload": body}, maxlen=100_000, approximate=True)

    def _redis(self):
        with self._lock:
            if self._client is None:
                import redis  # 可选依赖：仅实盘下单时加载

                self._client = redis.Redis.from_url(
                    self._redis_url, decode_responses=True, socket_timeout=2.0
                )
            return self._client

    def _fatal(self, reason: str) -> None:
        with self._fatal_lock:
            if self._fatal_reported:
                return
            self._fatal_reported = True
        if self._on_fatal is not None:
            self._on_fatal(reason)
