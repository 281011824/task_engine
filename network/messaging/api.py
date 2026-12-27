"""业务可见的消息契约；不包含 NNG 地址、Redis Stream ID 等适配器细节。"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

ENVELOPE_VERSION = 1


def utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


@dataclass(frozen=True)
class Message:
    """一条业务消息。

    ``message_id`` 是幂等键，可靠重投时保持不变；``delivery_count`` 只用于
    重试观测与死信判断，不能被业务当成全局顺序号。
    """

    topic: str
    payload: dict[str, Any]
    message_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    published_at: str = field(default_factory=utc_now)
    delivery_count: int = 1

    def __post_init__(self) -> None:
        if not self.topic or any(char.isspace() for char in self.topic):
            raise ValueError(f"invalid topic: {self.topic!r}")
        if not isinstance(self.payload, dict):
            raise TypeError("payload must be a dict")
        if not self.message_id.strip():
            raise ValueError("message_id must not be blank")
        if self.delivery_count < 1:
            raise ValueError("delivery_count must be >= 1")

    def with_delivery_count(self, count: int) -> Message:
        return replace(self, delivery_count=count)

    def to_envelope(self) -> dict[str, Any]:
        return {
            "version": ENVELOPE_VERSION,
            "message_id": self.message_id,
            "topic": self.topic,
            "published_at": self.published_at,
            "payload": self.payload,
        }

    @classmethod
    def from_envelope(
        cls, topic: str, envelope: dict[str, Any], *, delivery_count: int = 1
    ) -> Message:
        if not isinstance(envelope, dict):
            raise ValueError("message envelope must be an object")
        if envelope.get("version") != ENVELOPE_VERSION:
            raise ValueError(
                f"unsupported message envelope: {envelope.get('version')!r}"
            )
        if envelope.get("topic") != topic:
            raise ValueError("message envelope topic does not match its channel")
        message_id = envelope.get("message_id")
        published_at = envelope.get("published_at")
        payload = envelope.get("payload")
        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError("message envelope requires message_id")
        if not isinstance(published_at, str) or not published_at.strip():
            raise ValueError("message envelope requires published_at")
        if not isinstance(payload, dict):
            raise ValueError("message envelope payload must be an object")
        return cls(
            topic=topic,
            payload=payload,
            message_id=message_id,
            published_at=published_at,
            delivery_count=delivery_count,
        )


@dataclass(frozen=True)
class PublishReceipt:
    """发布已被当前通路接受；不宣称消费者已经处理，也不暴露后端。"""

    message_id: str
    topic: str
    published_at: str


MessageHandler = Callable[[Message], None]


@runtime_checkable
class Subscription(Protocol):
    """同步轮询订阅；handler 成功返回就是业务可靠提交点。"""

    def run_once(
        self,
        handler: MessageHandler,
        *,
        timeout: float = 0.05,
        max_messages: int = 10,
    ) -> int: ...

    def status(self) -> dict[str, Any]: ...

    def close(self) -> None: ...
