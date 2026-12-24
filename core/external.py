"""外部任务租约注册表：让"不在本进程里跑"的任务也能被引擎看见和控制。

协议（外部进程 → 引擎，全部走 APIServer）::

    1. POST   /api/v1/external/tasks                 注册，拿到 task_id
    2. POST   /api/v1/external/tasks/{id}/heartbeat  周期心跳（带 runs / errors / last_result）
    3. GET    /api/v1/external/tasks/{id}/commands   拉取并清空引擎下发的指令
    4. DELETE /api/v1/external/tasks/{id}            注销（正常退出时）

设计取舍：

* **控制只排队指令，不直接杀进程。** pause / resume / stop 由外部进程主动拉取
  执行；跨进程发信号在容器、PID 复用、远程主机等场景都不可靠，指令队列则
  可以自然失效（外部进程卡死后租约过期标记 lost，不会误杀无关进程）。
* **判活靠心跳租约。** 超过 ``lost_factor × heartbeat_interval`` 没有心跳即
  标记 ``lost``；下一次心跳会恢复为 running/paused。状态如实反映"引擎失联"，
  不是猜测。
* **崩溃不自动重启。** 外部进程不归引擎托管，进程没了就无法拉起；引擎能做
  的是把状态标成 lost，让面板和告警看到。
* **指令队列是 at-most-once。** GET /commands 拉取即清空；外部进程若在
  "拉到指令、还没执行"之间崩溃，这条指令就丢了（不会重放）。控制指令本身是
  幂等的状态切换，丢一条可以由下一次心跳/人工操作补齐；需要强一致执行的任务
  请走持久任务队列（jobs，at-least-once）。
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

#: 默认心跳周期（秒）；外部进程按它发心跳，引擎按它的 3 倍判失联
DEFAULT_HEARTBEAT_INTERVAL = 5.0
#: 失联阈值 = 心跳周期 × 该系数
LOST_FACTOR = 3.0
#: 引擎可下发的指令（外部进程拉取后自行执行）
COMMANDS = ("pause", "resume", "stop")

RUNNING = "running"
PAUSED = "paused"
LOST = "lost"
STOPPED = "stopped"
#: 心跳里允许外部进程自报的状态（lost 由引擎判定，不能自报）
_REPORTABLE = (RUNNING, PAUSED)


class ExternalTaskError(ValueError):
    """注册参数非法 / 指令非法。"""


class ExternalTaskExists(ExternalTaskError):
    """task_id 已被占用（拒绝覆盖，避免两个进程抢同一租约）。"""


class ExternalTaskNotFound(KeyError):
    """task_id 不存在（已注销或从未注册）。"""


@dataclass
class ExternalTask:
    """一份外部任务租约。"""

    task_id: str
    name: str
    pid: int | None = None
    endpoint: str = ""
    status: str = RUNNING
    registered_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)
    runs: int = 0
    errors: int = 0
    last_result: Any = None
    meta: dict[str, Any] = field(default_factory=dict)
    commands: deque[str] = field(default_factory=deque, repr=False)

    def to_dict(self, *, now: float, lost_after: float) -> dict[str, Any]:
        age = max(now - self.last_heartbeat, 0.0)
        return {
            "task_id": self.task_id,
            "name": self.name,
            "pid": self.pid,
            "endpoint": self.endpoint,
            "status": self.status,
            "alive": self.status in (RUNNING, PAUSED),
            "runs": self.runs,
            "errors": self.errors,
            "last_result": self.last_result,
            "registered_at": self.registered_at,
            "last_heartbeat": self.last_heartbeat,
            "heartbeat_age_seconds": round(age, 3),
            "lost_after_seconds": lost_after,
            "pending_commands": len(self.commands),
            "meta": dict(self.meta),
        }


class ExternalTaskRegistry:
    """线程安全的外部任务租约表（进程内单例，由 run.py 创建后共享给 Health/API Server）。"""

    def __init__(
        self,
        *,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        lost_factor: float = LOST_FACTOR,
        clock: Any = time.time,
    ) -> None:
        if heartbeat_interval <= 0:
            raise ValueError(
                f"heartbeat_interval 必须 > 0，实际为 {heartbeat_interval}"
            )
        if lost_factor <= 0:
            raise ValueError(f"lost_factor 必须 > 0，实际为 {lost_factor}")
        self._heartbeat_interval = float(heartbeat_interval)
        self._lost_after = self._heartbeat_interval * float(lost_factor)
        self._clock = clock
        self._tasks: dict[str, ExternalTask] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ 只读属性
    @property
    def heartbeat_interval(self) -> float:
        return self._heartbeat_interval

    @property
    def lost_after(self) -> float:
        return self._lost_after

    # ------------------------------------------------------------------ 写操作
    def register(
        self,
        name: str,
        *,
        task_id: str | None = None,
        pid: int | None = None,
        endpoint: str = "",
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """登记一个外部任务，返回租约快照。同 task_id 重复注册直接拒绝。"""
        clean_name = (name or "").strip()
        if not clean_name:
            raise ExternalTaskError("name 不能为空")
        tid = (task_id or "").strip() or str(uuid.uuid4())
        now = self._clock()
        with self._lock:
            self._sweep_locked()  # 先按当前时钟刷新 lost，再判断是否有同名旧租约
            if tid in self._tasks:
                raise ExternalTaskExists(
                    f"task_id {tid!r} 已注册"
                    f"（name={self._tasks[tid].name!r}）；请换 task_id 或先 DELETE"
                )
            # 同名旧租约已失联 → 视为被新进程取代，直接清掉，避免面板上留幽灵行。
            # 同名但仍在心跳的租约不清理：那可能是两个进程抢同一任务，需要人看见。
            stale = [
                key
                for key, task in self._tasks.items()
                if task.name == clean_name and task.status == LOST
            ]
            for key in stale:
                del self._tasks[key]
            task = ExternalTask(
                task_id=tid,
                name=clean_name,
                pid=pid,
                endpoint=endpoint.strip(),
                registered_at=now,
                last_heartbeat=now,
                meta=dict(meta or {}),
            )
            self._tasks[tid] = task
            return task.to_dict(now=now, lost_after=self._lost_after)

    def heartbeat(
        self,
        task_id: str,
        *,
        status: str | None = None,
        runs: int | None = None,
        errors: int | None = None,
        last_result: Any = None,
    ) -> dict[str, Any]:
        """刷新租约；可选回传运行状态与最近结果。未知 task_id 抛 NotFound。"""
        if status is not None and status not in _REPORTABLE:
            raise ExternalTaskError(
                f"status 只能是 {' / '.join(_REPORTABLE)}，实际为 {status!r}"
            )
        with self._lock:
            task = self._require(task_id)
            now = self._clock()
            task.last_heartbeat = now
            # 失联任务恢复心跳即视为重新存活（进程重启后复用同一 task_id 的场景）
            task.status = status if status is not None else RUNNING
            if runs is not None:
                task.runs = int(runs)
            if errors is not None:
                task.errors = int(errors)
            if last_result is not None:
                task.last_result = last_result
            return task.to_dict(now=now, lost_after=self._lost_after)

    def enqueue_command(self, task_id: str, command: str) -> dict[str, Any]:
        """给外部任务排队一条控制指令（等它下次拉取时执行）。"""
        clean = (command or "").strip().lower()
        if clean not in COMMANDS:
            raise ExternalTaskError(
                f"command 只能是 {' / '.join(COMMANDS)}，实际为 {command!r}"
            )
        with self._lock:
            task = self._require(task_id)
            task.commands.append(clean)
            now = self._clock()
            payload = task.to_dict(now=now, lost_after=self._lost_after)
            payload["queued"] = clean
            return payload

    def pop_commands(self, task_id: str) -> list[str]:
        """取走并清空该任务待执行的指令（外部进程心跳循环里调用）。"""
        with self._lock:
            task = self._require(task_id)
            commands = list(task.commands)
            task.commands.clear()
            # 拉取指令说明进程还活着，顺手续约
            task.last_heartbeat = self._clock()
            return commands

    def unregister(self, task_id: str) -> bool:
        """注销租约；返回是否真的删掉了。"""
        with self._lock:
            return self._tasks.pop(task_id, None) is not None

    # ------------------------------------------------------------------ 读操作
    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._sweep_locked()
            task = self._tasks.get(task_id)
            if task is None:
                return None
            return task.to_dict(now=self._clock(), lost_after=self._lost_after)

    def list_tasks(self) -> list[dict[str, Any]]:
        """按任务名排序返回全部租约（稳定顺序，便于 diff 与面板对比）。"""
        with self._lock:
            self._sweep_locked()
            now = self._clock()
            return [
                task.to_dict(now=now, lost_after=self._lost_after)
                for task in sorted(self._tasks.values(), key=lambda item: item.name)
            ]

    def sweep(self) -> list[str]:
        """把超时未心跳的任务标记 lost，返回本次新失联的任务名。"""
        with self._lock:
            return self._sweep_locked()

    def snapshot(self) -> dict[str, Any]:
        """聚合视图：/status 与 /api/v1/tasks 共用。"""
        tasks = self.list_tasks()
        alive = sum(1 for task in tasks if task["alive"])
        return {
            "tasks": tasks,
            "count": len(tasks),
            "alive": alive,
            "lost": len(tasks) - alive,
            "heartbeat_interval": self._heartbeat_interval,
            "lost_after_seconds": self._lost_after,
        }

    def _sweep_locked(self) -> list[str]:
        now = self._clock()
        newly_lost: list[str] = []
        for task in self._tasks.values():
            if task.status in (LOST, STOPPED):
                continue
            if now - task.last_heartbeat > self._lost_after:
                task.status = LOST
                newly_lost.append(task.name)
        return newly_lost

    def _require(self, task_id: str) -> ExternalTask:
        task = self._tasks.get(task_id)
        if task is None:
            raise ExternalTaskNotFound(task_id)
        return task


__all__ = [
    "COMMANDS",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "LOST",
    "LOST_FACTOR",
    "PAUSED",
    "RUNNING",
    "STOPPED",
    "ExternalTask",
    "ExternalTaskError",
    "ExternalTaskExists",
    "ExternalTaskNotFound",
    "ExternalTaskRegistry",
]
