"""NNG 实时适配与 local 兼容适配；可靠语义在 Router 中即被拒绝。"""

from __future__ import annotations

import threading
from collections import deque
from functools import partial
from typing import Any

from task_engine.core.delivery.inbox_guard import InboxBusy, InboxGuard
from task_engine.network.messaging.api import Message, MessageHandler, PublishReceipt
from task_engine.network.messaging.errors import RouteUnavailable
from task_engine.network.messaging.policy import (
    LOCAL_CAPABILITIES,
    NNG_CAPABILITIES,
    ChannelPolicy,
)
from task_engine.network.pubsub import LocalTransport, NngTransport, Transport


class TransportSubscription:
    def __init__(self, topic: str, transport: Transport) -> None:
        self._topic = topic
        self._transport = transport
        self._handled = 0
        self._failures = 0
        self._decode_errors = 0
        self._dropped = 0
        self._busy = 0
        self._inbox: InboxGuard | None = None
        self._pending: deque[Message] = deque(maxlen=1000)
        self._last_error = ""
        self._closed = False

    def bind_inbox(self, inbox: InboxGuard | None) -> None:
        """接入持久 inbox：同一条 message_id 只执行一次，重复投递走结果重放。"""
        self._inbox = inbox

    def run_once(
        self,
        handler: MessageHandler,
        *,
        timeout: float = 0.05,
        max_messages: int = 10,
    ) -> int:
        if self._closed:
            return 0
        if max_messages < 1:
            raise ValueError("max_messages must be >= 1")
        handled = 0
        for topic, envelope in self._transport.poll(timeout):
            if topic != self._topic:
                continue
            try:
                message = Message.from_envelope(topic, envelope)
            except Exception as exc:
                self._decode_errors += 1
                self._last_error = str(exc)
                continue
            if (
                self._pending.maxlen is not None
                and len(self._pending) == self._pending.maxlen
            ):
                self._dropped += 1
            self._pending.append(message)
        while self._pending and handled < max_messages:
            message = self._pending.popleft()
            try:
                if self._inbox is None:
                    handler(message)
                else:
                    self._inbox.run(
                        message.message_id,
                        self._topic,
                        partial(handler, message),
                    )
            except InboxBusy:
                # 另一处理者持租约：不执行。NNG 是实时通路，丢弃可接受但必须计数
                self._busy += 1
                self._last_error = "inbox busy"
                continue
            except Exception as exc:
                self._failures += 1
                self._last_error = str(exc)
                raise
            self._handled += 1
            handled += 1
        return handled

    def status(self) -> dict[str, Any]:
        return {
            "topic": self._topic,
            "handled": self._handled,
            "failures": self._failures,
            "decode_errors": self._decode_errors,
            "dropped": self._dropped,
            "busy": self._busy,
            "inbox": self._inbox is not None,
            "queue_depth": len(self._pending),
            "last_error": self._last_error,
            "closed": self._closed,
            "transport": self._transport.status(),
        }

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._pending.clear()
            self._transport.close()


class NngAdapter:
    backend = "nng"
    capabilities = NNG_CAPABILITIES

    def __init__(
        self,
        *,
        pub_address: str = "",
        sub_address: str = "",
        transport: Transport | None = None,
    ) -> None:
        self._sub_address = sub_address
        self._publisher = transport or (
            NngTransport(pub_address=pub_address) if pub_address else None
        )
        if self._publisher is None and not sub_address:
            raise RouteUnavailable("NNG 至少需要 pub_address 或 sub_address")
        self._subscriptions: list[TransportSubscription] = []
        self._lock = threading.RLock()

    def publish(self, message: Message) -> PublishReceipt:
        if self._publisher is None:
            raise RouteUnavailable(f"{message.topic}: NNG 未配置 pub_address")
        self._publisher.publish(message.topic, message.to_envelope())
        return PublishReceipt(message.message_id, message.topic, message.published_at)

    def subscribe(
        self,
        policy: ChannelPolicy,
        *,
        consumer_name: str = "",
        inbox: InboxGuard | None = None,
    ) -> TransportSubscription:
        if not self._sub_address:
            raise RouteUnavailable(f"{policy.topic}: NNG 未配置 sub_address")
        subscription = TransportSubscription(
            policy.topic,
            NngTransport(sub_address=self._sub_address, topics=(policy.topic,)),
        )
        subscription.bind_inbox(inbox)
        with self._lock:
            self._subscriptions.append(subscription)
        return subscription

    def can_publish(self) -> bool:
        return self._publisher is not None and self._publisher.can_publish()

    def status(self) -> dict[str, Any]:
        with self._lock:
            subscriptions = [item.status() for item in self._subscriptions]
        return {
            "backend": self.backend,
            "publisher": self._publisher.status() if self._publisher else None,
            "subscriptions": subscriptions,
        }

    def health(self) -> dict[str, Any]:
        status = self.status()
        errors = [
            item["transport"]["stats"].get("last_error", "")
            for item in status["subscriptions"]
        ]
        publisher = status["publisher"]
        errors.append(publisher["stats"].get("last_error", "") if publisher else "")
        return {"backend": self.backend, "ok": not any(errors), "status": status}

    def close(self) -> None:
        with self._lock:
            for subscription in self._subscriptions:
                subscription.close()
            self._subscriptions.clear()
            if self._publisher is not None:
                self._publisher.close()


class LocalAdapter:
    """仅为已有 local 配置提供兼容；AUTO 永远不会选择此适配器。"""

    backend = "local"
    capabilities = LOCAL_CAPABILITIES

    def __init__(self, *, event_bus: Any = None) -> None:
        self._event_bus = event_bus
        self._publisher = LocalTransport(event_bus=event_bus)
        self._subscriptions: list[TransportSubscription] = []

    def publish(self, message: Message) -> PublishReceipt:
        self._publisher.publish(message.topic, message.to_envelope())
        return PublishReceipt(message.message_id, message.topic, message.published_at)

    def subscribe(
        self,
        policy: ChannelPolicy,
        *,
        consumer_name: str = "",
        inbox: InboxGuard | None = None,
    ) -> TransportSubscription:
        subscription = TransportSubscription(
            policy.topic,
            LocalTransport((policy.topic,), event_bus=self._event_bus),
        )
        subscription.bind_inbox(inbox)
        self._subscriptions.append(subscription)
        return subscription

    def can_publish(self) -> bool:
        return True

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "publisher": self._publisher.status(),
            "subscriptions": [item.status() for item in self._subscriptions],
        }

    def health(self) -> dict[str, Any]:
        return {"backend": self.backend, "ok": True, "status": self.status()}

    def close(self) -> None:
        for subscription in self._subscriptions:
            subscription.close()
        self._subscriptions.clear()
        self._publisher.close()
