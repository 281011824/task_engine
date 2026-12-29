"""任务 6 — 定时任务（cron-like 或固定间隔）。

调度语义：
- 执行循环先询问 ``_should_execute``，未到期只等待，不执行业务；
- 每小时/每天选择最近的未来窗口，不跳过尚未到达的当次窗口；
- 进程或暂停导致错过多个窗口时，按 ``misfire_policy`` 处理：
  ``collapse_to_latest``（默认）跳过旧窗口、只执行最近一个已到期窗口；
  ``skip`` 跳过所有错过窗口只执行当前；
  ``backfill`` 逐个补跑所有错过窗口（每个独立幂等）；
- 配置 ``ledger_path`` 时用持久窗口台账保证跨重启 exactly-once；
  未配置时仅进程内去重，日志显式告警；
- 显式 ``timezone`` 时用 ``zoneinfo`` 处理 DST：跳过的窗口不产生 fire_id，
  重复的窗口以 UTC offset 区分；
- ``deadline_seconds`` 过期的窗口标为 ``skipped`` 并计数，不静默丢弃。
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from task_engine import TaskParams, ThreadService
from task_engine.core.scheduling import WindowLedger

log = logging.getLogger(__name__)


class Schedule:
    """内置周期调度枚举（每分钟/5 分钟/每小时/每日等）。"""

    EVERY_MINUTE = "every_minute"
    EVERY_5_MINUTES = "every_5_minutes"
    HOURLY = "hourly"
    DAILY = "daily"


class MisfirePolicy:
    """错失窗口处理策略：合并到最新、跳过或回补。"""

    COLLAPSE = "collapse_to_latest"
    SKIP = "skip"
    BACKFILL = "backfill"


@dataclass(frozen=True)
class TimedParams(TaskParams):
    """周期任务参数：schedule、自定义时分与错失策略。"""

    schedule: str = Schedule.EVERY_MINUTE
    custom_hour: int = 0
    custom_minute: int = 0
    minute_offset: int = 0
    min_trigger_gap: float = 5.0
    interval: float | None = None
    label: str = "timed"
    timezone: str | None = None
    deadline_seconds: float | None = None
    misfire_policy: str = MisfirePolicy.COLLAPSE
    ledger_path: str | None = None

    def __post_init__(self) -> None:
        schedules = {
            "",
            Schedule.EVERY_MINUTE,
            Schedule.EVERY_5_MINUTES,
            Schedule.HOURLY,
            Schedule.DAILY,
        }
        if self.schedule not in schedules:
            raise ValueError(f"unsupported schedule: {self.schedule}")
        if self.interval is not None and self.interval <= 0:
            raise ValueError("interval must be > 0")
        if not 0 <= self.custom_hour <= 23:
            raise ValueError("custom_hour must be between 0 and 23")
        if not 0 <= self.custom_minute <= 59:
            raise ValueError("custom_minute must be between 0 and 59")
        if not 0 <= self.minute_offset <= 59:
            raise ValueError("minute_offset must be between 0 and 59")
        if self.min_trigger_gap < 0:
            raise ValueError("min_trigger_gap must be >= 0")
        if not self.label:
            raise ValueError("label must not be empty")
        if self.deadline_seconds is not None and self.deadline_seconds <= 0:
            raise ValueError("deadline_seconds must be > 0")
        policies = {MisfirePolicy.COLLAPSE, MisfirePolicy.SKIP, MisfirePolicy.BACKFILL}
        if self.misfire_policy not in policies:
            raise ValueError(f"unsupported misfire_policy: {self.misfire_policy}")
        if self.timezone is not None:
            try:
                import zoneinfo

                zoneinfo.ZoneInfo(self.timezone)
            except Exception as exc:
                raise ValueError(f"invalid timezone {self.timezone!r}: {exc}") from exc


class TimedTask(ThreadService):
    """通用定时任务：固定间隔或按点触发，到点返回触发时间戳。"""

    name = "timed"
    params_schema = TimedParams

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        params = self.params
        if not isinstance(params, TimedParams):
            raise TypeError("timed requires params_schema=TimedParams")
        self._interval = params.interval
        self._schedule = params.schedule
        self._custom_hour = params.custom_hour
        self._custom_minute = params.custom_minute
        self._minute_offset = params.minute_offset
        self._label = params.label
        self._timezone_name = params.timezone
        self._tz = None
        if self._timezone_name is not None:
            import zoneinfo

            self._tz = zoneinfo.ZoneInfo(self._timezone_name)
        self._deadline_seconds = params.deadline_seconds
        self._misfire_policy = params.misfire_policy
        self._ledger_path = params.ledger_path
        self._ledger: WindowLedger | None = None
        if params.ledger_path is not None:
            try:
                self._ledger = WindowLedger(params.ledger_path)
                self.logger.info(
                    "timed_task: persistent window ledger %s (task=%s)",
                    self._ledger.path,
                    self._task_key,
                )
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise RuntimeError(
                    f"timed_task: cannot open window ledger at {params.ledger_path}: {exc}"
                ) from exc
        else:
            self.logger.warning(
                "timed_task: no ledger_path — cross-restart exactly-once not guaranteed"
            )

        self._trigger_count = 0
        self._next_fire_at: datetime | None = None
        self._pending_fire_id: str | None = None
        self._pending_missed = 0
        self._pending_backfill: list[str] = []
        self._recovery_windows: list[str] = []
        self._last_fire_id: str | None = None
        self._missed_windows = 0
        self._skipped_windows = 0
        self._reset_schedule(self._now())

    # ------------------------------------------------------------ 时间基准
    def _now(self) -> datetime:
        if self._tz is not None:
            return datetime.now(self._tz)
        return datetime.now()

    def _window_iso(self, dt: datetime) -> str:
        """窗口键：带时区信息（如有时），保证 DST 重复窗口可区分。"""
        return dt.isoformat(timespec="milliseconds")

    def _is_valid_local(self, dt: datetime) -> bool:
        """检测本地时间是否真实存在（DST 跳过的窗口不存在）。"""
        if self._tz is None or dt.tzinfo is None:
            return True
        from datetime import timezone as _tz_utc

        utc = dt.astimezone(_tz_utc.utc)
        back = utc.astimezone(self._tz)
        return back.replace(tzinfo=None) == dt.replace(tzinfo=None)

    def _next_valid_window(
        self, candidate: datetime, step_hours: float = 1.0
    ) -> datetime:
        """如果 candidate 在 DST 跳过的区间，向后推进到第一个存在的窗口。

        步长取 ``min(step_hours, 1.0)``：DST 空隙最长 2 小时，用小时级步长就能
        跨过“整段不存在的本地时间”。若按调度周期步进（例如 daily 的 24 小时），
        02:30 落在空隙里会被直接推到第二天，等于整日不执行——对金融日切任务是
        数据缺口，因此这里不跟随调度周期。
        """
        step = timedelta(hours=min(step_hours, 1.0))
        result = candidate
        # DST 跳过最多 2 小时；按最小步长计算最大迭代次数
        max_iterations = max(48, int(2.0 / (step.total_seconds() / 3600.0)) + 2)
        for _ in range(max_iterations):
            if self._is_valid_local(result):
                return result
            result += step
        # 理论上不应到达；fail-loud 而非返回不存在的时间
        raise ValueError(f"cannot find valid local window after {candidate}")

    # ------------------------------------------------------------ 窗口计算
    def _reset_schedule(self, now: datetime) -> None:
        self._next_fire_at = self._calculate_next_fire(now)
        self._pending_fire_id = None
        self._pending_missed = 0
        self._pending_backfill = []

    def _calculate_next_fire(self, now: datetime) -> datetime:
        """选择严格晚于 now 的最近窗口。"""
        if self._interval is not None:
            return now + timedelta(seconds=self._interval)
        if self._schedule == Schedule.EVERY_5_MINUTES:
            minutes = 5 - (now.minute % 5)
            candidate = now.replace(second=0, microsecond=0) + timedelta(
                minutes=minutes
            )
            return self._next_valid_window(candidate, step_hours=5 / 60)
        if self._schedule == Schedule.HOURLY:
            candidate = now.replace(minute=self._minute_offset, second=0, microsecond=0)
            if candidate <= now:
                candidate += timedelta(hours=1)
            return self._next_valid_window(candidate, step_hours=1.0)
        if self._schedule == Schedule.DAILY:
            candidate = now.replace(
                hour=self._custom_hour,
                minute=self._custom_minute,
                second=0,
                microsecond=0,
            )
            if candidate <= now:
                candidate += timedelta(days=1)
            return self._next_valid_window(candidate, step_hours=24.0)

        # EVERY_MINUTE；空 schedule 且未指定 interval 保持整分钟兜底。
        candidate = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
        return self._next_valid_window(candidate, step_hours=1 / 60)

    def _window_seconds(self) -> float:
        if self._interval is not None:
            return self._interval
        return {
            Schedule.EVERY_MINUTE: 60.0,
            Schedule.EVERY_5_MINUTES: 300.0,
            Schedule.HOURLY: 3600.0,
            Schedule.DAILY: 86_400.0,
        }.get(self._schedule, 60.0)

    @property
    def _task_key(self) -> str:
        return f"{self.name}/{self._label}"

    # ------------------------------------------------------------ 到期判定
    def _recover_pending_windows(self, now: datetime) -> bool | None:
        recovered = self._recovery_windows
        self._recovery_windows = []
        valid_ids = self._filter_recovery_windows(now, recovered)
        if not valid_ids:
            return None
        effective_id = valid_ids[-1]
        self._pending_fire_id = effective_id
        self._pending_backfill = valid_ids[:-1]
        self._pending_missed = 0
        try:
            effective_dt = datetime.fromisoformat(effective_id)
        except ValueError:
            effective_dt = now
        if self._next_fire_at is None or effective_dt >= self._next_fire_at:
            self._next_fire_at = effective_dt + timedelta(
                seconds=self._window_seconds()
            )
        return True

    def _filter_recovery_windows(
        self, now: datetime, recovered: list[str]
    ) -> list[str]:
        valid_ids: list[str] = []
        for window_id in recovered:
            try:
                window_dt = datetime.fromisoformat(window_id)
            except ValueError:
                self.logger.error(
                    "timed_task: invalid pending window id %r, skipped", window_id
                )
                continue
            if self._deadline_seconds is not None:
                try:
                    age = (now - window_dt).total_seconds()
                except TypeError:
                    # 时区表示不一致时不误跳，按有效窗口补处理
                    age = 0.0
                if age > self._deadline_seconds:
                    if self._ledger is not None:
                        self._ledger.skip_window(
                            self._task_key,
                            window_id,
                            f"deadline expired on recovery: age={age:.1f}s",
                        )
                    self._skipped_windows += 1
                    continue
            valid_ids.append(window_id)
        return valid_ids

    def _collect_due_windows(
        self, scheduled: datetime, step: float, missed: int, now: datetime
    ) -> list[datetime]:
        due_windows: list[datetime] = []
        for i in range(missed + 1):
            w = scheduled + timedelta(seconds=step * i)
            if w <= now:
                due_windows.append(w)
        return due_windows

    def _filter_expired_due_windows(
        self, now: datetime, due_windows: list[datetime], deadline_seconds: float
    ) -> list[datetime]:
        valid: list[datetime] = []
        for w in due_windows:
            age = (now - w).total_seconds()
            if age > deadline_seconds:
                skipped_ok = True
                if self._ledger is not None:
                    skipped_ok = self._ledger.skip_window(
                        self._task_key,
                        self._window_iso(w),
                        f"deadline expired: age={age:.1f}s > {deadline_seconds}s",
                    )
                if skipped_ok:
                    self._skipped_windows += 1
                self.logger.info(
                    "timed_task: skip window %s (deadline expired, age=%.1fs)",
                    self._window_iso(w),
                    age,
                )
            else:
                valid.append(w)
        return valid

    def _apply_misfire_policy(self, due_windows: list[datetime]) -> datetime:
        if self._misfire_policy == MisfirePolicy.SKIP:
            # 只执行最近窗口，跳过其余
            for w in due_windows[:-1]:
                skipped_ok = True
                if self._ledger is not None:
                    skipped_ok = self._ledger.skip_window(
                        self._task_key,
                        self._window_iso(w),
                        "misfire_policy=skip",
                    )
                if skipped_ok:
                    self._skipped_windows += 1
            effective = due_windows[-1]
            self._pending_backfill = []
        elif self._misfire_policy == MisfirePolicy.BACKFILL:
            # 逐个补跑所有窗口
            effective = due_windows[-1]
            self._pending_backfill = [self._window_iso(w) for w in due_windows[:-1]]
        else:
            # collapse_to_latest：只执行最近窗口，累计错过数
            effective = due_windows[-1]
            self._pending_backfill = []
            for w in due_windows[:-1]:
                if self._ledger is not None:
                    self._ledger.skip_window(
                        self._task_key,
                        self._window_iso(w),
                        "misfire_policy=collapse_to_latest",
                    )
        return effective

    def _should_execute(self) -> bool:
        """到期才允许执行循环调用业务；未到期时不改变触发状态。"""
        now = self._now()
        if self._recovery_windows:
            recovered = self._recover_pending_windows(now)
            if recovered is not None:
                return recovered
        if self._next_fire_at is None:
            self._reset_schedule(now)
        if self._next_fire_at is None or now < self._next_fire_at:
            return False

        scheduled = self._next_fire_at
        step = self._window_seconds()
        elapsed = max(0.0, (now - scheduled).total_seconds())
        missed = int(elapsed // step)

        # 收集所有已到期窗口（从最早到最近）
        due_windows = self._collect_due_windows(scheduled, step, missed, now)

        # deadline 过滤：过期窗口标为 skipped
        if self._deadline_seconds is not None:
            due_windows = self._filter_expired_due_windows(
                now, due_windows, self._deadline_seconds
            )

        if not due_windows:
            # 所有窗口都过期或被跳过
            self._next_fire_at = scheduled + timedelta(seconds=step * (missed + 1))
            return False

        effective = self._apply_misfire_policy(due_windows)
        actual_missed = len(due_windows) - 1
        self._missed_windows += actual_missed
        self._pending_missed = actual_missed
        self._pending_fire_id = self._window_iso(effective)
        self._next_fire_at = effective + timedelta(seconds=step)
        return True

    # ------------------------------------------------------------ 执行
    def execute_window(self, window_id: str) -> Any:
        """业务扩展点：子类/脚手架覆写真实窗口业务，默认空操作保持触发语义。

        - 返回非 None 会写入结果 ``business_result``；
        - 抛异常时窗口会调用 ``fail_window`` 标记 failed 并继续向上抛出，
          由 ThreadService 记录错误与退避；重启后可按 pending/failed 恢复重试。
        """
        return None

    def run_once(self) -> dict[str, Any]:
        """执行一次业务；直接调用 execute_once 仍保留手动调试/强制触发语义。"""
        fired_at = self._now()
        is_manual = self._pending_fire_id is None
        fire_id = self._pending_fire_id or fired_at.isoformat(timespec="milliseconds")
        missed = self._pending_missed if not is_manual else 0
        backfill = list(self._pending_backfill)
        self._pending_fire_id = None
        self._pending_missed = 0
        self._pending_backfill = []

        duplicate = self._duplicate_window_result(fire_id, fired_at, is_manual)
        if duplicate is not None:
            self.last_result = duplicate
            return dict(duplicate)

        backfill_results = self._run_backfill(backfill)
        self._last_fire_id = fire_id
        self._trigger_count += 1
        business_result = self._execute_main_window(fire_id, is_manual)
        result = self._build_window_result(
            fired_at, fire_id, missed, business_result, backfill_results
        )
        self._complete_ledger_window(fire_id, result, is_manual)
        self.last_result = result
        return dict(result)

    def _duplicate_window_result(
        self, fire_id: str, fired_at: datetime, is_manual: bool
    ) -> dict[str, Any] | None:
        """台账已记录 applied/skipped 时返回幂等跳过结果；否则返回 None。"""
        if self._ledger is None or is_manual:
            return None
        window_start = fire_id  # fire_id 就是 window_start（ISO 格式）
        outcome = self._ledger.begin_window(self._task_key, window_start)
        if outcome == "applied":
            self.logger.info(
                "timed_task: window %s already applied, skipping", window_start
            )
            return self._window_base_result(
                fired_at, fire_id, 0, skipped=True, reason="already_applied"
            )
        if outcome == "skipped":
            self.logger.info(
                "timed_task: window %s already skipped, not re-executing",
                window_start,
            )
            return self._window_base_result(
                fired_at, fire_id, 0, skipped=True, reason="already_skipped"
            )
        return None

    def _window_base_result(
        self,
        fired_at: datetime,
        fire_id: str,
        missed: int,
        *,
        skipped: bool = False,
        reason: str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "mode": "interval" if self._interval is not None else "cron",
            "triggered_at": fired_at.isoformat(timespec="seconds"),
            "fire_id": fire_id,
            "scheduled_at": fire_id,
            "trigger_count": self._trigger_count,
            "label": self._label,
            "missed_windows": missed,
            "misfire_policy": self._misfire_policy,
        }
        if skipped:
            result["skipped"] = True
            result["reason"] = reason
        result["next_schedule"] = (
            self._next_fire_at.isoformat(timespec="seconds")
            if self._next_fire_at
            else None
        )
        return result

    def _run_backfill(self, backfill: list[str]) -> list[dict[str, Any]]:
        """执行 backfill：业务钩子与窗口登记成对执行，失败记 failed。"""
        backfill_results: list[dict[str, Any]] = []
        if not backfill or self._ledger is None:
            return backfill_results
        for bf_id in backfill:
            bf_outcome = self._ledger.begin_window(self._task_key, bf_id)
            if bf_outcome == "new":
                self._trigger_count += 1
                bf_result: dict[str, Any] = {
                    "fire_id": bf_id,
                    "trigger_count": self._trigger_count,
                    "backfill": True,
                }
                try:
                    business_result = self.execute_window(bf_id)
                except Exception as exc:
                    self._ledger.fail_window(
                        self._task_key, bf_id, f"{type(exc).__name__}: {exc}"
                    )
                    raise
                if business_result is not None:
                    bf_result["business_result"] = business_result
                self._ledger.complete_window(self._task_key, bf_id, bf_result)
                backfill_results.append(bf_result)
            else:
                self.logger.info(
                    "timed_task: backfill window %s already %s", bf_id, bf_outcome
                )
        return backfill_results

    def _execute_main_window(self, fire_id: str, is_manual: bool) -> Any:
        """执行主窗口业务：台账模式先落 failed 并上抛，手动触发不登记。"""
        if self._ledger is not None and not is_manual:
            try:
                return self.execute_window(fire_id)
            except Exception as exc:
                self._ledger.fail_window(
                    self._task_key, fire_id, f"{type(exc).__name__}: {exc}"
                )
                raise
        return self.execute_window(fire_id)

    def _build_window_result(
        self,
        fired_at: datetime,
        fire_id: str,
        missed: int,
        business_result: Any,
        backfill_results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        result = self._window_base_result(fired_at, fire_id, missed)
        if business_result is not None:
            result["business_result"] = business_result
        if backfill_results:
            result["backfill_executed"] = len(backfill_results)
            result["backfill_fire_ids"] = [r["fire_id"] for r in backfill_results]
        if self._interval is not None:
            result["interval_s"] = self._interval
        else:
            result["schedule_type"] = self._schedule
        if self._timezone_name is not None:
            result["timezone"] = self._timezone_name
        return result

    def _complete_ledger_window(
        self, fire_id: str, result: dict[str, Any], is_manual: bool
    ) -> None:
        """台账确认：先落 applied，再返回结果；手动触发不登记。"""
        if self._ledger is None or is_manual:
            return
        completed = self._ledger.complete_window(self._task_key, fire_id, result)
        if not completed:
            # 窗口记录不存在：begin_window 未正确创建，fail-loud
            raise RuntimeError(
                f"timed_task: complete_window failed for {fire_id} "
                "(window record missing after begin_window)"
            )

    # ------------------------------------------------------------ 观测与生命周期
    def idle_seconds(self) -> float:
        """距离下一窗口的秒数；调用本身不推进窗口。"""
        if self._next_fire_at is None:
            self._reset_schedule(self._now())
        next_fire_at = self._next_fire_at
        if next_fire_at is None:
            raise RuntimeError("timed_task: next window was not scheduled")
        return max(0.05, (next_fire_at - self._now()).total_seconds())

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        schedule_snap: dict[str, Any] = {
            "type": "interval" if self._interval is not None else self._schedule,
            "trigger_count": self._trigger_count,
            "next_fire_at": (
                self._next_fire_at.isoformat() if self._next_fire_at else None
            ),
            "last_fire_id": self._last_fire_id,
            "missed_windows": self._missed_windows,
            "skipped_windows": self._skipped_windows,
            "misfire_policy": self._misfire_policy,
            "time_basis": self._timezone_name or "local_naive",
        }
        if self._deadline_seconds is not None:
            schedule_snap["deadline_seconds"] = self._deadline_seconds
        if self._ledger is not None:
            schedule_snap["ledger"] = self._ledger.stats(self._task_key)
        snap["schedule"] = schedule_snap
        return snap

    def _load_recovery_windows(self) -> None:
        """启动时读取上次崩溃/失败遗留的 pending/failed 窗口（不丢失补处理）。"""
        self._recovery_windows = []
        if self._ledger is None:
            return
        try:
            pending = self._ledger.pending_windows(self._task_key)
        except sqlite3.Error as exc:
            raise RuntimeError(
                f"timed_task: cannot read pending windows from ledger: {exc}"
            ) from exc
        self._recovery_windows = [str(row["window_start"]) for row in pending]
        if self._recovery_windows:
            self.logger.warning(
                "timed_task: recovering %d pending/failed window(s) for %s: %s",
                len(self._recovery_windows),
                self._task_key,
                self._recovery_windows,
            )

    def start(self) -> bool:
        # 停止后重启需重新打开台账，否则会静默退化成“手动触发不登记台账”
        if self._ledger_path is not None and self._ledger is None:
            try:
                self._ledger = WindowLedger(self._ledger_path)
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise RuntimeError(
                    f"timed_task: cannot reopen window ledger at {self._ledger_path}: {exc}"
                ) from exc
        self._load_recovery_windows()
        ok = super().start()
        if not ok:
            self._recovery_windows = []
        return ok

    def stop(self) -> None:
        """先停线程再关闭窗口台账；线程被放弃时保留台账避免并发访问已关闭连接。"""
        super().stop()
        if self.alive:
            self.logger.error(
                "timed_task: thread still alive after stop timeout; keep window ledger open"
            )
            return
        if self._ledger is not None:
            self._ledger.close()
            self._ledger = None
