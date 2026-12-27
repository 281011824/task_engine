"""带并发预算的 ThreadingHTTPServer（控制面与健康端点共用）。

预算耗尽时立即返回 503 + Retry-After，不继续创建线程；同时统计
accepted/rejected/active/max_active，供 /metrics 与峰值 SLO 压测证据使用。
"""

from __future__ import annotations

import threading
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
    ) -> None:
        if (
            isinstance(max_concurrent_requests, bool)
            or not isinstance(max_concurrent_requests, int)
            or max_concurrent_requests < 1
        ):
            raise ValueError(
                f"max_concurrent_requests must be a positive int, got {max_concurrent_requests!r}"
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

    def budget_snapshot(self) -> dict[str, int]:
        with self._stats_lock:
            return {
                "accepted_requests": self._accepted,
                "rejected_requests": self._rejected,
                "active_requests": self._active,
                "max_active_requests": self._max_active,
            }

    def _reject(self, request: Any) -> None:
        with self._stats_lock:
            self._rejected += 1
        body = b'{"error":"server busy","reason":"concurrency budget exhausted","retry_after":1}'
        head = (
            b"HTTP/1.1 503 Service Unavailable\r\n"
            b"Content-Type: application/json; charset=utf-8\r\n"
            b"Retry-After: 1\r\n"
            b"Connection: close\r\n"
            + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        )
        try:
            request.sendall(head + body)
        except OSError:
            pass
        finally:
            self.shutdown_request(request)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self._reject(request)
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
