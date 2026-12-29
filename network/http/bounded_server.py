"""带并发预算的 ThreadingHTTPServer（控制面与健康端点共用）。

预算耗尽时立即返回 503 + Retry-After，不继续创建线程；同时统计
accepted/rejected/active/max_active，供 /metrics 与峰值 SLO 压测证据使用。
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class BoundedThreadingHTTPServer(ThreadingHTTPServer):
    """并发有界的 HTTP 服务端；槽位在请求线程结束时归还。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler: type[BaseHTTPRequestHandler],
        *,
        max_concurrent_requests: int,
        max_connections_per_second: float | None = None,
    ) -> None:
        if (
            isinstance(max_concurrent_requests, bool)
            or not isinstance(max_concurrent_requests, int)
            or max_concurrent_requests < 1
        ):
            raise ValueError(
                f"max_concurrent_requests must be a positive int, got {max_concurrent_requests!r}"
            )
        if max_connections_per_second is not None and (
            isinstance(max_connections_per_second, bool)
            or not isinstance(max_connections_per_second, (int, float))
            or max_connections_per_second <= 0
        ):
            raise ValueError(
                "max_connections_per_second must be > 0 or None, "
                f"got {max_connections_per_second!r}"
            )
        # 默认 listen backlog=5 会在突发并发连接时触发 SYN 重试（实测 p99 升到 1s+），
        # 按并发预算放大 accept 队列；socketserver 在 server_activate 时读取该属性。
        self.request_queue_size = max(128, max_concurrent_requests * 2)
        super().__init__(server_address, request_handler)
        self._slots = threading.BoundedSemaphore(max_concurrent_requests)
        self._stats_lock = threading.Lock()
        self._rejected = 0
        self._accepted = 0
        self._active = 0
        self._max_active = 0
        self._max_connections_per_second = (
            None
            if max_connections_per_second is None
            else float(max_connections_per_second)
        )
        self._rate_tokens = (
            float(max(1, int(max_connections_per_second)))
            if max_connections_per_second is not None
            else 0.0
        )
        self._rate_capacity = self._rate_tokens
        self._rate_last_refill = time.monotonic()
        self._rate_limited = 0

    def _note_acquired(self) -> None:
        with self._stats_lock:
            self._accepted += 1
            self._active += 1
            if self._active > self._max_active:
                self._max_active = self._active

    def _note_released(self) -> None:
        with self._stats_lock:
            if self._active > 0:
                self._active -= 1

    @property
    def rejected_requests(self) -> int:
        with self._stats_lock:
            return self._rejected

    def budget_snapshot(self) -> dict[str, Any]:
        with self._stats_lock:
            return {
                "accepted_requests": self._accepted,
                "rejected_requests": self._rejected,
                "rate_limited_requests": self._rate_limited,
                "active_requests": self._active,
                "max_active_requests": self._max_active,
                "max_connections_per_second": self._max_connections_per_second,
            }

    def _allow_connection(self) -> bool:
        if self._max_connections_per_second is None:
            return True
        now = time.monotonic()
        with self._stats_lock:
            elapsed = max(0.0, now - self._rate_last_refill)
            self._rate_last_refill = now
            self._rate_tokens = min(
                self._rate_capacity,
                self._rate_tokens + elapsed * self._max_connections_per_second,
            )
            if self._rate_tokens < 1.0:
                return False
            self._rate_tokens -= 1.0
            return True

    def _reject(
        self, request: Any, *, reason: str, status: str = "503 Service Unavailable"
    ) -> None:
        with self._stats_lock:
            self._rejected += 1
            if reason == "connection rate limit":
                self._rate_limited += 1
        body = (
            f'{{"error":"{"too many requests" if status.startswith("429") else "server busy"}",'
            f'"reason":"{reason}","retry_after":1}}'
        ).encode()
        head = (
            f"HTTP/1.1 {status}\r\n".encode("ascii")
            + b"Content-Type: application/json; charset=utf-8\r\n"
            + b"Retry-After: 1\r\n"
            + b"Connection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        )
        try:
            request.sendall(head + body)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._allow_connection():
            self._reject(
                request,
                reason="connection rate limit",
                status="429 Too Many Requests",
            )
            return
        if not self._slots.acquire(blocking=False):
            self._reject(
                request,
                reason="concurrency budget exhausted",
                status="503 Service Unavailable",
            )
            return
        try:
            self._note_acquired()
            super().process_request(request, client_address)
        except Exception:
            self._note_released()
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._note_released()
            self._slots.release()
