"""M-06/M-08 回归：关键业务强制可靠链路、SLA 声明、生产者 outbox 示例。"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.delivery.journal import DeliveryJournal
from task_engine.network.messaging.config import (
    create_bus,
    persist_override,
    read_config,
)
from task_engine.network.messaging.errors import CapabilityError, MessagingError
from task_engine.network.messaging.outbox import OutboxPublisher
from task_engine.network.messaging.policy import (
    NNG_CAPABILITIES,
    REDIS_CAPABILITIES,
    Backend,
    ChannelPolicy,
    Guarantee,
    Scope,
    delivery_sla,
    is_critical_topic,
)
from task_engine.network.messaging.router import Router


def _raw(topic: str, guarantee: str, backend: str = "auto") -> dict[str, Any]:
    return {
        "channels": [
            {
                "topic": topic,
                "guarantee": guarantee,
                "scope": "cross_process",
                "backend": backend,
            }
        ]
    }


def _write_config(tmp_path: Path, raw: dict[str, Any]) -> Path:
    path = tmp_path / "messaging.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_critical_business_topics_force_reliable_redis() -> None:
    assert is_critical_topic("trading.orders")
    assert is_critical_topic("trade.signal")
    assert is_critical_topic("task_engine.run_requests")
    assert not is_critical_topic("market.ticks")

    with pytest.raises(CapabilityError, match="关键业务通道强制"):
        Router([ChannelPolicy("trading.orders", Guarantee.REALTIME)], {})
    with pytest.raises(CapabilityError, match="关键业务通道强制"):
        create_bus(_raw("trading.orders", "realtime"), adapters={})
    # 关键业务显式指定非 Redis 后端也不允许
    with pytest.raises(CapabilityError, match="RELIABLE"):
        create_bus(_raw("trading.orders", "reliable", "nng"), adapters={})
    # 正确声明可以通过配置校验并路由到 Redis
    router = Router(
        [ChannelPolicy("trading.orders", Guarantee.RELIABLE)],
        {"redis": REDIS_CAPABILITIES},
    )
    decision = router.decision("trading.orders")
    assert decision.selected == Backend.REDIS
    assert decision.policy.guarantee == Guarantee.RELIABLE


def test_config_rejects_lossy_critical_topic_and_persist_override(
    tmp_path: Path,
) -> None:
    path = _write_config(tmp_path, _raw("trading.orders", "realtime"))
    with pytest.raises(CapabilityError, match="关键业务通道强制"):
        read_config(path)

    good = _write_config(tmp_path, _raw("trade.signal", "reliable", "redis"))
    with pytest.raises(CapabilityError):
        persist_override(good, "trade.signal", "nng")


def test_delivery_sla_declares_lossy_and_reliable_semantics() -> None:
    reliable = delivery_sla(Guarantee.RELIABLE)
    assert reliable["allowed_loss"] is False
    assert reliable["delivery"] == "at_least_once"
    assert "consumer must dedupe" in reliable["duplicates"]
    assert "cross_retry" in reliable["ordering"]

    realtime = delivery_sla(Guarantee.REALTIME)
    assert realtime["allowed_loss"] is True
    assert realtime["delivery"] == "at_most_once_best_effort"
    assert "loss allowed" in realtime["loss_sla"]

    decision = Router(
        [ChannelPolicy("trade.signal", Guarantee.RELIABLE)],
        {"redis": REDIS_CAPABILITIES},
    ).decision("trade.signal")
    assert decision.to_dict()["selected_backend"] == "redis"
    assert decision.to_dict()["delivery_sla"]["allowed_loss"] is False


class _FakeReceipt:
    def __init__(self, ok: bool = True) -> None:
        self.ok = ok


class _FakeBus:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str | None]] = []
        self.fail_for: set[str] = set()

    def publish(
        self, topic: str, payload: dict[str, Any], *, message_id: str | None = None
    ) -> Any:
        self.calls.append((topic, payload, message_id))
        if message_id in self.fail_for:
            raise RuntimeError("broker unavailable")
        return _FakeReceipt()


def test_outbox_publisher_persists_then_flushes_and_fails_loud(
    tmp_path: Path,
) -> None:
    journal = DeliveryJournal(tmp_path / "delivery.db")
    bus = _FakeBus()
    publisher = OutboxPublisher(journal, bus, max_batch=2)  # type: ignore[arg-type]
    try:
        assert publisher.enqueue("trade.signal", {"id": 1}, message_id="m-1") is True
        assert publisher.enqueue("trade.signal", {"id": 1}, message_id="m-1") is False
        assert publisher.enqueue("trade.signal", {"id": 2}, message_id="m-2") is True
        assert publisher.enqueue("trade.signal", {"id": 3}, message_id="m-3") is True

        now = time.time() + 1.0
        bus.fail_for.add("m-2")
        result = publisher.flush(now=now)
        assert result["attempted"] == 2
        assert result["sent"] == 1
        assert result["failed"] == 1
        assert result["errors"][0]["message_id"] == "m-2"
        assert "broker unavailable" in result["errors"][0]["error"]

        # 失败意图保留并按退避时间到期后重试；成功后不再重复发送
        bus.fail_for.discard("m-2")
        result2 = publisher.flush(now=now + 3.0)
        assert result2["sent"] == 2
        assert result2["failed"] == 0
        assert [c[2] for c in bus.calls].count("m-1") == 1
        assert [c[2] for c in bus.calls].count("m-3") == 1
    finally:
        journal.close()


def test_messaging_config_rejects_unknown_backend_and_allows_lossy_channel(
    tmp_path: Path,
) -> None:
    path = _write_config(tmp_path, _raw("market.ticks", "realtime", "auto"))
    loaded = read_config(path)
    assert loaded["channels"][0]["topic"] == "market.ticks"
    with pytest.raises(ValueError):
        create_bus(_raw("market.ticks", "realtime", "bogus"), adapters={})
    router = Router(
        [ChannelPolicy("market.ticks", Guarantee.REALTIME)],
        {"nng": NNG_CAPABILITIES},
    )
    assert router.decision("market.ticks").policy.guarantee == Guarantee.REALTIME
    assert Scope.CROSS_PROCESS.value == "cross_process"
    assert Backend.AUTO.value == "auto"


@pytest.mark.parametrize(
    ("topic", "expected"),
    [
        ("trading.orders", True),
        ("trading.", True),
        ("trading", False),
        ("trade.signal", True),
        ("trader.signal", False),
        ("order.created", True),
        ("orders.cancelled", True),
        ("orderx.created", False),
        ("command.run", True),
        ("commands.stop", True),
        ("commandx.run", False),
        ("task_engine.run_requests", True),
        ("task_engine.run_requests.extra", False),
        ("market.ticks", False),
    ],
)
def test_is_critical_topic_prefix_boundaries(topic: str, expected: bool) -> None:
    assert is_critical_topic(topic) is expected


def test_critical_topic_missing_guarantee_and_override_edges(tmp_path: Path) -> None:
    missing = _write_config(
        tmp_path,
        {"channels": [{"topic": "order.created", "scope": "cross_process"}]},
    )
    with pytest.raises(CapabilityError, match="关键业务通道强制"):
        read_config(missing)

    explicit_nng = _write_config(tmp_path, _raw("order.created", "reliable", "nng"))
    with pytest.raises(CapabilityError, match="关键业务通道"):
        read_config(explicit_nng)
    with pytest.raises(CapabilityError, match="RELIABLE"):
        create_bus(_raw("order.created", "reliable", "nng"), adapters={})

    capabilities = {
        "redis": REDIS_CAPABILITIES,
        "nng": NNG_CAPABILITIES,
    }
    with pytest.raises(CapabilityError, match="RELIABLE"):
        Router(
            [ChannelPolicy("order.created", Guarantee.RELIABLE)],
            capabilities,
            overrides={"order.created": "nng"},
        )
    router = Router(
        [ChannelPolicy("order.created", Guarantee.RELIABLE)],
        capabilities,
    )
    with pytest.raises(CapabilityError, match="RELIABLE"):
        router.stage_override("order.created", "nng")

    good = _write_config(tmp_path, _raw("order.created", "reliable", "redis"))
    updated = persist_override(good, "order.created", "auto")
    assert updated["channels"][0]["backend"] == "auto"


def test_outbox_publisher_validates_batch_and_limit_boundaries(tmp_path: Path) -> None:
    journal = DeliveryJournal(tmp_path / "delivery.db")
    bus = _FakeBus()
    try:
        for bad in (0, -1, 501, True, "2"):
            with pytest.raises(ValueError, match="max_batch"):
                OutboxPublisher(journal, bus, max_batch=bad)  # type: ignore[arg-type]
        publisher = OutboxPublisher(journal, bus, max_batch=2)  # type: ignore[arg-type]
        for bad_limit in (0, -1, 3, True):
            with pytest.raises(ValueError, match="limit"):
                publisher.flush(limit=bad_limit)  # type: ignore[arg-type]
    finally:
        journal.close()


def test_outbox_dead_letters_after_max_attempts_and_requires_explicit_reset(
    tmp_path: Path,
) -> None:
    journal = DeliveryJournal(tmp_path / "delivery.db", max_attempts=1)
    bus = _FakeBus()
    publisher = OutboxPublisher(journal, bus)  # type: ignore[arg-type]
    try:
        assert publisher.enqueue("trade.signal", {"id": 9}, message_id="m-dead")
        bus.fail_for.add("m-dead")
        now = time.time() + 1.0
        result = publisher.flush(now=now)
        assert result["attempted"] == 1
        assert result["sent"] == 0
        assert result["failed"] == 1
        assert result["outbox_counts"]["dead"] == 1
        intent = journal.intent("m-dead")
        assert intent is not None
        assert intent["state"] == "dead"
        assert intent["attempts"] == 1
        assert "broker unavailable" in intent["last_error"]

        # dead 不会自动复活：显式 reset 前 flush 不应尝试发布
        again = publisher.flush(now=now + 60.0)
        assert again["attempted"] == 0
        assert journal.reset_for_retry("m-dead") is True
        bus.fail_for.clear()
        recovered = publisher.flush(now=now + 120.0)
        assert recovered["sent"] == 1
        assert recovered["failed"] == 0
        assert journal.outbox_counts()["sent"] == 1
    finally:
        journal.close()


class _RaceJournal:
    def pending_intents(
        self, limit: int = 50, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        return [
            {
                "message_id": "m-race",
                "topic": "trade.signal",
                "payload": {"id": 1},
                "attempts": 0,
            }
        ]

    def mark_sent(self, message_id: str, *, now: float | None = None) -> bool:
        return False

    def mark_failed(self, *args: Any, **kwargs: Any) -> str | None:
        raise AssertionError("publish succeeded; mark_failed must not be called")

    def outbox_counts(self) -> dict[str, int]:
        return {"pending": 0, "sent": 0, "dead": 0, "failed": 0}


def test_outbox_mark_sent_race_fails_loud() -> None:
    publisher = OutboxPublisher(_RaceJournal(), _FakeBus())  # type: ignore[arg-type]
    with pytest.raises(MessagingError, match="m-race"):
        publisher.flush()
