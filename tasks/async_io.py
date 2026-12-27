"""异步 I/O 任务示例：用 asyncio 并发请求本机 HTTP 端点。

这个任务演示的是「业务侧 async I/O + 引擎线程执行」的接入方式：
  - run_once 写成 async def，引擎会在任务线程内用独立事件循环执行
  - requests 控制总请求数，concurrency 控制同时在途的请求数
  - 整体并发仍受 --job-concurrency 限制
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from task_engine import TaskParams, ThreadService


@dataclass(frozen=True)
class AsyncIOParams(TaskParams):
    """异步 I/O 任务参数；非法值在入队/注册阶段直接报错。"""

    url: str = "http://127.0.0.1:8765/health"
    requests: int = 8
    concurrency: int = 8
    timeout: float = 2.0
    interval: float = 60.0

    def __post_init__(self) -> None:
        parsed = urlparse(self.url)
        if parsed.scheme != "http" or not parsed.hostname:
            raise ValueError(f"url must be a valid http URL, got {self.url!r}")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"url has an invalid port: {self.url!r}") from exc
        if not 1 <= self.requests <= 64:
            raise ValueError(f"requests must be in [1, 64], got {self.requests}")
        if not 1 <= self.concurrency <= 64:
            raise ValueError(f"concurrency must be in [1, 64], got {self.concurrency}")
        if self.timeout <= 0:
            raise ValueError(f"timeout must be > 0, got {self.timeout}")
        if self.interval <= 0:
            raise ValueError(f"interval must be > 0, got {self.interval}")


class AsyncIOTask(ThreadService):
    """并发读取本机 HTTP /health，验证异步 I/O 与结果汇总。"""

    name = "async_io"
    remote_invocable = True
    params_schema = AsyncIOParams

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        params = self.params
        if not isinstance(params, AsyncIOParams):
            raise TypeError("async_io requires params_schema=AsyncIOParams")
        parsed = urlparse(params.url)
        self._url = params.url
        self._host = parsed.hostname or "127.0.0.1"
        self._port = parsed.port or 80
        self._path = parsed.path or "/"
        if parsed.query:
            self._path += "?" + parsed.query
        self._requests = params.requests
        self._concurrency = min(params.concurrency, params.requests)
        self._timeout = params.timeout
        self._interval = params.interval

    async def _fetch(self) -> tuple[int, float]:
        """执行一次 HTTP 请求，返回 (status_code, elapsed_ms)。"""
        started = time.perf_counter()
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(self._host, self._port), timeout=self._timeout
        )
        try:
            request = (
                f"GET {self._path} HTTP/1.1\r\n"
                f"Host: {self._host}:{self._port}\r\n"
                "Accept: */*\r\n"
                "Connection: close\r\n\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()
            status_line = await asyncio.wait_for(
                reader.readline(), timeout=self._timeout
            )
            await asyncio.wait_for(reader.read(), timeout=self._timeout)
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        elapsed_ms = (time.perf_counter() - started) * 1000
        parts = status_line.split(maxsplit=2)
        status = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 0
        self.logger.debug("async_io: %s %.1fms", status_line.strip(), elapsed_ms)
        return status, elapsed_ms

    async def run_once(self) -> dict[str, object]:
        semaphore = asyncio.Semaphore(self._concurrency)

        async def guarded_fetch() -> tuple[int, float]:
            async with semaphore:
                return await self._fetch()

        started = time.perf_counter()
        outcomes = await asyncio.gather(
            *(guarded_fetch() for _ in range(self._requests)),
            return_exceptions=True,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000

        statuses: list[int] = []
        latencies: list[float] = []
        errors: Counter[str] = Counter()
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                statuses.append(0)
                errors[type(outcome).__name__] += 1
                continue
            status, latency = outcome
            statuses.append(status)
            latencies.append(latency)

        ok = sum(1 for status in statuses if 200 <= status < 300)
        failed = self._requests - ok
        result = {
            "url": self._url,
            "requests": self._requests,
            "concurrency": self._concurrency,
            "ok": ok,
            "failed": failed,
            "elapsed_ms": round(elapsed_ms, 2),
            "latency_ms": self._latency_summary(latencies),
            "errors": dict(errors) if errors else None,
        }
        self.last_result = result
        self.logger.info(
            "async_io: %d/%d ok in %.1fms (concurrency=%d)",
            ok,
            self._requests,
            elapsed_ms,
            self._concurrency,
        )
        if ok == 0:
            raise RuntimeError(
                f"async_io: all {self._requests} requests failed: {dict(errors)}"
            )
        return result

    @staticmethod
    def _latency_summary(values: list[float]) -> dict[str, float] | None:
        if not values:
            return None
        ordered = sorted(values)

        def pick(ratio: float) -> float:
            index = min(len(ordered) - 1, int(len(ordered) * ratio))
            return round(ordered[index], 2)

        return {
            "p50": pick(0.50),
            "p95": pick(0.95),
            "max": round(ordered[-1], 2),
        }

    def idle_seconds(self) -> float:
        return self._interval
