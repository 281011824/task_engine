"""多实例协调数据模型。

所有跨实例共享的状态都序列化为 JSON 存进 Redis（或内存），字段语义：

  - ``DesiredState``  — 控制面写入的全局期望（唯一真源）
  - ``ObservedState`` — 实例上报的本地观测（用于漂移检测）
  - ``InstanceInfo``  — 实例心跳（TTL 过期即失联）

关键不变量：
  * ``generation`` 单调递增；控制面写必须 CAS，旧 generation 指令被丢弃。
  * ``version`` 是任务代码版本（hot registry 的 sha256[:12]），滚动升级的依据。
  * 任务执行语义为 at-least-once，业务侧必须幂等。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any

# ---- 任务期望状态 --------------------------------------------------------
TASK_STATUS_ACTIVE = "active"
TASK_STATUS_DRAINING = "draining"
TASK_STATUS_STOPPED = "stopped"
_TASK_STATUSES = {TASK_STATUS_ACTIVE, TASK_STATUS_DRAINING, TASK_STATUS_STOPPED}

# ---- 观测状态 ------------------------------------------------------------
OBS_STARTING = "starting"
OBS_RUNNING = "running"
OBS_PAUSED = "paused"
OBS_STOPPING = "stopping"
OBS_ERROR = "error"
OBS_ABSENT = "absent"


def _now() -> float:
    return time.time()


def _as_bool(value: Any, default: bool = False) -> bool:
    """跨存储反序列化布尔（Redis 把所有值存成字符串）。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


@dataclass
class DesiredState:
    """一个任务的全局期望状态。"""

    task: str                              # 逻辑名（= ThreadService.name）
    class_path: str | None = None          # "pkg.mod.ClassName"（与 file_path 二选一）
    file_path: str | None = None
    class_name: str | None = None
    version: str = ""                      # 代码版本（sha256[:12]），滚动依据
    kwargs: dict = field(default_factory=dict)
    replicas: int = 1
    isolation: bool = True                 # 协调模式默认子进程隔离
    status: str = TASK_STATUS_ACTIVE       # active | draining | stopped
    generation: int = 0                    # 存储层 CAS 用，写入时由 store 赋值
    updated_at: float = field(default_factory=_now)

    # ---------------------------------------------------------------- 校验
    def validate(self) -> None:
        if not self.task or not isinstance(self.task, str):
            raise ValueError("desired.task must be a non-empty string")
        if not self.class_path and not (self.file_path and self.class_name):
            raise ValueError(
                "desired requires class_path, or file_path + class_name"
            )
        if self.status not in _TASK_STATUSES:
            raise ValueError(f"invalid status: {self.status!r}")
        if not isinstance(self.kwargs, dict):
            raise ValueError("kwargs must be a dict")
        if any(not isinstance(k, str) for k in self.kwargs):
            raise ValueError("kwargs keys must be strings")
        self.replicas = max(1, int(self.replicas))
        self.isolation = bool(self.isolation)

    # ---------------------------------------------------------- 序列化
    def to_dict(self) -> dict:
        d = asdict(self)
        d["kwargs"] = json.dumps(self.kwargs, ensure_ascii=False)
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "DesiredState":
        if not isinstance(d, dict):
            raise ValueError("desired record must be an object")
        kwargs_raw = d.get("kwargs")
        if isinstance(kwargs_raw, str):
            try:
                kwargs = json.loads(kwargs_raw)
            except (TypeError, ValueError):
                kwargs = {}
        elif isinstance(kwargs_raw, dict):
            kwargs = kwargs_raw
        else:
            kwargs = {}
        return cls(
            task=str(d.get("task", "")),
            class_path=d.get("class_path") or None,
            file_path=d.get("file_path") or None,
            class_name=d.get("class_name") or None,
            version=str(d.get("version", "")),
            kwargs=kwargs,
            replicas=_as_int(d.get("replicas"), 1) or 1,
            isolation=_as_bool(d.get("isolation"), True),
            status=str(d.get("status", TASK_STATUS_ACTIVE)),
            generation=_as_int(d.get("generation"), 0),
            updated_at=_as_float(d.get("updated_at"), 0.0),
        )


@dataclass
class ObservedState:
    """某实例上某任务的观测状态。"""

    instance_id: str
    task: str
    version: str = ""
    pid: int | None = None
    status: str = OBS_ABSENT
    restarts: int = 0
    last_error: str | None = None
    heartbeat: float = field(default_factory=_now)
    generation: int = 0                 # 该实例所观测到的 desired.generation

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ObservedState":
        if not isinstance(d, dict):
            raise ValueError("observed record must be an object")
        pid_raw = d.get("pid")
        pid = _as_int(pid_raw, -1)
        pid = None if pid <= 0 else pid
        err = d.get("last_error")
        if err == "" or err is None:
            err = None
        return cls(
            instance_id=str(d.get("instance_id", "")),
            task=str(d.get("task", "")),
            version=str(d.get("version", "")),
            pid=pid,
            status=str(d.get("status", OBS_ABSENT)),
            restarts=_as_int(d.get("restarts"), 0),
            last_error=err,
            heartbeat=_as_float(d.get("heartbeat"), 0.0),
            generation=_as_int(d.get("generation"), 0),
        )


@dataclass
class InstanceInfo:
    """实例心跳信息。"""

    instance_id: str
    zone: str = "default"
    capacity: int = 10
    version: str = ""                   # 引擎版本（用于滚动升级感知）
    last_seen: float = field(default_factory=_now)
    tasks: list[str] = field(default_factory=list)
    leader: bool = False

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "InstanceInfo":
        if not isinstance(d, dict):
            raise ValueError("instance record must be an object")
        return cls(
            instance_id=str(d.get("instance_id", "")),
            zone=str(d.get("zone", "default")),
            capacity=_as_int(d.get("capacity"), 10) or 10,
            version=str(d.get("version", "")),
            last_seen=_as_float(d.get("last_seen"), 0.0),
            tasks=list(d.get("tasks", []) or []),
            leader=_as_bool(d.get("leader"), False),
        )


class CoordEvent:
    """事件总线消息类型常量（te:events Pub/Sub）。"""

    DESIRED_CHANGED = "desired_changed"
    ASSIGN_CHANGED = "assign_changed"
    INSTANCE_CHANGED = "instance_changed"

    @staticmethod
    def make(etype: str, task: str | None = None, **extra: Any) -> dict:
        msg = {"type": etype, "ts": _now()}
        if task is not None:
            msg["task"] = task
        msg.update(extra)
        return msg
