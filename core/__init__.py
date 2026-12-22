"""示例：任务引擎核心接口说明。

本模块是 ``stock_services`` 任务引擎的**最小可运行副本**——
剥离了 MySQL / Redis / Tushare 等外部依赖，仅保留引擎骨架。

复制说明（见同目录 README.md）：
1. 把 ``task_engine/`` 整个目录拷到任意项目下
2. 在 ``tasks/`` 里写自定义任务（继承 ThreadService）
3. 运行 ``python run.py`` 启动引擎
"""

from .base import ThreadService
from .history import RunHistoryStore
from .params import ParamContractError, TaskParams
from .registry import ServiceDescriptor, construct_service, discover_services

__all__ = [
    "ThreadService",
    "TaskParams",
    "ParamContractError",
    "RunHistoryStore",
    "discover_services",
    "construct_service",
    "ServiceDescriptor",
]
