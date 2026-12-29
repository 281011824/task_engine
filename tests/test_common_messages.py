"""common 基础组件与 messages ProtoBuf 协议回归测试。"""

from __future__ import annotations

import multiprocessing
import threading
import time
from pathlib import Path

import pytest
from task_engine.common import (
    BoundedDaemonThreadPool,
    BoundedProcessPool,
    LockedQueue,
    ProcessPoolError,
    QueueClosed,
    QueueEmpty,
    QueueFull,
    SPSCQueue,
    create_queue,
    utc_ms_now,
    utc_now,
)
from task_engine.common.timeutils import utc_now as common_utc_now
from task_engine.core.events import utc_ms_now as legacy_utc_ms_now
from task_engine.core.security.redaction import redact as legacy_redact
from task_engine.core.thread_pool import (
    BoundedDaemonThreadPool as LegacyThreadPool,
)
from task_engine.messages import (
    CommandAction,
    MarketSnapshot,
    MessageCodecError,
    MessageEnvelope,
    MonitorLevel,
    MonitorStatus,
    OrderType,
    Side,
    TradingCommand,
    decode_envelope,
    decode_message,
    encode_envelope,
    encode_message,
    make_envelope,
    payload_kind,
    validate_envelope,
)


def _square(value: int) -> int:
    return value * value


def _boom(value: int) -> int:
    raise ValueError(f"boom:{value}")


def _slow(value: int) -> int:
    time.sleep(0.3)
    return value


def test_locked_queue_blocking_timeout_and_close() -> None:
    queue: LockedQueue[int] = LockedQueue(maxsize=1)
    queue.put_nowait(1)
    assert queue.full() is True
    with pytest.raises(QueueFull):
        queue.put_nowait(2)
    with pytest.raises(QueueFull):
        queue.put(2, timeout=0.01)
    assert queue.get_nowait() == 1
    with pytest.raises(QueueEmpty):
        queue.get_nowait()
    with pytest.raises(QueueEmpty):
        queue.get(timeout=0.01)

    blocker_error: list[BaseException] = []
    started = threading.Event()

    def waiter() -> None:
        started.set()
        try:
            queue.get(timeout=5.0)
        except BaseException as exc:
            blocker_error.append(exc)

    thread = threading.Thread(target=waiter, daemon=True)
    thread.start()
    assert started.wait(1.0)
    time.sleep(0.02)
    queue.close()
    thread.join(1.0)
    assert not thread.is_alive()
    assert len(blocker_error) == 1
    assert isinstance(blocker_error[0], QueueClosed)
    with pytest.raises(QueueClosed):
        queue.put_nowait(3)
    assert queue.stats()["puts"] == 1
    assert queue.stats()["gets"] == 1
    with pytest.raises(ValueError):
        LockedQueue(-1)
    with pytest.raises(ValueError):
        queue.get(timeout=-1.0)


def test_spsc_queue_and_backend_factory() -> None:
    queue: SPSCQueue[int] = SPSCQueue(maxsize=2)
    assert queue.try_push(1) is True
    assert queue.try_push(2) is True
    assert queue.try_push(3) is False
    assert queue.try_pop() == 1
    assert queue.try_pop() == 2
    with pytest.raises(QueueEmpty):
        queue.try_pop()
    queue.close()
    with pytest.raises(QueueClosed):
        queue.try_push(4)
    with pytest.raises(QueueClosed):
        queue.try_pop()

    assert create_queue("locked", maxsize=1).maxsize == 1
    assert isinstance(create_queue("spsc", maxsize=1), SPSCQueue)
    with pytest.raises(ValueError):
        create_queue("no-such-backend")


def test_process_pool_lifecycle_map_and_failure() -> None:
    context = multiprocessing.get_context("fork")
    pool: BoundedProcessPool[int] = BoundedProcessPool(2, mp_context=context)
    with pytest.raises(ProcessPoolError):
        pool.submit(_square, 2)
    pool.start()
    pool.start()
    try:
        futures = [pool.submit(_square, index) for index in range(4)]
        assert [future.result(timeout=5.0) for future in futures] == [0, 1, 4, 9]
        assert pool.map(_square, [2, 3]) == [4, 9]
        with pytest.raises(ValueError, match="boom:7"):
            pool.submit(_boom, 7).result(timeout=5.0)
        assert pool.stats()["submitted"] == 7
        assert pool.stats()["completed"] == 6
        assert pool.stats()["failed"] == 1
        assert "ValueError: boom:7" in str(pool.stats()["last_error"])
    finally:
        pool.shutdown(wait=True)
        pool.shutdown(wait=True)
    assert pool.closed is True
    with pytest.raises(ProcessPoolError):
        pool.submit(_square, 1)
    with pytest.raises(ProcessPoolError):
        pool.start()
    with pytest.raises(ValueError):
        BoundedProcessPool(0)
    with pytest.raises(TypeError):
        BoundedProcessPool(True)


def test_process_pool_map_collect_collects_errors_and_timeout() -> None:
    context = multiprocessing.get_context("fork")
    pool: BoundedProcessPool[int] = BoundedProcessPool(2, mp_context=context)
    with pool:
        outcome = pool.map_collect(_square, [2, 3])
        assert outcome.complete is True
        assert outcome.results == [4, 9]
        assert outcome.errors == []

        with pytest.raises(ValueError):
            pool.map_collect(_square, [1], timeout=0)

    pool2: BoundedProcessPool[int] = BoundedProcessPool(1, mp_context=context)
    pool2.start()
    try:
        broken = pool2.map_collect(_boom, [1, 2])
        assert broken.complete is True
        assert broken.results == [None, None]
        assert [error.error_type for error in broken.errors] == [
            "ValueError",
            "ValueError",
        ]
        assert broken.errors[0].index == 0
        assert broken.errors[0].item == 1
    finally:
        pool2.shutdown(wait=True)

    pool3: BoundedProcessPool[int] = BoundedProcessPool(1, mp_context=context)
    pool3.start()
    try:
        timed_out = pool3.map_collect(_slow, [1, 2], timeout=0.05)
        assert timed_out.complete is False
        assert any(error.error_type == "TimeoutError" for error in timed_out.errors)
    finally:
        pool3.shutdown(wait=True, cancel_futures=True)


def test_common_exports_and_compatibility_shims() -> None:
    assert BoundedDaemonThreadPool is LegacyThreadPool
    assert utc_now is common_utc_now
    assert utc_ms_now is legacy_utc_ms_now
    assert legacy_redact({"api_key": "secret", "ok": "value"}) == {
        "api_key": "***",
        "ok": "value",
    }
    sample = utc_now()
    assert sample.endswith("Z")
    assert "T" in sample
    assert "." in sample


def test_protobuf_market_trading_monitor_envelope_roundtrip() -> None:
    market = MarketSnapshot(
        message_id="m-1",
        symbol="000001.SZ",
        price=10.5,
        ts_engine=utc_ms_now(),
        ts_exchange="2026-12-29T10:00:00Z",
        source="snapshot",
    )
    market.bid = 10.49
    market.ask = 10.51
    command = TradingCommand(
        message_id="m-2",
        command_id="cmd-1",
        intent_id="intent-1",
        rule_id="rule-1",
        client_order_id="client-1",
        account="acct",
        symbol="000001.SZ",
        side=Side.SIDE_BUY,
        qty=100.0,
        order_type=OrderType.ORDER_TYPE_LIMIT,
        trigger_price=10.5,
        reason="test",
        ts_engine=utc_ms_now(),
        dry_run=True,
        action=CommandAction.COMMAND_ACTION_PLACE,
    )
    command.limit_price = 10.5
    monitor = MonitorStatus(
        message_id="m-3",
        instance_id="inst-1",
        service_name="job-runner",
        status="running",
        healthy=True,
        ts_engine=utc_ms_now(),
        cpu_percent=12.5,
        memory_bytes=1024,
        queue_depth=2,
        error_count=0,
        level=MonitorLevel.MONITOR_LEVEL_OK,
    )
    monitor.labels["env"] = "test"

    for payload, topic in (
        (market, "market.snapshot"),
        (command, "trading.command"),
        (monitor, "monitor.status"),
    ):
        envelope = make_envelope(
            payload=payload,
            topic=topic,
            message_id=payload.message_id,
            published_at=utc_ms_now(),
        )
        validate_envelope(envelope)
        assert payload_kind(envelope) is not None
        encoded = encode_envelope(envelope)
        assert encode_envelope(envelope) == encoded
        decoded = decode_envelope(encoded)
        assert decoded == envelope
        assert type(decoded) is MessageEnvelope

    assert decode_message(encode_message(market), MarketSnapshot) == market


def test_protobuf_codec_fail_loud() -> None:
    with pytest.raises(MessageCodecError):
        decode_message(b"\xff\xff", MarketSnapshot)
    with pytest.raises(TypeError):
        decode_message("not-bytes", MarketSnapshot)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        encode_message(object())  # type: ignore[arg-type]

    envelope = MessageEnvelope(
        protocol_version=1,
        message_id="m",
        topic="t",
        published_at=utc_now(),
    )
    with pytest.raises(MessageCodecError, match="missing payload"):
        validate_envelope(envelope)
    with pytest.raises(MessageCodecError, match="topic"):
        make_envelope(
            payload=MarketSnapshot(symbol="X", price=1.0),
            topic="",
            message_id="m",
            published_at=utc_now(),
        )
    with pytest.raises(MessageCodecError, match="protocol_version"):
        make_envelope(
            payload=MarketSnapshot(symbol="X", price=1.0),
            topic="t",
            message_id="m",
            published_at=utc_now(),
            protocol_version=2,
        )
    with pytest.raises(TypeError, match="unsupported payload"):
        make_envelope(
            payload=MessageEnvelope(),
            topic="t",
            message_id="m",
            published_at=utc_now(),
        )
    with pytest.raises(MessageCodecError, match="protocol_version"):
        validate_envelope(
            MessageEnvelope(
                protocol_version=9,
                message_id="m",
                topic="t",
                published_at=utc_now(),
            )
        )


def test_common_boundary_does_not_import_core_or_business() -> None:
    root = Path(__file__).resolve().parent.parent
    for path in sorted((root / "common").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        assert "task_engine.core" not in source
        assert "task_engine.business" not in source
        assert "task_engine.network" not in source
        assert "task_engine.messages" not in source
