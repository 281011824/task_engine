"""task_engine — 最小可运行的后台任务引擎。

独立副本，零外部依赖（无 MySQL / Redis）。
复制整个 ``task_engine/`` 目录到任意项目下即可使用。

快速上手::

    from task_engine import ThreadService, discover_services, construct_service
    from task_engine import HealthServer, APIServer, RunRequest, RunResult, dispatch

一行 import 拿全功能。底层模块路径保持向后兼容：
``from task_engine.core.api_server import APIServer`` 依然有效。
"""

# 导入顺序即依赖顺序：core 内部模块会反向 import 本包，打乱会触发循环导入。
from .core.base import ThreadService  # noqa: I001
from .core.history import RunHistoryStore
from .core.params import ParamContractError, TaskParams
from .core.registry import ServiceDescriptor, construct_service, discover_services
from .core.health import HealthServer
from .core.api_server import APIServer
from .core.events import Batch, Event, EventBus, Gap, Subscription, get_event_bus
from .core.extensions import (
    Extension,
    ExtensionContext,
    RouteRegistry,
    load_extensions,
)
from .core.transport import RunRequest, RunResult, dispatch
from .core.task_manager import TaskEntry, TaskManager, TaskStatus

__all__ = [
    "ThreadService",
    "TaskParams",
    "ParamContractError",
    "RunHistoryStore",
    "ServiceDescriptor",
    "construct_service",
    "discover_services",
    "HealthServer",
    "APIServer",
    "Batch",
    "Event",
    "EventBus",
    "Gap",
    "Subscription",
    "get_event_bus",
    "Extension",
    "ExtensionContext",
    "RouteRegistry",
    "load_extensions",
    "RunRequest",
    "RunResult",
    "dispatch",
    "TaskManager",
    "TaskStatus",
    "TaskEntry",
]
