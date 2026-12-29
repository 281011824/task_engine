from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any

import pytest
from task_engine.network.http.health import HealthServer


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_health_server_rate_limit_rejects_burst_with_429() -> None:
    port = _free_port()
    server = HealthServer(
        [],
        host="127.0.0.1",
        port=port,
        max_connections_per_second=0.0001,
    )
    server.start()
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=5
        ) as resp:
            assert resp.status == 200
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5)
        assert excinfo.value.code == 429
        body: dict[str, Any] = json.loads(excinfo.value.read().decode("utf-8"))
        assert body["reason"] == "connection rate limit"
        stats = server.budget_stats()
        assert stats["rate_limited_requests"] >= 1
        assert stats["max_connections_per_second"] == 0.0001
    finally:
        server.stop()


@pytest.mark.parametrize("bad", [0, -1, True, "2"])
def test_http_rate_limit_rejects_invalid_configuration(bad: Any) -> None:
    with pytest.raises(ValueError, match="max_connections_per_second"):
        HealthServer([], max_connections_per_second=bad)
