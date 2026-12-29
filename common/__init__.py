"""公共基础组件层（零业务语义、仅依赖 Python 标准库）。

职责边界：
- ``thread_pool``：有界可复用线程池；
- ``process_pool``：通用短任务进程池封装；
- ``queue``：有锁队列、SPSC 队列与后端工厂；
- ``timeutils``：UTC 时间工具；
- ``redaction``：敏感信息脱敏；
- ``logging_utils``：request_id/trace_id 上下文与结构化日志格式。

依赖方向：``business/`` / ``network/`` / ``core/`` 可依赖 ``common/``；
``common/`` 不依赖以上任何一层，也不依赖 ``messages/``。
"""

from task_engine.common.logging_utils import (
    ContextTextFormatter,
    LogContext,
    StructuredFormatter,
    bind_log_context,
    current_request_id,
    current_trace_id,
    install_log_context_factory,
    new_request_id,
    normalize_request_id,
    request_log_context,
)
from task_engine.common.process_pool import (
    BatchError,
    BatchOutcome,
    BoundedProcessPool,
    ProcessPoolError,
)
from task_engine.common.queue import (
    LockedQueue,
    QueueClosed,
    QueueEmpty,
    QueueError,
    QueueFull,
    SPSCQueue,
    create_queue,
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
    "BatchError",
    "BatchOutcome",
    "BoundedDaemonThreadPool",
    "BoundedProcessPool",
    "ContextTextFormatter",
    "LockedQueue",
    "LogContext",
    "PoolTask",
    "ProcessPoolError",
    "QueueClosed",
    "QueueEmpty",
    "QueueError",
    "QueueFull",
    "SPSCQueue",
    "StructuredFormatter",
    "ThreadPoolClosed",
    "bind_log_context",
    "create_queue",
    "current_request_id",
    "current_trace_id",
    "install_log_context_factory",
    "is_sensitive_key",
    "new_request_id",
    "normalize_request_id",
    "redact",
    "redact_headers",
    "redact_text",
    "request_log_context",
    "utc_ms_now",
    "utc_now",
]
