"""task_engine 适配层 — 桥接 stock_services。

设计原则：
  1. 不修改 task_engine/core/*.py
  2. 新增 StockServiceBase（继承 task_engine ThreadService + 桥接 TaskSchedule）
  3. construct_stock_service() 反射注入 stock_services 固定五依赖池
  4. HealthServer + APIServer + Transport 直接从 task_engine 导入

使用方法（runner_new.py）：
  from task_engine import HealthServer, APIServer, RunRequest, RunResult, dispatch
  from task_engine.adapters import (
      StockServiceBase,
      construct_stock_service,
      discover_stock_services,
  )
"""

from task_engine.adapters.bridge import (
    StockServiceBase,
    construct_stock_service,
    discover_stock_services,
)

__all__ = [
    "StockServiceBase",
    "construct_stock_service",
    "discover_stock_services",
]
