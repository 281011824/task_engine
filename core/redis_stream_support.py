"""Redis Stream 共享内核：两个消费实现共用的 PENDING 解析与死信命名约定。

``tasks/redis_consumer.py``（生产主路径）与
``network/messaging/adapters/redis_stream.py``（可选消息扩展）各自承担不同的
业务/协议职责，但 PENDING 行格式、死信 Stream 命名必须保持同一语义，
避免可靠性修复只落到其中一处。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class PendingEntry:
    """对 redis-py 不同返回形态归一化后的 PENDING 行。"""

    message_id: str | None
    idle_ms: int
    delivery_count: int


def _to_text(value: Any) -> str:
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "replace")
    return str(value)


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(_to_text(value))
    except (TypeError, ValueError):
        return default


def parse_pending_entry(row: Any) -> PendingEntry:
    """统一解析 Redis >= 5 的 XPENDING/XCLAIM 行（dict 或 tuple）。"""
    if isinstance(row, dict):
        raw_id = row.get("message_id", row.get("messageId"))
        idle = row.get("time_since_delivered", row.get("time_since_delivered_ms", 0))
        delivered = row.get(
            "times_delivered",
            row.get("delivery_count", row.get("times_delivered_ms", 1)),
        )
        message_id = None if raw_id is None else _to_text(raw_id)
        return PendingEntry(
            message_id=message_id,
            idle_ms=_to_int(idle),
            delivery_count=max(1, _to_int(delivered, 1)),
        )
    if isinstance(row, (list, tuple)):
        raw_id = row[0] if len(row) > 0 else None
        idle = row[2] if len(row) > 2 else 0
        delivered = row[3] if len(row) > 3 else 1
        # 兼容 xpending_range 扩展形态：(id, consumer, idle, times_delivered)
        message_id = None if raw_id is None else _to_text(raw_id)
        return PendingEntry(
            message_id=message_id,
            idle_ms=_to_int(idle),
            delivery_count=max(1, _to_int(delivered, 1)),
        )
    return PendingEntry(message_id=None, idle_ms=0, delivery_count=1)


def dead_letter_stream(stream: str) -> str:
    """死信 Stream 的统一命名：原 Stream + ``:dead``。"""
    return f"{stream}:dead"


__all__ = [
    "PendingEntry",
    "dead_letter_stream",
    "parse_pending_entry",
]
