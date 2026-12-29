"""通用进程内事件总线：主题注册、顺序号、有界重放、订阅合并。

核心层不包含任何业务语义：
- 主题（topic）由业务层注册，容量/订阅上限由业务层决定；
- 订阅可选 ``conflate_key``，把同一 key 的积压事件折叠为最新一条并计数；
- 订阅落后于保留窗口时返回 ``Gap``，交由业务层显式处理，绝不静默跳过。

已知边界：事件只存在进程内，重启即丢失；跨机/持久化由业务层接 Redis 等实现。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from task_engine.common.timeutils import utc_ms_now


@dataclass(frozen=True)
class Event:
    """事件总线中的单条有序事件（topic + 单调 seq + payload）。"""

    topic: str
    seq: int
    payload: dict[str, Any]
    key: str | None
    ts: str


@dataclass(frozen=True)
class Gap:
    """订阅端可见的序号缺口，用于显式暴露环形缓冲丢弃而非静默跳过。"""

    topic: str
    from_seq: int
    to_seq: int


@dataclass
class Batch:
    """一次拉取返回的事件、缺口与按 topic 统计的丢弃计数。"""

    events: list[Event] = field(default_factory=list)
    gaps: list[Gap] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)


class Topic:
    """一个有界事件流；所有订阅者共享同一份重放窗口。"""

    def __init__(self, name: str, *, history: int, max_subscribers: int) -> None:
        if history < 1:
            raise ValueError(f"history must be >= 1, got {history}")
        if max_subscribers < 1:
            raise ValueError(f"max_subscribers must be >= 1, got {max_subscribers}")
        self.name = name
        self.history = history
        self.max_subscribers = max_subscribers
        self._events: deque[Event] = deque(maxlen=history)
        self._next_seq = 1
        self._cond = threading.Condition()
        self._subscriber_count = 0

    @property
    def next_seq(self) -> int:
        with self._cond:
            return self._next_seq

    def publish(self, payload: dict[str, Any], key: str | None) -> Event:
        with self._cond:
            event = Event(
                topic=self.name,
                seq=self._next_seq,
                payload=payload,
                key=key,
                ts=utc_ms_now(),
            )
            self._next_seq += 1
            self._events.append(event)
            self._cond.notify_all()
            return event

    def subscribe(
        self,
        *,
        conflate_key: str | None,
        last_event_id: int | None,
        latest: bool,
    ) -> Subscription | None:
        with self._cond:
            if self._subscriber_count >= self.max_subscribers:
                return None
            if last_event_id is not None:
                cursor = max(1, min(int(last_event_id) + 1, self._next_seq))
            elif latest:
                cursor = self._events[0].seq if self._events else self._next_seq
            else:
                cursor = self._next_seq
            self._subscriber_count += 1
        return Subscription(self, conflate_key, cursor)

    def unsubscribe(self, subscription: Subscription) -> None:
        with self._cond:
            self._subscriber_count = max(0, self._subscriber_count - 1)

    def read(self, cursor: int, timeout: float) -> tuple[list[Event], Gap | None, int]:
        """按游标读取事件；落后保留窗口时返回 Gap 并推进到窗口起点。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while True:
                first = self._events[0].seq if self._events else self._next_seq
                gap: Gap | None = None
                if cursor < first:
                    gap = Gap(self.name, cursor, first - 1)
                    cursor = first
                ready = [event for event in self._events if event.seq >= cursor]
                if ready:
                    return ready, gap, ready[-1].seq + 1
                if gap is not None:
                    return [], gap, cursor
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not self._cond.wait(remaining):
                    return [], None, cursor


def _conflate(
    events: list[Event], conflate_key: str
) -> tuple[list[Event], dict[str, int]]:
    latest: dict[str, Event] = {}
    dropped: dict[str, int] = {}
    for event in events:
        key = str(event.payload.get(conflate_key, ""))
        if key in latest:
            dropped[key] = dropped.get(key, 0) + 1
        latest[key] = event
    ordered = sorted(latest.values(), key=lambda item: item.seq)
    return ordered, dropped


class Subscription:
    """单个订阅者的游标；只应由一个读取线程调用 poll。"""

    def __init__(self, topic: Topic, conflate_key: str | None, cursor: int) -> None:
        self._topic = topic
        self._cursor = cursor
        self._conflate_key = conflate_key
        self._closed = False

    @property
    def topic(self) -> str:
        return self._topic.name

    def poll(self, timeout: float) -> Batch:
        if self._closed:
            return Batch()
        events, gap, self._cursor = self._topic.read(self._cursor, timeout)
        batch = Batch(events=events, gaps=[gap] if gap is not None else [])
        if self._conflate_key is not None and events:
            batch.events, batch.dropped = _conflate(events, self._conflate_key)
        return batch

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._topic.unsubscribe(self)


class EventBus:
    """进程内线程安全发布/订阅总线，按 topic 维护 seq 与环形缓冲。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._topics: dict[str, Topic] = {}

    def register_topic(
        self, name: str, *, history: int = 1000, max_subscribers: int = 64
    ) -> Topic:
        with self._lock:
            if name in self._topics:
                raise ValueError(f"topic already registered: {name}")
            topic = Topic(name, history=history, max_subscribers=max_subscribers)
            self._topics[name] = topic
            return topic

    def topic(self, name: str) -> Topic:
        with self._lock:
            existing = self._topics.get(name)
            if existing is None:
                raise KeyError(f"unknown topic: {name}")
            return existing

    def publish(
        self, topic: str, payload: dict[str, Any], *, key: str | None = None
    ) -> Event:
        if not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        return self.topic(topic).publish(dict(payload), key)

    def subscribe(
        self,
        topic: str,
        *,
        conflate_key: str | None = None,
        last_event_id: int | None = None,
        latest: bool = False,
    ) -> Subscription | None:
        return self.topic(topic).subscribe(
            conflate_key=conflate_key, last_event_id=last_event_id, latest=latest
        )

    def unsubscribe(self, subscription: Subscription) -> None:
        subscription.close()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                name: {
                    "next_seq": topic.next_seq,
                    "history": topic.history,
                    "max_subscribers": topic.max_subscribers,
                }
                for name, topic in self._topics.items()
            }


_default_bus = EventBus()


def get_event_bus() -> EventBus:
    """进程内共享事件总线；扩展与核心组件使用同一个实例。"""
    return _default_bus
