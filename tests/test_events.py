"""通用事件总线测试：主题注册、重放、合并、缺口与订阅上限。"""
from __future__ import annotations

import pytest

from task_engine.core.events import EventBus


def _bus(topic: str = "test.topic", **kwargs) -> tuple[EventBus, str]:
    bus = EventBus()
    bus.register_topic(topic, **kwargs)
    return bus, topic


def test_publish_and_subscribe_new_only() -> None:
    bus, topic = _bus()
    bus.publish(topic, {"v": 1})
    sub = bus.subscribe(topic)
    assert sub is not None
    assert sub.poll(0).events == []

    bus.publish(topic, {"v": 2})
    batch = sub.poll(0.5)
    assert [event.payload["v"] for event in batch.events] == [2]
    assert batch.events[0].seq == 2
    assert batch.gaps == []


def test_history_replay_by_last_event_id() -> None:
    bus, topic = _bus(history=10)
    for value in range(3):
        bus.publish(topic, {"v": value})
    sub = bus.subscribe(topic, last_event_id=1)
    assert sub is not None
    assert [event.payload["v"] for event in sub.poll(0).events] == [1, 2]


def test_gap_is_explicit_when_history_overflowed() -> None:
    bus, topic = _bus(history=2)
    for value in range(4):
        bus.publish(topic, {"v": value})
    sub = bus.subscribe(topic, last_event_id=0)
    assert sub is not None
    batch = sub.poll(0)
    assert batch.gaps and batch.gaps[0].from_seq == 1 and batch.gaps[0].to_seq == 2
    assert [event.payload["v"] for event in batch.events] == [2, 3]


def test_conflated_subscription_keeps_latest_per_key() -> None:
    bus, topic = _bus()
    sub = bus.subscribe(topic, conflate_key="symbol")
    assert sub is not None
    bus.publish(topic, {"symbol": "A", "px": 1})
    bus.publish(topic, {"symbol": "A", "px": 2})
    bus.publish(topic, {"symbol": "B", "px": 9})

    batch = sub.poll(0.5)
    by_symbol = {event.payload["symbol"]: event for event in batch.events}
    assert by_symbol["A"].payload["px"] == 2
    assert by_symbol["B"].payload["px"] == 9
    assert batch.dropped["A"] == 1
    assert "B" not in batch.dropped


def test_all_and_conflated_subscribers_are_independent() -> None:
    bus, topic = _bus()
    all_sub = bus.subscribe(topic)
    conflated = bus.subscribe(topic, conflate_key="symbol")
    assert all_sub is not None and conflated is not None
    bus.publish(topic, {"symbol": "A", "px": 1})
    bus.publish(topic, {"symbol": "A", "px": 2})

    assert len(all_sub.poll(0.5).events) == 2
    assert len(conflated.poll(0).events) == 1


def test_latest_subscription_replays_buffered_latest() -> None:
    bus, topic = _bus()
    bus.publish(topic, {"symbol": "A", "px": 1})
    bus.publish(topic, {"symbol": "A", "px": 2})
    sub = bus.subscribe(topic, conflate_key="symbol", latest=True)
    assert sub is not None
    batch = sub.poll(0)
    assert len(batch.events) == 1 and batch.events[0].payload["px"] == 2


def test_subscriber_limit_and_close() -> None:
    bus, topic = _bus(max_subscribers=1)
    sub = bus.subscribe(topic)
    assert sub is not None
    assert bus.subscribe(topic) is None
    sub.close()
    assert bus.subscribe(topic) is not None


def test_topic_registration_errors() -> None:
    bus, topic = _bus()
    with pytest.raises(ValueError):
        bus.register_topic(topic)
    with pytest.raises(KeyError):
        bus.publish("missing.topic", {})
