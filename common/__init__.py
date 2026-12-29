"""公共基础组件层（零业务语义、仅依赖 Python 标准库）。

职责边界：
- ``thread_pool``：有界可复用线程池；
- ``process_pool``：通用短任务进程池封装；
- ``queue``：有锁队列、SPSC 队列与后端工厂（moodycamel native 绑定未接入时显式失败）；
- ``timeutils``：UTC 时间工具；
- ``redaction``：敏感信息脱敏。

依赖方向：``business/`` / ``network/`` / ``core/`` 可依赖 ``common/``；
``common/`` 不依赖以上任何一层，也不依赖 ``messages/``。
"""

from task_engine.common.process_pool import BoundedProcessPool, ProcessPoolError
from task_engine.common.queue import (
    LockedQueue,
    QueueBackendUnavailable,
    QueueClosed,
    QueueEmpty,
    QueueError,
    QueueFull,
    SPSCQueue,
    create_queue,
    moodycamel_available,
)
from task_engine.common.redaction import (
    REDACTED,
    SENSITIVE_KEY_PARTS,
    is_sensitive_key,
    redact,
    redact_headers,
    redact_text,
)
from task_engine.common.thread_pool import (
    BoundedDaemonThreadPool,
    PoolTask,
    ThreadPoolClosed,
)
from task_engine.common.timeutils import utc_ms_now, utc_now

__all__ = [
    "REDACTED",
    "SENSITIVE_KEY_PARTS",
    "BoundedDaemonThreadPool",
    "BoundedProcessPool",
    "LockedQueue",
    "PoolTask",
    "ProcessPoolError",
    "QueueBackendUnavailable",
    "QueueClosed",
    "QueueEmpty",
    "QueueError",
    "QueueFull",
    "SPSCQueue",
    "ThreadPoolClosed",
    "create_queue",
    "is_sensitive_key",
    "moodycamel_available",
    "redact",
    "redact_headers",
    "redact_text",
    "utc_ms_now",
    "utc_now",
]
