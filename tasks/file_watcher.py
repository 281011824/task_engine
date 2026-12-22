"""示例 3 — 长时任务：文件守护。

演示覆盖 idle_seconds 实现「工作时段内高频轮询 + 非工作时段长休眠」。
"""

from __future__ import annotations

import os
from datetime import datetime

from task_engine import ThreadService


class FileWatcherTask(ThreadService):
    """每 1 秒检查目标文件是否存在；每分钟写一次日志。"""

    name = "file_watcher"

    def __init__(self, *, watch_path: str = "/tmp/example.txt", **kwargs):
        super().__init__(**kwargs)
        self.watch_path = watch_path

    def run_once(self):
        exists = os.path.exists(self.watch_path)
        size = os.path.getsize(self.watch_path) if exists else 0
        self.last_result = {
            "path": self.watch_path,
            "exists": exists,
            "size": size,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
        }
        self.logger.info(
            "watching %s → exists=%s size=%d", self.watch_path, exists, size
        )

    def idle_seconds(self) -> float:
        # 9:00-18:00 高频，夜间低频
        h = datetime.now().hour
        return 1.0 if 9 <= h < 18 else 30.0
