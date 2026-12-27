"""BATCH-4 端到端：安全网关真的挂在 HTTP 写路径上。

这里断言的是“接线正确”，不是纯函数行为：
- 未知 token → 401；
- viewer 读 → 200，viewer 写 → 403 且有审计；
- 高风险动作缺审批 → 403；
- 审批通过后不再返回 403；
- GET /api/v1/audit 仅 approver 可读，且能看到拒绝记录。
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.security import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
)
from task_engine.network.http.api_server import APIServer


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(
    method: str,
    url: str,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


@pytest.fixture
def secured_api(tmp_path: Path) -> Iterator[tuple[str, SecurityGate]]:
    gate = SecurityGate(
        audit=AuditLog(tmp_path / "audit.db"),
        approvals=ApprovalStore(tmp_path / "approvals.db"),
        token_principals={
            "tok-viewer": Principal("viewer-1", frozenset({ROLE_VIEWER})),
            "tok-operator": Principal("op-1", frozenset({ROLE_OPERATOR})),
            "tok-approver": Principal("appr-1", frozenset({ROLE_APPROVER})),
            "tok-admin": Principal("admin-1", frozenset({ROLE_ADMIN})),
        },
        audit_reads=False,  # 读请求不写审计，避免 GET 噪音掩盖真实拒绝记录
    )
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok-viewer",  # 旧单 token 字段保留，但由 gate 决定主体
        security=gate,
        # 让高风险动作能真正执行到“已接受”，从而断言不是安全层拦截
        engine_control={"stop": lambda: None, "restart": lambda: None},
        service_control={"restart": lambda name: (True, "restarted")},
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", gate
    finally:
        server.stop()
        gate.close()


def test_unknown_token_rejected_with_401(secured_api) -> None:
    base, _gate = secured_api
    status, body = _call(
        "GET", f"{base}/api/v1/services", headers={"X-API-Token": "nope"}
    )
    assert status == 401
    assert body["error"] == "authentication required"


def test_viewer_can_read(secured_api) -> None:
    base, _gate = secured_api
    status, _body = _call(
        "GET", f"{base}/api/v1/services", headers={"X-API-Token": "tok-viewer"}
    )
    assert status == 200


def test_viewer_cannot_restart_service(secured_api) -> None:
    base, gate = secured_api
    status, body = _call(
        "POST",
        f"{base}/api/v1/services/web/restart",
        headers={"X-API-Token": "tok-viewer"},
    )
    assert status == 403
    assert body["action"] == "service:restart"
    denied = [e for e in gate.audit_events(limit=10) if e["outcome"] == "denied"]
    assert denied, "拒绝必须留下审计记录"
    assert denied[0]["actor"] == "viewer-1"


def test_high_risk_without_approval_is_403(secured_api) -> None:
    base, gate = secured_api
    status, body = _call(
        "POST", f"{base}/api/v1/engine/stop", headers={"X-API-Token": "tok-admin"}
    )
    assert status == 403
    assert "approval" in body["reason"]
    assert gate.audit_events(limit=1)[0]["outcome"] == "denied"


def test_high_risk_with_approval_passes_gate(secured_api) -> None:
    base, gate = secured_api
    approval_id = gate._approvals.request(  # noqa: SLF001 - 测试内构造审批
        action="engine:stop", target="/api/v1/engine/stop", requester="admin-1"
    )
    gate._approvals.approve(approval_id, "appr-1")  # noqa: SLF001

    status, _body = _call(
        "POST",
        f"{base}/api/v1/engine/stop",
        headers={"X-API-Token": "tok-admin", "X-Approval-Id": approval_id},
    )
    # 引擎控制已配置 → 安全层放行后返回 202
    assert status == 202
    allowed = [e for e in gate.audit_events(limit=10) if e["outcome"] == "allowed"]
    assert any(e["action"] == "engine:stop" for e in allowed)


def test_external_command_lifecycle_is_audited(secured_api) -> None:
    base, gate = secured_api
    headers = {"X-API-Token": "tok-operator"}

    status, _body = _call(
        "POST",
        f"{base}/api/v1/external/tasks",
        {"name": "worker", "task_id": "ext-audit"},
        headers,
    )
    assert status == 201
    status, queued = _call(
        "POST",
        f"{base}/api/v1/external/tasks/ext-audit/pause",
        {"command_id": "cmd-audit"},
        headers,
    )
    assert status == 202
    assert queued["command"]["expires_at"] > queued["command"]["created_at"]

    status, pulled = _call(
        "GET", f"{base}/api/v1/external/tasks/ext-audit/commands", headers=headers
    )
    assert status == 200
    assert pulled["deliveries"][0]["command_id"] == "cmd-audit"
    status, acked = _call(
        "POST",
        f"{base}/api/v1/external/tasks/ext-audit/commands/cmd-audit/ack",
        {"outcome": "succeeded", "result": {"status": "paused"}},
        headers,
    )
    assert status == 200
    assert acked["status"] == "succeeded"

    events = gate.audit_events(limit=30)
    actions = {event["action"] for event in events}
    assert {
        "external:command:enqueue",
        "external:command:deliver",
        "external:command:ack",
    } <= actions
    for action in (
        "external:command:enqueue",
        "external:command:deliver",
        "external:command:ack",
    ):
        event = next(item for item in events if item["action"] == action)
        assert event["detail"]["command_id"] == "cmd-audit"
        assert event["actor"] == "op-1"


def test_audit_endpoint_requires_approver(secured_api) -> None:
    base, _gate = secured_api
    denied_status, _ = _call(
        "GET", f"{base}/api/v1/audit", headers={"X-API-Token": "tok-operator"}
    )
    assert denied_status == 403

    status, body = _call(
        "GET", f"{base}/api/v1/audit", headers={"X-API-Token": "tok-approver"}
    )
    assert status == 200
    assert body["stats"]["chain_intact"] is True
    assert isinstance(body["events"], list)


# ------------------------------------------------------------------ run.py 装配
def test_build_security_gate_from_config(tmp_path: Path) -> None:
    """--rbac-config 能被正确解析为主体映射（启动期装配路径）。"""
    from task_engine.run import _build_security_gate, _EngineState

    config = tmp_path / "rbac.json"
    config.write_text(
        json.dumps({"tokens": {"tok-a": {"subject": "alice", "roles": ["admin"]}}}),
        encoding="utf-8",
    )
    state = _EngineState(
        rbac_config=str(config),
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
    )
    gate = _build_security_gate(state)
    assert gate is not None
    try:
        decision = gate.evaluate(method="GET", path="/api/v1/services", token="tok-a")
        assert decision.allowed is True
        assert decision.subject == "alice"
    finally:
        gate.close()


def test_build_security_gate_rejects_bad_config(tmp_path: Path) -> None:
    from task_engine.run import _build_security_gate, _EngineState

    config = tmp_path / "rbac.json"
    config.write_text(
        json.dumps({"tokens": {"tok-a": {"roles": ["root"]}}}), encoding="utf-8"
    )
    state = _EngineState(
        rbac_config=str(config),
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
    )
    with pytest.raises(RuntimeError):
        _build_security_gate(state)


def test_build_security_gate_disabled_when_unconfigured(tmp_path: Path) -> None:
    from task_engine.run import _build_security_gate, _EngineState

    state = _EngineState(
        rbac_config=None,
        audit_log=str(tmp_path / "audit.db"),
        approvals_db=str(tmp_path / "approvals.db"),
    )
    assert _build_security_gate(state) is None
