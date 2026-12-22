"""任务 6 — 定时任务（cron-like 或 固定间隔）。

两种模式：
  ① cron-like — 在整分钟 / 整点 / 特定时间点触发（schedule 枚举）
  ② 固定间隔 — 每 interval 秒跑一次，永不停止（interval 参数）

零外部依赖（只用 datetime）。
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta

from task_engine import ThreadService


# cron-like 触发频率枚举
class Schedule:
    EVERY_MINUTE = "every_minute"  # 整分钟 :00
    EVERY_5_MINUTES = "every_5_minutes"  # :00, :05, :10, ...
    HOURLY = "hourly"  # 整点 HH:00:00
    DAILY = "daily"  # 每天 00:00:00


class TimedTask(ThreadService):
    """定时任务 — 两种模式合一。

    用法 A — cron-like（默认）::

        TimedTask(schedule=Schedule.EVERY_MINUTE)   # 每整分钟触发一次
        TimedTask(schedule=Schedule.HOURLY, minute_offset=30)  # 每小时 :30 分
        TimedTask(schedule=Schedule.DAILY, custom_hour=3)      # 每天凌晨 3 点

    用法 B — 固定间隔不停跑::

        TimedTask(interval=2.0)                      # 每 2 秒跑一次
        TimedTask(interval=10.0, label="heartbeat") # 监控心跳，每 10 秒
    """

    name = "timed"

    def __init__(
        self,
        *,
        # ---- cron-like 参数 ----
        schedule: str = Schedule.EVERY_MINUTE,
        custom_hour: int = 0,  # daily 时指定小时
        minute_offset: int = 0,  # hourly 时指定分钟偏移
        min_trigger_gap: float = 5.0,  # 防重复触发阈值（秒）
        # ---- 固定间隔参数 ----
        interval: float | None = None,  # 不为 None 时 → 固定间隔模式
        # ---- 通用 ----
        label: str = "timed",  # 标识，last_result / 日志里用
        **kwargs,
    ):
        super().__init__(**kwargs)

        self._interval = interval  # None → cron-like, 有值 → 固定间隔
        self._schedule = schedule
        self._custom_hour = custom_hour
        self._minute_offset = minute_offset
        self._min_trigger_gap = min_trigger_gap
        self._label = label

        # 固定间隔模式自动把防重复阈值设为 interval 本身（确保每轮都跑）
        if self._interval is not None:
            self._min_trigger_gap = max(self._interval, 0.05)

        self._last_trigger_ts: float | None = None
        self._trigger_count = 0

    # ------------------------------------------------------------- 调度核心
    def _next_trigger(self) -> datetime:
        """计算 cron-like 模式下的下一个触发时刻。"""
        now = datetime.now().replace(microsecond=0)

        if self._schedule == Schedule.EVERY_MINUTE:
            next_t = now.replace(second=0) + timedelta(minutes=1)
        elif self._schedule == Schedule.EVERY_5_MINUTES:
            bucket = (now.minute // 5 + 1) * 5
            next_t = now.replace(minute=bucket % 60, second=0)
            if bucket >= 60:
                next_t += timedelta(hours=1)
        elif self._schedule == Schedule.HOURLY:
            next_t = now.replace(minute=self._minute_offset, second=0) + timedelta(
                hours=1
            )
        elif self._schedule == Schedule.DAILY:
            next_t = now.replace(
                hour=self._custom_hour, minute=0, second=0
            ) + timedelta(days=1)
        else:
            next_t = now.replace(second=0) + timedelta(minutes=1)

        return next_t

    # ------------------------------------------------------------- idle_seconds
    def idle_seconds(self) -> float:
        """决定下一次 run_once 之前 sleep 多久。

        固定间隔模式 → 直接返回 interval
        cron-like 模式 → 返回"到下一个触发时刻还有多少秒"（最小 0.5s 防空转）
        """
        if self._interval is not None:
            return max(self._interval, 0.05)
        next_t = self._next_trigger()
        return max((next_t - datetime.now()).total_seconds(), 0.5)

    # ------------------------------------------------------------- 执行
    def run_once(self):
        """每次引擎 wake 都会调用；内部判断是否真到了触发条件。"""
        now_ts = time.time()

        # cron-like 模式才有"防重复触发"检查；固定间隔模式 interval 本身就保证了
        if self._interval is None and self._last_trigger_ts is not None:
            elapsed = now_ts - self._last_trigger_ts
            if elapsed < self._min_trigger_gap:
                self.logger.debug(
                    "timed[%s]: skip (last_trigger=%.0fs ago)", self._label, elapsed
                )
                return

        # 真正触发
        self._last_trigger_ts = now_ts
        self._trigger_count += 1

        if self._interval is not None:
            # 固定间隔模式
            self.last_result = {
                "mode": "interval",
                "triggered_at": datetime.now().isoformat(timespec="seconds"),
                "interval_s": self._interval,
                "trigger_count": self._trigger_count,
                "label": self._label,
            }
            self.logger.info(
                "timed[%s]: triggered (interval=%.1fs, count=%d)",
                self._label,
                self._interval,
                self._trigger_count,
            )
        else:
            # cron-like 模式
            next_t = self._next_trigger()
            self.last_result = {
                "mode": "cron",
                "triggered_at": datetime.now().isoformat(timespec="seconds"),
                "next_schedule": next_t.isoformat(timespec="seconds"),
                "schedule_type": self._schedule,
                "trigger_count": self._trigger_count,
                "label": self._label,
            }
            self.logger.info(
                "timed[%s]: triggered (%s) — next=%s",
                self._label,
                self._schedule,
                next_t.strftime("%H:%M:%S"),
            )
