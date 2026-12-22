"""多实例协调层。

把单机内存控制升级为"全局期望状态控制"：

  - ``models``    — DesiredState / ObservedState / InstanceInfo 数据模型
  - ``store``     — 期望状态存储抽象（Memory 回退 + Redis 生产实现）
  - ``agent``     — 实例 Agent：心跳、监听分配、本地对账、上报观测
  - ``leader``    — Leader 协调器：租约、分配、滚动升级、失联接管

设计详见 ``task_engine/docs/multi-instance-coordination.html``。
"""

from .agent import InstanceAgent
from .leader import LeaderReconciler
from .models import (
    TASK_STATUS_ACTIVE,
    TASK_STATUS_DRAINING,
    TASK_STATUS_STOPPED,
    DesiredState,
    InstanceInfo,
    ObservedState,
)
from .store import (
    DesiredStateStore,
    MemoryDesiredStateStore,
    RedisDesiredStateStore,
    make_store,
)

__all__ = [
    "DesiredState",
    "ObservedState",
    "InstanceInfo",
    "TASK_STATUS_ACTIVE",
    "TASK_STATUS_DRAINING",
    "TASK_STATUS_STOPPED",
    "DesiredStateStore",
    "MemoryDesiredStateStore",
    "RedisDesiredStateStore",
    "make_store",
    "InstanceAgent",
    "LeaderReconciler",
]
