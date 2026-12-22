"""任务目录热发现服务。

作为普通 ThreadService 运行，由引擎统一监控/暂停/停止：
- ``run_once`` 调用 ``HotTaskRegistry.refresh()``
- ``idle_seconds`` 控制扫描周期（默认 2s）
- 发现变化时把差异写入 ``last_result``，可在 /services 与 /status 中查看
"""

from __future__ import annotations

from typing import Any

from task_engine.core.base import ThreadService


class TaskRegistryTask(ThreadService):
    """周期性扫描任务目录，把新任务类注册到 HotTaskRegistry。"""

    name = ""  # 空 name → discover_services 跳过，需显式构造并传 name

    def __init__(self, *, registry: Any, interval: float = 2.0, **kwargs):
        super().__init__(**kwargs)
        self._registry = registry
        self._interval = max(0.5, float(interval))
        self.last_result = {"added": [], "updated": [], "missing": []}

    def run_once(self) -> None:
        diff = self._registry.refresh()
        if diff["added"] or diff["updated"] or diff["missing"] or diff["errors"]:
            self.last_result = {
                "added": [x["name"] for x in diff["added"]],
                "updated": [x["name"] for x in diff["updated"]],
                "missing": [x["name"] for x in diff["missing"]],
                "errors": diff["errors"],
                "generation": diff.get("generation"),
            }

    def idle_seconds(self) -> float:
        return self._interval
