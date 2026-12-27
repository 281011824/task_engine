"""统一消息门面、路由语义和可靠 ACK 的契约测试。"""

from __future__ import annotations

import json
import socket
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from task_engine.network.messaging import (
    AcknowledgementError,
    CapabilityError,
    ChannelPolicy,
    Guarantee,
    Message,
    MessageBus,
    PermanentMessageError,
    Scope,
)
from task_engine.network.messaging.adapters.nng import LocalAdapter, NngAdapter
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.policy import (
    NNG_CAPABILITIES,
    REDIS_CAPABILITIES,
)


class StubAdapter:
    def __init__(self, backend: str, capabilities: Any) -> None:
        self.backend = backend
        self.capabilities = capabilities
        self.messages: list[Message] = []

    def publish(self, message: Message):
        self.messages.append(message)
        return message

    def subscribe(self, policy: ChannelPolicy, *, consumer_name: str = ""):
        raise NotImplementedError

    def can_publish(self) -> bool:
        return True

    def health(self) -> dict[str, Any]:
        return {"backend": self.backend, "ok": True}

    def status(self) -> dict[str, Any]:
        return {"backend": self.backend}

    def close(self) -> None:
        pass


def _bus(overrides: dict[str, str] | None = None) -> MessageBus:
    return MessageBus(
        [
            ChannelPolicy("market.tick", Guarantee.REALTIME),
            ChannelPolicy("trade.signal", Guarantee.RELIABLE),
        ],
        {
            "nng": StubAdapter("nng", NNG_CAPABILITIES),
            "redis": StubAdapter("redis", REDIS_CAPABILITIES),
        },
        overrides=overrides,
    )


def test_auto_routing_is_declarative_not_topic_guessing() -> None:
    bus = _bus()
    assert bus.explain("market.tick")["selected_backend"] == "nng"
    assert bus.explain("trade.signal")["selected_backend"] == "redis"
    assert "REALTIME" not in bus.explain("market.tick")["reason"]
    assert bus.explain("market.tick")["reason"] == "AUTO: realtime -> nng"


def test_manual_redis_is_valid_but_reliable_nng_fails_at_startup() -> None:
    bus = _bus({"market.tick": "redis"})
    assert bus.explain("market.tick")["selected_backend"] == "redis"
    with pytest.raises(CapabilityError, match="RELIABLE"):
        _bus({"trade.signal": "nng"})


def test_override_is_staged_without_changing_live_subscription_generation() -> None:
    bus = _bus()
    staged = bus.stage_override("trade.signal", "auto")
    assert staged["restart_required"] is False
    staged = bus.stage_override("market.tick", "redis")
    assert staged["restart_required"] is True
    assert bus.explain("market.tick")["selected_backend"] == "nng"
    assert bus.explain("market.tick")["pending_selected_backend"] == "redis"


def test_message_envelope_preserves_idempotency_key() -> None:
    message = Message("demo", {"value": 1}, message_id="business-7")
    restored = Message.from_envelope("demo", message.to_envelope(), delivery_count=3)
    assert restored.message_id == "business-7"
    assert restored.delivery_count == 3
    assert restored.payload == {"value": 1}


def test_local_compatibility_adapter_uses_same_public_contract() -> None:
    bus = MessageBus(
        [ChannelPolicy("demo.input", scope=Scope.IN_PROCESS)],
        {"local": LocalAdapter()},
        overrides={"demo.input": "local"},
    )
    subscription = bus.subscribe("demo.input")
    try:
        bus.publish("demo.input", {"value": 9}, message_id="event-9")
        received: list[Message] = []
        deadline = time.monotonic() + 2
        while not received and time.monotonic() < deadline:
            subscription.run_once(received.append, timeout=0.05)
        assert received[0].message_id == "event-9"
        assert received[0].payload == {"value": 9}
    finally:
        bus.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_realtime_subscription_keeps_bounded_batch_overflow() -> None:
    bus = MessageBus(
        [ChannelPolicy("demo.batch", scope=Scope.IN_PROCESS)],
        {"local": LocalAdapter()},
        overrides={"demo.batch": "local"},
    )
    subscription = bus.subscribe("demo.batch")
    try:
        for index in range(3):
            bus.publish("demo.batch", {"seq": index})
        received: list[int] = []
        assert (
            subscription.run_once(
                lambda message: received.append(message.payload["seq"]),
                max_messages=2,
            )
            == 2
        )
        assert (
            subscription.run_once(
                lambda message: received.append(message.payload["seq"]),
                max_messages=2,
            )
            == 1
        )
        assert received == [0, 1, 2]
    finally:
        bus.close()


def test_nng_adapter_roundtrip_uses_versioned_envelope() -> None:
    address = f"tcp://127.0.0.1:{_free_port()}"
    adapter = NngAdapter(pub_address=address, sub_address=address)
    bus = MessageBus([ChannelPolicy("market.tick")], {"nng": adapter})
    subscription = bus.subscribe("market.tick")
    received: list[Message] = []
    try:
        deadline = time.monotonic() + 8
        while not received and time.monotonic() < deadline:
            bus.publish("market.tick", {"seq": 3}, message_id="tick-3")
            subscription.run_once(received.append, timeout=0.1)
        assert received and received[0].message_id == "tick-3"
        assert received[0].payload == {"seq": 3}
    finally:
        bus.close()


def _redis_adapter() -> tuple[RedisStreamAdapter, MagicMock]:
    client = MagicMock()
    client.ping.return_value = True
    client.xautoclaim.return_value = ("0-0", [])
    client.xpending_range.return_value = [{"times_delivered": 1}]
    client.xack.return_value = 1
    adapter = RedisStreamAdapter(client=client, claim_interval=1000)
    return adapter, client


def _redis_message(payload: dict[str, Any] | None = None) -> tuple[str, dict[str, str]]:
    message = Message("trade.signal", payload or {"signal": "buy"}, message_id="sig-1")
    return "1-0", {"envelope": json.dumps(message.to_envelope())}


def test_redis_handler_success_precedes_ack_and_keeps_message_id() -> None:
    adapter, client = _redis_adapter()
    bus = MessageBus(
        [ChannelPolicy("trade.signal", Guarantee.RELIABLE)], {"redis": adapter}
    )
    subscription = bus.subscribe("trade.signal", consumer_name="worker-a")
    client.xreadgroup.return_value = [("stream", [_redis_message()])]
    client.xpending_range.return_value = [{"times_delivered": 2}]
    received: list[Message] = []

    assert subscription.run_once(received.append) == 1
    assert received[0].message_id == "sig-1"
    assert received[0].delivery_count == 2
    client.xack.assert_called_once_with(
        "task_engine:messages:trade.signal", "task-engine-messages", "1-0"
    )


def test_redis_transient_handler_failure_stays_pending() -> None:
    adapter, client = _redis_adapter()
    subscription = adapter.subscribe(
        ChannelPolicy("trade.signal", Guarantee.RELIABLE), consumer_name="worker-a"
    )
    client.xreadgroup.return_value = [("stream", [_redis_message()])]

    def fail(_message: Message) -> None:
        raise RuntimeError("downstream unavailable")

    with pytest.raises(RuntimeError, match="downstream unavailable"):
        subscription.run_once(fail)
    client.xack.assert_not_called()
    client.xadd.assert_not_called()
    assert subscription.status()["retries"] == 1
    assert subscription.status()["retry_after_seconds"] > 0
    client.xreadgroup.reset_mock()
    assert subscription.run_once(lambda _message: None, timeout=0) == 0
    client.xreadgroup.assert_not_called()


def test_redis_poison_message_dead_letters_before_ack() -> None:
    adapter, client = _redis_adapter()
    subscription = adapter.subscribe(
        ChannelPolicy("trade.signal", Guarantee.RELIABLE), consumer_name="worker-a"
    )
    client.xreadgroup.return_value = [("stream", [_redis_message()])]
    calls: list[str] = []
    client.xadd.side_effect = lambda *args, **kwargs: calls.append("dead")
    client.xack.side_effect = lambda *args, **kwargs: calls.append("ack") or 1

    def reject(_message: Message) -> None:
        raise PermanentMessageError("invalid business command")

    assert subscription.run_once(reject) == 0
    assert calls == ["dead", "ack"]


def test_redis_dead_letter_failure_never_acks() -> None:
    adapter, client = _redis_adapter()
    subscription = adapter.subscribe(
        ChannelPolicy("trade.signal", Guarantee.RELIABLE), consumer_name="worker-a"
    )
    client.xreadgroup.return_value = [("stream", [_redis_message()])]
    client.xadd.side_effect = ConnectionError("redis read-only")

    def reject(_message: Message) -> None:
        raise PermanentMessageError("bad command")

    with pytest.raises(ConnectionError, match="read-only"):
        subscription.run_once(reject)
    client.xack.assert_not_called()


def test_redis_ack_failure_is_visible() -> None:
    adapter, client = _redis_adapter()
    subscription = adapter.subscribe(
        ChannelPolicy("trade.signal", Guarantee.RELIABLE), consumer_name="worker-a"
    )
    client.xreadgroup.return_value = [("stream", [_redis_message()])]
    client.xack.side_effect = ConnectionError("ack failed")
    with pytest.raises(AcknowledgementError, match="XACK"):
        subscription.run_once(lambda _message: None)


def test_redis_publish_failure_does_not_fallback() -> None:
    adapter, client = _redis_adapter()
    bus = MessageBus(
        [ChannelPolicy("trade.signal", Guarantee.RELIABLE)], {"redis": adapter}
    )
    client.xadd.side_effect = ConnectionError("redis down")
    with pytest.raises(ConnectionError, match="redis down"):
        bus.publish("trade.signal", {"signal": "sell"})
    assert client.xadd.call_count == 1
    assert adapter.status()["publish_errors"] == 1


def test_redis_health_failure_is_visible() -> None:
    adapter, client = _redis_adapter()
    client.ping.side_effect = ConnectionError("unavailable")
    assert adapter.health()["ok"] is False


def _legacy_redis_consumer(client: MagicMock):
    from task_engine.tasks.redis_consumer import RedisConsumerTask

    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url", return_value=client
    ):
        return RedisConsumerTask(redis_url="redis://localhost:6379/0")


def _legacy_run_request() -> list[tuple[str, list[tuple[str, dict[str, str]]]]]:
    payload = {
        "class": "task_engine.tasks.counter_task.CounterTask",
        "kwargs": {},
        "request_id": "req-1",
    }
    return [("task_engine:run_requests", [("1-0", {"json": json.dumps(payload)})])]


def test_legacy_result_write_failure_is_not_dead_lettered_or_acked() -> None:
    client = MagicMock()
    client.xreadgroup.return_value = _legacy_run_request()
    client.xadd.side_effect = ConnectionError("result stream unavailable")
    consumer = _legacy_redis_consumer(client)
    with patch("task_engine.network.transport.dispatch") as dispatch:
        from task_engine.network.transport import RunResult

        dispatch.return_value = RunResult("req-1", "done", {"ok": True})
        with pytest.raises(RuntimeError, match="result XADD failed"):
            consumer.run_once()
    dispatch.assert_called_once()
    client.xack.assert_not_called()
    assert client.xadd.call_count == 1


def test_legacy_ack_failure_is_not_silently_retried_as_dead_letter() -> None:
    client = MagicMock()
    client.xreadgroup.return_value = _legacy_run_request()
    client.xack.side_effect = ConnectionError("ack unavailable")
    consumer = _legacy_redis_consumer(client)
    with patch("task_engine.network.transport.dispatch") as dispatch:
        from task_engine.network.transport import RunResult

        dispatch.return_value = RunResult("req-1", "done", {"ok": True})
        with pytest.raises(RuntimeError, match="XACK failed"):
            consumer.run_once()
    dispatch.assert_called_once()
    client.xack.assert_called_once()
    assert client.xadd.call_count == 1
