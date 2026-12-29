#!/usr/bin/env python3
"""故障注入演练（BATCH-5 / BATCH-6 修正版）。

覆盖台账 §6 BATCH-5 的不变量，并按 BATCH-5 复核意见修正证据强度：

- INV-20 SIGKILL 后重投不重复执行（mock 级：伪造 ACK 失败）
- INV-21 协调失联后单写者不双跑（双实例共库 + 分区注入，验证停止先于接管）
- INV-22 磁盘满 fail-closed（真实 SQLITE_FULL：`PRAGMA max_page_count`）
- INV-23 时钟跳变下窗口幂等（注入式时钟，不触碰窗口内部状态）

用法：
    python scripts/drill/fault_injection.py --output task_io_logs/drill/fault_injection.json
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.coordination.agent import InstanceAgent
from task_engine.core.coordination.models import TASK_STATUS_ACTIVE, DesiredState
from task_engine.core.coordination.store import MemoryDesiredStateStore
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.scheduling import WindowLedger
from task_engine.core.security import AuditLog
from task_engine.tasks.redis_consumer import RedisConsumerTask, TransientDeliveryError
from task_engine.tasks.timed_task import TimedTask

_MAX_SQLITE_PAGES = 1_073_741_823  # SQLite 默认上限，用于恢复


def _pragma_max_page_count(pages: int) -> str:
    """构造已校验整数 PRAGMA，避免调用方拼接未信任字符串。"""
    if isinstance(pages, bool) or not isinstance(pages, int) or pages <= 0:
        raise ValueError(f"max_page_count must be a positive int, got {pages!r}")
    return f"PRAGMA max_page_count={pages}"  # nosec B608 - validated positive int


def _wait(pred: Callable[[], bool], timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ================================================================== SIGKILL
def drill_sigkill(output: dict[str, Any]) -> bool:
    """INV-20：ACK 未完成（模拟 SIGKILL）后重投不得重复执行副作用。"""
    print("=== SIGKILL 场景（mock 级：伪造 XACK 失败）===")
    calls: list[str] = []

    def counting_dispatch(req):
        from task_engine.network.transport import RunResult

        calls.append(req.request_id)
        return RunResult(request_id=req.request_id, status="done", result={"ok": True})

    with tempfile.TemporaryDirectory() as tmpdir:
        journal_path = Path(tmpdir) / "ingest.db"
        fake_redis = MagicMock()
        payload = {
            "json": json.dumps(
                {
                    "class_path": "task_engine.tasks.counter_task.CounterTask",
                    "kwargs": {},
                    "request_id": "req-sigkill-001",
                }
            )
        }

        # 在同一 patch 内构造消费者：连接失败会关闭台账，必须避免真实建连
        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            consumer = RedisConsumerTask(
                redis_url="redis://localhost:6379/0", journal_path=journal_path
            )
        assert consumer._journal is not None, "inbox 台账未启用，无法验证不重复"

        fake_redis.xreadgroup.return_value = [
            ("task_engine:run_requests", [("msg-1", payload)])
        ]
        fake_redis.xack.side_effect = [RuntimeError("simulated SIGKILL"), None]
        with patch("task_engine.network.transport.dispatch", counting_dispatch):
            try:
                consumer.run_once()
            except TransientDeliveryError:
                pass
        assert calls == ["req-sigkill-001"], f"第一次应执行一次，实际 {calls}"

        # 重启：同一台账，同一消息重投
        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            consumer2 = RedisConsumerTask(
                redis_url="redis://localhost:6379/0", journal_path=journal_path
            )
        fake_redis.xreadgroup.return_value = [
            ("task_engine:run_requests", [("msg-1", payload)])
        ]
        with patch("task_engine.network.transport.dispatch", counting_dispatch):
            consumer2.run_once()

        consumer._journal.close()
        consumer2._journal.close() if consumer2._journal else None

    assert calls == ["req-sigkill-001"], f"SIGKILL 后重投不得重复执行，实际 {calls}"
    print(f"  执行次数: {len(calls)}（未重复）")
    output["sigkill"] = {
        "passed": True,
        "evidence_level": "mock",
        "detail": {
            "executions": len(calls),
            "note": "伪造 XACK 失败模拟 ACK 前崩溃；真实 SIGKILL 证据见 BATCH-2C 真实 Redis 用例",
        },
    }
    print("  PASS")
    return True


# ================================================================== 网络分区
class _PartitionStore(MemoryDesiredStateStore):
    """可注入网络分区：指定实例的协调调用全部抛 ConnectionError。"""

    def __init__(self) -> None:
        super().__init__()
        self._partitioned: set[str] = set()
        self._plock = threading.Lock()

    def partition(self, instance_id: str) -> None:
        with self._plock:
            self._partitioned.add(instance_id)

    def heal(self, instance_id: str) -> None:
        with self._plock:
            self._partitioned.discard(instance_id)

    def _blocked(self, instance_id: str) -> bool:
        with self._plock:
            return instance_id in self._partitioned

    def heartbeat(self, info, ttl: float) -> None:  # type: ignore[override]
        if self._blocked(info.instance_id):
            raise ConnectionError("network partition")
        super().heartbeat(info, ttl)

    def renew_slot_lock(  # type: ignore[override]
        self, task: str, instance_id: str, fencing_token: int, ttl_ms: int
    ) -> bool:
        if self._blocked(instance_id):
            raise ConnectionError("network partition")
        return super().renew_slot_lock(task, instance_id, fencing_token, ttl_ms)


class _RunWindow:
    """记录服务真实运行区间，用于证明“不双跑”。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.starts: dict[str, float] = {}
        self.stops: dict[str, float] = {}
        self.intervals: list[tuple[str, float, float | None]] = []

    def start(self, who: str) -> None:
        with self._lock:
            self.starts[who] = time.time()
            self.intervals.append((who, self.starts[who], None))

    def stop(self, who: str) -> None:
        with self._lock:
            self.stops[who] = time.time()
            self.intervals = [
                (w, s, self.stops[who] if (w == who and e is None) else e)
                for (w, s, e) in self.intervals
            ]

    def snapshot(self) -> list[tuple[str, float, float | None]]:
        with self._lock:
            return list(self.intervals)


class _RecordingService:
    """与 ProcessService 同构的最小服务：只记录 start/stop 时间。"""

    def __init__(self, who: str, windows: _RunWindow) -> None:
        self.name = who
        self._who = who
        self._windows = windows
        self._alive = False

    @property
    def alive(self) -> bool:
        return self._alive

    def start(self) -> bool:
        self._alive = True
        self._windows.start(self._who)
        return True

    def stop(self) -> bool:
        if self._alive:
            self._alive = False
            self._windows.stop(self._who)
        return True

    def is_alive(self) -> bool:
        return self._alive

    def wait_ready(self, timeout: float) -> bool:
        return self._alive

    def snapshot(self) -> dict[str, Any]:
        return {"running": self._alive, "alive": self._alive}


def _factory_for(
    who: str, windows: _RunWindow
) -> Callable[[DesiredState], _RecordingService]:
    return lambda desired: _RecordingService(f"{who}:{desired.task}", windows)


def drill_network_partition(output: dict[str, Any]) -> bool:
    """INV-21：分区期间必须“先停后接”，不得出现两个实例同时运行同一任务。"""
    print("=== 网络分区场景（双实例 + 分区注入）===")
    windows = _RunWindow()
    store = _PartitionStore()
    desired = DesiredState(
        task="t1",
        version="v1",
        class_path="task_engine.tasks.counter_task.CounterTask",
        kwargs={},
        replicas=1,
        status=TASK_STATUS_ACTIVE,
    )
    store.put_cas(desired, expected_generation=0)
    store.assign("t1", ["inst-1"])

    slot_ttl_ms = 300
    heartbeat_ttl = 0.6
    agent_a = InstanceAgent(
        store=store,
        instance_id="inst-1",
        services=[],
        service_factory=_factory_for("inst-1", windows),
        interval=0.05,
        heartbeat_ttl=heartbeat_ttl,
        slot_lock_ttl_ms=slot_ttl_ms,
        max_renew_failures=2,
        watchdog_enabled=True,
    )
    agent_b = InstanceAgent(
        store=store,
        instance_id="inst-2",
        services=[],
        service_factory=_factory_for("inst-2", windows),
        interval=0.05,
        heartbeat_ttl=heartbeat_ttl,
        slot_lock_ttl_ms=slot_ttl_ms,
        max_renew_failures=2,
        watchdog_enabled=True,
    )

    # 配置不变量：槽位锁租约必须短于心跳 TTL，接管才会发生在旧持有者停止之后
    assert slot_ttl_ms / 1000.0 < heartbeat_ttl, "slot TTL 必须短于 heartbeat TTL"

    metrics: dict[str, Any] = {
        "slot_ttl_ms": slot_ttl_ms,
        "heartbeat_ttl_s": heartbeat_ttl,
        "slot_ttl_lt_heartbeat_ttl": True,
    }
    try:
        agent_a.start()
        assert _wait(lambda: "inst-1:t1" in windows.starts, 3.0), "inst-1 应启动任务"
        metrics["a_started"] = True

        # 分区前先启动 B：B 未被分配，不得运行
        agent_b.start()
        time.sleep(0.3)
        assert "inst-2:t1" not in windows.starts, "未分配实例不得运行任务"
        metrics["unassigned_instance_idle"] = True

        # 注入分区：inst-1 无法续约
        partitioned_at = time.time()
        store.partition("inst-1")
        assert _wait(lambda: "inst-1:t1" in windows.stops, 3.0), (
            "分区后 inst-1 应停止任务"
        )
        a_stop = windows.stops["inst-1:t1"]
        stopped_in = a_stop - partitioned_at
        metrics["a_stopped_in_s"] = round(stopped_in, 3)
        assert stopped_in <= slot_ttl_ms / 1000.0 * 3, (
            f"看门狗应在约 slot TTL 内停止，实际 {stopped_in:.3f}s"
        )

        # Leader 在心跳 TTL 过期后改派给 inst-2
        time.sleep(heartbeat_ttl)
        reassigned_at = time.time()
        store.assign("t1", ["inst-2"])
        assert _wait(lambda: "inst-2:t1" in windows.starts, 3.0), (
            "inst-2 接管后应启动任务"
        )
        b_start = windows.starts["inst-2:t1"]
        metrics["reassign_to_start_s"] = round(b_start - reassigned_at, 3)
        assert b_start > a_stop, (
            f"必须停旧再起新：a_stop={a_stop:.3f} b_start={b_start:.3f}"
        )
        metrics["stop_before_start_s"] = round(b_start - a_stop, 3)

        # 运行区间两两不重叠
        intervals: list[tuple[str, float, float]] = [
            (w, s, e) for (w, s, e) in windows.snapshot() if e is not None
        ]
        intervals.sort(key=lambda iv: iv[1])
        for prev, nxt in zip(intervals, intervals[1:], strict=False):
            assert nxt[1] >= prev[2], f"运行区间重叠：{prev} 与 {nxt}"
        metrics["intervals"] = [
            {"who": w, "start": round(s, 3), "end": round(e, 3)}
            for (w, s, e) in intervals
        ]
        metrics["no_overlap"] = True
        metrics["note"] = (
            "槽位锁按 (task, instance) 分键，互斥依赖 Leader 单一分配；"
            "本次验证的是“分区后旧实例先停、再接管”的时序安全"
        )
        print(
            f"  分区后停止耗时: {stopped_in:.3f}s，接管晚于停止 {metrics['stop_before_start_s']:.3f}s"
        )
        print("  PASS")
        output["network_partition"] = {
            "passed": True,
            "evidence_level": "dual-instance-in-process",
            "detail": metrics,
        }
        return True
    finally:
        agent_a.stop()
        agent_b.stop()


# ================================================================== 磁盘满
@contextmanager
def _capture_sqlite_connections() -> Iterator[list[sqlite3.Connection]]:
    """记录台账自己创建的连接，便于对其注入页数上限（不读私有属性）。"""
    captured: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def spy(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        conn = real_connect(*args, **kwargs)
        captured.append(conn)
        return conn

    with patch("sqlite3.connect", spy):
        yield captured


def _fill_until_full(
    writer: Callable[[int], Any], limit: int = 5000
) -> tuple[int, sqlite3.OperationalError]:
    """持续写入直到 SQLITE_FULL；返回成功次数与异常。"""
    ok = 0
    for i in range(limit):
        try:
            writer(i)
        except sqlite3.OperationalError as exc:
            if "full" not in str(exc).lower():
                raise
            return ok, exc
        ok += 1
    raise AssertionError(f"写入 {limit} 次仍未触发 SQLITE_FULL，页上限未生效")


def drill_disk_full(output: dict[str, Any]) -> bool:
    """INV-22：真实磁盘满（SQLITE_FULL）时审计/outbox/window 都必须失败且不静默降级。"""
    print("=== 磁盘满场景（真实 SQLITE_FULL）===")
    detail: dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        # ---------- 审计 ----------
        with _capture_sqlite_connections() as conns:
            audit = AuditLog(Path(tmpdir) / "audit.db")
        assert conns, "未捕获到审计连接"
        audit_conn = conns[-1]
        base = audit.count()
        page_count = int(audit_conn.execute("PRAGMA page_count").fetchone()[0])
        audit_conn.execute(_pragma_max_page_count(page_count))

        def audit_writer(i: int) -> None:
            audit.record(
                actor="drill",
                roles=("operator",),
                action="drill:fill",
                target=f"/drill/{i}",
                outcome="allowed",
                detail={"pad": "x" * 2000, "i": i},
            )

        ok, err = _fill_until_full(audit_writer)
        assert "full" in str(err).lower()
        assert audit.count() == base + ok, "失败的审计写入不得留下半条记录"
        metrics = {"writes_ok": ok, "error": str(err)}
        # 释放上限后必须能继续写（失败不等于损坏）
        audit_conn.execute(_pragma_max_page_count(_MAX_SQLITE_PAGES))
        audit.record(
            actor="drill",
            roles=("operator",),
            action="drill:recover",
            target="/drill/recover",
            outcome="allowed",
        )
        intact, _ = audit.verify_chain()
        assert intact, "磁盘满恢复后审计链必须仍完整"
        metrics["recovered"] = True
        metrics["chain_intact"] = True
        detail["audit"] = metrics
        audit.close()
        print(f"  审计: 写入 {ok} 条后触发 {err}；恢复后可继续写，链完整")

        # ---------- outbox ----------
        with _capture_sqlite_connections() as conns:
            journal = DeliveryJournal(Path(tmpdir) / "ingest.db")
        journal_conn = conns[-1]
        base_total = sum(journal.outbox_counts().values())
        journal_conn.execute(
            _pragma_max_page_count(
                journal_conn.execute("PRAGMA page_count").fetchone()[0]
            )
        )

        def journal_writer(i: int) -> None:
            journal.record_intent(f"full-{i}", "drill", {"pad": "x" * 2000, "i": i})

        ok, err = _fill_until_full(journal_writer)
        assert sum(journal.outbox_counts().values()) == base_total + ok, (
            "失败的意图不得落库"
        )
        detail["outbox"] = {"writes_ok": ok, "error": str(err)}
        journal_conn.execute(_pragma_max_page_count(_MAX_SQLITE_PAGES))
        assert journal.record_intent("full-recovered", "drill", {"ok": True}) is True
        detail["outbox"]["recovered"] = True
        print(f"  outbox: 写入 {ok} 条后触发 {err}；恢复后可继续写")
        journal.close()

        # ---------- window ----------
        with _capture_sqlite_connections() as conns:
            windows = WindowLedger(Path(tmpdir) / "schedule.db")
        window_conn = conns[-1]
        base_total = sum(windows.counts("drill").values())
        window_conn.execute(
            _pragma_max_page_count(
                window_conn.execute("PRAGMA page_count").fetchone()[0]
            )
        )

        def window_writer(i: int) -> None:
            key = f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}.000"
            windows.begin_window("drill", key)
            windows.complete_window("drill", key, {"pad": "x" * 2000})

        ok, err = _fill_until_full(window_writer)
        assert sum(windows.counts("drill").values()) >= base_total + ok, (
            "窗口计数不得丢失"
        )
        detail["window"] = {"writes_ok": ok, "error": str(err)}
        window_conn.execute(_pragma_max_page_count(_MAX_SQLITE_PAGES))
        assert windows.begin_window("drill", "2026-02-01T00:00:00.000") == "new"
        detail["window"]["recovered"] = True
        print(f"  window: 写入 {ok} 条后触发 {err}；恢复后可继续写")
        windows.close()

    # ---------- 消费入口 fail-closed：台账不可用时不得执行、不得 ACK ----------
    # 说明：这里用“关闭连接”制造台账不可用，属于与 ENOSPC 不同的故障类；
    # ENOSPC 本身已由上面三类台账的真实 SQLITE_FULL 覆盖。
    with tempfile.TemporaryDirectory() as tmpdir:
        journal_path = Path(tmpdir) / "ingest.db"
        fake_redis = MagicMock()
        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            consumer = RedisConsumerTask(
                redis_url="redis://localhost:6379/0", journal_path=journal_path
            )
        assert consumer._journal is not None
        consumer._journal.close()  # 台账不可用

        dispatched: list[str] = []

        def counting_dispatch(req):
            from task_engine.network.transport import RunResult

            dispatched.append(req.request_id)
            return RunResult(request_id=req.request_id, status="done")

        fake_redis.xreadgroup.return_value = [
            (
                "task_engine:run_requests",
                [
                    (
                        "msg-full",
                        {
                            "json": json.dumps(
                                {
                                    "class_path": "task_engine.tasks.counter_task.CounterTask",
                                    "kwargs": {},
                                    "request_id": "req-full",
                                }
                            )
                        },
                    )
                ],
            )
        ]
        raised = None
        with patch("task_engine.network.transport.dispatch", counting_dispatch):
            try:
                consumer.run_once()
            except TransientDeliveryError as exc:
                raised = exc
        assert raised is not None, "台账不可用时必须抛出 TransientDeliveryError"
        assert dispatched == [], "台账不可用时不得执行副作用"
        fake_redis.xack.assert_not_called()
        detail["consumer"] = {
            "fault": "ledger-unavailable",
            "raised": str(raised)[:120],
            "dispatched": len(dispatched),
            "acked": fake_redis.xack.called,
            "note": "ENOSPC 已由三类台账的真实 SQLITE_FULL 覆盖；此处验证消费入口 fail-closed",
        }
        print("  消费入口: 台账不可用 → 不执行、不 ACK（fail-closed）")

    output["disk_full"] = {
        "passed": True,
        "evidence_level": "real-sqlite-full",
        "detail": detail,
    }
    print("  PASS")
    return True


# ================================================================== 时钟跳变
class _FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now


class _ClockedTimedTask(TimedTask):
    """只覆盖 ``_now()`` 注入时钟，不读写任何窗口内部状态。

    与生产路径一致：配置了 ``timezone`` 时把 tzinfo 解析为 ZoneInfo，
    这样 DST 期间 ``replace()`` 得到的偏移按目标日期计算，而非沿用切换前的偏移。
    """

    def __init__(self, *, clock: _FakeClock, **kwargs: Any) -> None:
        self._clock = clock  # 必须在 super().__init__ 之前：构造期会调用 _now()
        super().__init__(**kwargs)

    def _now(self) -> datetime:
        now = self._clock.now
        if self._tz is not None:
            return now.replace(tzinfo=self._tz)
        return now


def drill_clock_jump(output: dict[str, Any]) -> bool:
    """INV-23：真实时钟跳变（回拨 / 跨多窗口 / DST）下窗口仍幂等。"""
    print("=== 时钟跳变场景（注入式时钟）===")
    metrics: dict[str, Any] = {}

    with tempfile.TemporaryDirectory() as tmpdir:
        ledger = str(Path(tmpdir) / "schedule.db")
        clock = _FakeClock(datetime(2026, 1, 1, 14, 10))
        task = _ClockedTimedTask(
            clock=clock,
            schedule="hourly",
            minute_offset=30,
            ledger_path=ledger,
            label="clock",
        )
        try:
            next_fire = task.snapshot()["schedule"]["next_fire_at"]
            assert "14:30" in next_fire, f"下一窗口应为 14:30，实际 {next_fire}"

            # 1) 未到期不触发
            clock.now = datetime(2026, 1, 1, 14, 29)
            assert task._should_execute() is False, "未到期不得触发"
            print("  14:29 未到期: 不触发")
            metrics["not_due_before_window"] = True

            # 2) 到点触发
            clock.now = datetime(2026, 1, 1, 14, 30)
            assert task._should_execute() is True
            first = task.execute_once()
            assert "14:30" in first["fire_id"], first
            print(f"  14:30 触发: fire_id={first['fire_id']}")
            metrics["first_fire_id"] = first["fire_id"]

            # 3) 时钟回拨 40 分钟：不得重复触发
            clock.now = datetime(2026, 1, 1, 13, 50)
            assert task._should_execute() is False, "时钟回拨不得触发"
            print("  回拨到 13:50: 不触发")
            metrics["backward_jump_no_fire"] = True

            # 4) 向前跳跃跨 3 个窗口：collapse 只执行最近窗口，其余标 skipped
            clock.now = datetime(2026, 1, 1, 17, 35)
            assert task._should_execute() is True
            jumped = task.execute_once()
            assert "17:30" in jumped["fire_id"], jumped
            assert jumped["missed_windows"] == 2, (
                f"应错过 2 个窗口，实际 {jumped['missed_windows']}"
            )
            print(
                f"  跳到 17:35: 执行 {jumped['fire_id']}，错过 {jumped['missed_windows']} 个"
            )
            metrics["forward_jump_fire_id"] = jumped["fire_id"]
            metrics["missed_windows"] = jumped["missed_windows"]

            counts_ledger = WindowLedger(ledger)
            counts = counts_ledger.counts(f"{task.name}/clock")
            counts_ledger.close()
            metrics["ledger_after_jump"] = counts
            assert counts["applied"] == 2, f"应已应用 2 个窗口，实际 {counts}"
            assert counts["skipped"] == 2, f"应跳过 2 个窗口，实际 {counts}"
            print(f"  台账: applied={counts['applied']} skipped={counts['skipped']}")
        finally:
            task.stop()

        # 5) 重启后重投同一窗口：只重放、不重复执行
        clock2 = _FakeClock(datetime(2026, 1, 1, 17, 29))
        task2 = _ClockedTimedTask(
            clock=clock2,
            schedule="hourly",
            minute_offset=30,
            ledger_path=ledger,
            label="clock",
        )
        try:
            next_fire = task2.snapshot()["schedule"]["next_fire_at"]
            assert "17:30" in next_fire, f"重启后下一窗口应为 17:30，实际 {next_fire}"
            clock2.now = datetime(2026, 1, 1, 17, 30)
            assert task2._should_execute() is True
            replay = task2.execute_once()
            assert replay.get("skipped") is True, f"已应用窗口必须跳过，实际 {replay}"
            assert replay.get("reason") == "already_applied", replay
            print("  重启重投 17:30: skipped=already_applied")
            metrics["restart_replay"] = {"skipped": True, "reason": "already_applied"}
        finally:
            task2.stop()

        # 6) DST 春季跳变：02:30 不存在 → 顺延到 03:30
        clock3 = _FakeClock(datetime(2026, 3, 7, 12, 0))
        dst_task = _ClockedTimedTask(
            clock=clock3,
            schedule="daily",
            custom_hour=2,
            custom_minute=30,
            timezone="America/New_York",
            ledger_path=str(Path(tmpdir) / "dst.db"),
            label="dst",
        )
        try:
            next_fire = dst_task.snapshot()["schedule"]["next_fire_at"]
            assert next_fire is not None
            parsed = datetime.fromisoformat(next_fire)
            assert (parsed.hour, parsed.minute) == (3, 30), (
                f"DST 跳过窗口应顺延到 03:30，实际 {next_fire}"
            )
            print(f"  DST 2026-03-08: 02:30 不存在 → 顺延到 {next_fire}")
            metrics["dst_next_fire_at"] = next_fire
        finally:
            dst_task.stop()

    output["clock_jump"] = {
        "passed": True,
        "evidence_level": "injected-clock",
        "detail": metrics,
    }
    print("  PASS")
    return True


# ================================================================== 主流程
def main() -> int:
    parser = argparse.ArgumentParser(description="故障注入演练")
    parser.add_argument(
        "--output",
        default="task_io_logs/drill/fault_injection.json",
        help="输出证据文件路径",
    )
    args = parser.parse_args()

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "scenarios": {},
        "all_passed": True,
    }

    scenarios = [
        ("sigkill", drill_sigkill),
        ("network_partition", drill_network_partition),
        ("disk_full", drill_disk_full),
        ("clock_jump", drill_clock_jump),
    ]

    for name, func in scenarios:
        try:
            if not func(output["scenarios"]):
                output["all_passed"] = False
        except Exception as exc:  # noqa: BLE001 - 演练证据必须记录任何失败
            print(f"  FAIL: {type(exc).__name__}: {exc}")
            output["scenarios"][name] = {
                "passed": False,
                "error": f"{type(exc).__name__}: {exc}",
            }
            output["all_passed"] = False

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
