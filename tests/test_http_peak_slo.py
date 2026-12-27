"""BATCH-32 / PERF-P1-01 HTTP 峰值、慢连接、限速与恢复回归（真实 HTTP/socket）。

覆盖：
- 百分位与 SLO 评估纯函数（确定性、失败时必须显式报失败）；
- 健康端点并发预算：槽位耗尽 503 + Retry-After，释放后恢复；
- 控制面慢连接超时释放预算，过载计数/并发线程峰值统计正确；
- 认证失败 429 + Retry-After、锁定期 fail-closed、到期恢复；
- 金融场景：RBAC 并发读 + 暴力猜测限速 + 审计链完整；
- listen backlog 不再成为突发并发的瓶颈（p99 SLO）。
"""

from __future__ import annotations

import importlib.util
import json
import socket
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from task_engine.core.security import (
    ROLE_VIEWER,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DRILL_PATH = ENGINE_ROOT / "scripts" / "drill" / "http_peak_slo.py"


def _load_drill_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("http_peak_slo_drill", DRILL_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    url: str,
    *,
    token: str = "",
) -> tuple[int, Any, dict[str, str]]:
    request = urllib.request.Request(url, method="GET")
    if token:
        request.add_header("X-API-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=5.0) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body), dict(response.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = body
        return exc.code, payload, dict(exc.headers)


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# ---------------------------------------------------------------- 1. 纯函数
def test_percentile_is_deterministic_and_interpolates() -> None:
    drill = _load_drill_module()
    values = [1.0, 2.0, 3.0, 4.0]
    assert drill._percentile([], 99.0) == 0.0
    assert drill._percentile([5.0], 99.0) == 5.0
    assert drill._percentile(values, 50.0) == 2.5
    assert drill._percentile(values, 100.0) == 4.0
    assert drill._percentile(values, 99.0) == pytest.approx(3.97)
    assert drill._percentile(values, 99.0) == drill._percentile(
        list(reversed(values)), 99.0
    )


def test_evaluate_slo_flags_violations_loudly() -> None:
    drill = _load_drill_module()
    thresholds = {
        "max_concurrent_requests": 64,
        "read_timeout_seconds": 1.0,
        "concurrency_p99_ms": 100.0,
        "peak_min_success_rate": 0.9,
        "slow_close_margin_s": 1.0,
    }
    scenario = {
        "concurrency": 20,
        "unexpected_responses": 0,
        "error_count": 0,
        "throttled_429": 0,
        "missing_retry_after": 0,
        "statuses": {"200": 20},
        "success_rate": 1.0,
        "p99_ms": 250.0,
        "server_stats": {"max_active_requests": 20},
    }
    checks = drill.evaluate_slo({"concurrency_20": scenario}, thresholds)
    failed = {item["name"] for item in checks if not item["passed"]}
    assert failed == {"concurrency_20_p99_ms"}

    profile = scenario | {
        "p99_ms": 50.0,
        "unexpected_responses": 1,
        "missing_retry_after": 1,
        "success_rate": 0.5,
    }
    checks2 = drill.evaluate_slo(
        {"concurrency_100": profile | {"concurrency": 100}}, thresholds
    )
    failed2 = {item["name"] for item in checks2 if not item["passed"]}
    assert "concurrency_100_p99_ms" not in failed2
    assert "concurrency_100_response_contract" in failed2
    assert "concurrency_100_success_rate" in failed2


# ---------------------------------------------------------------- 2. 并发预算与恢复
def test_health_server_bounded_budget_rejects_and_recovers() -> None:
    port = _free_port()
    server = HealthServer(
        [],
        host="127.0.0.1",
        port=port,
        max_concurrent_requests=1,
        read_timeout_seconds=2.0,
    )
    server.start()
    slow = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    try:
        slow.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n")
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 1)
        status, body, headers = _request(f"http://127.0.0.1:{port}/health")
        assert status == 503
        assert body["error"] == "server busy"
        assert headers.get("Retry-After") == "1"
        stats = server.budget_stats()
        assert stats["max_concurrent_requests"] == 1
        assert stats["rejected_requests"] == 1
        assert stats["max_active_requests"] == 1
    finally:
        slow.close()
    try:
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0)
        status, body, _headers = _request(f"http://127.0.0.1:{port}/health")
        assert status == 200
        assert body["status"] == "ok"
    finally:
        server.stop()


def test_slow_connection_timeout_releases_budget_and_recovers() -> None:
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok",
        max_concurrent_requests=1,
        read_timeout_seconds=0.2,
    )
    server.start()
    slow = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    try:
        slow.sendall(b"GET /api/v1/services HTTP/1.1\r\nHost: x\r\n")
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 1)
        started = time.monotonic()
        assert slow.recv(1024) == b""
        assert time.monotonic() - started < 2.0
    finally:
        slow.close()
    try:
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0)
        status, _body, _headers = _request(
            f"http://127.0.0.1:{port}/api/v1/services", token="tok"
        )
        assert status == 200
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0)
        stats = server.budget_stats()
        assert stats["max_active_requests"] == 1
        assert stats["active_requests"] == 0
        assert stats["accepted_requests"] >= 2
    finally:
        server.stop()


def test_budget_stats_and_auth_throttle_recovery() -> None:
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok",
        max_concurrent_requests=2,
        auth_failure_limit=2,
        auth_lockout_seconds=0.2,
    )
    server.start()
    base = f"http://127.0.0.1:{port}/api/v1/services"
    try:
        assert _request(base, token="tok")[0] == 200
        assert _request(base, token="bad")[0] == 401
        assert _request(base, token="bad")[0] == 401
        status, body, headers = _request(base, token="bad")
        assert status == 429
        assert body["error"] == "too many failed authentication attempts"
        assert int(headers.get("Retry-After", "0")) >= 1
        # 锁定期内正确 token 也 fail-closed，避免暴力猜测继续消耗验证路径
        assert _request(base, token="tok")[0] == 429
        stats = server.budget_stats()
        assert stats["auth_throttled_requests"] == 2
        assert stats["rejected_requests"] == 0
        assert _wait_until(lambda: _request(base, token="tok")[0] == 200, timeout=2.0)
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0)
    finally:
        server.stop()


def test_bounded_server_validates_parameters() -> None:
    with pytest.raises(ValueError, match="max_concurrent_requests"):
        HealthServer([], max_concurrent_requests=0)
    with pytest.raises(ValueError, match="read_timeout_seconds"):
        HealthServer([], read_timeout_seconds=-1.0)


# ---------------------------------------------------------------- 3. 金融场景
def test_financial_concurrent_reads_with_rbac_and_audit_chain(
    tmp_path: Path,
) -> None:
    audit = AuditLog(tmp_path / "audit.db")
    approvals = ApprovalStore(tmp_path / "approvals.db")
    gate = SecurityGate(
        audit=audit,
        approvals=approvals,
        token_principals={
            "viewer-secret": Principal("viewer", frozenset({ROLE_VIEWER})),
        },
        audit_reads=False,
    )
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="viewer-secret",
        security=gate,
        max_concurrent_requests=16,
        auth_failure_limit=3,
        auth_lockout_seconds=0.2,
    )
    server.start()
    base = f"http://127.0.0.1:{port}/api/v1/services"
    try:
        with ThreadPoolExecutor(max_workers=20) as pool:
            statuses = list(
                pool.map(lambda _i: _request(base, token="viewer-secret")[0], range(60))
            )
        assert statuses == [200] * 60
        assert _request(base, token="wrong")[0] == 401
        assert _request(base, token="wrong")[0] == 401
        assert _request(base, token="wrong")[0] == 401
        assert _request(base, token="wrong")[0] == 429
        assert _wait_until(lambda: server.budget_stats()["active_requests"] == 0)
        stats = server.budget_stats()
        assert stats["max_active_requests"] <= 16
        assert stats["auth_throttled_requests"] == 1
        intact, broken = audit.verify_chain()
        assert intact is True, f"audit chain broken at {broken}"
    finally:
        server.stop()
        gate.close()


def test_engine_metrics_exposes_http_budget_and_throttles() -> None:
    from task_engine import run as run_mod

    state = run_mod._EngineState()
    port = _free_port()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok",
        max_concurrent_requests=2,
        auth_failure_limit=1,
        auth_lockout_seconds=1.0,
    )
    health = HealthServer(
        [], host="127.0.0.1", port=_free_port(), max_concurrent_requests=2
    )
    api.start()
    health.start()
    try:
        base = f"http://127.0.0.1:{port}/api/v1/services"
        assert _request(base, token="tok")[0] == 200
        assert _request(base, token="bad")[0] == 401
        assert _request(base, token="bad")[0] == 429
        state.api = api
        state.health = health
        metrics = run_mod._engine_metrics(state)
        for expected in (
            "task_http_requests_accepted_total",
            "task_http_requests_rejected_total",
            "task_http_requests_inflight",
            "task_http_requests_max_inflight 1",
            "task_http_auth_throttled_total 1",
            "task_health_requests_rejected_total",
            "task_health_requests_inflight",
        ):
            assert expected in metrics
    finally:
        api.stop()
        health.stop()


def test_peak_burst_latency_not_dominated_by_listen_backlog() -> None:
    """listen backlog=5 曾让 20/100 并发 p99 升到 1s+；放大队列后应远低于阈值。"""
    drill = _load_drill_module()
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok",
        max_concurrent_requests=64,
    )
    server.start()
    try:
        load = drill._client_load(
            "127.0.0.1", port, "tok", concurrency=100, requests=200, timeout=5.0
        )
        assert load["success_rate"] == 1.0
        assert load["error_count"] == 0
        assert load["p99_ms"] < 1000.0
        assert server.budget_stats()["max_active_requests"] <= 64
    finally:
        server.stop()
