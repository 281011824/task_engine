"""持久投递台账（intent/outbox/inbox）与 outbox 中继的语义回归。

覆盖台账 §4.3 里 BATCH-2B 的不变量：

- 同一稳定键至多一条意图记录（含并发）；
- 重发时 message_id 不变；
- 已 applied 的消息重投不再执行副作用，且复用已存结果；
- 处理者租约未过期时不允许并发应用；
- 失败与未发出状态可查询（failed/dead/pending）。

不覆盖：真实 Redis 的传输语义（见 test_messaging_redis_safety.py）。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.delivery import DeliveryJournal, OutboxRelay


def _journal(tmp_path: Path, **kwargs: Any) -> DeliveryJournal:
    return DeliveryJournal(tmp_path / "delivery.db", **kwargs)


# ---------------------------------------------------------------- 意图登记
def test_record_intent_is_idempotent_and_keeps_first_payload(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        assert journal.record_intent("k1", "topic", {"qty": 1}) is True
        assert journal.record_intent("k1", "topic", {"qty": 999}) is False
        snapshot = journal.intent("k1")
        assert snapshot is not None
        assert snapshot["payload"] == {"qty": 1}
        assert snapshot["state"] == "pending"
        assert snapshot["attempts"] == 0
    finally:
        journal.close()


def test_record_intent_requires_non_empty_key(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        with pytest.raises(ValueError):
            journal.record_intent("  ", "topic", {})
        with pytest.raises(ValueError):
            journal.record_intent("k", "", {})
        with pytest.raises(TypeError):
            journal.record_intent("k", "topic", {"bad": object()})
    finally:
        journal.close()


def test_concurrent_record_intent_creates_single_row(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    created: list[bool] = []
    lock = threading.Lock()
    start = threading.Barrier(8)

    def worker() -> None:
        start.wait()
        result = journal.record_intent("same-key", "topic", {"n": 1})
        with lock:
            created.append(result)

    try:
        threads = [threading.Thread(target=worker) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5.0)
        assert created.count(True) == 1
        assert journal.outbox_counts()["pending"] == 1
    finally:
        journal.close()


# ---------------------------------------------------------------- outbox 重试
def test_retry_keeps_same_message_id_and_backs_off(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        journal.record_intent("msg-1", "topic", {"x": 1}, now=100.0)
        assert journal.mark_failed("msg-1", "boom", now=100.0) == "pending"
        # 退避未到：不该被读取
        assert journal.pending_intents(now=100.0) == []
        due = journal.pending_intents(now=101.0)
        assert [row["message_id"] for row in due] == ["msg-1"]
        assert due[0]["attempts"] == 1
        assert journal.mark_sent("msg-1", now=101.0) is True
        assert journal.intent("msg-1")["state"] == "sent"  # type: ignore[index]
        # 已发送后再次标记失败不得复活
        assert journal.mark_failed("msg-1", "late", now=102.0) is None
        assert journal.pending_intents(now=1e10) == []
    finally:
        journal.close()


def test_non_retryable_failure_is_visible_and_requires_explicit_reset(
    tmp_path: Path,
) -> None:
    journal = _journal(tmp_path)
    try:
        journal.record_intent("msg-2", "topic", {})
        assert journal.mark_failed("msg-2", "channel down", retryable=False) == "failed"
        assert journal.pending_intents(now=1e10) == []
        snapshot = journal.intent("msg-2")
        assert snapshot is not None
        assert snapshot["last_error"] == "channel down"
        assert journal.outbox_counts()["failed"] == 1
        assert journal.reset_for_retry("msg-2") is True
        assert journal.intent("msg-2")["state"] == "pending"  # type: ignore[index]
    finally:
        journal.close()


def test_retry_budget_exhaustion_moves_to_dead(tmp_path: Path) -> None:
    journal = _journal(tmp_path, max_attempts=2)
    try:
        journal.record_intent("msg-3", "topic", {}, now=0.0)
        assert journal.mark_failed("msg-3", "e1", now=0.0) == "pending"
        assert journal.mark_failed("msg-3", "e2", now=5.0) == "dead"
        assert journal.outbox_counts() == {
            "pending": 0,
            "sent": 0,
            "dead": 1,
            "failed": 0,
        }
        assert journal.reset_for_retry("msg-3") is True
        assert journal.reset_for_retry("msg-3") is False  # 已是 pending，不重复复位
    finally:
        journal.close()


def test_fail_stale_pending_marks_failed_without_replay(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        journal.record_intent("p1", "topic", {})
        journal.record_intent("p2", "topic", {})
        journal.record_intent("s1", "topic", {})
        journal.mark_sent("s1")
        assert journal.fail_stale_pending("restart") == 2
        assert journal.intent("p1")["state"] == "failed"  # type: ignore[index]
        assert journal.intent("s1")["state"] == "sent"  # type: ignore[index]
        assert journal.pending_intents(now=1e10) == []
    finally:
        journal.close()


# ---------------------------------------------------------------- inbox
def test_inbox_applied_message_is_not_reapplied(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    side_effects: list[str] = []

    def handle(message_id: str) -> dict[str, Any] | None:
        outcome = journal.begin_inbox(message_id, "topic")
        if outcome == "applied":
            return journal.inbox_result(message_id)
        assert outcome == "new"
        side_effects.append(message_id)
        result = {"accepted": True, "message_id": message_id}
        assert journal.complete_inbox(message_id, result) is True
        return result

    try:
        first = handle("m1")
        second = handle("m1")  # ACK 失败后的重投
        assert side_effects == ["m1"]
        assert first == second == {"accepted": True, "message_id": "m1"}
        assert journal.inbox_counts() == {"processing": 0, "applied": 1, "failed": 0}
    finally:
        journal.close()


def test_inbox_lease_blocks_concurrent_apply_then_expires(tmp_path: Path) -> None:
    journal = _journal(tmp_path, inbox_lease_seconds=30.0)
    try:
        assert journal.begin_inbox("m2", "topic", now=100.0) == "new"
        # 另一个处理者仍在租约内：不得并发应用
        assert journal.begin_inbox("m2", "topic", now=110.0) == "in_flight"
        # 处理者崩溃、租约过期：允许重新接管
        assert journal.begin_inbox("m2", "topic", now=131.0) == "new"
        assert journal.inbox_counts()["processing"] == 1
    finally:
        journal.close()


def test_inbox_failure_allows_retry_and_is_visible(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        assert journal.begin_inbox("m3", "topic") == "new"
        assert journal.fail_inbox("m3", "downstream timeout") is True
        assert journal.inbox_counts()["failed"] == 1
        assert journal.begin_inbox("m3", "topic") == "new"
        assert journal.inbox_result("m3") is None
    finally:
        journal.close()


# ---------------------------------------------------------------- 持久性与观测
def test_records_survive_reopen(tmp_path: Path) -> None:
    path = tmp_path / "delivery.db"
    journal = DeliveryJournal(path)
    journal.record_intent("d1", "topic", {"payload": [1, 2, 3]})
    journal.mark_sent("d1")
    journal.record_intent("d2", "topic", {"payload": "pending"})
    journal.close()

    reopened = DeliveryJournal(path)
    try:
        sent = reopened.intent("d1")
        pending = reopened.intent("d2")
        assert sent is not None and sent["state"] == "sent"
        assert sent["payload"] == {"payload": [1, 2, 3]}
        assert pending is not None and pending["state"] == "pending"
        assert [row["message_id"] for row in reopened.pending_intents()] == ["d2"]
    finally:
        reopened.close()


def test_stats_expose_state_and_durability(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        journal.record_intent("s1", "topic", {})
        journal.record_intent("s2", "topic", {})
        journal.mark_sent("s2")
        stats = journal.stats()
        assert stats["outbox"] == {"pending": 1, "sent": 1, "dead": 0, "failed": 0}
        assert stats["inbox"] == {"processing": 0, "applied": 0, "failed": 0}
        assert stats["durability"] == "sqlite-wal-synchronous=FULL"
        assert stats["pending_age_seconds"] is not None
        assert "secret" not in json.dumps(stats).lower()
    finally:
        journal.close()


def test_prune_sent_removes_only_old_sent_rows(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        journal.record_intent("old", "topic", {}, now=10.0)
        journal.mark_sent("old", now=11.0)
        journal.record_intent("pending", "topic", {}, now=10.0)
        assert journal.prune_sent(before=12.0) == 1
        assert journal.intent("old") is None
        assert journal.intent("pending") is not None
    finally:
        journal.close()


# ---------------------------------------------------------------- outbox 中继
def test_relay_publishes_with_stable_message_id(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    published: list[tuple[str, dict[str, Any], str]] = []

    def publish(topic: str, payload: dict[str, Any], message_id: str) -> None:
        published.append((topic, payload, message_id))

    journal.record_intent("stable-key", "topic", {"qty": 1})
    relay = OutboxRelay(journal, publish, interval=0.05)
    try:
        assert relay.run_once() == 1
        assert published == [("topic", {"qty": 1}, "stable-key")]
        assert journal.intent("stable-key")["state"] == "sent"  # type: ignore[index]
        assert relay.status()["sent"] == 1
        assert relay.run_once() == 0  # 已发送不会被重复中继
        assert len(published) == 1
    finally:
        journal.close()


def test_relay_records_failure_without_losing_intent(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    calls: list[str] = []

    def publish(topic: str, payload: dict[str, Any], message_id: str) -> None:
        calls.append(message_id)
        raise ConnectionError("bus down")

    journal.record_intent("flaky", "topic", {}, now=0.0)
    relay = OutboxRelay(journal, publish, interval=0.05)
    try:
        assert relay.run_once() == 0
        snapshot = journal.intent("flaky")
        assert snapshot is not None
        assert snapshot["state"] == "pending"
        assert "bus down" in snapshot["last_error"]
        assert relay.status()["failed"] == 1
        assert "bus down" in relay.status()["last_error"]
        # 退避到期后用同一 message_id 再试
        calls.clear()
        relay_ready = journal.pending_intents(now=1e10)
        assert [row["message_id"] for row in relay_ready] == ["flaky"]
    finally:
        journal.close()


def test_relay_thread_stops_cleanly(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    relay = OutboxRelay(journal, lambda topic, payload, message_id: None, interval=0.05)
    try:
        relay.start()
        assert relay.running is True
        relay.stop()
        assert relay.running is False
    finally:
        journal.close()


# ---------------------------------------------------------------- 分组提交（PERF-P1-02）
def _wait_for_batched_writes(journal: DeliveryJournal, count: int) -> None:
    """等到至少 count 次写进入聚合窗口（此时它们还没被 commit）。"""
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if journal.stats()["commit_batching"]["batched_writes"] >= count:
            return
        time.sleep(0.001)
    raise AssertionError("写操作未进入分组提交窗口")


def test_group_commit_rejects_invalid_window_and_batch(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        DeliveryJournal(tmp_path / "a.db", group_commit_window_ms=-1.0)
    with pytest.raises(ValueError):
        DeliveryJournal(tmp_path / "b.db", group_commit_window_ms="3")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        DeliveryJournal(
            tmp_path / "c.db", group_commit_window_ms=3.0, group_commit_max_batch=0
        )


def test_group_commit_keeps_begin_durable_before_side_effects(tmp_path: Path) -> None:
    """约束 1：只聚合提交，不合并写入 —— begin 返回时另一个连接必须已能看见。"""
    path = tmp_path / "delivery.db"
    journal = DeliveryJournal(path, group_commit_window_ms=5.0)
    observer = DeliveryJournal(path)  # 等价于崩溃后另一个进程/连接
    try:
        assert journal.begin_inbox("g1", "topic") == "new"
        assert observer.inbox_counts()["processing"] == 1
        assert journal.complete_inbox("g1", {"ok": True}) is True
        assert observer.inbox_result("g1") == {"ok": True}
    finally:
        observer.close()
        journal.close()


def test_group_commit_uses_one_commit_per_write_when_serial(tmp_path: Path) -> None:
    """单写者时窗口不会把 begin 与 complete 合并成一次提交（否则丢崩溃语义）。"""
    journal = _journal(tmp_path, group_commit_window_ms=2.0)
    try:
        assert journal.begin_inbox("s1", "topic") == "new"
        stats = journal.stats()["commit_batching"]
        assert stats["commits"] == 1
        assert stats["batched_writes"] == 1
        assert journal.complete_inbox("s1", {"v": 1}) is True
        stats = journal.stats()["commit_batching"]
        assert stats["commits"] == 2
        assert stats["batched_writes"] == 2
    finally:
        journal.close()


def test_group_commit_merges_concurrent_writes_into_fewer_commits(
    tmp_path: Path,
) -> None:
    """约束：并发写共用一次 fsync，但每一行都必须落库。"""
    journal = _journal(tmp_path, group_commit_window_ms=50.0)
    barrier = threading.Barrier(8)
    failures: list[BaseException] = []

    def worker(index: int) -> None:
        barrier.wait()
        try:
            journal.record_intent(f"b{index}", "topic", {"i": index})
        except BaseException as exc:  # noqa: BLE001 - 线程内异常要带回主线程断言
            failures.append(exc)

    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)
        assert failures == []
        assert journal.outbox_counts()["pending"] == 8
        stats = journal.stats()["commit_batching"]
        assert stats["batched_writes"] == 8
        assert stats["commits"] < 8
        assert stats["avg_writes_per_commit"] > 1.0
    finally:
        journal.close()


def test_group_commit_rolls_back_whole_batch_when_disk_is_full(
    tmp_path: Path,
) -> None:
    """约束 3：批量失败整批回滚，并让批内每个等待者显式失败（不假装成功）。"""
    journal = _journal(tmp_path, group_commit_window_ms=50.0)
    conn = journal._conn
    try:
        assert journal.record_intent("warm", "topic", {"pad": "x" * 2048}) is True
        page_count = int(conn.execute("PRAGMA page_count").fetchone()[0])
        conn.execute(f"PRAGMA max_page_count={page_count}")

        barrier = threading.Barrier(4)
        errors: list[BaseException] = []
        committed: list[int] = []
        lock = threading.Lock()

        def worker(index: int) -> None:
            barrier.wait()
            try:
                journal.record_intent(
                    f"full-{index}", "topic", {"pad": "x" * 8192, "i": index}
                )
                with lock:
                    committed.append(index)
            except sqlite3.Error as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10.0)

        assert errors, "磁盘满必须显式失败，不能静默丢写"
        assert all(isinstance(exc, sqlite3.Error) for exc in errors)
        # 只有 warm 那条在写满之前落库，失败的意图不得留下半条记录
        assert sum(journal.outbox_counts().values()) == 1

        conn.execute("PRAGMA max_page_count=1073741823")
        assert journal.record_intent("after", "topic", {"ok": True}) is True
        assert sum(journal.outbox_counts().values()) == 2
    finally:
        journal.close()


def test_group_commit_flush_persists_open_batch(tmp_path: Path) -> None:
    path = tmp_path / "delivery.db"
    journal = DeliveryJournal(path, group_commit_window_ms=60.0)
    result: list[bool] = []

    def writer() -> None:
        result.append(journal.record_intent("late", "topic", {"v": 1}))

    thread = threading.Thread(target=writer)
    thread.start()
    _wait_for_batched_writes(journal, 1)
    assert journal.flush() is True
    thread.join(5.0)
    assert not thread.is_alive()
    assert result == [True]

    observer = DeliveryJournal(path)
    try:
        snapshot = observer.intent("late")
        assert snapshot is not None and snapshot["payload"] == {"v": 1}
    finally:
        observer.close()
        journal.close()


def test_group_commit_close_flushes_pending_batch(tmp_path: Path) -> None:
    path = tmp_path / "delivery.db"
    journal = DeliveryJournal(path, group_commit_window_ms=60.0)
    outcome: list[bool] = []

    def writer() -> None:
        outcome.append(journal.record_intent("pending-close", "topic", {"v": 2}))

    thread = threading.Thread(target=writer)
    thread.start()
    _wait_for_batched_writes(journal, 1)
    journal.close()
    thread.join(5.0)
    assert not thread.is_alive()
    assert outcome == [True]

    reopened = DeliveryJournal(path)
    try:
        snapshot = reopened.intent("pending-close")
        assert snapshot is not None and snapshot["payload"] == {"v": 2}
    finally:
        reopened.close()


def test_group_commit_is_off_by_default(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        assert journal.record_intent("d1", "topic", {}) is True
        stats = journal.stats()["commit_batching"]
        assert stats["window_ms"] == 0.0
        assert journal.flush() is True
    finally:
        journal.close()


# ------------------------------------------- 跨消息提交流水线（BATCH-14 / PERF-P1-02）
def test_deferred_complete_is_invisible_until_ticket_wait(tmp_path: Path) -> None:
    path = tmp_path / "delivery.db"
    journal = DeliveryJournal(path, group_commit_window_ms=40.0)
    observer = DeliveryJournal(path)
    try:
        assert journal.begin_inbox("d1", "topic") == "new"
        ticket = journal.complete_inbox_deferred("d1", {"ok": 1})
        assert ticket.settled is False
        # 未提交的 applied 不能被别的连接看到：ACK 之前必须先 wait()
        assert observer.inbox_result("d1") is None
        ticket.wait()
        assert observer.inbox_result("d1") == {"ok": 1}
    finally:
        observer.close()
        journal.close()


def test_deferred_complete_merges_with_next_begin_in_one_commit(
    tmp_path: Path,
) -> None:
    journal = _journal(tmp_path, group_commit_window_ms=50.0)
    try:
        journal.begin_inbox("m1", "topic")
        before = journal.stats()["commit_batching"]
        ticket = journal.complete_inbox_deferred("m1", {"ok": True})
        journal.begin_inbox("m2", "topic")
        ticket.wait()
        after = journal.stats()["commit_batching"]
        assert after["commits"] - before["commits"] == 1, "两条写必须合并成一次 commit"
        assert after["batched_writes"] - before["batched_writes"] == 2
        assert journal.inbox_counts() == {"processing": 1, "applied": 1, "failed": 0}
    finally:
        journal.close()


def test_deferred_complete_is_settled_when_group_commit_is_off(tmp_path: Path) -> None:
    journal = _journal(tmp_path)
    try:
        assert journal.begin_inbox("d1", "topic") == "new"
        ticket = journal.complete_inbox_deferred("d1", {"v": 1})
        assert ticket.settled is True
        ticket.wait()
        assert journal.inbox_result("d1") == {"v": 1}
    finally:
        journal.close()
