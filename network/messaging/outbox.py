"""生产者 outbox 示例/适配器（M-06/M-08 评估落地）。

语义与边界：
- 先通过 ``DeliveryJournal.record_intent`` 持久化业务意图，再调用
  ``MessageBus.publish``；发布成功后 ``mark_sent``，失败则记录错误并退避重试；
- Redis Stream 提供至少一次投递，崩溃/重试可能重复，消费方必须以
  ``message_id`` 做幂等；跨重试/多实例顺序不保证（见 ``delivery_sla``）；
- 本模块只提供显式 ``flush`` 的生产者 outbox 示例，不在后台偷偷自动补发；
  业务是否自动补发/补偿由业务显式决策（见交易域 ``OrderExecutor``）。
"""

from __future__ import annotations

from typing import Any

from task_engine.core.delivery.journal import DeliveryJournal
from task_engine.network.messaging.bus import MessageBus
from task_engine.network.messaging.errors import MessagingError


class OutboxPublisher:
    """把 ``DeliveryJournal`` outbox 与 ``MessageBus`` 组合成显式生产者 outbox。"""

    def __init__(
        self,
        journal: DeliveryJournal,
        bus: MessageBus,
        *,
        max_batch: int = 50,
    ) -> None:
        if (
            isinstance(max_batch, bool)
            or not isinstance(max_batch, int)
            or not 1 <= max_batch <= 500
        ):
            raise ValueError(f"max_batch must be an int in [1, 500], got {max_batch!r}")
        self._journal = journal
        self._bus = bus
        self._max_batch = max_batch

    def enqueue(
        self,
        topic: str,
        payload: dict[str, Any],
        *,
        message_id: str,
    ) -> bool:
        """登记待发布意图；重复 message_id 不覆盖正文并返回 False。"""
        return self._journal.record_intent(message_id, topic, payload)

    def flush(
        self, *, limit: int | None = None, now: float | None = None
    ) -> dict[str, Any]:
        """尝试发布一批到期 pending 意图，逐条记录成功/失败，绝不静默吞错。"""
        if limit is None:
            batch = self._max_batch
        else:
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or not 1 <= limit <= self._max_batch
            ):
                raise ValueError(
                    f"limit must be an int in [1, {self._max_batch}], got {limit!r}"
                )
            batch = limit
        pending = self._journal.pending_intents(batch, now=now)
        sent = 0
        failed = 0
        errors: list[dict[str, str]] = []
        for item in pending:
            message_id = str(item["message_id"])
            topic = str(item["topic"])
            try:
                self._bus.publish(
                    topic,
                    item["payload"],
                    message_id=message_id,
                )
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                self._journal.mark_failed(message_id, error, retryable=True, now=now)
                failed += 1
                errors.append(
                    {"message_id": message_id, "topic": topic, "error": error}
                )
                continue
            if not self._journal.mark_sent(message_id, now=now):
                error = "outbox intent missing or already sent after publish"
                failed += 1
                errors.append(
                    {"message_id": message_id, "topic": topic, "error": error}
                )
                raise MessagingError(f"{message_id}: {error}")
            sent += 1
        return {
            "attempted": len(pending),
            "sent": sent,
            "failed": failed,
            "errors": errors,
            "outbox_counts": self._journal.outbox_counts(),
        }

    def retry_failed(
        self, *, limit: int | None = None, now: float | None = None
    ) -> dict[str, Any]:
        """显式尝试补发 pending；dead/failed 需业务先 reset，不会在这里自动复活。"""
        return self.flush(limit=limit, now=now)


__all__ = ["OutboxPublisher"]
