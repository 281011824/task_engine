"""外部任务租约注册表：让"不在本进程里跑"的任务也能被引擎看见和控制。

协议（外部进程 → 引擎，全部走 APIServer）::

    1. POST   /api/v1/external/tasks                 注册，拿到 task_id
    2. POST   /api/v1/external/tasks/{id}/heartbeat  周期心跳（带 runs / errors / last_result）
    3. GET    /api/v1/external/tasks/{id}/commands   拉取带 ID/有效期的指令租约
       POST   /api/v1/external/tasks/{id}/commands/{command_id}/ack
                                                     执行后确认并回传结果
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
* **指令在同一 task_id 租约内至少投递一次。** GET /commands 只租出指令，未 ACK
  的指令在重投间隔后按同一 command_id 再交付；调用方执行失败或 ACK 未达后，
  后续拉取会收到同一 ID。pause / resume / stop 本身幂等，调用方仍须按 ID 去重
  执行结果。外部进程换新 task_id 或引擎重启都不会继承旧指令，本机制不承诺
  跨租约、跨引擎重启持久化。
"""

from __future__ import annotations

import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

#: 默认心跳周期（秒）；外部进程按它发心跳，引擎按它的 3 倍判失联
DEFAULT_HEARTBEAT_INTERVAL = 5.0
#: 失联阈值 = 心跳周期 × 该系数
LOST_FACTOR = 3.0
#: 未 ACK 指令的默认有效期；过期后不再交付，迟到 ACK 显式拒绝
DEFAULT_COMMAND_TTL_SECONDS = 300.0
#: 引擎可下发的指令（外部进程拉取后自行执行）
COMMANDS = ("pause", "resume", "stop")
COMMAND_OUTCOMES = ("succeeded", "failed")
_COMMAND_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")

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


class ExternalCommandNotFound(KeyError):
    """command_id 不属于该外部任务。"""


class ExternalCommandConflict(ExternalTaskError):
    """同一 command_id 被用于不同指令/结果，或尚未投递就 ACK。"""


class ExternalCommandExpired(ExternalTaskError):
    """指令已超过有效期，不再允许交付或首次 ACK。"""


class ExternalLeaseStale(ExternalTaskError):
    """上报携带的代际与当前租约目标代际不一致（旧进程仍在写）。"""


@dataclass
class ExternalCommand:
    """一条控制指令及其投递租约；首次 ACK 后结果不可覆盖。"""

    command_id: str
    command: str
    created_at: float
    expires_at: float
    deliveries: int = 0
    last_delivered_at: float | None = None
    next_delivery_at: float = 0.0
    acknowledged_at: float | None = None
    outcome: str | None = None
    result: Any = None
    error: str | None = None

    def status(self, now: float) -> str:
        if self.outcome is not None:
            return self.outcome
        if now >= self.expires_at:
            return "expired"
        return "delivered" if self.deliveries else "pending"

    def to_dict(self, *, now: float) -> dict[str, Any]:
        return {
            "command_id": self.command_id,
            "command": self.command,
            "status": self.status(now),
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "deliveries": self.deliveries,
            "last_delivered_at": self.last_delivered_at,
            "next_delivery_at": self.next_delivery_at,
            "acknowledged_at": self.acknowledged_at,
            "outcome": self.outcome,
            "result": self.result,
            "error": self.error,
        }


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
    generation: int = 0
    data_plane: dict[str, Any] | None = None
    data_plane_at: float | None = None
    commands: dict[str, ExternalCommand] = field(default_factory=dict, repr=False)

    def to_dict(self, *, now: float, lost_after: float) -> dict[str, Any]:
        age = max(now - self.last_heartbeat, 0.0)
        command_counts = dict.fromkeys(
            ("pending", "delivered", "succeeded", "failed", "expired"), 0
        )
        for command in self.commands.values():
            command_counts[command.status(now)] += 1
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
            "pending_commands": (
                command_counts["pending"] + command_counts["delivered"]
            ),
            "command_counts": command_counts,
            "generation": self.generation,
            "data_plane": self.data_plane,
            "data_plane_reported_at": self.data_plane_at,
            "meta": dict(self.meta),
        }


class ExternalTaskRegistry:
    """线程安全的外部任务租约表（进程内单例，由 run.py 创建后共享给 Health/API Server）。"""

    def __init__(
        self,
        *,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        lost_factor: float = LOST_FACTOR,
        command_ttl_seconds: float = DEFAULT_COMMAND_TTL_SECONDS,
        clock: Any = time.time,
    ) -> None:
        if heartbeat_interval <= 0:
            raise ValueError(
                f"heartbeat_interval 必须 > 0，实际为 {heartbeat_interval}"
            )
        if lost_factor <= 0:
            raise ValueError(f"lost_factor 必须 > 0，实际为 {lost_factor}")
        if not math.isfinite(command_ttl_seconds) or command_ttl_seconds <= 0:
            raise ValueError(
                f"command_ttl_seconds 必须是有限正数，实际为 {command_ttl_seconds}"
            )
        self._heartbeat_interval = float(heartbeat_interval)
        self._lost_after = self._heartbeat_interval * float(lost_factor)
        self._command_ttl_seconds = float(command_ttl_seconds)
        self._clock = clock
        self._tasks: dict[str, ExternalTask] = {}
        self._lock = threading.RLock()
        # 实例代际：每次注册分配新值，旧代际上报一律拒绝（防止旧进程继续写指标）
        self._generation_seq = 0
        self._stale_reports = 0
        self._data_plane_reports = 0

    # ------------------------------------------------------------------ 只读属性
    @property
    def heartbeat_interval(self) -> float:
        return self._heartbeat_interval

    @property
    def lost_after(self) -> float:
        return self._lost_after

    @property
    def command_ttl_seconds(self) -> float:
        return self._command_ttl_seconds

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
            self._generation_seq += 1
            task = ExternalTask(
                task_id=tid,
                name=clean_name,
                pid=pid,
                endpoint=endpoint.strip(),
                registered_at=now,
                last_heartbeat=now,
                generation=self._generation_seq,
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
        generation: int | None = None,
        messaging: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """刷新租约；可选回传运行状态、目标代际与数据面指标。

        ``messaging`` 必须配合 ``generation``：缺代际无法判定写者新旧，
        直接拒绝而不是当作最新写入。
        """
        if status is not None and status not in _REPORTABLE:
            raise ExternalTaskError(
                f"status 只能是 {' / '.join(_REPORTABLE)}，实际为 {status!r}"
            )
        if messaging is not None and generation is None:
            raise ExternalTaskError("上报数据面指标必须携带 generation（目标代际）")
        with self._lock:
            task = self._require(task_id)
            now = self._clock()
            if generation is not None:
                if isinstance(generation, bool) or not isinstance(generation, int):
                    raise ExternalTaskError("generation 必须是整数")
                if generation != task.generation:
                    self._stale_reports += 1
                    raise ExternalLeaseStale(
                        f"generation {generation} 已过期（当前目标代际 "
                        f"{task.generation}）；请重新注册"
                    )
            task.last_heartbeat = now
            # 失联任务恢复心跳即视为重新存活（进程重启后复用同一 task_id 的场景）
            task.status = status if status is not None else RUNNING
            if runs is not None:
                task.runs = int(runs)
            if errors is not None:
                task.errors = int(errors)
            if last_result is not None:
                task.last_result = last_result
            if messaging is not None:
                task.data_plane = messaging
                task.data_plane_at = now
                self._data_plane_reports += 1
            return task.to_dict(now=now, lost_after=self._lost_after)

    def enqueue_command(
        self, task_id: str, command: str, *, command_id: str | None = None
    ) -> dict[str, Any]:
        """排队一条控制指令；同任务同 ID 重复提交返回原指令，不重复入队。"""
        clean = (command or "").strip().lower()
        if clean not in COMMANDS:
            raise ExternalTaskError(
                f"command 只能是 {' / '.join(COMMANDS)}，实际为 {command!r}"
            )
        clean_id = (command_id or "").strip()
        if clean_id and not _COMMAND_ID_PATTERN.fullmatch(clean_id):
            raise ExternalTaskError(
                "command_id 须为 1~128 位字母/数字/._:-，且以字母或数字开头"
            )
        with self._lock:
            task = self._require(task_id)
            now = self._clock()
            existing = task.commands.get(clean_id) if clean_id else None
            if existing is not None:
                if existing.command != clean:
                    raise ExternalCommandConflict(
                        f"command_id {clean_id!r} 已用于 {existing.command!r}，"
                        f"不能再用于 {clean!r}"
                    )
                return self._command_enqueued_payload(
                    task, existing, now=now, replayed=True
                )

            cid = clean_id or str(uuid.uuid4())
            while cid in task.commands:
                cid = str(uuid.uuid4())
            item = ExternalCommand(
                command_id=cid,
                command=clean,
                created_at=now,
                expires_at=now + self._command_ttl_seconds,
            )
            task.commands[cid] = item
            return self._command_enqueued_payload(task, item, now=now, replayed=False)

    def pull_commands(self, task_id: str) -> list[dict[str, Any]]:
        """租出待执行/已到重投时间的指令；只有 ACK 才会终结交付。"""
        with self._lock:
            task = self._require(task_id)
            now = self._clock()
            due = [
                item
                for item in task.commands.values()
                if item.outcome is None
                and now < item.expires_at
                and now >= item.next_delivery_at
            ]
            for item in due:
                item.deliveries += 1
                item.last_delivered_at = now
                item.next_delivery_at = now + self._heartbeat_interval
            # 拉取指令说明进程还活着，顺手续约
            task.last_heartbeat = now
            return [item.to_dict(now=now) for item in due]

    def ack_command(
        self,
        task_id: str,
        command_id: str,
        *,
        outcome: str,
        result: Any = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        """确认已投递指令；同参数重复 ACK 幂等，不同结果显式冲突。"""
        if outcome not in COMMAND_OUTCOMES:
            raise ExternalTaskError(
                f"outcome 只能是 {' / '.join(COMMAND_OUTCOMES)}，实际为 {outcome!r}"
            )
        clean_error = (error or "").strip() or None
        if outcome == "failed" and clean_error is None:
            raise ExternalTaskError("outcome=failed 时 error 不能为空")
        if outcome == "succeeded" and clean_error is not None:
            raise ExternalTaskError("outcome=succeeded 时不得携带 error")

        with self._lock:
            task = self._require(task_id)
            item = self._require_command(task, command_id)
            now = self._clock()
            if item.outcome is not None:
                if (
                    item.outcome == outcome
                    and item.result == result
                    and item.error == clean_error
                ):
                    payload = item.to_dict(now=now)
                    payload["ack_replayed"] = True
                    return payload
                raise ExternalCommandConflict(
                    f"command_id {command_id!r} 已 ACK，不能覆盖首次执行结果"
                )
            if now >= item.expires_at:
                raise ExternalCommandExpired(
                    f"command_id {command_id!r} 已过期，拒绝迟到 ACK"
                )
            if item.deliveries == 0:
                raise ExternalCommandConflict(
                    f"command_id {command_id!r} 尚未投递，不能 ACK"
                )
            item.outcome = outcome
            item.result = result
            item.error = clean_error
            item.acknowledged_at = now
            payload = item.to_dict(now=now)
            payload["ack_replayed"] = False
            return payload

    def get_command(self, task_id: str, command_id: str) -> dict[str, Any]:
        """查询单条指令的投递与执行结果。"""
        with self._lock:
            task = self._require(task_id)
            item = self._require_command(task, command_id)
            return item.to_dict(now=self._clock())

    def _command_enqueued_payload(
        self,
        task: ExternalTask,
        item: ExternalCommand,
        *,
        now: float,
        replayed: bool,
    ) -> dict[str, Any]:
        payload = task.to_dict(now=now, lost_after=self._lost_after)
        payload["queued"] = item.command
        payload["command"] = item.to_dict(now=now)
        payload["replayed"] = replayed
        return payload

    @staticmethod
    def _require_command(task: ExternalTask, command_id: str) -> ExternalCommand:
        item = task.commands.get(command_id)
        if item is None:
            raise ExternalCommandNotFound(command_id)
        return item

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
            "data_plane": self.data_plane_stats(),
        }

    def data_plane_stats(self) -> dict[str, int]:
        """数据面上报计数；``stale_reports`` 必须可见，不能被静默丢弃。"""
        with self._lock:
            return {
                "reported_instances": sum(
                    1 for task in self._tasks.values() if task.data_plane is not None
                ),
                "accepted_reports": self._data_plane_reports,
                "stale_reports": self._stale_reports,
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
    "COMMAND_OUTCOMES",
    "DEFAULT_COMMAND_TTL_SECONDS",
    "DEFAULT_HEARTBEAT_INTERVAL",
    "LOST",
    "LOST_FACTOR",
    "PAUSED",
    "RUNNING",
    "STOPPED",
    "ExternalCommand",
    "ExternalCommandConflict",
    "ExternalCommandExpired",
    "ExternalCommandNotFound",
    "ExternalLeaseStale",
    "ExternalTask",
    "ExternalTaskError",
    "ExternalTaskExists",
    "ExternalTaskNotFound",
    "ExternalTaskRegistry",
]
