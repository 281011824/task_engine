"""ProcessService（进程隔离执行）的关键路径契约。

此前该文件覆盖率约 13%，意味着"任务崩溃不带走引擎"这条承诺基本靠阅读代码
保证。这里只锁三条最要紧的行为：正常执行、崩溃后被重拉、卡死能被强杀。
"""

from __future__ import annotations

import logging
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.process_service import (  # noqa: E402
    ErrorBudget,
    ErrorBudgetPolicy,
    ProcessService,
)

_HEADER = "from task_engine import ThreadService\n"


def _write_task(tmp_path: Path, filename: str, body: str) -> str:
    path = tmp_path / filename
    path.write_text(_HEADER + body, encoding="utf-8")
    return str(path)


def _wait(predicate, timeout: float = 10.0, interval: float = 0.1) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_runs_task_in_child_process(tmp_path: Path) -> None:
    file_path = _write_task(
        tmp_path,
        "quick_task.py",
        """
class QuickTask(ThreadService):
    name = "quick_proc"

    def run_once(self):
        # 子进程直接调 execute_once()，结果要靠 last_result 回传
        self.last_result = {"ok": True}
        return self.last_result

    def idle_seconds(self):
        return 0.1
""",
    )
    svc = ProcessService(
        name="quick",
        file_path=file_path,
        class_name="QuickTask",
        idle_seconds=0.1,
        start_timeout=20.0,
        heartbeat_timeout=20.0,
        log_level=logging.WARNING,
    )
    try:
        assert svc.start() is True
        assert svc.alive is True
        assert isinstance(svc.pid, int)

        assert _wait(lambda: svc.snapshot()["runs"] >= 1), svc.snapshot()
        assert svc.snapshot()["last_result"] == {"ok": True}
        assert svc.snapshot()["mode"] == "process"
    finally:
        svc.stop()
    assert svc.alive is False


def test_future_timed_task_does_not_run_on_process_wakeup() -> None:
    # 目标窗口固定在约两分钟后；旧实现启动即执行，60 秒唤醒还会重复执行。
    now = datetime.now()
    svc = ProcessService(
        name="future-timed",
        class_path="task_engine.tasks.timed_task.TimedTask",
        kwargs={"schedule": "hourly", "minute_offset": (now.minute + 2) % 60},
        idle_seconds=0.1,
        start_timeout=20.0,
        heartbeat_timeout=20.0,
        log_level=logging.WARNING,
    )
    try:
        assert svc.start() is True
        time.sleep(0.6)
        assert svc.snapshot()["runs"] == 0
        assert svc.snapshot()["last_result"] is None
    finally:
        svc.stop()


def test_crashed_child_is_restarted(tmp_path: Path) -> None:
    file_path = _write_task(
        tmp_path,
        "boom_task.py",
        """
import os


class BoomTask(ThreadService):
    name = "boom_proc"

    def run_once(self):
        os._exit(7)

    def idle_seconds(self):
        return 0.05
""",
    )
    svc = ProcessService(
        name="boom",
        file_path=file_path,
        class_name="BoomTask",
        idle_seconds=0.05,
        max_restarts=2,
        start_timeout=20.0,
        heartbeat_timeout=10.0,
        log_level=logging.WARNING,
    )
    try:
        assert svc.start() is True
        # 崩溃 → 监督循环按 2^1 秒退避重拉
        assert _wait(lambda: svc.snapshot()["restarts"] >= 1, timeout=15.0), (
            svc.snapshot()
        )
        assert "exited unexpectedly" in (svc.snapshot()["last_error"] or "")
    finally:
        svc.stop()


def test_stop_kills_hung_child_within_timeout(tmp_path: Path) -> None:
    file_path = _write_task(
        tmp_path,
        "slow_task.py",
        """
import time


class SlowTask(ThreadService):
    name = "slow_proc"

    def run_once(self):
        time.sleep(30)

    def idle_seconds(self):
        return 0.1
""",
    )
    svc = ProcessService(
        name="slow",
        file_path=file_path,
        class_name="SlowTask",
        idle_seconds=0.1,
        stop_timeout=1.0,
        start_timeout=20.0,
        heartbeat_timeout=60.0,
        log_level=logging.WARNING,
    )
    try:
        assert svc.start() is True
        started = time.time()
        svc.stop()
        elapsed = time.time() - started
        # stop_timeout=1 → join 1s + terminate join 2s，不应卡住整段 30s 睡眠
        assert elapsed < 6.0, elapsed
        assert svc.alive is False
        # stop() 收尾会摘掉子进程句柄（exitcode 由监督线程在子进程先死时才回填，
        # 强制终止这条路径上它是 None，不作为契约断言）
        assert svc.pid is None
    finally:
        svc.stop()


def test_error_budget_window_and_total_budget() -> None:
    with pytest.raises(ValueError, match="error_window_seconds"):
        ErrorBudgetPolicy(window_seconds=0)
    with pytest.raises(ValueError, match="max_errors_per_window"):
        ErrorBudgetPolicy(max_errors_per_window=0)
    with pytest.raises(ValueError, match="max_total_errors"):
        ErrorBudgetPolicy(total_budget=0)

    windowed = ErrorBudget(
        ErrorBudgetPolicy(window_seconds=60.0, max_errors_per_window=2, total_budget=10)
    )
    assert windowed.record_error(now=100.0) == (False, "")
    assert windowed.record_error(now=110.0) == (False, "")
    exhausted, reason = windowed.record_error(now=120.0)
    assert exhausted is True
    assert "窗口" in reason and "上限 2" in reason
    assert windowed.total == 3 and windowed.window_count == 3

    # 超出窗口的历史异常被滑出，但生命周期总预算仍持续累计
    sliding = ErrorBudget(
        ErrorBudgetPolicy(window_seconds=60.0, max_errors_per_window=1, total_budget=2)
    )
    assert sliding.record_error(now=0.0) == (False, "")
    assert sliding.record_error(now=61.0) == (False, "")
    exhausted, reason = sliding.record_error(now=122.0)
    assert exhausted is True
    assert "总预算 2" in reason
    assert sliding.total == 3


def test_crash_loop_halts_after_error_budget_and_does_not_restart(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    file_path = _write_task(
        tmp_path,
        "always_boom.py",
        """
class AlwaysBoom(ThreadService):
    name = "always_boom_proc"

    def run_once(self):
        raise RuntimeError("always failing task")

    def idle_seconds(self):
        return 0.05
""",
    )
    svc = ProcessService(
        name="always-boom",
        file_path=file_path,
        class_name="AlwaysBoom",
        idle_seconds=0.05,
        max_restarts=10,
        error_window_seconds=10.0,
        max_errors_per_window=1,
        max_total_errors=5,
        start_timeout=20.0,
        heartbeat_timeout=20.0,
        log_level=logging.WARNING,
    )
    try:
        with caplog.at_level(logging.ERROR, logger="task_engine.core.process_service"):
            assert svc.start() is True
            # 第 1 次异常退避 2s；窗口内第 2 次异常触发停止（不再重启子进程）
            assert _wait(lambda: svc.snapshot()["halted"], timeout=15.0), svc.snapshot()
            assert _wait(lambda: not svc.alive, timeout=5.0), svc.snapshot()
            snapshot = svc.snapshot()
            assert snapshot["halted"] is True
            assert snapshot["restarts"] == 0
            assert "error budget exhausted" in (snapshot["last_error"] or "")
            assert snapshot["halt_reason"]
            assert snapshot["errors"] >= 2
        assert any("halted" in record.message for record in caplog.records)
    finally:
        svc.stop()


def test_manual_start_resets_halted_flag(tmp_path: Path) -> None:
    # 仅验证启动前清空 halted 状态，不引入真实崩溃等待
    svc = ProcessService(
        name="reset-halted",
        class_path="task_engine.tasks.timed_task.TimedTask",
        kwargs={"schedule": "hourly", "minute_offset": 2},
        idle_seconds=0.1,
        start_timeout=20.0,
        heartbeat_timeout=20.0,
        log_level=logging.WARNING,
    )
    svc._halted = True
    svc._halt_reason = "previous budget exhausted"
    try:
        assert svc.start() is True
        snapshot = svc.snapshot()
        assert snapshot["halted"] is False
        assert snapshot["halt_reason"] is None
    finally:
        svc.stop()
