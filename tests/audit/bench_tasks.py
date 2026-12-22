"""供 APIServer 通过 class 路径反射加载的审计任务类。

bench_normal.py 会把本文件所在目录加入 sys.path，因此 class 路径写作
`bench_tasks.FastTask`（与旧审计脚本的 `audit_tasks` 口径一致）。
"""

from __future__ import annotations

import time
from typing import Any

from task_engine import ThreadService


class FastTask(ThreadService):
    """空任务：测量队列/调度开销，不含业务耗时。"""

    name = "audit_fast"
    remote_invocable = True

    def run_once(self) -> dict[str, Any]:
        return {"ok": True}


class Sleep20Task(ThreadService):
    """可控睡眠任务：端到端延迟减去睡眠时间即为调度开销。"""

    name = "audit_sleep20"
    remote_invocable = True

    def __init__(self, *, ms: int = 20, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._ms = ms

    def run_once(self) -> dict[str, Any]:
        time.sleep(self._ms / 1000.0)
        return {"slept_ms": self._ms}


class CpuTask(ThreadService):
    """固定时长忙等任务：制造 GIL/CPU 争用，观察 /health 与 on_tick 抖动。"""

    name = "audit_cpu"
    remote_invocable = True

    def __init__(self, *, ms: int = 300, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._ms = ms

    def run_once(self) -> dict[str, Any]:
        end = time.perf_counter() + self._ms / 1000.0
        iterations = 0
        while time.perf_counter() < end:
            iterations += 1
        return {"iters": iterations}
