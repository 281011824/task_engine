"""统一配置目录（引擎参数 / 任务参数 / 动态注册快照）。

用法::

    from task_engine.config import ConfigStore

    store = ConfigStore()                 # 默认 task_engine/config/
    defaults = store.parser_defaults()    # 作为 CLI 默认值，命令行仍可覆盖
    task = store.get_task("counter")      # {"enabled": True, "params": {...}}
    store.sync(services, descriptors=descriptors)   # 刷新 tasks/ 与 registry.json
"""

from __future__ import annotations

from .loop import ConfigSyncLoop
from .store import (
    CONFIG_DIR,
    ENGINE_SCHEMA,
    ConfigError,
    ConfigStore,
    TaskConfig,
)

__all__ = [
    "CONFIG_DIR",
    "ENGINE_SCHEMA",
    "ConfigError",
    "ConfigStore",
    "ConfigSyncLoop",
    "TaskConfig",
]
