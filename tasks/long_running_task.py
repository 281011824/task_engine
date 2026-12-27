"""任务 7 — 耗时 CPU 密集型任务（子进程隔离）。

演示场景：
  ① 纯 Python CPU 计算（找素数），故意耗时 1-3 秒
  ② 用 multiprocessing.Process 跑，避免占住 GIL 饿死其他线程
  ③ 引擎本身是 threading，CPU 密集任务不拆分出进程就会严重影响其他任务延迟

零外部依赖（只用 multiprocessing / math）。
"""

from __future__ import annotations

import math
import multiprocessing as mp
import time

from task_engine import ThreadService


def _is_prime(n: int) -> bool:
    """纯 CPU 密集：判断是否素数（故意不做任何跳过优化）。"""
    if n < 2:
        return False
    if n == 2:
        return True
    if n % 2 == 0:
        return False
    # 故意"慢" — 只用 math.isqrt 但循环不做 step=2 跳过
    for i in range(3, math.isqrt(n) + 1):
        if n % i == 0:
            return False
    return True


def _count_primes(limit: int, queue: mp.Queue) -> None:
    """子进程里跑：计算 2..limit 之间的素数个数。"""
    count = sum(1 for i in range(2, limit + 1) if _is_prime(i))
    queue.put(count)


class LongRunningTask(ThreadService):
    """每 15 秒跑一次 CPU 密集计算，放在子进程里隔离 GIL。"""

    name = "long_running"

    def __init__(
        self, *, prime_limit: int = 50000, process_timeout: float = 20.0, **kwargs
    ):
        super().__init__(**kwargs)
        self._prime_limit = prime_limit
        self._process_timeout = process_timeout
        # Windows 下 multiprocessing 需要 spawn，设个启动方式
        try:
            mp.set_start_method("spawn", force=False)
        except RuntimeError:
            pass  # 已经设过了就忽略

    def run_once(self):
        """把子进程启动 + 结果取回放在 ThreadService 的线程里。"""
        t0 = time.time()
        queue: mp.Queue = mp.Queue()
        proc = mp.Process(target=_count_primes, args=(self._prime_limit, queue))
        proc.start()
        proc.join(self._process_timeout)

        if proc.is_alive():
            # 超时了，强杀
            proc.terminate()
            proc.join(1)
            self.logger.error(
                "long_running: timeout after %.1fs", self._process_timeout
            )
            self.last_result = {
                "error": "timeout",
                "elapsed_ms": (time.time() - t0) * 1000,
            }
            return

        try:
            count = queue.get_nowait()
        except Exception:
            count = -1  # 拿不到结果（进程异常退出）

        elapsed_ms = (time.time() - t0) * 1000
        self.last_result = {
            "prime_limit": self._prime_limit,
            "prime_count": count,
            "elapsed_ms": round(elapsed_ms, 1),
        }
        self.logger.info(
            "long_running: primes up to %d = %d (%.0fms)",
            self._prime_limit,
            count,
            elapsed_ms,
        )

    def idle_seconds(self) -> float:
        return 15.0
