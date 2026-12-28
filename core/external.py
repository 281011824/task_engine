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
  执行结果。

持久化与重启补偿契约（F-04，``store_path`` 非空时启用，默认内存模式兼容旧调用）::

    1. 租约与全部指令写入 SQLite（``core.external_store.ExternalTaskStore``），
       每次写操作在事务内落盘后才更新内存视图；序列化/磁盘失败显式抛出，
       不留下半截状态，也不静默降级成内存模式。
    2. 引擎重启后自动恢复任务与指令；``generation_seq`` 与每任务 ``generation``
       单调不重用。旧代际上报仍被 ``ExternalLeaseStale`` 拒绝。
    3. 恢复时/首次访问时按既有心跳 sweep 把超时任务标 ``lost`` 并持久化；
       ``lost``/``stopped`` 状态在 ``snapshot()`` 与 API 中可见。
    4. 同一 task_id 的外部进程重启后，可用原 ``task_id`` + 原 ``generation``
       发 heartbeat 恢复 ``running``，并继续拉取/ACK 未过期指令（至少一次语义）。
    5. 未 ACK 指令保留原 ``command_id`` 与投递计数，重启后 GET commands 仍按原
       ID 重投；首次 ACK 结果持久化，重复 ACK 幂等、冲突结果不可覆盖。
    6. 新进程用新 task_id 注册同名任务时，按既有规则清理已 ``lost`` 的旧任务；
       旧任务未 ACK 指令随旧租约删除，不继承给新租约，避免跨租约误投。
    7. 默认内存模式（``store_path=None``）保持纯进程内语义，不承诺跨重启持久化。
"""

from __future__ import annotations

import copy
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from task_engine.core.external_store import ExternalTaskStore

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
    """线程安全的外部任务租约表（进程内单例，由 run.py 创建后共享给 Health/API Server）。

    ``store_path=None`` 时为纯内存模式（与历史行为完全兼容）；提供 SQLite 路径时
    启用持久化与重启补偿契约（见模块 docstring）。
    """

    def __init__(
        self,
        *,
        heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL,
        lost_factor: float = LOST_FACTOR,
        command_ttl_seconds: float = DEFAULT_COMMAND_TTL_SECONDS,
        clock: Any = time.time,
        store_path: str | Path | None = None,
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
        if isinstance(store_path, str) and not store_path.strip():
            raise ValueError("store_path 不能为空字符串；内存模式请显式传 None")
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
        self._store: ExternalTaskStore | None = None
        self._restored_tasks = 0
        self._restored_commands = 0
        self._lost_on_recovery = 0
        if store_path is not None:
            self._init_store(store_path)

    def _init_store(self, store_path: str | Path) -> None:
        from task_engine.core.external_store import ExternalTaskStore

        store = ExternalTaskStore(store_path)
        try:
            tasks, generation_seq = store.load_state()
            self._store = store
            self._tasks = tasks
            self._generation_seq = generation_seq
            self._restored_tasks = len(tasks)
            self._restored_commands = sum(len(task.commands) for task in tasks.values())
            before_lost = sum(1 for task in tasks.values() if task.status == LOST)
            # 恢复/首次访问即按当前时钟执行 sweep，超时任务标 lost 并持久化
            self._sweep_locked()
            after_lost = sum(1 for task in self._tasks.values() if task.status == LOST)
            self._lost_on_recovery = max(after_lost - before_lost, 0)
        except BaseException:
            self._store = None
            store.close()
            raise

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

    @property
    def store_path(self) -> str | None:
        return self._store.path if self._store is not None else None

    @property
    def persistent(self) -> bool:
        return self._store is not None

    @property
    def closed(self) -> bool:
        return self._store is not None and self._store.closed

    def _ensure_open(self) -> None:
        if self._store is not None:
            self._store.ensure_open()

    @staticmethod
    def _copy_task(task: ExternalTask) -> ExternalTask:
        """复制租约壳与指令表，用于先落盘、成功后再替换内存视图。"""
        clone = copy.copy(task)
        clone.commands = dict(task.commands)
        return clone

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
            self._ensure_open()
            self._sweep_locked()  # 先按当前时钟刷新 lost，再判断是否有同名旧租约
            if tid in self._tasks:
                raise ExternalTaskExists(
                    f"task_id {tid!r} 已注册"
                    f"（name={self._tasks[tid].name!r}）；请换 task_id 或先 DELETE"
                )
            # 同名旧租约已失联 → 视为被新进程取代，直接清掉，避免面板上留幽灵行。
            # 同名但仍在心跳的租约不清理：那可能是两个进程抢同一任务，需要人看见。
            stale = sorted(
                key
                for key, task in self._tasks.items()
                if task.name == clean_name and task.status == LOST
            )
            new_generation = self._generation_seq + 1
            task = ExternalTask(
                task_id=tid,
                name=clean_name,
                pid=pid,
                endpoint=endpoint.strip(),
                registered_at=now,
                last_heartbeat=now,
                generation=new_generation,
                meta=dict(meta or {}),
            )
            if self._store is not None:
                # 原子替换旧租约并插入新租约；失败时内存状态保持不变
                self._store.replace_task(task, stale, new_generation)
            for key in stale:
                del self._tasks[key]
            self._generation_seq = new_generation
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
            self._ensure_open()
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
            new_task = self._copy_task(task)
            new_task.last_heartbeat = now
            # 失联任务恢复心跳即视为重新存活（进程重启后复用同一 task_id 的场景）
            new_task.status = status if status is not None else RUNNING
            if runs is not None:
                new_task.runs = int(runs)
            if errors is not None:
                new_task.errors = int(errors)
            if last_result is not None:
                new_task.last_result = last_result
            if messaging is not None:
                new_task.data_plane = messaging
                new_task.data_plane_at = now
            if self._store is not None:
                self._store.upsert_task(new_task)
            self._tasks[task_id] = new_task
            if messaging is not None:
                self._data_plane_reports += 1
            return new_task.to_dict(now=now, lost_after=self._lost_after)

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
            self._ensure_open()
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
            if self._store is not None:
                self._store.upsert_command(task_id, item)
            task.commands[cid] = item
            return self._command_enqueued_payload(task, item, now=now, replayed=False)

    def pull_commands(self, task_id: str) -> list[dict[str, Any]]:
        """租出待执行/已到重投时间的指令；只有 ACK 才会终结交付。"""
        with self._lock:
            self._ensure_open()
            task = self._require(task_id)
            now = self._clock()
            due = [
                item
                for item in task.commands.values()
                if item.outcome is None
                and now < item.expires_at
                and now >= item.next_delivery_at
            ]
            new_task = self._copy_task(task)
            delivered: list[ExternalCommand] = []
            for item in due:
                updated = copy.copy(item)
                updated.deliveries += 1
                updated.last_delivered_at = now
                updated.next_delivery_at = now + self._heartbeat_interval
                new_task.commands[updated.command_id] = updated
                delivered.append(updated)
            # 拉取指令说明进程还活着，顺手续约
            new_task.last_heartbeat = now
            if self._store is not None:
                self._store.upsert_task_commands(new_task, delivered)
            self._tasks[task_id] = new_task
            return [item.to_dict(now=now) for item in delivered]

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
            self._ensure_open()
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
            updated = copy.copy(item)
            updated.outcome = outcome
            updated.result = result
            updated.error = clean_error
            updated.acknowledged_at = now
            if self._store is not None:
                self._store.upsert_command(task_id, updated)
            task.commands[command_id] = updated
            payload = updated.to_dict(now=now)
            payload["ack_replayed"] = False
            return payload

    def get_command(self, task_id: str, command_id: str) -> dict[str, Any]:
        """查询单条指令的投递与执行结果。"""
        with self._lock:
            self._ensure_open()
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
            self._ensure_open()
            if task_id not in self._tasks:
                return False
            if self._store is not None:
                self._store.delete_task(task_id)
            self._tasks.pop(task_id, None)
            return True

    # ------------------------------------------------------------------ 读操作
    def get(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._ensure_open()
            self._sweep_locked()
            task = self._tasks.get(task_id)
            if task is None:
                return None
            return task.to_dict(now=self._clock(), lost_after=self._lost_after)

    def list_tasks(self) -> list[dict[str, Any]]:
        """按任务名排序返回全部租约（稳定顺序，便于 diff 与面板对比）。"""
        with self._lock:
            self._ensure_open()
            self._sweep_locked()
            now = self._clock()
            return [
                task.to_dict(now=now, lost_after=self._lost_after)
                for task in sorted(self._tasks.values(), key=lambda item: item.name)
            ]

    def sweep(self) -> list[str]:
        """把超时未心跳的任务标记 lost，返回本次新失联的任务名。"""
        with self._lock:
            self._ensure_open()
            return self._sweep_locked()

    def persistence_stats(self) -> dict[str, Any]:
        """持久化与恢复观测视图（内存模式 enabled=False）。"""
        with self._lock:
            self._ensure_open()
            return {
                "enabled": self._store is not None,
                "path": self.store_path,
                "generation_seq": self._generation_seq,
                "restored_tasks": self._restored_tasks,
                "restored_commands": self._restored_commands,
                "lost_on_recovery": self._lost_on_recovery,
            }

    def recovery_report(self) -> dict[str, Any]:
        """重启补偿/恢复报告：持久化、恢复、lost 与指令投递计数。"""
        with self._lock:
            self._ensure_open()
            self._sweep_locked()
            now = self._clock()
            tasks = list(self._tasks.values())
            commands = [command for task in tasks for command in task.commands.values()]
            unacked = [command for command in commands if command.outcome is None]
            return {
                "persistent": self._store is not None,
                "store_path": self.store_path,
                "restored_tasks": self._restored_tasks,
                "restored_commands": self._restored_commands,
                "lost_on_recovery": self._lost_on_recovery,
                "tasks_total": len(tasks),
                "running": sum(1 for task in tasks if task.status == RUNNING),
                "paused": sum(1 for task in tasks if task.status == PAUSED),
                "lost": sum(1 for task in tasks if task.status == LOST),
                "stopped": sum(1 for task in tasks if task.status == STOPPED),
                "commands_total": len(commands),
                "pending_commands": sum(
                    1 for command in unacked if now < command.expires_at
                ),
                "expired_commands": sum(
                    1 for command in unacked if now >= command.expires_at
                ),
                "acked_commands": len(commands) - len(unacked),
                "generation_seq": self._generation_seq,
                "stale_reports": self._stale_reports,
                "data_plane_reports": self._data_plane_reports,
            }

    def snapshot(self) -> dict[str, Any]:
        """聚合视图：/status 与 /api/v1/tasks 共用。"""
        with self._lock:
            self._ensure_open()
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
                "persistence": self.persistence_stats(),
            }

    def data_plane_stats(self) -> dict[str, int]:
        """数据面上报计数；``stale_reports`` 必须可见，不能被静默丢弃。"""
        with self._lock:
            self._ensure_open()
            return {
                "reported_instances": sum(
                    1 for task in self._tasks.values() if task.data_plane is not None
                ),
                "accepted_reports": self._data_plane_reports,
                "stale_reports": self._stale_reports,
            }

    def close(self) -> None:
        """释放持久化 SQLite 连接与写者锁；内存模式为空操作，可重复调用。"""
        with self._lock:
            if self._store is not None:
                self._store.close()

    def _sweep_locked(self) -> list[str]:
        now = self._clock()
        newly_lost: list[str] = []
        updated: list[ExternalTask] = []
        for task in self._tasks.values():
            if task.status in (LOST, STOPPED):
                continue
            if now - task.last_heartbeat > self._lost_after:
                clone = self._copy_task(task)
                clone.status = LOST
                updated.append(clone)
                newly_lost.append(clone.name)
        if updated and self._store is not None:
            self._store.upsert_tasks(updated)
        for clone in updated:
            self._tasks[clone.task_id] = clone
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
