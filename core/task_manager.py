"""运行中任务的生命周期管理器。

职责：
  1. 维护一次性 task_id → 状态机（pending/running/paused/done/error/terminated）
  2. 委托长期服务（ThreadService）的 pause/resume/terminate
  3. 状态变更时 fire-and-forget 通知：Redis Pub/Sub + NNG PUB
  4. 内存上限保护（MAX_TASK_ENTRIES）+ 自动清理已完成任务

线程安全：per-task threading.Lock（细粒度）+ 全局 threading.RLock（保护 _tasks dict）。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from task_engine import ThreadService

logger = logging.getLogger(__name__)

# 安全上限 — 防止内存泄漏（超过时自动清理已完成 > 60s 的任务）
MAX_TASK_ENTRIES = 10_000


class TaskStatus(str, Enum):
    """一次性任务状态机。"""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    DONE = "done"
    ERROR = "error"
    TERMINATED = "terminated"

    def is_terminal(self) -> bool:
        """终态：done / error / terminated 不再变更。"""
        return self in (TaskStatus.DONE, TaskStatus.ERROR, TaskStatus.TERMINATED)


@dataclass
class TaskEntry:
    """一个 task_id 的完整运行记录。"""

    task_id: str
    service_name: str  # 服务名（"basket"）或 "class:pkg.mod.Class"
    status: TaskStatus = TaskStatus.PENDING
    result: dict | None = None  # 最终执行结果（done 时填）
    error: str | None = None  # 错误信息（error 时填）
    started_at: float | None = None  # unix ts
    finished_at: float | None = None
    last_heartbeat: float = field(default_factory=time.time)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


class TaskManager:
    """全局任务管理器（单例持有）。

    构造时传入已启动的 services 列表（ThreadService 实例），
    可选 nng_pub_socket 用于状态通知（**v2：Redis 不对外，仅 NNG PUB**）。

    redis_client 参数保留但不再使用（前向兼容）。
    """

    def __init__(
        self,
        *,
        services: list[ThreadService],
        heartbeat_interval: float = 10.0,
        redis_client: Any = None,  # 🗑️ v2 已弃用：Redis 不对外，仅保留前向兼容
        nng_pub_socket: Any = None,
    ) -> None:
        self._services = services
        self._heartbeat_interval = heartbeat_interval
        self._redis = redis_client  # 保留但不再 _publish() 里使用
        self._nng_pub = nng_pub_socket

        self._tasks: dict[str, TaskEntry] = {}
        self._lock = threading.RLock()  # manager 全局锁（保护 _tasks dict 结构）
        self._metrics_lock = threading.Lock()  # 计数器锁

        # 内部指标（HealthServer / /metrics 端点可用）
        # 语义统一（L-8）：
        #   - tasks_total            : 当前任务条目数（gauge，== entry_count == 各状态之和）
        #   - tasks_registered_total : 累计注册数（counter，只增不减）
        #   - tasks_<status>         : 当前处于该状态的任务数（gauge）
        self._metrics = {
            "tasks_total": 0,
            "tasks_registered_total": 0,
            "tasks_pending": 0,
            "tasks_running": 0,
            "tasks_paused": 0,
            "tasks_done": 0,
            "tasks_error": 0,
            "tasks_terminated": 0,
            "state_notify_ok": 0,
            "state_notify_fail": 0,
        }

    # ================================================================== 一次性任务
    # ==================================================================

    def register_task(self, service_name: str, task_id: str | None = None) -> TaskEntry:
        """登记一个新任务，返回 TaskEntry。task_id 不传则自动生成 uuid。

        🔒 唯一性约束（AF-17 修复，P1-3 子根因）：
          同一 task_id 已存在时直接抛 ValueError，拒绝覆盖。允许覆盖会破坏
          L-8 不变量 ``tasks_total == entry_count == status_sum``（覆盖 dict 条目但指标计数仍累加）。

        🔒 超限保护（MAX_TASK_ENTRIES = 10_000）：
          1. 先调 cleanup_old_tasks（只清终态 > max_age 的）
          2. 超限继续 → 调 _overflow_cleanup 清终态 + 心跳已死的 RUNNING（P1-3 修复：
             不再强制删除 PAUSED / 活跃 PENDING，避免把未取消的 worker 从字典里偷偷删掉）
          3. 仍然超限 → raise RuntimeError（拒绝新任务，防止内存无限增长）

        AF-11 修复：原实现 cleanup 只清终态 + 不阻塞超限突破 → 现在真正强制上限。
        """
        tid = task_id or str(uuid.uuid4())
        entry = TaskEntry(
            task_id=tid,
            service_name=service_name,
            started_at=time.time(),
        )
        with self._lock:
            # ✅ 先判重：重复 task_id 直接拒绝（P1-3 根因修复）
            if tid in self._tasks:
                existing = self._tasks[tid]
                raise ValueError(
                    f"task_id {tid!r} already registered (service={existing.service_name!r}, "
                    f"status={existing.status.value!r}); duplicate register rejected"
                )
            # 两级清理策略
            if len(self._tasks) >= MAX_TASK_ENTRIES:
                removed = self.cleanup_old_tasks(max_age=60)
                logger.warning(
                    "TaskManager 超限（%d），一级清理终态 60s 过期 → 移除 %d",
                    MAX_TASK_ENTRIES,
                    removed,
                )
            if len(self._tasks) >= MAX_TASK_ENTRIES:
                removed, reasons = self._overflow_cleanup()
                logger.warning(
                    "TaskManager 超限（%d），二级清理 → 移除 %d（terminal=%d idle_running=%d）",
                    MAX_TASK_ENTRIES,
                    removed,
                    reasons.get("terminal", 0),
                    reasons.get("idle_running", 0),
                )
            if len(self._tasks) >= MAX_TASK_ENTRIES:
                raise RuntimeError(
                    f"TaskManager MAX_TASK_ENTRIES ({MAX_TASK_ENTRIES}) exceeded, "
                    f"cannot register new task {tid} for {service_name}"
                )
            self._tasks[tid] = entry
        # ✅ 锁外才加指标计数（仅当 add 成功路径到达此处）
        self._inc_metrics("tasks_total")
        self._inc_metrics("tasks_registered_total")
        self._inc_metrics("tasks_pending")
        self._notify_state_change(entry)
        logger.info("TaskManager.register → %s (%s)", tid, service_name)
        return entry

    def mark_running(self, task_id: str) -> bool:
        return self._transition(task_id, TaskStatus.RUNNING)

    def mark_paused(self, task_id: str) -> bool:
        return self._transition(task_id, TaskStatus.PAUSED)

    def mark_resumed(self, task_id: str) -> bool:
        return self._transition(task_id, TaskStatus.RUNNING)  #  resumed → running

    def mark_done(self, task_id: str, result: dict | None = None) -> bool:
        return self._transition(task_id, TaskStatus.DONE, result=result)

    def mark_error(self, task_id: str, error: str | None = None) -> bool:
        return self._transition(task_id, TaskStatus.ERROR, error=error)

    def mark_terminated(
        self, task_id: str, error: str = "terminated by control"
    ) -> bool:
        return self._transition(task_id, TaskStatus.TERMINATED, error=error)

    # 合法迁移表: old_status → {允许的 new_status}
    _VALID_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
        TaskStatus.PENDING: {
            TaskStatus.RUNNING,
            TaskStatus.DONE,
            TaskStatus.ERROR,
            TaskStatus.TERMINATED,
        },
        TaskStatus.RUNNING: {
            TaskStatus.PAUSED,
            TaskStatus.DONE,
            TaskStatus.ERROR,
            TaskStatus.TERMINATED,
        },
        TaskStatus.PAUSED: {
            TaskStatus.RUNNING,
            TaskStatus.DONE,
            TaskStatus.ERROR,
            TaskStatus.TERMINATED,
        },
        TaskStatus.DONE: set(),  # 终态, 不可逆
        TaskStatus.ERROR: set(),  # 终态, 不可逆
        TaskStatus.TERMINATED: set(),  # 终态, 不可逆
    }

    def _transition(
        self,
        task_id: str,
        new_status: TaskStatus,
        *,
        result: dict | None = None,
        error: str | None = None,
    ) -> bool:
        """状态迁移（内部）。per-task lock 保护原子性。

        迁移合法性由 _VALID_TRANSITIONS 约束:
          - 终态 (DONE/ERROR/TERMINATED) 不可逆
          - PENDING → RUNNING / DONE / ERROR / TERMINATED
          - RUNNING ↔ PAUSED + → DONE / ERROR / TERMINATED
          - PAUSED 继续向前或向后, 但不能绕回 PENDING

        同一状态重复 mark 视为幂等 (返回 True, 但不再重复通知/计数)。
        """
        with self._lock:
            entry = self._tasks.get(task_id)
        if entry is None:
            logger.warning("TaskManager: task_id %s not found", task_id)
            return False

        with entry._lock:
            old_status = entry.status

            # 幂等: 同状态重复 mark
            if old_status == new_status:
                logger.debug(
                    "TaskManager.transition → %s already %s (no-op)",
                    task_id,
                    old_status.value,
                )
                return True

            # 迁移合法性检查
            allowed = self._VALID_TRANSITIONS.get(old_status, set())
            if new_status not in allowed:
                logger.warning(
                    "TaskManager: illegal transition %s → %s for %s",
                    old_status.value,
                    new_status.value,
                    task_id,
                )
                return False

            entry.status = new_status
            entry.last_heartbeat = time.time()

            if new_status.is_terminal():
                entry.finished_at = time.time()
            if result is not None:
                entry.result = result
            if error is not None:
                entry.error = error

        # 更新计数器（旧 status 减, 新 status 加）
        self._dec_metrics(f"tasks_{old_status.value}")
        self._inc_metrics(f"tasks_{new_status.value}")

        self._notify_state_change(entry)
        logger.info(
            "TaskManager.transition → %s %s → %s",
            task_id,
            old_status.value,
            new_status.value,
        )
        return True

    def get_task(self, task_id: str) -> dict | None:
        """查询单个 task_id 状态（线程安全）。"""
        with self._lock:
            entry = self._tasks.get(task_id)
        if entry is None:
            return None
        return self._entry_to_dict(entry)

    def list_tasks(
        self, *, limit: int = 100, include_terminal: bool = False
    ) -> list[dict]:
        """列出所有 task_id 的当前状态。"""
        with self._lock:
            entries = list(self._tasks.values())
        if not include_terminal:
            entries = [e for e in entries if not e.status.is_terminal()]
        # 按 started_at 倒序，最多 limit 条
        entries.sort(key=lambda e: e.started_at or 0, reverse=True)
        return [self._entry_to_dict(e) for e in entries[:limit]]

    # ================================================================== 长期服务（ThreadService 委托）
    # ==================================================================

    def pause_service(self, name: str) -> bool:
        svc = self._find_service(name)
        if svc is None:
            logger.warning("TaskManager: service '%s' not found", name)
            return False
        try:
            svc.pause()
            self._broadcast_service_state(svc, "paused")
            return True
        except Exception as exc:
            logger.error("TaskManager.pause_service(%s) failed: %s", name, exc)
            return False

    def resume_service(self, name: str) -> bool:
        svc = self._find_service(name)
        if svc is None:
            logger.warning("TaskManager: service '%s' not found", name)
            return False
        try:
            svc.resume()
            self._broadcast_service_state(svc, "running")
            return True
        except Exception as exc:
            logger.error("TaskManager.resume_service(%s) failed: %s", name, exc)
            return False

    def terminate_service(self, name: str) -> bool:
        svc = self._find_service(name)
        if svc is None:
            logger.warning("TaskManager: service '%s' not found", name)
            return False
        try:
            svc.stop()
            self._broadcast_service_state(svc, "terminated")
            return True
        except Exception as exc:
            logger.error("TaskManager.terminate_service(%s) failed: %s", name, exc)
            return False

    def query_service(self, name: str) -> dict | None:
        """查询单个长期服务状态（含 snapshot）。"""
        svc = self._find_service(name)
        if svc is None:
            return None
        snap = svc.snapshot()
        return {
            "name": svc.name,
            "alive": svc.alive,
            "paused": snap.get("paused", False),
            "runs": snap.get("runs", 0),
            "errors": snap.get("errors", 0),
            "last_result": snap.get("last_result"),
        }

    def list_services(self) -> list[dict]:
        """列出全部长期服务当前状态。"""
        result = []
        # M-3：先做快照，避免 APIServer 并发 append/remove 时迭代抛 RuntimeError
        for svc in list(self._services):
            result.append(self.query_service(svc.name))
        return [s for s in result if s is not None]

    def _find_service(self, name: str) -> ThreadService | None:
        for svc in list(self._services):
            if svc.name == name:
                return svc
        return None

    def _broadcast_service_state(self, svc: ThreadService, event: str) -> None:
        """长期服务状态变更 → 通知。"""
        snap = svc.snapshot()
        self._publish(
            {
                "event": "service_state_change",
                "service": svc.name,
                "action": event,  # "paused" / "running" / "terminated"
                "alive": svc.alive,
                "paused": snap.get("paused", False),
                "runs": snap.get("runs", 0),
                "errors": snap.get("errors", 0),
                "ts": time.time(),
            }
        )

    # ================================================================== 通知（fire-and-forget）
    # ==================================================================

    def _notify_state_change(self, entry: TaskEntry) -> None:
        """一次性任务状态变更 → 通知。"""
        self._publish(
            {
                "event": "state_change",
                "task_id": entry.task_id,
                "service": entry.service_name,
                "status": entry.status.value,
                "ts": time.time(),
            }
        )

    def _publish(self, payload: dict) -> None:
        """统一通知入口 — NNG PUB only（Redis 已内部化，不对外暴露）。

        fire-and-forget，任何失败吞掉。不传 nng_pub_socket 时跳过（metrics 计入 state_notify_fail）。
        """
        json_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

        if self._nng_pub is not None:
            try:
                self._nng_pub.send(json_bytes)
                self._inc_metrics("state_notify_ok")
            except Exception as exc:
                logger.debug("TaskManager NNG PUB send failed: %s", exc)
                self._inc_metrics("state_notify_fail")
        else:
            self._inc_metrics("state_notify_fail")

    # ================================================================== 清理 + 指标
    # ==================================================================

    def cleanup_old_tasks(self, max_age: float = 3600) -> int:
        """移除已完成且 finished_at 超过 max_age 秒的任务。返回移除数量。"""
        cutoff = time.time() - max_age
        removed = 0
        with self._lock:
            # 先标记要删的 task_id（避免迭代中改 dict）
            dead_ids = [
                tid
                for tid, entry in self._tasks.items()
                if entry.status.is_terminal()
                and entry.finished_at is not None
                and entry.finished_at < cutoff
            ]
            for tid in dead_ids:
                entry = self._tasks.pop(tid)
                # L-8：终态条目被移除后，同步回退状态 gauge 与当前总数
                self._dec_metrics(f"tasks_{entry.status.value}")
                self._dec_metrics("tasks_total")
                removed += 1
        if removed:
            logger.info("TaskManager.cleanup → 移除 %d 个过期已完成任务", removed)
        return removed

    def _overflow_cleanup(self) -> tuple[int, dict]:
        """二级清理策略 — 当 cleanup_old_tasks 无法释放空间时调用。

        P1-3 修复：**不再强制删除 PAUSED 或活跃 PENDING 条目**。
          原因：把未被 operator 取消的任务从字典里偷偷删掉，会让 worker 继续执行
          但 TaskManager 查不到、指标不再变化——比"超限"更糟。协作式取消应由调用方
          通过 mark_terminated() 显式发起，本方法只处理已死/已完成条目。

        清理优先级：
          1. 终态（DONE/ERROR/TERMINATED）条目（无论年龄，超限场景下终态无保留价值）
          2. RUNNING 超过 heartbeat_interval × 3 未更新 heartbeat 的（疑似卡死进程）

        Returns:
            (total_removed, {"terminal": n, "idle_running": n})
        """
        now = time.time()
        removed = 0
        reasons = {"terminal": 0, "idle_running": 0}
        with self._lock:
            # ① 清所有终态条目（超限场景下终态无保留价值）
            terminal_ids = [
                tid for tid, e in self._tasks.items() if e.status.is_terminal()
            ]
            for tid in terminal_ids:
                entry = self._tasks.pop(tid)
                self._dec_metrics(f"tasks_{entry.status.value}")
                self._dec_metrics("tasks_total")
                removed += 1
                reasons["terminal"] += 1

            # ② RUNNING 心跳超时 → 视为卡死 + 从字典移除
            idle_cutoff = now - self._heartbeat_interval * 3
            for e in list(self._tasks.values()):
                if e.status == TaskStatus.RUNNING and e.last_heartbeat < idle_cutoff:
                    old_status = e.status
                    e.status = TaskStatus.TERMINATED
                    e.finished_at = now
                    e.error = "overflow_cleanup: idle running (heartbeat timeout)"
                    self._dec_metrics(f"tasks_{old_status.value}")
                    self._dec_metrics("tasks_total")
                    del self._tasks[e.task_id]
                    removed += 1
                    reasons["idle_running"] += 1

        if removed:
            logger.warning(
                "TaskManager._overflow_cleanup → 移除 %d（terminal=%d idle_running=%d）",
                removed,
                reasons["terminal"],
                reasons["idle_running"],
            )
        return removed, reasons

    def metrics_snapshot(self) -> dict:
        """只读指标快照（HealthServer / /metrics 可用）。

        L-8 语义：``tasks_total`` / ``entry_count`` / ``status_sum`` 三者恒相等，
        均为“当前条目数”；累计注册数见 ``tasks_registered_total``。
        """
        with self._metrics_lock:
            total = dict(self._metrics)
        with self._lock:
            total["entry_count"] = len(self._tasks)
        total["status_sum"] = sum(total[f"tasks_{s.value}"] for s in TaskStatus)
        return total

    # ================================================================== 内部辅助
    # ==================================================================

    def _entry_to_dict(self, entry: TaskEntry) -> dict:
        return {
            "task_id": entry.task_id,
            "service": entry.service_name,
            "status": entry.status.value,
            "started_at": entry.started_at,
            "finished_at": entry.finished_at,
            "last_heartbeat": entry.last_heartbeat,
            "error": entry.error,
            "result": entry.result,  # L-8：一次性任务结果可直接读取
            "has_result": entry.result is not None,
        }

    def _inc_metrics(self, key: str) -> None:
        with self._metrics_lock:
            self._metrics[key] = self._metrics.get(key, 0) + 1

    def _dec_metrics(self, key: str) -> None:
        with self._metrics_lock:
            self._metrics[key] = max(self._metrics.get(key, 0) - 1, 0)
