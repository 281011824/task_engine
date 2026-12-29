"""可靠消息保留边界与能力预检：未确认不可裁、能力缺失 fail-closed。

这批用例对应台账 M-P0-01 / M-P0-02；Mock 覆盖分支，真实 Redis 覆盖能力探测
与容量压力下的正文保留。
"""

from __future__ import annotations

import importlib.util
import json
import os
import uuid
from unittest.mock import MagicMock

import pytest
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.api import Message
from task_engine.network.messaging.errors import (
    BackpressureError,
    RouteUnavailable,
)
from task_engine.network.messaging.policy import ChannelPolicy, Guarantee

RELIABLE = ChannelPolicy("trade.signal", Guarantee.RELIABLE)


def _mock_adapter(
    *, maxlen: int = 100, version: str | None = None
) -> tuple[RedisStreamAdapter, MagicMock]:
    client = MagicMock()
    client.ping.return_value = True
    client.xautoclaim.return_value = ["0-0", [], []]
    client.xlen.return_value = 0
    client.xpending_range.return_value = []
    client.xinfo_groups.return_value = []
    if version is not None:
        client.info.return_value = {"redis_version": version}
    adapter = RedisStreamAdapter(client=client, maxlen=maxlen, claim_interval=1000)
    return adapter, client


def _message(seq: int = 1) -> Message:
    return Message("trade.signal", {"seq": seq}, message_id=f"m-{seq}")


# ------------------------------------------------------------------ 能力预检
def test_missing_xautoclaim_fails_closed_everywhere() -> None:
    client = MagicMock()
    client.ping.return_value = True
    client.xautoclaim.side_effect = Exception(
        "unknown command `XAUTOCLAIM`, with args beginning with: `probe`"
    )

    adapter = RedisStreamAdapter(client=client, claim_interval=1000)

    assert adapter.status()["capabilities"]["xautoclaim"] is False
    health = adapter.health()
    assert health["ok"] is False
    assert "XAUTOCLAIM" in health["error"]
    with pytest.raises(RouteUnavailable, match="XAUTOCLAIM"):
        adapter.subscribe(RELIABLE)


def test_xgroup_create_non_busygroup_error_is_not_swallowed() -> None:
    client = MagicMock()
    client.ping.return_value = True
    client.info.return_value = {"redis_version": "7.2.0"}
    client.xgroup_create.side_effect = RuntimeError(
        "NOPERM this user has no permissions"
    )
    client.xautoclaim.return_value = ["0-0", [], []]

    adapter = RedisStreamAdapter(client=client, claim_interval=1000)

    assert adapter.status()["capabilities"]["xautoclaim"] is False
    assert "NOPERM" in adapter.status()["capability_error"]
    client.xautoclaim.assert_not_called()


def test_capability_probe_success_reports_healthy() -> None:
    adapter, _ = _mock_adapter(version="7.2.0")

    assert adapter.status()["capabilities"] == {
        "xautoclaim": True,
        "trim_minid": True,
    }
    assert adapter.health()["ok"] is True


# ------------------------------------------------------------------ 发布保留
def test_publish_never_asks_redis_to_trim() -> None:
    adapter, client = _mock_adapter()

    adapter.publish(_message())

    args, kwargs = client.xadd.call_args
    assert args[0] == "task_engine:messages:trade.signal"
    assert set(args[1]) == {"envelope"}
    assert "maxlen" not in kwargs
    assert "approximate" not in kwargs
    assert adapter.status()["retention"] == "never_trim_unacked"


def test_capacity_pressure_raises_backpressure_without_xadd() -> None:
    adapter, client = _mock_adapter(maxlen=2, version="6.0.16")
    client.xlen.return_value = 2

    with pytest.raises(BackpressureError, match="容量水位"):
        adapter.publish(_message())

    client.xadd.assert_not_called()
    status = adapter.status()
    assert status["capacity"]["policy"] == "backpressure"
    assert status["capacity"]["backpressure_rejections"] == 1
    assert "MINID" in status["capacity"]["last_trim_error"]


def test_safe_reclaim_trims_only_below_oldest_pending() -> None:
    adapter, client = _mock_adapter(maxlen=2, version="7.2.0")
    client.xlen.side_effect = [2, 1]
    client.xpending_range.return_value = [
        {"message_id": "3-0", "consumer": "worker-a", "times_delivered": 1}
    ]

    adapter.publish(_message())

    client.xtrim.assert_called_once_with(
        "task_engine:messages:trade.signal", minid="3-0", approximate=False
    )
    client.xadd.assert_called_once()


def test_safe_reclaim_uses_last_delivered_when_nothing_pending() -> None:
    adapter, client = _mock_adapter(maxlen=2, version="7.2.0")
    client.xlen.side_effect = [2, 1]
    client.xpending_range.return_value = []
    client.xinfo_groups.return_value = [
        {"name": "task-engine-messages", "last-delivered-id": "7-0"}
    ]

    adapter.publish(_message())

    client.xtrim.assert_called_once_with(
        "task_engine:messages:trade.signal", minid="7-0", approximate=False
    )


def test_failed_reclaim_keeps_data_and_reports_backpressure() -> None:
    adapter, client = _mock_adapter(maxlen=2, version="7.2.0")
    client.xlen.return_value = 2
    client.xpending_range.return_value = [{"message_id": "3-0"}]
    client.xtrim.side_effect = ConnectionError("read-only replica")

    with pytest.raises(BackpressureError):
        adapter.publish(_message())

    client.xadd.assert_not_called()
    assert "安全回收失败" in adapter.status()["capacity"]["last_trim_error"]


# ------------------------------------------------------------------ 真实 Redis
def _real_client():
    if importlib.util.find_spec("redis") is None:
        pytest.skip("redis-py 未安装")
    import redis

    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    client = redis.Redis.from_url(
        url, decode_responses=True, socket_connect_timeout=1.0, socket_timeout=2.0
    )
    try:
        client.ping()
    except Exception as exc:
        pytest.skip(f"本地 Redis 不可用：{exc}")
    return client


def _major_minor(version: str) -> tuple[int, int]:
    parts = version.split(".")
    try:
        return int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        return (0, 0)


def test_real_redis_capability_matches_enforcement() -> None:
    client = _real_client()
    prefix = f"te:test:{uuid.uuid4().hex}:"
    try:
        adapter = RedisStreamAdapter(
            client=client, stream_prefix=prefix, maxlen=10, claim_interval=1000
        )
        status = adapter.status()
        version = _major_minor(status["server_version"])
        if version < (6, 2):
            assert status["capabilities"]["xautoclaim"] is False
            assert adapter.health()["ok"] is False
            with pytest.raises(RouteUnavailable, match="XAUTOCLAIM"):
                adapter.subscribe(RELIABLE)
        else:
            assert status["capabilities"]["xautoclaim"] is True
            assert adapter.health()["ok"] is True
            subscription = adapter.subscribe(RELIABLE)
            subscription.close()
    finally:
        client.close()


def test_real_redis_capacity_pressure_never_destroys_unacked_payloads() -> None:
    client = _real_client()
    prefix = f"te:test:{uuid.uuid4().hex}:"
    stream = f"{prefix}trade.signal"
    group = "capacity-group"
    try:
        adapter = RedisStreamAdapter(
            client=client, stream_prefix=prefix, maxlen=2, claim_interval=1000
        )
        adapter.publish(_message(1))
        adapter.publish(_message(2))

        # 模拟另一消费者已读取但未确认 → 两条都在 PENDING
        client.xgroup_create(stream, group, id="0", mkstream=True)
        client.xreadgroup(group, "worker-a", {stream: ">"}, count=10)
        assert client.xpending(stream, group)["pending"] == 2
        before = client.xrange(stream, "-", "+")
        assert len(before) == 2

        with pytest.raises(BackpressureError):
            adapter.publish(_message(3))

        after = client.xrange(stream, "-", "+")
        assert after == before, "容量压力下未确认正文不得被裁剪"
        assert client.xlen(stream) == 2
        assert adapter.status()["capacity"]["backpressure_rejections"] == 1
        assert adapter.status()["retention"] == "never_trim_unacked"
    finally:
        client.delete(stream)
        client.close()


def test_real_redis_reclaims_only_acked_entries_or_applies_backpressure() -> None:
    client = _real_client()
    prefix = f"te:test:{uuid.uuid4().hex}:"
    stream = f"{prefix}trade.signal"
    group = "acked-group"
    try:
        adapter = RedisStreamAdapter(
            client=client, stream_prefix=prefix, maxlen=2, claim_interval=1000
        )
        adapter.publish(_message(1))
        adapter.publish(_message(2))
        client.xgroup_create(stream, group, id="0", mkstream=True)
        read = client.xreadgroup(group, "worker-a", {stream: ">"}, count=10)
        ids = [entry[0] for entry in read[0][1]]
        client.xack(stream, group, *ids)

        if adapter.status()["capabilities"]["trim_minid"]:
            adapter.publish(_message(3))
            rows = client.xrange(stream, "-", "+")
            payloads = [
                json.loads(row[1]["envelope"])["payload"]["seq"] for row in rows
            ]
            assert payloads == [2, 3], "只允许回收已确认条目"
        else:
            with pytest.raises(BackpressureError):
                adapter.publish(_message(3))
            assert adapter.status()["capacity"]["backpressure_rejections"] == 1
        assert client.xlen(stream) == 2
    finally:
        client.delete(stream)
        client.close()
