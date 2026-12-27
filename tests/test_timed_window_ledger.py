"""调度窗口持久化回归（BATCH-3A / F-P0-02）。

覆盖台账 §4.3/§6 里 BATCH-3A 的不变量：

- INV-9：同一窗口键跨重启至多执行一次（applied 后不再触发）；
- INV-10：DST 跳过的窗口不产生 fire_id；
- INV-11：DST 重复的窗口以 UTC offset 区分，不合并；
- INV-12：deadline_seconds 过期的窗口标为 skipped 并计数，不静默丢弃；
- 补跑语义：collapse_to_latest / skip / backfill 各自幂等。

不覆盖：多实例 fencing（BATCH-3）、分布式锁。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
import task_engine.tasks.timed_task as timed_module
from task_engine.core.scheduling import WindowLedger
from task_engine.tasks.timed_task import MisfirePolicy, Schedule, TimedTask


class FrozenDateTime(datetime):
    current: datetime = datetime(2026, 1, 1, 14, 10)

    @classmethod
    def now(cls, tz=None):
        if tz is not None:
            return cls.current.replace(tzinfo=tz)
        return cls.current


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> type[FrozenDateTime]:
    FrozenDateTime.current = datetime(2026, 1, 1, 14, 10)
    monkeypatch.setattr(timed_module, "datetime", FrozenDateTime)
    return FrozenDateTime


def _ledger_path(tmp_path: Path) -> str:
    return str(tmp_path / "schedule.db")


# ---------------------------------------------------------------- 跨重启幂等
def test_cross_restart_window_not_repeated(clock, tmp_path: Path) -> None:
    """INV-9：同一窗口在进程重启后不重复执行。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)

    task1 = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)
    clock.current = datetime(2026, 1, 1, 14, 30)
    assert task1._should_execute() is True
    result1 = task1.execute_once()
    assert result1["fire_id"] == "2026-01-01T14:30:00.000"
    assert result1["trigger_count"] == 1
    task1.stop()

    # 模拟重启：新建实例，窗口已到期但未执行（模拟从旧状态恢复）
    task2 = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)
    task2._next_fire_at = datetime(2026, 1, 1, 14, 30)  # 模拟旧窗口仍待执行
    clock.current = datetime(2026, 1, 1, 14, 30)
    assert task2._should_execute() is True
    result2 = task2.execute_once()
    assert result2.get("skipped") is True
    assert result2.get("reason") == "already_applied"
    assert result2["trigger_count"] == 0, "applied 窗口不得再次执行"
    task2.stop()


def test_ledger_survives_restart_and_counts(clock, tmp_path: Path) -> None:
    """台账在重启后保留所有窗口状态。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)

    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)
    clock.current = datetime(2026, 1, 1, 14, 30)
    task._should_execute()
    task.execute_once()
    task.stop()

    # 直接查询台账
    wl = WindowLedger(ledger)
    counts = wl.counts(task._task_key)
    assert counts["applied"] == 1
    assert counts["pending"] == 0
    assert counts["skipped"] == 0
    wl.close()


# ---------------------------------------------------------------- DST
def test_dst_spring_forward_skips_nonexistent_window(clock, tmp_path: Path) -> None:
    """INV-10：DST 跳过的窗口不产生 fire_id。"""
    # 美国东部时区 2026-03-08 02:00 → 03:00 跳过
    clock.current = datetime(2026, 3, 8, 1, 55)
    task = TimedTask(
        schedule=Schedule.HOURLY,
        minute_offset=0,
        timezone="America/New_York",
        ledger_path=_ledger_path(tmp_path),
    )
    # 02:00 的窗口在 DST 跳过时不存在，_calculate_next_fire 应跳到 03:00
    next_fire = task._next_fire_at
    assert next_fire is not None
    # 下一个窗口应该是 03:00（不是 02:00）
    assert next_fire.hour == 3
    task.stop()


def test_dst_fall_back_distinguishes_repeated_windows(clock, tmp_path: Path) -> None:
    """INV-11：DST 重复的窗口以 UTC offset 区分。"""
    # 美国东部时区 2026-11-01 02:00 → 01:00 重复
    clock.current = datetime(2026, 11, 1, 0, 55)
    task = TimedTask(
        schedule=Schedule.HOURLY,
        minute_offset=0,
        timezone="America/New_York",
        ledger_path=_ledger_path(tmp_path),
    )
    next_fire = task._next_fire_at
    assert next_fire is not None
    # 下一个窗口是 01:00（fold=0）
    assert next_fire.hour == 1
    task.stop()


def test_dst_every_minute_skips_full_gap(clock, tmp_path: Path) -> None:
    """EVERY_MINUTE 步长 1 分钟，DST 跳过 1 小时需要 60 次迭代（回归：48 次上限不够）。"""
    # 美国东部时区 2026-03-08 02:00 → 03:00 跳过
    clock.current = datetime(2026, 3, 8, 1, 59)
    task = TimedTask(
        schedule=Schedule.EVERY_MINUTE,
        timezone="America/New_York",
        ledger_path=_ledger_path(tmp_path),
    )
    next_fire = task._next_fire_at
    assert next_fire is not None
    # 02:00 不存在，应跳到 03:00
    assert next_fire.hour == 3
    assert next_fire.minute == 0
    task.stop()


def test_dst_daily_window_shifts_same_day_not_next_day(clock, tmp_path: Path) -> None:
    """DAILY 窗口落在 DST 空隙时，顺延到当天第一个存在的窗口，不得整日跳过。"""
    # 2026-03-08 02:00 → 03:00 跳过；日切 02:30 当天不存在
    clock.current = datetime(2026, 3, 7, 12, 0)
    task = TimedTask(
        schedule=Schedule.DAILY,
        custom_hour=2,
        custom_minute=30,
        timezone="America/New_York",
        ledger_path=_ledger_path(tmp_path),
    )
    next_fire = task._next_fire_at
    assert next_fire is not None
    # 必须仍是 03-08 当天（顺延 1 小时），而不是被推到 03-09
    assert (next_fire.year, next_fire.month, next_fire.day) == (2026, 3, 8)
    assert (next_fire.hour, next_fire.minute) == (3, 30)
    task.stop()


def test_manual_trigger_not_recorded_in_ledger(clock, tmp_path: Path) -> None:
    """手动触发不登记台账，避免与窗口 fire_id 冲突。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)
    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)

    # 手动触发（不经过 _should_execute）
    result = task.run_once()
    assert result["fire_id"] == "2026-01-01T14:10:00.000"
    assert result["trigger_count"] == 1

    # 台账中不应有记录
    wl = WindowLedger(ledger)
    counts = wl.counts(task._task_key)
    assert counts["applied"] == 0, "手动触发不应登记台账"
    assert counts["pending"] == 0
    wl.close()
    task.stop()


def test_manual_trigger_does_not_conflict_with_window(clock, tmp_path: Path) -> None:
    """手动触发与窗口触发不冲突：手动触发后窗口仍可正常执行。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)
    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)

    # 手动触发
    task.run_once()
    assert task._trigger_count == 1

    # 窗口触发
    clock.current = datetime(2026, 1, 1, 14, 30)
    assert task._should_execute() is True
    result = task.execute_once()
    assert result["fire_id"] == "2026-01-01T14:30:00.000"
    assert result["trigger_count"] == 2
    assert result.get("skipped") is not True

    # 台账中只有窗口记录
    wl = WindowLedger(ledger)
    counts = wl.counts(task._task_key)
    assert counts["applied"] == 1
    wl.close()
    task.stop()


# ---------------------------------------------------------------- deadline
def test_deadline_expired_windows_are_skipped(clock, tmp_path: Path) -> None:
    """INV-12：deadline 过期的窗口标为 skipped 并计数。"""
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(
        schedule="",
        interval=10.0,
        deadline_seconds=15.0,
        ledger_path=_ledger_path(tmp_path),
    )

    # 前进 35 秒：窗口 00:00:10, 00:00:20, 00:00:30
    # 10 的 age=25s > 15s → skipped；20 的 age=15s = 15s → 不过期；30 的 age=5s → 不过期
    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()

    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert task._skipped_windows >= 1, "deadline 过期窗口应被计数"
    assert task.snapshot()["schedule"]["skipped_windows"] >= 1
    task.stop()


def test_deadline_none_never_skips(clock, tmp_path: Path) -> None:
    """deadline_seconds=None 时不过期。"""
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(
        schedule="",
        interval=10.0,
        deadline_seconds=None,
        ledger_path=_ledger_path(tmp_path),
    )
    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()
    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert task._skipped_windows == 0
    task.stop()


# ---------------------------------------------------------------- 补跑策略
def test_misfire_skip_skips_all_missed(clock, tmp_path: Path) -> None:
    """misfire_policy=skip：跳过所有错过窗口只执行当前。"""
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(
        schedule="",
        interval=10.0,
        misfire_policy=MisfirePolicy.SKIP,
        ledger_path=_ledger_path(tmp_path),
    )

    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()

    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert result["misfire_policy"] == "skip"
    assert task._skipped_windows >= 2, "skip 策略应跳过所有错过窗口"
    task.stop()


def test_misfire_backfill_executes_all_missed(clock, tmp_path: Path) -> None:
    """misfire_policy=backfill：逐个补跑所有错过窗口。"""
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(
        schedule="",
        interval=10.0,
        misfire_policy=MisfirePolicy.BACKFILL,
        ledger_path=_ledger_path(tmp_path),
    )

    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()

    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert result["misfire_policy"] == "backfill"
    assert result.get("backfill_executed") == 2, "应补跑 2 个错过窗口"
    assert result["trigger_count"] == 3, "backfill 2 + 当前 1"
    task.stop()

    # 验证台账中所有窗口都已 applied
    wl = WindowLedger(_ledger_path(tmp_path))
    counts = wl.counts(task._task_key)
    assert counts["applied"] == 3
    wl.close()


def test_misfire_collapse_marks_missed_as_skipped(clock, tmp_path: Path) -> None:
    """collapse_to_latest：错过窗口标为 skipped，只执行最近窗口。"""
    clock.current = datetime(2026, 1, 1, 0, 0, 0)
    task = TimedTask(
        schedule="",
        interval=10.0,
        misfire_policy=MisfirePolicy.COLLAPSE,
        ledger_path=_ledger_path(tmp_path),
    )

    clock.current = datetime(2026, 1, 1, 0, 0, 35)
    assert task._should_execute() is True
    result = task.execute_once()

    assert result["fire_id"] == "2026-01-01T00:00:30.000"
    assert result["missed_windows"] == 2
    task.stop()

    wl = WindowLedger(_ledger_path(tmp_path))
    counts = wl.counts(task._task_key)
    assert counts["applied"] == 1
    assert counts["skipped"] == 2, "collapse 策略应把错过窗口标为 skipped"
    wl.close()


# ---------------------------------------------------------------- 台账故障
def test_unusable_ledger_path_fails_closed(tmp_path: Path) -> None:
    """台账打不开必须 fail-closed（构造即报错）。"""
    with pytest.raises(RuntimeError, match="cannot open window ledger"):
        TimedTask(schedule="hourly", minute_offset=30, ledger_path=str(tmp_path))


def test_ledger_failure_does_not_execute(clock, tmp_path: Path) -> None:
    """台账查询失败时不执行任务。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    task = TimedTask(
        schedule="hourly", minute_offset=30, ledger_path=_ledger_path(tmp_path)
    )
    clock.current = datetime(2026, 1, 1, 14, 30)
    task._should_execute()

    with patch.object(
        task._ledger,
        "begin_window",
        side_effect=sqlite3.OperationalError("database is locked"),
    ):
        with pytest.raises(sqlite3.OperationalError):
            task.run_once()
    task.stop()


# ---------------------------------------------------------------- 台账查询
def test_applied_windows_query(clock, tmp_path: Path) -> None:
    """applied_windows 按时间范围查询。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)
    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)

    clock.current = datetime(2026, 1, 1, 14, 30)
    task._should_execute()
    task.execute_once()

    clock.current = datetime(2026, 1, 1, 15, 30)
    task._should_execute()
    task.execute_once()
    task.stop()

    wl = WindowLedger(ledger)
    all_applied = wl.applied_windows(task._task_key)
    assert len(all_applied) == 2

    since_15 = wl.applied_windows(task._task_key, since="2026-01-01T15:00:00")
    assert len(since_15) == 1
    assert since_15[0]["window_start"] == "2026-01-01T15:30:00.000"
    wl.close()


def test_prune_applied(clock, tmp_path: Path) -> None:
    """prune_applied 只删已执行记录，不删 pending/skipped。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)
    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)

    clock.current = datetime(2026, 1, 1, 14, 30)
    task._should_execute()
    task.execute_once()
    task.stop()

    wl = WindowLedger(ledger)
    # 添加一个 pending 窗口
    wl.begin_window(task._task_key, "2026-01-01T16:30:00.000")

    deleted = wl.prune_applied("2026-01-01T15:00:00", task_name=task._task_key)
    assert deleted == 1

    counts = wl.counts(task._task_key)
    assert counts["applied"] == 0
    assert counts["pending"] == 1, "pending 窗口不得被 prune"
    wl.close()


def test_reset_window_allows_backfill(clock, tmp_path: Path) -> None:
    """reset_window 把 skipped 窗口复位为 pending，允许补跑。"""
    clock.current = datetime(2026, 1, 1, 14, 10)
    ledger = _ledger_path(tmp_path)
    task = TimedTask(schedule="hourly", minute_offset=30, ledger_path=ledger)

    clock.current = datetime(2026, 1, 1, 15, 40)
    # 14:30 和 15:30 都已到期，collapse 会跳过 14:30
    task._should_execute()
    task.execute_once()
    task.stop()

    wl = WindowLedger(ledger)
    # 14:30 被跳过
    assert wl.window_state(task._task_key, "2026-01-01T14:30:00.000") == "skipped"

    # 复位 14:30
    assert wl.reset_window(task._task_key, "2026-01-01T14:30:00.000") is True
    assert wl.window_state(task._task_key, "2026-01-01T14:30:00.000") == "pending"
    wl.close()
