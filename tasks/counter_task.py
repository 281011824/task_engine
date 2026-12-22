"""示例 1 — 简单周期任务：计数器。

每 2 秒 +1 一次，演示最基本的 ThreadService 用法。
"""
from __future__ import annotations

import time
from task_engine import ThreadService


class CounterTask(ThreadService):
    """每 2 秒给计数器 +1。"""

    name = "counter"        # ① 必须设置 name（也是日志 / 监控里的服务标识）

    # 🔒 声明可被外部一次性执行通道调用（H-1 白名单）；其余任务默认不可远程执行
    remote_invocable = True

    def __init__(self, *, counter_name: str = "default", **kwargs):
        super().__init__(**kwargs)
        self.counter_name = counter_name   # ② 自定义参数
        self.value = 0

    def run_once(self):                   # ③ 必须实现
        self.value += 1
        self.last_result = {"counter": self.value, "at": time.time()}
        self.logger.info("[%s] counter = %d", self.counter_name, self.value)

    def idle_seconds(self) -> float:      # ④ 可选覆盖：控制跑多勤
        return 2.0
