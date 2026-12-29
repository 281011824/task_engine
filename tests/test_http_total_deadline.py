from __future__ import annotations

import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from typing import Any

import pytest
from task_engine.network.http.bounded_server import BoundedThreadingHTTPServer
from task_engine.network.http.health import HealthServer


def _wait_until(predicate: Any, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


@pytest.mark.parametrize("bad", [0, -1, True, "1"])
def test_total_request_timeout_rejects_invalid_values(bad: Any) -> None:
    with pytest.raises(ValueError, match="total_request_timeout_seconds"):
        BoundedThreadingHTTPServer(
            ("127.0.0.1", 0),
            BaseHTTPRequestHandler,
            max_concurrent_requests=1,
            total_request_timeout_seconds=bad,
        )


def test_slow_drip_request_expires_and_releases_slot() -> None:
    server = HealthServer(
        [],
        host="127.0.0.1",
        port=0,
        max_concurrent_requests=1,
        read_timeout_seconds=5.0,
        total_request_timeout_seconds=0.15,
    )
    server.start()
    port = server._actual_port
    sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
    try:
        sock.sendall(b"GET /ready HTTP/1.1\r\nHost: localhost\r\nX-Slow: ")
        assert _wait_until(
            lambda: server.budget_stats()["deadline_expired_requests"] >= 1,
            2.0,
        )
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0, 2.0)
    finally:
        sock.close()
    try:
        # 槽位已释放，新请求应正常返回 200
        probe = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        try:
            probe.sendall(
                b"GET /health HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            data = b""
            while True:
                chunk = probe.recv(4096)
                if not chunk:
                    break
                data += chunk
            assert b"200 OK" in data
        finally:
            probe.close()
    finally:
        server.stop()


def test_response_headers_cancel_total_deadline_for_streaming_body() -> None:
    class SlowBodyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def end_headers(self) -> None:
            self.server.mark_response_started(self.connection)
            super().end_headers()

        def do_GET(self) -> None:
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            time.sleep(0.35)
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: Any) -> None:
            return None

    server = BoundedThreadingHTTPServer(
        ("127.0.0.1", 0),
        SlowBodyHandler,
        max_concurrent_requests=1,
        total_request_timeout_seconds=0.12,
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        try:
            sock.sendall(
                b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
            )
            data = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
            assert data.endswith(b"ok")
        finally:
            sock.close()
        snapshot = server.budget_snapshot()
        assert snapshot["deadline_expired_requests"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)
