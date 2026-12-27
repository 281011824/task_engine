"""M-P0-03 收口：NNG 入口与消息订阅链路共用同一套 inbox 去重契约。

覆盖台账 §5.2 M-P0-03 的剩余缺口（此前的证据只覆盖 Redis 任务入口）：

- 同一 ``request_id`` / ``message_id`` 重投时只执行一次副作用，第二次重放结果；
- 另一处理者持租约（``in_flight``）时既不执行也不确认，且必须可见（计数）；
- 执行失败先释放租约，重投可重试；
- 未配置台账时行为不变但 ``replayed`` 恒为 False，不假装有去重；
- ``None`` 结果归一成 ``{"ok": True}``，避免与「已应用但快照丢失」混淆。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.delivery import DeliveryJournal, InboxBusy, InboxGuard, InboxRun
from task_engine.network.messaging import (
    ChannelPolicy,
    Guarantee,
    MessageBus,
    RouteUnavailable,
    Scope,
)
from task_engine.network.messaging.adapters.nng import LocalAdapter
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter

REDIS_URL = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
requires_redis = pytest.mark.skipif(
    not REDIS_URL, reason="需要 TASK_ENGINE_TEST_REDIS_URL 才能验证真实 Redis 订阅去重"
)


def _journal(tmp_path: Path) -> DeliveryJournal:
    return DeliveryJournal(str(tmp_path / "inbox.db"))


# ---------------------------------------------------------------- guard 语义
def test_guard_executes_once_then_replays(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    guard = InboxGuard(journal)
    calls: list[str] = []

    def apply() -> dict[str, Any]:
        calls.append("x")
        return {"status": "done", "n": len(calls)}

    first = guard.run("req-1", "topic.a", apply)
    second = guard.run("req-1", "topic.a", apply)

    assert calls == ["x"], "同一条消息只能执行一次副作用"
    assert first.replayed is False
    assert second.replayed is True
    assert second.result == {"status": "done", "n": 1}
    journal.close()


def test_guard_key_scopes_by_topic(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    guard = InboxGuard(journal)
    calls: list[str] = []
    guard.run("req-1", "topic.a", lambda: calls.append("a"))
    guard.run("req-1", "topic.b", lambda: calls.append("b"))
    assert calls == ["a", "b"], "不同通道的同名 id 不是同一条消息"
    journal.close()


def test_guard_blocks_when_lease_held(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    other = _journal(tmp_path)  # 模拟第二个消费者
    key = InboxGuard.key("topic.a", "req-1")
    assert other.begin_inbox(key, "topic.a") == "new"

    guard = InboxGuard(journal)
    calls: list[str] = []
    with pytest.raises(InboxBusy):
        guard.run("req-1", "topic.a", lambda: calls.append("x"))
    assert calls == [], "租约被持有时不得执行副作用"
    journal.close()
    other.close()


def test_guard_releases_lease_after_failure(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    guard = InboxGuard(journal)
    attempts: list[int] = []

    def boom() -> None:
        attempts.append(1)
        raise RuntimeError("side effect failed")

    with pytest.raises(RuntimeError):
        guard.run("req-1", "topic.a", boom)
    outcome = guard.run("req-1", "topic.a", lambda: {"status": "done"})
    assert len(attempts) == 1
    assert outcome.replayed is False, "失败后重投必须重新执行，不能复用失败结果"
    journal.close()


def test_guard_without_journal_never_fakes_dedupe(tmp_path: Path) -> None:
    guard = InboxGuard(None)
    calls: list[int] = []
    run = guard.run("", "topic.a", lambda: calls.append(1))
    assert run == InboxRun(result=None, replayed=False) or run.replayed is False
    assert guard.enabled is False


def test_guard_normalizes_none_result(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    guard = InboxGuard(journal)
    guard.run("req-1", "topic.a", lambda: None)
    replay = guard.run("req-1", "topic.a", lambda: {"unexpected": True})
    assert replay.replayed is True
    assert replay.result == {"ok": True}, "None 必须归一成快照，不能冒充「无快照」"
    journal.close()


# ------------------------------------------------------- 订阅链路（NNG/local）
def test_subscription_dedupes_duplicate_message_id(tmp_path: Path) -> None:
    adapter = LocalAdapter()
    bus = MessageBus(
        [ChannelPolicy("local.signal", Guarantee.REALTIME, Scope.IN_PROCESS)],
        {"local": adapter},
        overrides={"local.signal": "local"},
        inbox_journal_path=str(tmp_path / "inbox.db"),
    )
    subscription = bus.subscribe("local.signal")
    handled: list[str] = []

    bus.publish("local.signal", {"seq": 1}, message_id="m-dup")
    bus.publish("local.signal", {"seq": 2}, message_id="m-dup")
    assert subscription.run_once(handled.append, timeout=0.05) == 2

    assert len(handled) == 1, "同一条 message_id 重投不得重复执行"
    assert subscription.status()["handled"] == 2
    bus.close()


def test_redis_subscription_dedupes_redelivery(tmp_path: Path) -> None:
    """可靠通道重投：第二次只重放、不执行，且必须 ACK（否则 PEL 永远不清）。

    本机 Redis 6.0.16 无 XAUTOCLAIM，可靠订阅按设计 fail-closed，故用 MagicMock
    覆盖分支；真实 Redis 的传输语义由 test_messaging.py / 容量演练覆盖。
    """
    from unittest.mock import MagicMock

    from task_engine.network.messaging.api import Message

    policy = ChannelPolicy("trade.signal", Guarantee.RELIABLE)
    stream = "task_engine:inbox-contract"
    envelope = Message(policy.topic, {"seq": 1}, message_id="same-id").to_envelope()
    batch = [
        ("1-0", {"envelope": json.dumps(envelope)}),
        ("2-0", {"envelope": json.dumps(envelope)}),
    ]
    client = MagicMock()
    client.ping.return_value = True
    client.xautoclaim.return_value = ["0-0", [], []]
    client.xlen.return_value = 2
    client.xpending_range.return_value = []
    client.xinfo_groups.return_value = []
    client.info.return_value = {"redis_version": "7.0.0"}
    client.xreadgroup.return_value = [[stream, batch]]

    adapter = RedisStreamAdapter(client=client, stream_prefix=stream)
    bus = MessageBus(
        [policy], {"redis": adapter}, inbox_journal_path=str(tmp_path / "inbox.db")
    )
    subscription = bus.subscribe(policy.topic)
    handled: list[int] = []
    total = subscription.run_once(lambda m: handled.append(1), timeout=0.05)
    assert total == 2
    assert handled == [1], "重投必须走重放，不能第二次执行副作用"
    acked = [call.args[-1] for call in client.xack.call_args_list]
    assert acked == ["1-0", "2-0"], "重放也算处理完成，必须逐条 ACK"
    bus.close()


@requires_redis
def test_redis_stream_server_supports_reliable_subscription() -> None:
    """支持 XAUTOCLAIM 时可订阅；不支持时必须显式拒绝可靠通路。"""
    import redis

    client = redis.Redis.from_url(str(REDIS_URL), decode_responses=True)
    adapter = RedisStreamAdapter(client=client, stream_prefix="te:test:capability:")
    policy = ChannelPolicy("trade.signal", Guarantee.RELIABLE)
    try:
        if adapter.status()["capabilities"]["xautoclaim"]:
            subscription = adapter.subscribe(policy)
            subscription.close()
        else:
            assert adapter.health()["ok"] is False
            with pytest.raises(RouteUnavailable, match="XAUTOCLAIM"):
                adapter.subscribe(policy)
    finally:
        client.close()
