"""MessageBus 门面：业务只依赖消息契约，路由绑定在通道初始化时完成。"""

from __future__ import annotations

import threading
import uuid
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from typing import Any

from task_engine.core.delivery.inbox_guard import InboxGuard
from task_engine.core.delivery.journal import DeliveryJournal
from task_engine.network.messaging.adapters.base import Adapter
from task_engine.network.messaging.api import (
    Message,
    PublishReceipt,
    Subscription,
    utc_now,
)
from task_engine.network.messaging.errors import MessagingError, RouteUnavailable
from task_engine.network.messaging.policy import ChannelPolicy
from task_engine.network.messaging.router import Router


class MessageBus:
    """按 ChannelPolicy 路由发布/订阅的消息总线门面。"""

    def __init__(
        self,
        policies: Iterable[ChannelPolicy],
        adapters: Mapping[str, Adapter],
        *,
        overrides: Mapping[str, str] | None = None,
        audit_limit: int = 500,
        inbox_journal_path: str | None = None,
        inbox_lease_seconds: float = 300.0,
    ) -> None:
        if audit_limit < 1:
            raise ValueError("audit_limit must be >= 1")
        self._inbox: InboxGuard | None = None
        if inbox_journal_path:
            # inbox 打开失败必须 fail-closed：静默退化成无去重会重复副作用
            self._inbox = InboxGuard(
                DeliveryJournal(inbox_journal_path), lease_seconds=inbox_lease_seconds
            )
        self._adapters = {
            str(name).lower(): adapter for name, adapter in adapters.items()
        }
        self._router = Router(
            policies,
            {name: adapter.capabilities for name, adapter in self._adapters.items()},
            overrides=overrides,
        )
        self._subscriptions: list[Subscription] = []
        self._audit: deque[dict[str, Any]] = deque(maxlen=audit_limit)
        self._audit_dropped = 0
        self._lock = threading.RLock()
        self._closed = False
        for channel in self._router.channels():
            self._record("route_selected", **channel)

    def _record(self, action: str, topic: str = "", **details: Any) -> None:
        with self._lock:
            if (
                self._audit.maxlen is not None
                and len(self._audit) == self._audit.maxlen
            ):
                self._audit_dropped += 1
            self._audit.append(
                {
                    "ts": utc_now(),
                    "action": action,
                    "topic": topic,
                    "details": details,
                }
            )

    def _adapter(self, topic: str) -> Adapter:
        decision = self._router.decision(topic)
        try:
            return self._adapters[decision.selected.value]
        except KeyError:
            raise RouteUnavailable(
                f"{topic}: 通路 {decision.selected.value} 不可用，不执行降级"
            ) from None

    def publish(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        message_id: str = "",
        published_at: str = "",
    ) -> PublishReceipt:
        if self._closed:
            raise RuntimeError("message bus is closed")
        if published_at and not published_at.strip():
            raise ValueError("published_at must not be blank")
        message = Message(
            topic=topic,
            payload=payload,
            message_id=message_id or uuid.uuid4().hex,
            published_at=published_at or utc_now(),
        )
        try:
            return self._adapter(topic).publish(message)
        except Exception as exc:
            self._record("publish_failed", topic, error=str(exc))
            raise

    def subscribe(self, topic: str, *, consumer_name: str = "") -> Subscription:
        if self._closed:
            raise RuntimeError("message bus is closed")
        decision = self._router.decision(topic)
        subscription = self._adapter(topic).subscribe(
            decision.policy, consumer_name=consumer_name, inbox=self._inbox
        )
        with self._lock:
            self._subscriptions.append(subscription)
        self._record(
            "subscription_opened",
            topic,
            backend=decision.selected.value,
            consumer=consumer_name,
            inbox=self._inbox is not None,
        )
        return subscription

    def can_publish(self, topic: str) -> bool:
        return self._adapter(topic).can_publish()

    def protocol_for(self, topic: str) -> str:
        """返回该 topic 当前传输协议（适配器未声明时按旧 JSON）。"""
        adapter = self._adapter(topic)
        resolver = getattr(adapter, "protocol_for", None)
        if callable(resolver):
            return str(resolver(topic))
        return "json"

    def set_protocol_override(self, topic: str, protocol: str | None) -> str:
        """运行时灰度/回滚：切换 topic 传输协议（None 恢复默认）。"""
        adapter = self._adapter(topic)
        setter = getattr(adapter, "set_protocol_override", None)
        if not callable(setter):
            raise MessagingError(
                f"{topic}: adapter {adapter.backend} does not support protocol overrides"
            )
        setter(topic, protocol)
        return self.protocol_for(topic)

    def explain(self, topic: str) -> dict[str, Any]:
        return self._router.explain(topic)

    def validate_override(self, topic: str, backend: str) -> dict[str, Any]:
        return self._router.validate_override(topic, backend).to_dict()

    def stage_override(self, topic: str, backend: str) -> dict[str, Any]:
        result = self._router.stage_override(topic, backend)
        self._record(
            "override_staged",
            topic,
            requested=result["pending_backend"],
            restart_required=result["restart_required"],
        )
        return result

    def health(self) -> dict[str, Any]:
        backends: dict[str, Any] = {}
        for name in sorted(
            {item["selected_backend"] for item in self._router.channels()}
        ):
            try:
                backends[name] = self._adapters[name].health()
            except Exception as exc:
                backends[name] = {
                    "backend": name,
                    "ok": False,
                    "error": str(exc),
                }
        return {
            "ok": bool(backends) and all(item["ok"] for item in backends.values()),
            "backends": backends,
        }

    def snapshot(self) -> dict[str, Any]:
        health = self.health()
        channels = []
        for channel in self._router.channels():
            backend = channel["selected_backend"]
            channels.append(
                channel
                | {
                    "healthy": health["backends"].get(backend, {}).get("ok", False),
                    "capabilities": asdict(self._adapters[backend].capabilities),
                    "metrics": self._adapters[backend].status(),
                }
            )
        with self._lock:
            audit = list(self._audit)
        return {
            "contract_version": 1,
            "delivery_semantics": "at_least_once_for_reliable",
            "healthy": health["ok"],
            "health": health,
            "channels": channels,
            "audit": audit,
            "audit_dropped": self._audit_dropped,
        }

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            subscriptions = list(self._subscriptions)
            self._subscriptions.clear()
        for subscription in subscriptions:
            subscription.close()
        for adapter in self._adapters.values():
            adapter.close()
        if self._inbox is not None:
            self._inbox.close()
            self._inbox = None
        self._record("bus_closed")
