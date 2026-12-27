"""调度窗口持久台账。

与 ``core/delivery`` 的消息 inbox 完全独立：调度窗口的生命周期、查询模式、
保留策略与消息消费不同，不共享表结构。
"""

from task_engine.core.scheduling.window_ledger import (
    WINDOW_STATES,
    WindowLedger,
    WindowOutcome,
)

__all__ = [
    "WINDOW_STATES",
    "WindowLedger",
    "WindowOutcome",
]
