"""示例任务：HelloWorldTask — 每 3 秒打印一句问候。"""

from __future__ import annotations

import time

from task_engine import ThreadService


class HelloWorldTask(ThreadService):
    """示例任务：可远程调用，返回 greeting 供 API/CLI/演示使用。"""

    name = "hello_world"
    remote_invocable = True

    def __init__(self, *, say_hello: str = "hi", **kwargs):
        super().__init__(**kwargs)
        self.say_hello = say_hello
        self._count = 0

    def run_once(self):
        self._count += 1
        return {
            "msg": self.say_hello,
            "count": self._count,
            "at": time.time(),
        }

    def idle_seconds(self) -> float:
        return 3.0
