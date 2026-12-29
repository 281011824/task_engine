"""任务 4 — 异步网络请求任务（concurrent.futures + 超时）。

演示场景：
  ① ThreadPoolExecutor 把慢 IO 变成非阻塞，run_once 本身不卡引擎
  ② stdlib urllib + 连接超时 + 重试（引擎自带指数退避兜底）
  ③ 并发请求多个 URL（真实项目里换成你的数据 API）

零外部依赖（只用 concurrent.futures / urllib）。
"""

from __future__ import annotations

import random
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutTimeout
from urllib.parse import urlparse

from task_engine import ThreadService

_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})


def validate_fetch_url(url: str) -> str:
    """只允许无凭据的 http/https URL，拒绝 file/ftp/内联凭据等危险输入。"""
    if not isinstance(url, str) or not url.strip():
        raise ValueError("url must be a non-empty string")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES:
        raise ValueError(f"unsupported url scheme: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError("url must include a host")
    if parsed.username or parsed.password:
        raise ValueError("url must not embed credentials")
    return url.strip()


class NetworkTask(ThreadService):
    """每 6 秒并发请求几个 URL，带 2 秒超时。"""

    name = "network"

    def __init__(
        self,
        *,
        urls: list[str] | None = None,
        request_timeout: float = 2.0,
        simulate_flake: bool = True,
        flake_probability: float = 0.3,
        rng: random.Random | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._rng = rng if rng is not None else random.Random()
        # 默认用几个稳定的公共端点做示例
        self.urls = [
            validate_fetch_url(url)
            for url in (
                urls
                or [
                    "https://httpbin.org/get",
                    "https://example.com",
                ]
            )
        ]
        self.request_timeout = request_timeout
        self._simulate_flake = simulate_flake
        self._flake_probability = flake_probability
        # 模块级 Executor，避免每次 run_once 都新建线程池
        self._pool = ThreadPoolExecutor(max_workers=len(self.urls) or 2)

    # ------------------------------------------------------------- 核心：并发请求
    def _fetch_one(self, url: str) -> tuple[str, float, int | None, str | None]:
        """请求单个 URL，返回 (url, latency_ms, status, error)。"""
        t0 = time.time()
        try:
            validated = validate_fetch_url(url)
            req = urllib.request.Request(
                validated, headers={"User-Agent": "task-engine/1.0"}
            )
            with urllib.request.urlopen(  # nosec B310 - scheme/host validated above
                req, timeout=self.request_timeout
            ) as resp:
                _ = resp.read(256)  # 只读前 256 字节够了
                return url, (time.time() - t0) * 1000, resp.status, None
        except Exception as exc:
            return url, (time.time() - t0) * 1000, None, str(exc)

    def run_once(self):
        """并发请求所有 URL，汇总结果。"""
        # 模拟一个"不稳定"的服务，30% 概率让其中一个 URL 失败 — 演示退避
        if (
            self._simulate_flake
            and self._rng.random() < self._flake_probability
            and len(self.urls) > 0
        ):
            # 抛异常让引擎的指数退避接管
            raise RuntimeError("simulated network flake in network_task")

        futures = {self._pool.submit(self._fetch_one, u): u for u in self.urls}
        results = []
        for fut, url in futures.items():
            try:
                results.append(fut.result(timeout=self.request_timeout + 1.0))
            except FutTimeout:
                results.append((url, -1.0, None, "future_timeout"))

        success = [r for r in results if r[3] is None]
        self.last_result = {
            "total": len(results),
            "success": len(success),
            "avg_latency_ms": round(
                sum(r[1] for r in success) / max(len(success), 1), 2
            ),
            "urls": [
                {
                    "url": r[0],
                    "latency_ms": round(r[1], 1),
                    "status": r[2],
                    "error": r[3],
                }
                for r in results
            ],
        }
        self.logger.info(
            "network: %d/%d OK, avg_latency=%.1fms",
            len(success),
            len(results),
            self.last_result["avg_latency_ms"],
        )

    def idle_seconds(self) -> float:
        return 6.0

    # ------------------------------------------------------------- 优雅关闭
    def stop(self) -> None:
        self.logger.info("network: shutting down thread pool ...")
        self._pool.shutdown(wait=False)
        super().stop()
