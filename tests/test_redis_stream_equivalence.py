from __future__ import annotations

from typing import Any

from task_engine.core.redis_stream_support import (
    PendingEntry,
    dead_letter_stream,
    parse_pending_entry,
)


def test_pending_entry_parses_redis_py_dict_and_tuple_rows() -> None:
    redis_py_row = {
        "message_id": b"10-0",
        "consumer": "c1",
        "time_since_delivered": 60001,
        "times_delivered": 4,
    }
    assert parse_pending_entry(redis_py_row) == PendingEntry("10-0", 60001, 4)
    tuple_row: Any = (b"11-0", "c1", b"90000", "2")
    assert parse_pending_entry(tuple_row) == PendingEntry("11-0", 90000, 2)
    legacy_dict = {"messageId": "12-0", "time_since_delivered_ms": "45000"}
    assert parse_pending_entry(legacy_dict) == PendingEntry("12-0", 45000, 1)
    assert parse_pending_entry(object()) == PendingEntry(None, 0, 1)


def test_dead_letter_stream_naming_shared() -> None:
    assert dead_letter_stream("task_engine:run_requests") == (
        "task_engine:run_requests:dead"
    )
    assert dead_letter_stream("topic.a") == "topic.a:dead"


def test_consumer_xclaim_fallback_and_adapter_delivery_count_share_parsing(
    monkeypatch: Any,
) -> None:
    """两个实现对其各自 PENDING 行形态做一致的 idle/投递次数归一化。"""
    from task_engine.network.messaging.adapters.redis_stream import (
        RedisStreamSubscription,
    )
    from task_engine.tasks.redis_consumer import RedisConsumerTask

    entries = [{"message_id": "9-0", "time_since_delivered": 100000}]

    class FakeClient:
        def __init__(self) -> None:
            self.xclaim_args: tuple[Any, ...] | None = None

        def xpending_range(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
            return entries

        def xclaim(self, *args: Any) -> None:
            self.xclaim_args = args

    client = FakeClient()
    consumer = object.__new__(RedisConsumerTask)
    consumer._redis = client
    consumer._stream = "s"
    consumer._group = "g"
    consumer._consumer_name = "c"
    consumer._reclaim_mode = "xclaim"
    consumer.CLAIM_MIN_IDLE_MS = 60000
    consumer.CLAIM_SCAN_COUNT = 10
    consumer._claim_stale_with_xclaim()
    assert client.xclaim_args is not None
    assert client.xclaim_args[4] == ["9-0"]

    subscription = object.__new__(RedisStreamSubscription)
    subscription._client = client
    subscription._stream = "s"
    subscription._group = "g"
    entries = [{"message_id": "9-0", "times_delivered": 3}]
    assert subscription._delivery_count("9-0") == 3
