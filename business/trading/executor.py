"""订单出口：有界队列 + 独立发送线程 + 限速 + 持久幂等台账 + 失败即刹车。"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
from collections.abc import Callable
from typing import Any

from task_engine.core.delivery import DeliveryJournal

from .models import OrderIntent

log = logging.getLogger(__name__)

_SENTINEL = None


class OrderExecutor:
    def __init__(
        self,
        *,
        journal: DeliveryJournal,
        redis_url: str,
        stream: str = "trading:orders",
        dry_run: bool = True,
        publish: Callable[[str, dict[str, Any]], None],
        on_fatal: Callable[[str], None] | None = None,
        max_queue: int = 1000,
        max_per_second: float = 50.0,
        stream_maxlen: int | None = None,
    ) -> None:
        if max_queue < 1:
            raise ValueError("max_queue must be >= 1")
        if max_per_second <= 0:
            raise ValueError("max_per_second must be > 0")
        if stream_maxlen is not None and (
            isinstance(stream_maxlen, bool)
            or not isinstance(stream_maxlen, int)
            or stream_maxlen < 1
        ):
            raise ValueError("stream_maxlen must be a positive int or None")
        self._journal = journal
        self._redis_url = redis_url
        self._stream = stream
        self.dry_run = dry_run
        self._publish = publish
        self._on_fatal = on_fatal
        self._max_per_second = max_per_second
        # 默认不对实盘订单流做 MAXLEN 盲裁剪：未被券商侧确认的订单不允许静默丢弃。
        self._stream_maxlen = stream_maxlen
        self._queue: queue.Queue[OrderIntent | None] = queue.Queue(maxsize=max_queue)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: Any = None
        self._lock = threading.Lock()
        self._fatal_lock = threading.Lock()
        self._fatal_reported = False
        self.sent = 0
        self.failed = 0
        self.deduped = 0
        # 上次进程遗留、未能确认发出的意图数；只暴露不自动重放
        self.abandoned = 0

    # ------------------------------------------------------------ 外部
    def start(self) -> None:
        # 重启前登记但未发出的意图不自动补发：是否重发是资金决策，
        # 这里只把它们标成 failed，让运维在快照里看到数量与原因。
        self.abandoned = self._journal.fail_stale_pending(
            "process restarted before publish", topic=self._stream
        )
        self._thread = threading.Thread(
            target=self._run, name="order-executor", daemon=True
        )
        self._thread.start()

    def submit(self, intent: OrderIntent) -> bool:
        """非阻塞入队；队列满返回 False，由调用方立即刹车。

        去重依据是持久台账里的 ``intent_id``：同键只在首次登记时入队，
        at-least-once 重放（崩溃恢复、规则重评估）不会产生第二笔订单，
        且该判断跨进程重启有效。上一轮发送失败（``failed``）的键允许重新登记，
        避免运维 rearm 之后永远发不出单。
        """
        event = intent.to_dict(dry_run=self.dry_run)
        if not self._journal.record_intent(intent.intent_id, self._stream, event):
            snapshot = self._journal.intent(intent.intent_id)
            state = "" if snapshot is None else str(snapshot["state"])
            if state != "failed" or not self._journal.reset_for_retry(intent.intent_id):
                self.deduped += 1
                log.warning(
                    "duplicate order intent suppressed: %s %s (state=%s)",
                    intent.intent_id,
                    intent.rule_id,
                    state,
                )
                return True
        try:
            self._queue.put_nowait(intent)
        except queue.Full:
            # 已登记但没进队列：标成 failed，允许调用方下一次重试同一个键
            self._journal.mark_failed(
                intent.intent_id, "order queue full", retryable=False
            )
            return False
        return True

    def rearm(self) -> None:
        """重新武装失败刹车。

        `_fatal_reported` 是一次性闩锁：不复位的话，运维 resume 之后通道再坏
        也不会二次刹车，交易会在失败中继续放行（fail-open）。
        """
        with self._fatal_lock:
            self._fatal_reported = False

    @property
    def pending(self) -> int:
        """台账里尚未确认发出的意图数（含本进程在队列中的）。"""
        return self._journal.outbox_counts()["pending"]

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
            self._thread.join(5.0)
            if self._thread.is_alive():
                log.error(
                    "order executor thread still alive after stop timeout; "
                    "需人工确认无在途下单后再退出"
                )
        cancelled = 0
        while True:
            try:
                intent = self._queue.get_nowait()
            except queue.Empty:
                break
            if intent is None:
                continue
            self._cancel_intent(intent, "canceled at stop")
            cancelled += 1
        if cancelled:
            log.warning(
                "order executor stopped with %d queued intents canceled", cancelled
            )

    def _cancel_intent(self, intent: OrderIntent, reason: str) -> None:
        """取消一个尚未发送的意图：尽力通知 + 标记台账，异常只记录不中断批次。"""
        event = intent.to_dict(dry_run=self.dry_run)
        event["status"] = "canceled"
        try:
            self._publish(intent.account, event)
        except Exception:
            log.exception("order cancel publish failed: %s", intent.intent_id)
        try:
            self._journal.mark_failed(intent.intent_id, reason, retryable=False)
        except Exception:
            log.exception("order cancel journal failed: %s", intent.intent_id)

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
            if wait > 0 and self._stop.wait(wait):
                # 停机期间禁止继续发单：已出队意图按取消处理，不实际下发
                self._cancel_intent(intent, "canceled at stop")
                break
            if self._stop.is_set():
                self._cancel_intent(intent, "canceled at stop")
                break
            next_allowed = time.monotonic() + interval
            try:
                self._dispatch(intent)
            except Exception as err:
                # 原实现未捕获异常：_publish/_mark_sent 异常会让发送线程静默死亡，
                # 之后队列堆积且无刹车信号（fail-open）。这里记录、刹车并保持线程存活。
                log.exception("order executor loop error")
                self.failed += 1
                self._fatal(f"order executor loop error: {type(err).__name__}")

    def _dispatch(self, intent: OrderIntent) -> None:
        event = intent.to_dict(dry_run=self.dry_run)
        if self.dry_run:
            event["status"] = "dry_run"
            self._publish(intent.account, event)
            self._mark_sent(intent.intent_id)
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
            # 失败的单没到券商：标成 failed，运维确认后可复位同一个键重发
            if not self._journal.mark_failed(
                intent.intent_id,
                f"{type(err).__name__}: {err}",
                retryable=False,
            ):
                log.warning(
                    "order intent %s not found or already settled", intent.intent_id
                )
            self._fatal("order channel send failed")
            return
        event["status"] = "submitted"
        self._publish(intent.account, event)
        self._mark_sent(intent.intent_id)
        self.sent += 1

    def _mark_sent(self, intent_id: str) -> None:
        if not self._journal.mark_sent(intent_id):
            # 直接调用 _dispatch（未先登记）时不阻断发送，但必须留下痕迹
            log.warning("order intent %s not found or already settled", intent_id)

    def _xadd(self, event: dict[str, Any]) -> None:
        client = self._redis()
        body = json.dumps(event, ensure_ascii=False)
        kwargs: dict[str, Any] = {}
        if self._stream_maxlen is not None:
            kwargs["maxlen"] = self._stream_maxlen
        client.xadd(self._stream, {"payload": body}, **kwargs)

    def _redis(self):
        with self._lock:
            if self._client is None:
                import redis  # 可选依赖：仅实盘下单时加载

                self._client = redis.Redis.from_url(
                    self._redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2.0,
                    socket_timeout=2.0,
                )
            return self._client

    def _fatal(self, reason: str) -> None:
        with self._fatal_lock:
            if self._fatal_reported:
                return
            self._fatal_reported = True
        if self._on_fatal is not None:
            self._on_fatal(reason)
