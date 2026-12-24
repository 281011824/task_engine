"""task_engine — 最小可运行的后台任务引擎。

独立副本，零外部依赖（无 MySQL / Redis）。
复制整个 ``task_engine/`` 目录到任意项目下即可使用。

快速上手::

    from task_engine import ThreadService, discover_services, construct_service
    from task_engine import HealthServer, APIServer, RunRequest, RunResult, dispatch

一行 import 拿全功能。需要细粒度导入时使用分层路径，例如
``from task_engine.network.http.api_server import APIServer``。
"""

# 手工递增的发布号；线上真实身份以 /status 的 engine.commit（git describe）为准
__version__ = "0.9.0"

# 导入顺序即依赖顺序：network / core 内部模块会反向 import 本包，打乱会触发循环导入。
from .core.base import ThreadService  # noqa: I001
from .core.history import RunHistoryStore
from .core.params import ParamContractError, TaskParams
from .core.registry import (
    ServiceDescriptor,
    construct_service,
    discover_packages,
    discover_services,
)
from .core.execution import ExecutionError, resolve_execution
from .core.external import ExternalTaskRegistry
from .network.http.health import HealthServer
from .network.http.api_server import APIServer
from .core.events import Batch, Event, EventBus, Gap, Subscription, get_event_bus
from .core.extensions import (
    Extension,
    ExtensionContext,
    RouteRegistry,
    load_extensions,
)
from .network.transport import RunRequest, RunResult, dispatch
from .core.task_manager import TaskEntry, TaskManager, TaskStatus

__all__ = [
    "ThreadService",
    "TaskParams",
    "ParamContractError",
    "RunHistoryStore",
    "ServiceDescriptor",
    "construct_service",
    "discover_packages",
    "discover_services",
    "ExecutionError",
    "resolve_execution",
    "ExternalTaskRegistry",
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
