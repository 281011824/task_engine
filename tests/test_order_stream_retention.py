"""BATCH-31 / M-P1-04 订单流安全保留、归档与容量监控回归（真实 Redis）。

覆盖：
- 无消费组拒绝裁剪；只有所有消费组确认（无更早 PENDING）才允许删除；
- 归档成功后才删除原消息，归档失败/异常不误删；
- 长度、最老消息年龄、PENDING、内存水位、驱逐策略告警与 Prometheus 指标；
- 交易运行时定时采样、state 暴露与维护入口。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any

import pytest
from task_engine.business.trading.order_stream import (
    OrderStreamError,
    OrderStreamPolicy,
    OrderStreamRetention,
    render_order_stream_metrics,
)
from task_engine.business.trading.runtime import TradingRuntime

REDIS_URL = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL,
    reason="需要 TASK_ENGINE_TEST_REDIS_URL 才能验证真实 Redis 订单流归档裁剪",
)


def _client():
    import redis

    return redis.Redis.from_url(str(REDIS_URL), decode_responses=True)


def _stream_name() -> str:
    return f"task_engine:test:orders:{uuid.uuid4().hex}"


def _read_group(
    client: Any, stream: str, group: str, consumer: str, count: int
) -> list[tuple[str, dict[str, str]]]:
    rows = client.xreadgroup(group, consumer, {stream: ">"}, count=count) or []
    if not rows:
        return []
    return [(str(entry[0]), dict(entry[1])) for entry in rows[0][1]]


def _archive_original_ids(client: Any, archive: str) -> list[str]:
    return [
        str(fields.get("original_id")) for _entry_id, fields in client.xrange(archive)
    ]


class _OverrideClient:
    """按需覆盖 xadd/config_get 的代理；其余命令透传真实 Redis 客户端。"""

    def __init__(
        self,
        inner: Any,
        *,
        fail_archive: str | None = None,
        maxmemory_policy: str | None = None,
        config_error: Exception | None = None,
    ) -> None:
        self._inner = inner
        self._fail_archive = fail_archive
        self._maxmemory_policy = maxmemory_policy
        self._config_error = config_error

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    def xadd(self, name: str, fields: dict[str, Any], **kwargs: Any) -> Any:
        if self._fail_archive is not None and name == self._fail_archive:
            raise RuntimeError("simulated archive outage")
        return self._inner.xadd(name, fields, **kwargs)

    def config_get(self, pattern: str) -> dict[str, str]:
        if self._config_error is not None:
            raise self._config_error
        if self._maxmemory_policy is not None:
            return {"maxmemory-policy": self._maxmemory_policy}
        return dict(self._inner.config_get(pattern))


def _cleanup(client: Any, *keys: str) -> None:
    for key in keys:
        client.delete(key)


def test_prune_refuses_without_consumer_group() -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    try:
        for seq in range(2):
            client.xadd(stream, {"payload": json.dumps({"seq": seq})})
        retention = OrderStreamRetention(
            OrderStreamPolicy(stream=stream, probe_timeout_seconds=2.0),
            client=client,
        )
        result = retention.prune()
        assert result["skipped_reason"] == "no consumer groups"
        assert result["pruned"] == 0
        assert result["archived"] == 0
        assert client.xlen(stream) == 2
        assert client.xlen(archive) == 0

        snapshot = retention.inspect()
        assert snapshot["available"] is True
        assert snapshot["exists"] is True
        assert snapshot["length"] == 2
        assert snapshot["archive_length"] == 0
        assert snapshot["groups"] == []
        assert snapshot["safe_trim_boundary"] is None
        assert snapshot["total_pending"] == 0
        assert snapshot["oldest_id"] is not None
        assert snapshot["memory_bytes"] is not None
        assert snapshot["memory_bytes"] > 0
    finally:
        _cleanup(client, stream, archive)
        client.close()


def test_prune_waits_for_all_groups_ack_and_archives_before_delete() -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    try:
        ids = [
            str(client.xadd(stream, {"payload": json.dumps({"seq": seq})}))
            for seq in range(4)
        ]
        client.xgroup_create(stream, "broker", id="0-0")
        client.xgroup_create(stream, "shadow", id="0-0")

        broker_first = _read_group(client, stream, "broker", "c1", 2)
        assert [entry[0] for entry in broker_first] == ids[:2]
        shadow_rows = _read_group(client, stream, "shadow", "c2", 4)
        client.xack(stream, "shadow", *[entry[0] for entry in shadow_rows])

        retention = OrderStreamRetention(
            OrderStreamPolicy(stream=stream, probe_timeout_seconds=2.0),
            client=client,
        )
        # shadow 全部确认，但 broker 仍有 id0/id1 两个 PENDING：边界为 id0，不允许删任何消息
        blocked = retention.prune()
        assert blocked["boundary"] == ids[0]
        assert blocked["skipped_reason"] == "no entries older than safe boundary"
        assert blocked["pruned"] == 0
        assert client.xlen(stream) == 4

        # broker 确认 id0 后，边界推进到 id1：只允许归档并删除 id0
        client.xack(stream, "broker", ids[0])
        dry = retention.prune(dry_run=True)
        assert dry["dry_run"] is True
        assert dry["boundary"] == ids[1]
        assert dry["candidate_entries"] == 1
        assert dry["would_prune"] == 1
        assert client.xlen(stream) == 4
        assert client.xlen(archive) == 0

        first = retention.prune()
        assert first["boundary"] == ids[1]
        assert first["archived"] == 1
        assert first["pruned"] == 1
        assert first["remaining_length"] == 3
        assert first["archive_length_after"] == 1
        assert [str(row[0]) for row in client.xrange(stream)] == ids[1:]
        assert _archive_original_ids(client, archive) == [ids[0]]
        archived_fields = dict(client.xrange(archive)[0][1])
        assert json.loads(archived_fields["payload"]) == {"seq": 0}

        # broker 继续读 id2/id3 并只确认 id1：PENDING 最早 id2 阻止删除 id2/id3
        broker_next = _read_group(client, stream, "broker", "c1", 2)
        assert [entry[0] for entry in broker_next] == ids[2:]
        client.xack(stream, "broker", ids[1])
        second = retention.prune()
        assert second["boundary"] == ids[2]
        assert second["pruned"] == 1
        assert second["archived"] == 1
        assert [str(row[0]) for row in client.xrange(stream)] == ids[2:]

        # broker 确认 id2/id3：边界为 id3，最多删到 id2，最后一个已投递条目保守保留
        client.xack(stream, "broker", ids[2], ids[3])
        third = retention.prune()
        assert third["boundary"] == ids[3]
        assert third["pruned"] == 1
        assert [str(row[0]) for row in client.xrange(stream)] == [ids[3]]
        assert _archive_original_ids(client, archive) == ids[:3]
        assert client.xpending(stream, "broker")["pending"] == 0

        snapshot = retention.inspect()
        assert snapshot["length"] == 1
        assert snapshot["archive_length"] == 3
        assert snapshot["total_pending"] == 0
        assert snapshot["safe_trim_boundary"] == ids[3]
    finally:
        _cleanup(client, stream, archive)
        client.close()


def test_prune_fails_closed_when_archive_fails() -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    try:
        ids = [
            str(client.xadd(stream, {"payload": json.dumps({"seq": seq})}))
            for seq in range(3)
        ]
        client.xgroup_create(stream, "broker", id="0-0")
        rows = _read_group(client, stream, "broker", "c1", 3)
        client.xack(stream, "broker", *[entry[0] for entry in rows])

        broken = _OverrideClient(client, fail_archive=archive)
        retention = OrderStreamRetention(
            OrderStreamPolicy(stream=stream, probe_timeout_seconds=2.0),
            client=broken,
        )
        with pytest.raises(OrderStreamError, match="archive order stream failed"):
            retention.prune()
        assert [str(row[0]) for row in client.xrange(stream)] == ids
        assert client.xlen(archive) == 0
    finally:
        _cleanup(client, stream, archive)
        client.close()


def test_capacity_alerts_and_eviction_policy() -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    try:
        for seq in range(3):
            client.xadd(stream, {"payload": json.dumps({"seq": seq})})
        client.xgroup_create(stream, "broker", id="0-0")
        _read_group(client, stream, "broker", "c1", 2)

        policy = OrderStreamPolicy(
            stream=stream,
            warn_entries=2,
            critical_entries=3,
            warn_pending=1,
            critical_pending=2,
            warn_age_seconds=60.0,
            critical_age_seconds=120.0,
            warn_memory_bytes=1,
            critical_memory_bytes=2,
            probe_timeout_seconds=2.0,
        )
        retention = OrderStreamRetention(policy, client=client)
        snapshot = retention.inspect()
        assert snapshot["level"] == "critical"
        assert snapshot["length"] == 3
        assert snapshot["total_pending"] == 2
        assert snapshot["groups"][0]["name"] == "broker"
        assert snapshot["groups"][0]["pending"] == 2
        assert snapshot["groups"][0]["oldest_pending_id"] is not None
        codes = {item["code"] for item in snapshot["alerts"]}
        assert {
            "stream_entries_critical",
            "stream_pending_critical",
            "stream_memory_critical",
        } <= codes

        eviction_client = _OverrideClient(client, maxmemory_policy="allkeys-lru")
        eviction_snapshot = OrderStreamRetention(
            policy, client=eviction_client
        ).inspect()
        eviction_codes = {item["code"] for item in eviction_snapshot["alerts"]}
        assert "redis_eviction_policy" in eviction_codes
        assert eviction_snapshot["redis_maxmemory_policy"] == "allkeys-lru"

        unknown_client = _OverrideClient(
            client, config_error=RuntimeError("CONFIG disabled")
        )
        unknown_snapshot = OrderStreamRetention(policy, client=unknown_client).inspect()
        unknown_codes = {item["code"] for item in unknown_snapshot["alerts"]}
        assert "redis_policy_unknown" in unknown_codes
        assert unknown_snapshot["redis_maxmemory_policy"] is None

        metrics = render_order_stream_metrics(snapshot)
        assert 'task_trading_order_stream_up{stream="' in metrics
        assert "} 1" in metrics
        assert "task_trading_order_stream_length{" in metrics
        assert "task_trading_order_stream_pending{" in metrics
        assert "task_trading_order_stream_memory_bytes{" in metrics
        assert "task_trading_order_stream_oldest_age_seconds{" in metrics
        assert "task_trading_order_stream_archive_length{" in metrics
        assert (
            'task_trading_order_stream_alert{stream="'
            f'{stream}",code="stream_entries_critical",level="critical"}} 1'
        ) in metrics

        unavailable = dict(snapshot)
        unavailable["available"] = False
        down = render_order_stream_metrics(unavailable)
        assert "task_trading_order_stream_up{" in down
        assert "} 0" in down
        assert "task_trading_order_stream_length{" not in down
        assert render_order_stream_metrics(None) == ""
    finally:
        _cleanup(client, stream, archive)
        client.close()


def test_oldest_message_age_warning() -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    try:
        old_id = f"{int((time.time() - 7200) * 1000)}-0"
        client.xadd(stream, {"payload": "old"}, id=old_id)
        policy = OrderStreamPolicy(
            stream=stream,
            warn_age_seconds=3600.0,
            critical_age_seconds=21600.0,
            probe_timeout_seconds=2.0,
        )
        snapshot = OrderStreamRetention(policy, client=client).inspect()
        assert snapshot["oldest_id"] == old_id
        assert snapshot["oldest_age_seconds"] >= 7000
        assert snapshot["level"] == "warning"
        assert "stream_oldest_age_warning" in {
            item["code"] for item in snapshot["alerts"]
        }
    finally:
        _cleanup(client, stream, archive)
        client.close()


def test_runtime_exposes_order_stream_and_prunes(tmp_path) -> None:
    client = _client()
    stream = _stream_name()
    archive = f"{stream}:archive"
    runtime: TradingRuntime | None = None
    try:
        ids = [
            str(client.xadd(stream, {"payload": json.dumps({"seq": seq})}))
            for seq in range(2)
        ]
        client.xgroup_create(stream, "broker", id="0-0")
        rows = _read_group(client, stream, "broker", "c1", 2)
        client.xack(stream, "broker", *[entry[0] for entry in rows])

        runtime = TradingRuntime(
            rules_path=str(tmp_path / "state.json"),
            redis_url=str(REDIS_URL),
            tick_channel="test:ticks",
            snapshot_prefix="test:last:",
            order_stream=stream,
            order_stream_policy=OrderStreamPolicy(
                stream=stream,
                sample_interval_seconds=0.2,
                probe_timeout_seconds=2.0,
            ),
            dry_run=True,
            enable_feed=False,
        )
        runtime.start()
        snapshot = runtime.refresh_order_stream()
        assert snapshot["available"] is True
        assert snapshot["length"] == 2
        assert runtime.state()["order_stream"]["length"] == 2
        assert f'task_trading_order_stream_length{{stream="{stream}"}} 2' in (
            runtime.order_stream_metrics()
        )

        dry = runtime.prune_order_stream(dry_run=True)
        assert dry["candidate_entries"] == 1
        assert dry["would_prune"] == 1
        result = runtime.prune_order_stream()
        assert result["boundary"] == ids[1]
        assert result["pruned"] == 1
        assert result["archived"] == 1
        state = runtime.state()
        assert state["order_stream"]["length"] == 1
        assert state["order_stream"]["archive_length"] == 1
    finally:
        if runtime is not None:
            runtime.stop()
        _cleanup(client, stream, archive)
        client.close()
