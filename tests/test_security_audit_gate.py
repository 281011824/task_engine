"""BATCH-4 审计链与安全网关回归。

不变量：
- INV-18 审计只可追加；改写/删除任意一行会被 ``verify_chain`` 定位到首个损坏序号；
- INV-16/17 由 ``SecurityGate`` 保证：默认拒绝、审批不可绕过、审计先落库再放行；
- INV-19 审计落库前已脱敏（token 不出现在库里）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from task_engine.core.security import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    ApprovalError,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
)


def _gate(tmp_path: Path) -> SecurityGate:
    return SecurityGate(
        audit=AuditLog(tmp_path / "audit.db"),
        approvals=ApprovalStore(tmp_path / "approvals.db"),
        token_principals={
            "tok-viewer": Principal("viewer-1", frozenset({ROLE_VIEWER})),
            "tok-operator": Principal("op-1", frozenset({ROLE_OPERATOR})),
            "tok-approver": Principal("appr-1", frozenset({ROLE_APPROVER})),
            "tok-admin": Principal("admin-1", frozenset({ROLE_ADMIN})),
        },
    )


# ------------------------------------------------------------------ 审计链
def test_audit_chain_intact_after_appends(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        for i in range(5):
            log.record(
                actor="alice",
                roles=("operator",),
                action="task:run",
                target=f"/runs/{i}",
                outcome="allowed",
            )
        intact, bad = log.verify_chain()
        assert intact is True and bad is None
        assert log.count() == 5
        assert log.stats()["chain_intact"] is True
    finally:
        log.close()


def test_audit_detects_tampered_row(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    log = AuditLog(path)
    try:
        for i in range(3):
            log.record(
                actor="alice",
                roles=("operator",),
                action="task:run",
                target=f"/runs/{i}",
                outcome="allowed",
            )
    finally:
        log.close()

    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE audit_events SET actor = 'mallory' WHERE seq = 2")
        conn.commit()
    finally:
        conn.close()

    reopened = AuditLog(path)
    try:
        intact, bad = reopened.verify_chain()
        assert intact is False
        assert bad == 2, f"应定位到被改写的 seq=2，实际 {bad}"
    finally:
        reopened.close()


def test_audit_detects_deleted_row(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    log = AuditLog(path)
    try:
        for i in range(4):
            log.record(
                actor="alice",
                roles=("operator",),
                action="task:run",
                target=f"/runs/{i}",
                outcome="allowed",
            )
    finally:
        log.close()

    conn = sqlite3.connect(path)
    try:
        conn.execute("DELETE FROM audit_events WHERE seq = 2")
        conn.commit()
    finally:
        conn.close()

    reopened = AuditLog(path)
    try:
        intact, _ = reopened.verify_chain()
        assert intact is False
    finally:
        reopened.close()


def test_audit_redacts_secrets_before_persisting(tmp_path: Path) -> None:
    path = tmp_path / "audit.db"
    log = AuditLog(path)
    try:
        log.record(
            actor="alice",
            roles=("operator",),
            action="config:write",
            target="/api/v1/config/tasks/t1",
            outcome="allowed",
            detail={"token": "super-secret-token", "note": "ok"},
        )
        row = log.events(limit=1)[0]
        assert row["detail"]["token"] == "***"
        assert row["detail"]["note"] == "ok"
    finally:
        log.close()
    raw = path.read_bytes()
    assert b"super-secret-token" not in raw


def test_audit_rejects_empty_actor(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        with pytest.raises(ValueError):
            log.record(
                actor="",
                roles=("operator",),
                action="task:run",
                target="/x",
                outcome="allowed",
            )
    finally:
        log.close()


# ------------------------------------------------------------------ 网关
def test_gate_unknown_token_is_401_and_audited(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        decision = gate.evaluate(method="GET", path="/api/v1/services", token="bogus")
        assert decision.allowed is False and decision.status == 401
        events = gate.audit_events(limit=5)
        assert events[0]["action"] == "auth:reject"
        assert "bogus" not in json.dumps(events, ensure_ascii=False)
    finally:
        gate.close()


def test_gate_denies_write_for_viewer(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        decision = gate.evaluate(
            method="POST", path="/api/v1/services/web/restart", token="tok-viewer"
        )
        assert decision.allowed is False and decision.status == 403
        assert decision.action == "service:restart"
        assert gate.audit_events(limit=1)[0]["outcome"] == "denied"
    finally:
        gate.close()


def test_gate_allows_operator_restart(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        decision = gate.evaluate(
            method="POST", path="/api/v1/services/web/restart", token="tok-operator"
        )
        assert decision.allowed is True
        assert decision.action == "service:restart"
        assert gate.audit_events(limit=1)[0]["outcome"] == "allowed"
    finally:
        gate.close()


def test_gate_high_risk_requires_approval(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        denied = gate.evaluate(
            method="POST", path="/api/v1/engine/stop", token="tok-admin"
        )
        assert denied.allowed is False
        assert "approval" in denied.reason

        approval_id = gate._approvals.request(  # noqa: SLF001 - 测试内构造审批
            action="engine:stop", target="/api/v1/engine/stop", requester="admin-1"
        )
        # 自己批准自己 → 拒绝
        with pytest.raises(ApprovalError, match="cannot approve"):
            gate._approvals.approve(approval_id, "admin-1")  # noqa: SLF001
        gate._approvals.approve(approval_id, "appr-1")  # noqa: SLF001

        allowed = gate.evaluate(
            method="POST",
            path="/api/v1/engine/stop",
            token="tok-admin",
            approval_id=approval_id,
        )
        assert allowed.allowed is True

        # 同一审批不能重放
        replay = gate.evaluate(
            method="POST",
            path="/api/v1/engine/stop",
            token="tok-admin",
            approval_id=approval_id,
        )
        assert replay.allowed is False
    finally:
        gate.close()


def test_gate_rejects_approval_for_other_action(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        approval_id = gate._approvals.request(  # noqa: SLF001
            action="task:delete",
            target="/api/v1/config/tasks/t1",
            requester="admin-1",
        )
        gate._approvals.approve(approval_id, "appr-1")  # noqa: SLF001
        decision = gate.evaluate(
            method="POST",
            path="/api/v1/engine/stop",
            token="tok-admin",
            approval_id=approval_id,
        )
        assert decision.allowed is False
        assert "approval" in decision.reason
    finally:
        gate.close()


def test_gate_requires_non_empty_principals(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        SecurityGate(
            audit=AuditLog(tmp_path / "a.db"),
            approvals=ApprovalStore(tmp_path / "p.db"),
            token_principals={},
        )


def test_gate_audit_read_requires_approver(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    try:
        assert (
            gate.evaluate(
                method="GET", path="/api/v1/audit", token="tok-operator"
            ).allowed
            is False
        )
        assert (
            gate.evaluate(
                method="GET", path="/api/v1/audit", token="tok-approver"
            ).allowed
            is True
        )
    finally:
        gate.close()
