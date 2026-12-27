"""BATCH-28 金融生产 P1 回归。

覆盖：
- HTTP 认证失败按 IP 限速（429 + Retry-After）、并发预算 503、读超时；
- /ready 额外依赖检查（扩展/组件异常 fail-closed）；
- 面板轮询 GET 不放大审计读，敏感 GET 仍审计；
- ProcessService 监督线程存活时拒绝重复 start（避免双 supervisor/双进程）；
- TimedTask 业务执行钩子 execute_window：backfill/有效窗口执行、失败记 failed、
  重启恢复 failed 窗口。
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.process_service import ProcessService
from task_engine.core.security import (
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer
from task_engine.tasks.timed_task import TimedTask


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 5.0,
) -> tuple[int, Any, dict[str, str]]:
    request = urllib.request.Request(url, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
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


# ---------------------------------------------------------------- 1. HTTP 限速/预算
def test_auth_failures_rate_limited_then_recover() -> None:
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="secret",
        auth_failure_limit=3,
        auth_lockout_seconds=0.2,
    )
    server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        statuses = []
        for _ in range(4):
            status, body, _headers = _request(
                "GET", f"{base}/api/v1/services", headers={"X-API-Token": "wrong"}
            )
            statuses.append(status)
        assert statuses[:3] == [401, 401, 401]
        assert statuses[3] == 429

        status, body, headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": "wrong"}
        )
        assert status == 429
        assert body["error"] == "too many failed authentication attempts"
        assert int(headers.get("Retry-After", "0")) >= 1

        assert _wait_until(lambda: _request("GET", f"{base}/api/v1/services")[0] == 401)
        # 锁定期结束后有效 token 恢复可用并清空失败计数
        status, _body, _headers = _request(
            "GET", f"{base}/api/v1/services", headers={"X-API-Token": "secret"}
        )
        assert status == 200
    finally:
        server.stop()


def test_http_concurrency_budget_returns_503() -> None:
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        max_concurrent_requests=1,
        read_timeout_seconds=2.0,
    )
    server.start()
    slow = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    try:
        time.sleep(0.1)  # 占住唯一槽位：连接已 accept 但尚未发送请求行
        status, body, headers = _request(
            "GET", f"http://127.0.0.1:{port}/api/v1/services"
        )
        assert status == 503
        assert body["error"] == "server busy"
        assert headers.get("Retry-After") == "1"
        stats = server.budget_stats()
        assert stats["max_concurrent_requests"] == 1
        assert stats["rejected_requests"] == 1
    finally:
        slow.close()
        server.stop()


def test_http_read_timeout_closes_slow_connection() -> None:
    port = _free_port()
    server = APIServer(
        services=[], host="127.0.0.1", port=port, read_timeout_seconds=0.3
    )
    server.start()
    sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
    try:
        started = time.monotonic()
        sock.sendall(b"GET /api/v1/services HTTP/1.1\r\nHost: x\r\n")
        data = sock.recv(1024)
        elapsed = time.monotonic() - started
        assert data == b""
        assert elapsed < 2.5
    finally:
        sock.close()
        server.stop()


# ---------------------------------------------------------------- 2. /ready 额外检查
def test_ready_fails_closed_when_extra_check_false() -> None:
    port = _free_port()
    server = HealthServer(
        [],
        host="127.0.0.1",
        port=port,
        extra_checks=lambda: {"extension:messaging": False},
    )
    server.start()
    try:
        status, body, _headers = _request("GET", f"http://127.0.0.1:{port}/ready")
        assert status == 503
        assert body["checks"]["extension:messaging"] is False
    finally:
        server.stop()


def test_ready_fails_closed_when_extra_checks_raise() -> None:
    port = _free_port()

    def boom() -> dict[str, bool]:
        raise RuntimeError("status probe down")

    server = HealthServer([], host="127.0.0.1", port=port, extra_checks=boom)
    server.start()
    try:
        status, body, _headers = _request("GET", f"http://127.0.0.1:{port}/ready")
        assert status == 503
        assert body["checks"]["extra_checks"] is False
    finally:
        server.stop()


# ---------------------------------------------------------------- 3. 审计读放大治理
def test_panel_polling_get_not_audited_but_sensitive_read_is(
    tmp_path: Path,
) -> None:
    audit = AuditLog(tmp_path / "audit.db")
    gate = SecurityGate(
        audit=audit,
        approvals=ApprovalStore(tmp_path / "approvals.db"),
        token_principals={
            "tok": Principal("viewer", frozenset({"viewer"})),
        },
        audit_reads=True,
    )
    try:
        decision = gate.evaluate(
            method="GET", path="/api/v1/panel/state", token="tok", target="/panel"
        )
        assert decision.allowed is True
        assert audit.events() == []

        decision2 = gate.evaluate(
            method="GET", path="/api/v1/services", token="tok", target="/services"
        )
        assert decision2.allowed is True
        events = audit.events()
        assert len(events) == 1
        assert events[0]["action"] == "task:read"
    finally:
        gate.close()


# ---------------------------------------------------------------- 4. ProcessService 幂等
def test_process_service_refuses_duplicate_start_while_supervisor_alive() -> None:
    svc = ProcessService(
        class_path="task_engine.tasks.demo_task.DemoTask",
        name="dup_start_proc",
    )
    blocker = threading.Event()
    thread = threading.Thread(target=blocker.wait, name="fake-supervisor", daemon=True)
    thread.start()
    svc._supervisor = thread  # 模拟监督线程存活、子进程处于重启退避/未 spawn 状态
    try:
        assert svc.start() is False
        assert svc._supervisor is thread
    finally:
        blocker.set()
        thread.join(1.0)
        svc._supervisor = None


# ---------------------------------------------------------------- 5. TimedTask 业务钩子
class _HookedTimedTask(TimedTask):
    name = "timed_hook_p1"

    def __init__(self, *args, fail_windows: set[str] | None = None, **kwargs) -> None:
        self.executed: list[str] = []
        self.fail_windows = fail_windows or set()
        super().__init__(*args, **kwargs)

    def execute_window(self, window_id: str) -> dict[str, Any]:
        self.executed.append(window_id)
        if window_id in self.fail_windows:
            raise RuntimeError(f"business failed for {window_id}")
        return {"window": window_id}


def _hour_window(offset_minutes: int = 0) -> str:
    base = datetime.now().replace(minute=30, second=0, microsecond=0)
    return (base + timedelta(minutes=offset_minutes)).isoformat(timespec="milliseconds")


def test_timed_task_executes_business_for_backfill_and_effective(
    tmp_path: Path,
) -> None:
    ledger_path = str(tmp_path / "windows.db")
    task = _HookedTimedTask(
        schedule="hourly",
        minute_offset=30,
        ledger_path=ledger_path,
    )
    try:
        assert task._ledger is not None
        bf = _hour_window(-60)
        eff = _hour_window(0)
        task._pending_backfill = [bf]
        task._pending_fire_id = eff
        task._pending_missed = 1
        result = task.run_once()
        assert task.executed == [bf, eff]
        assert result["business_result"] == {"window": eff}
        assert task._ledger.window_state(task._task_key, bf) == "applied"
        assert task._ledger.window_state(task._task_key, eff) == "applied"
    finally:
        task.stop()


def test_timed_task_business_failure_marks_failed_and_recovers(
    tmp_path: Path,
) -> None:
    ledger_path = str(tmp_path / "windows.db")
    eff = _hour_window(0)
    task = _HookedTimedTask(
        schedule="hourly",
        minute_offset=30,
        ledger_path=ledger_path,
        fail_windows={eff},
    )
    try:
        assert task._ledger is not None
        task._pending_fire_id = eff
        with pytest.raises(RuntimeError, match="business failed"):
            task.run_once()
        assert task._ledger.window_state(task._task_key, eff) == "failed"
        assert task._trigger_count == 1

        # 模拟同进程恢复：重新加载 failed 窗口并成功执行一次
        task.fail_windows.clear()
        task._load_recovery_windows()
        assert eff in task._recovery_windows
        assert task._should_execute() is True
        recovered = task.run_once()
        assert recovered["business_result"] == {"window": eff}
        assert task._ledger.window_state(task._task_key, eff) == "applied"
        assert task.executed.count(eff) == 2
    finally:
        task.stop()


def test_timed_task_applied_window_does_not_execute_business_again(
    tmp_path: Path,
) -> None:
    ledger_path = str(tmp_path / "windows.db")
    eff = _hour_window(0)
    task = _HookedTimedTask(
        schedule="hourly",
        minute_offset=30,
        ledger_path=ledger_path,
    )
    try:
        assert task._ledger is not None
        assert task._ledger.begin_window(task._task_key, eff) == "new"
        task._ledger.complete_window(task._task_key, eff, {"ok": True})
        task._pending_fire_id = eff
        task.run_once()
        assert task.executed == []
    finally:
        task.stop()
