"""Redis 任务入口的 inbox 去重语义（BATCH-2C）。

覆盖台账 §4.3/§6 里 BATCH-2C 的不变量：

- INV-6：已 ``applied`` 的消息重投不再执行任务，只重放已存结果；
- INV-7：结果 ``XADD`` 失败或 ``XACK`` 失败后重投不产生二次执行；
- INV-8：台账不可用时不 ACK（宁可重复投递，也不静默确认）；
- 台账损坏（applied 但无结果快照）走显式失败哨兵，不伪造成功。

不覆盖：真实 Redis 传输语义（见 test_messaging.py / 全量 Redis 用例）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from task_engine.core.delivery import DeliveryJournal
from task_engine.network.transport import RunResult
from task_engine.tasks.redis_consumer import RedisConsumerTask, TransientDeliveryError

STREAM = "task_engine:run_requests"
GROUP = "task-engine-grp"
REQUEST_ID = "req-inbox-001"
MESSAGE_ID = "1700000000000-0"


def _message(request_id: str = REQUEST_ID) -> list:
    """XREADGROUP 返回结构：[[stream, [(msg_id, fields), ...]]]。"""
    return [
        (
            STREAM,
            [
                (
                    MESSAGE_ID,
                    {
                        "json": json.dumps(
                            {
                                "class_path": "task_engine.tasks.counter_task.CounterTask",
                                "kwargs": {"counter_name": "inbox-test"},
                                "request_id": request_id,
                            }
                        )
                    },
                )
            ],
        )
    ]


def _consumer(
    tmp_path: Path, fake_redis: MagicMock, **kwargs: Any
) -> RedisConsumerTask:
    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        return RedisConsumerTask(
            redis_url="redis://localhost:6379/0",
            journal_path=tmp_path / "ingest.db",
            **kwargs,
        )


def _counting_dispatch(calls: list[str]):
    def fake_dispatch(req) -> RunResult:
        calls.append(req.request_id or "")
        return RunResult(request_id=req.request_id, status="done", result={"ok": True})

    return fake_dispatch


def test_ack_failure_redelivery_does_not_reexecute(tmp_path: Path) -> None:
    """XACK 失败 → 不确认；重投时命中 applied，只重放结果不重复执行。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    fake_redis.xack.side_effect = [RuntimeError("redis down"), None]
    calls: list[str] = []

    consumer = _consumer(tmp_path, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            with pytest.raises(TransientDeliveryError):
                consumer.run_once()
            assert calls == [REQUEST_ID]

            fake_redis.xreadgroup.return_value = _message()
            consumer.run_once()
    finally:
        consumer.stop()

    assert calls == [REQUEST_ID], "重投不得再次执行任务"
    assert fake_redis.xadd.call_count == 2, "结果需要重放一次"
    assert consumer.delivery["replayed"] == 1


def test_result_write_failure_replays_stored_result(tmp_path: Path) -> None:
    """结果 XADD 失败 → inbox 已 applied；重投只重放结果，不再执行。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    fake_redis.xadd.side_effect = [RuntimeError("xadd failed"), None]
    calls: list[str] = []

    consumer = _consumer(tmp_path, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            with pytest.raises(TransientDeliveryError):
                consumer.run_once()

            fake_redis.xreadgroup.return_value = _message()
            consumer.run_once()
    finally:
        consumer.stop()

    assert calls == [REQUEST_ID]
    assert fake_redis.xack.call_count == 1, "只有重放成功后才 ACK"
    payload = fake_redis.xadd.call_args_list[-1].args[1]
    assert json.loads(payload["result"]) == {"ok": True}
    assert payload["request_id"] == REQUEST_ID


def test_restart_with_same_journal_skips_execution(tmp_path: Path) -> None:
    """进程重启后同一消息重投：台账仍为 applied，不重复执行。"""
    calls: list[str] = []
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()

    first = _consumer(tmp_path, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            first.run_once()
    finally:
        first.stop()
    assert calls == [REQUEST_ID]

    second = _consumer(tmp_path, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            second.run_once()
    finally:
        second.stop()

    assert calls == [REQUEST_ID], "跨重启重投不得重复执行"
    assert second.delivery["replayed"] == 1


def test_lease_held_skips_message_without_ack(tmp_path: Path) -> None:
    """另一处理者租约未过期：不执行、不 ACK、保留 PENDING。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    calls: list[str] = []

    key = f"{STREAM}/{GROUP}:{REQUEST_ID}"
    holder = DeliveryJournal(tmp_path / "ingest.db")
    try:
        assert holder.begin_inbox(key, f"{STREAM}/{GROUP}") == "new"
        consumer = _consumer(tmp_path, fake_redis)
        try:
            with patch(
                "task_engine.network.transport.dispatch", _counting_dispatch(calls)
            ):
                consumer.run_once()
        finally:
            consumer.stop()
    finally:
        holder.close()

    assert calls == []
    fake_redis.xack.assert_not_called()
    assert consumer.delivery["in_flight_skips"] == 1


def test_applied_without_result_is_dead_lettered(tmp_path: Path) -> None:
    """台账损坏：applied 但无结果快照 → 死信 + ACK，不伪造成功结果。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    calls: list[str] = []

    key = f"{STREAM}/{GROUP}:{REQUEST_ID}"
    corrupt = DeliveryJournal(tmp_path / "ingest.db")
    try:
        corrupt.begin_inbox(key, f"{STREAM}/{GROUP}")
        corrupt.complete_inbox(key, None)  # result_json = "null"
    finally:
        corrupt.close()

    consumer = _consumer(tmp_path, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            consumer.run_once()
    finally:
        consumer.stop()

    assert calls == []
    dead_streams = [c.args[0] for c in fake_redis.xadd.call_args_list]
    assert f"{STREAM}:dead" in dead_streams
    fake_redis.xack.assert_called_once()


def test_ledger_failure_does_not_ack(tmp_path: Path) -> None:
    """台账查询失败 → 保留 PENDING，不 ACK、不执行。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    calls: list[str] = []

    consumer = _consumer(tmp_path, fake_redis)
    try:
        with (
            patch.object(
                consumer._journal,
                "begin_inbox",
                side_effect=sqlite3.OperationalError("database is locked"),
            ),
            patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)),
        ):
            with pytest.raises(TransientDeliveryError):
                consumer.run_once()
    finally:
        consumer.stop()

    assert calls == []
    fake_redis.xack.assert_not_called()


def test_unusable_journal_path_fails_closed(tmp_path: Path) -> None:
    """台账打不开必须 fail-closed（构造即报错），不允许静默退化为无去重。"""
    fake_redis = MagicMock()
    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        with pytest.raises(RuntimeError, match="cannot open inbox ledger"):
            RedisConsumerTask(
                redis_url="redis://localhost:6379/0",
                journal_path=tmp_path,  # 目录不是 SQLite 文件
            )


def test_without_journal_keeps_legacy_path(tmp_path: Path) -> None:
    """未配置台账：保持原行为，但快照显式标记 enabled=False。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    calls: list[str] = []

    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        consumer = RedisConsumerTask(redis_url="redis://localhost:6379/0")

    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            consumer.run_once()
    finally:
        consumer.stop()

    assert calls == [REQUEST_ID]
    fake_redis.xadd.assert_called_once()
    fake_redis.xack.assert_called_once()
    assert consumer.delivery["enabled"] is False


def test_dispatch_exception_marks_inbox_failed_then_retries(tmp_path: Path) -> None:
    """执行异常 → 死信 + ACK + inbox=failed；人工重投时允许重新执行。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    calls: list[str] = []

    consumer = _consumer(tmp_path, fake_redis)
    try:

        def boom(_req):
            raise RuntimeError("task crashed")

        with patch("task_engine.network.transport.dispatch", boom):
            consumer.run_once()
        assert consumer.delivery["inbox"]["failed"] == 1
        dead_streams = [c.args[0] for c in fake_redis.xadd.call_args_list]
        assert f"{STREAM}:dead" in dead_streams
        fake_redis.xack.assert_called_once()

        fake_redis.xreadgroup.return_value = _message()
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            consumer.run_once()
    finally:
        consumer.stop()

    assert calls == [REQUEST_ID], "failed 状态允许重投再执行一次"
    assert consumer.delivery["inbox"]["applied"] == 1


# ------------------------------------------------------------------ 真实 Redis
def _real_client() -> Any:
    import importlib.util
    import os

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


def _real_consumer(url: str, stream: str, group: str, tmp_path: Path):
    return RedisConsumerTask(
        redis_url=url,
        stream=stream,
        group=group,
        consumer_name="inbox-real",
        result_stream=f"{stream}:results",
        block_ms=200,
        max_messages_per_poll=5,
        journal_path=tmp_path / "ingest.db",
    )


def test_real_redis_ack_failure_redelivery_runs_once(tmp_path: Path) -> None:
    """真实 Redis：结果已写入但 ACK 未完成 → 重投只重放结果，任务只执行一次。"""
    import os
    import uuid

    client = _real_client()
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    suffix = uuid.uuid4().hex[:8]
    stream = f"te:test:inbox:{suffix}:run_requests"
    group = f"inbox-group-{suffix}"
    calls: list[str] = []
    try:
        # 组先以 id=0 建好，确保随后 XADD 的消息会被投递（默认 $ 只看新消息）
        client.xgroup_create(stream, group, id="0", mkstream=True)
        client.xadd(stream, {"json": _message()[0][1][0][1]["json"]})
        consumer = _real_consumer(url, stream, group, tmp_path)
        try:
            with (
                patch(
                    "task_engine.network.transport.dispatch", _counting_dispatch(calls)
                ),
                patch.object(
                    consumer,
                    "_ack",
                    side_effect=TransientDeliveryError("simulated crash before XACK"),
                ),
            ):
                with pytest.raises(TransientDeliveryError):
                    consumer.run_once()
            assert calls == [REQUEST_ID]
            assert client.xpending(stream, group)["pending"] == 1

            # 重投：同一消息仍在 PENDING，inbox 已 applied → 只重放结果并真正 ACK
            with patch(
                "task_engine.network.transport.dispatch", _counting_dispatch(calls)
            ):
                consumer.run_once()
        finally:
            consumer.stop()

        assert calls == [REQUEST_ID], "ACK 失败重投不得二次执行"
        assert client.xpending(stream, group)["pending"] == 0
        assert client.xlen(f"{stream}:results") == 2, "首次结果 + 重放结果"
        assert consumer.delivery["replayed"] == 1
    finally:
        client.delete(stream, f"{stream}:results", f"{stream}:dead")
        client.close()


def test_real_redis_result_write_failure_replays_once(tmp_path: Path) -> None:
    """真实 Redis：结果 XADD 失败 → 不 ACK；重投由 inbox 重放结果，任务只执行一次。"""
    import os
    import uuid

    client = _real_client()
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    suffix = uuid.uuid4().hex[:8]
    stream = f"te:test:inbox:{suffix}:run_requests"
    group = f"inbox-group-{suffix}"
    calls: list[str] = []
    try:
        client.xgroup_create(stream, group, id="0", mkstream=True)
        client.xadd(stream, {"json": _message()[0][1][0][1]["json"]})
        consumer = _real_consumer(url, stream, group, tmp_path)
        try:
            with (
                patch(
                    "task_engine.network.transport.dispatch", _counting_dispatch(calls)
                ),
                patch.object(
                    consumer,
                    "_write_result",
                    side_effect=TransientDeliveryError("simulated XADD failure"),
                ),
            ):
                with pytest.raises(TransientDeliveryError):
                    consumer.run_once()
            assert calls == [REQUEST_ID]
            assert client.xpending(stream, group)["pending"] == 1
            assert client.xlen(f"{stream}:results") == 0

            with patch(
                "task_engine.network.transport.dispatch", _counting_dispatch(calls)
            ):
                consumer.run_once()
        finally:
            consumer.stop()

        assert calls == [REQUEST_ID]
        assert client.xpending(stream, group)["pending"] == 0
        assert client.xlen(f"{stream}:results") == 1
        assert consumer.delivery["inbox"]["applied"] == 1
    finally:
        client.delete(stream, f"{stream}:results", f"{stream}:dead")
        client.close()


# ---------------------------------------------------------------- 共享台账（PERF-P1-02）
def test_shared_journal_survives_consumer_stop(tmp_path: Path) -> None:
    """注入的台账由创建方持有：consumer.stop() 不得关掉别人的连接。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _message()
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=0.5)
    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        consumer = RedisConsumerTask(
            redis_url="redis://localhost:6379/0",
            journal=journal,
        )
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch([])):
            consumer.run_once()
        assert journal.inbox_counts()["applied"] == 1
    finally:
        consumer.stop()

    # 台账仍可用：分组提交的统计也还在
    assert journal.stats()["commit_batching"]["batched_writes"] == 2
    assert journal.stats()["inbox"]["applied"] == 1
    journal.close()


def test_consumer_rejects_journal_and_path_together(tmp_path: Path) -> None:
    journal = DeliveryJournal(tmp_path / "shared.db")
    try:
        with pytest.raises(ValueError):
            RedisConsumerTask(
                redis_url="redis://localhost:6379/0",
                journal=journal,
                journal_path=tmp_path / "other.db",
            )
    finally:
        journal.close()


# ------------------------------------------- 跨消息提交流水线（BATCH-14 / PERF-P1-02）
MESSAGE_ID_2 = "1700000000000-1"
REQUEST_ID_2 = "req-inbox-002"


def _fields(request_id: str) -> dict[str, str]:
    return {
        "json": json.dumps(
            {
                "class_path": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "pipeline-test"},
                "request_id": request_id,
            }
        )
    }


def _two_messages() -> list:
    return [
        (
            STREAM,
            [
                (MESSAGE_ID, _fields(REQUEST_ID)),
                (MESSAGE_ID_2, _fields(REQUEST_ID_2)),
            ],
        )
    ]


def _pipelined_consumer(
    journal: DeliveryJournal, fake_redis: MagicMock, **kwargs: Any
) -> RedisConsumerTask:
    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        return RedisConsumerTask(
            redis_url="redis://localhost:6379/0",
            journal=journal,
            pipelined_commit=True,
            **kwargs,
        )


def test_pipelined_commit_merges_complete_and_next_begin(tmp_path: Path) -> None:
    """批内两条消息：begin/complete 写 4 次，但 commit 少于 4 次，且都 ACK。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _two_messages()
    calls: list[str] = []
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=20.0)
    consumer = _pipelined_consumer(journal, fake_redis, max_messages_per_poll=2)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            consumer.run_once()
        assert calls == [REQUEST_ID, REQUEST_ID_2], "副作用仍按到达顺序执行"
        assert fake_redis.xack.call_count == 2
        assert journal.inbox_counts()["applied"] == 2
        batching = journal.stats()["commit_batching"]
        assert batching["batched_writes"] == 4
        assert batching["commits"] < 4, "complete_i 与 begin_{i+1} 必须共用一次提交"
        results = [
            call.args[1]["request_id"] for call in fake_redis.xadd.call_args_list
        ]
        assert results == [REQUEST_ID, REQUEST_ID_2]
    finally:
        consumer.stop()
        journal.close()


def test_pipelined_redelivery_drains_pending_without_reexecuting(
    tmp_path: Path,
) -> None:
    fake_redis = MagicMock()
    calls: list[str] = []
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=5.0)
    consumer = _pipelined_consumer(journal, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch(calls)):
            consumer._process_message(MESSAGE_ID, _fields(REQUEST_ID))
            assert consumer._unconfirmed
            consumer._process_message(MESSAGE_ID, _fields(REQUEST_ID))
        assert calls == [REQUEST_ID], "同一条消息重投不得重复执行副作用"
        assert fake_redis.xack.call_count == 1
        assert consumer._unconfirmed == []
        assert journal.inbox_counts()["applied"] == 1
    finally:
        consumer.stop()
        journal.close()


def test_pipelined_stop_acks_pending_message(tmp_path: Path) -> None:
    fake_redis = MagicMock()
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=5.0)
    consumer = _pipelined_consumer(journal, fake_redis)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch([])):
            consumer._process_message(MESSAGE_ID, _fields(REQUEST_ID))
        assert fake_redis.xack.call_count == 0, "流水线里 ACK 推迟到批末/下一次 begin"
        consumer.stop()
        assert fake_redis.xack.call_count == 1, "stop() 必须把待确认消息补 ACK"
        assert journal.inbox_counts()["applied"] == 1
    finally:
        journal.close()


def test_pipelined_batches_xack_into_single_call(tmp_path: Path) -> None:
    """合并 XACK：同一批两条消息只发一次 XACK，id 全带上。"""
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = _two_messages()
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=20.0)
    consumer = _pipelined_consumer(
        journal, fake_redis, max_messages_per_poll=2, ack_batch_size=64
    )
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch([])):
            consumer.run_once()
        assert fake_redis.xack.call_count == 1, "两条消息必须合并成一次 XACK"
        assert list(fake_redis.xack.call_args.args[2:]) == [MESSAGE_ID, MESSAGE_ID_2]
        assert journal.inbox_counts()["applied"] == 2
        assert consumer.delivery["unacked_results"] == 0
    finally:
        consumer.stop()
        journal.close()


def test_pipelined_ack_batch_flushes_on_stop(tmp_path: Path) -> None:
    """批末/stop 必须把待合并的 XACK 发出去，不能把消息留在 PEL。"""
    fake_redis = MagicMock()
    journal = DeliveryJournal(tmp_path / "shared.db", group_commit_window_ms=5.0)
    consumer = _pipelined_consumer(journal, fake_redis, ack_batch_size=64)
    try:
        with patch("task_engine.network.transport.dispatch", _counting_dispatch([])):
            consumer._process_message(MESSAGE_ID, _fields(REQUEST_ID))
        assert fake_redis.xack.call_count == 0
        consumer.stop()
        assert fake_redis.xack.call_count == 1
        assert journal.inbox_counts()["applied"] == 1
    finally:
        journal.close()


def test_ack_batch_size_must_be_positive(tmp_path: Path) -> None:
    journal = DeliveryJournal(tmp_path / "shared.db")
    try:
        with pytest.raises(ValueError):
            _pipelined_consumer(journal, MagicMock(), ack_batch_size=0)
    finally:
        journal.close()
