"""BATCH-4 安全回归：脱敏、RBAC、双人复核。

不变量（详见台账 §6 BATCH-4）：

- INV-16 未授权主体不得执行写动作（默认拒绝）；
- INV-17 高风险动作缺少有效双人审批必须拒绝；
- INV-19 审计与日志中不得出现明文 token/密码/密钥。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from task_engine.core.security import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    ApprovalError,
    ApprovalStore,
    Principal,
    action_for,
    authorize,
    is_sensitive_key,
    redact,
    redact_headers,
    redact_text,
)


# ------------------------------------------------------------------ 脱敏
def test_redact_masks_sensitive_keys() -> None:
    payload = {
        "user": "alice",
        "password": "p@ss",
        "nested": {"api_key": "abc123", "note": "ok"},
        "X-API-Token": "tok",
    }
    out = redact(payload)
    assert out["user"] == "alice"
    assert out["password"] == "***"
    assert out["nested"]["api_key"] == "***"
    assert out["nested"]["note"] == "ok"
    assert out["X-API-Token"] == "***"


def test_redact_masks_bearer_and_kv_text() -> None:
    assert "s3cr3t" not in redact_text("Authorization: Bearer s3cr3t-token")
    assert "p@ss" not in redact_text("password=p@ss and user=bob")
    assert "user=bob" in redact_text("password=p@ss and user=bob")


def test_redact_text_masks_url_credentials() -> None:
    """SEC-P1-01：连接串里没有 password 键名，也必须按 userinfo 规则脱敏。"""
    redis_url = redact_text("redis://:p@ssw0rd@127.0.0.1:6379/0")
    assert "p@ssw0rd" not in redis_url
    assert "127.0.0.1:6379" in redis_url  # 主机与库号保留

    pg_url = redact_text("postgresql://svc:tok3n@db.internal:5432/app")
    assert "tok3n" not in pg_url
    assert "db.internal:5432" in pg_url
    assert "svc" in pg_url  # 用户名不算凭据


def test_redact_keeps_non_sensitive_numbers() -> None:
    # 0 / False 是有效值，不能被当成“空”清掉
    assert redact({"retries": 0, "enabled": False}) == {"retries": 0, "enabled": False}


def test_redact_headers() -> None:
    out = redact_headers({"Authorization": "Bearer abcdef", "Accept": "json"})
    assert out["Authorization"] == "***"
    assert out["Accept"] == "json"


def test_redact_depth_guard_does_not_hang() -> None:
    deep: dict = {}
    node = deep
    for _ in range(20):
        node["next"] = {}
        node = node["next"]
    assert redact(deep) is not None  # 不递归爆炸；超深以 <max-depth> 标记


def test_sensitive_key_detection() -> None:
    assert is_sensitive_key("db_password") is True
    assert is_sensitive_key("count") is False


# ------------------------------------------------------------------ RBAC
def test_role_hierarchy_implies_lower_roles() -> None:
    admin = Principal("root", frozenset({ROLE_ADMIN}))
    assert admin.has(ROLE_VIEWER) and admin.has(ROLE_OPERATOR)
    assert admin.has(ROLE_APPROVER) and admin.has(ROLE_ADMIN)
    viewer = Principal("v", frozenset({ROLE_VIEWER}))
    assert viewer.has(ROLE_VIEWER) is True
    assert viewer.has(ROLE_OPERATOR) is False


def test_unknown_role_rejected_at_construction() -> None:
    with pytest.raises(ValueError):
        Principal("x", frozenset({"superuser"}))


def test_authorize_denies_unknown_action() -> None:
    decision = authorize(
        Principal("a", frozenset({ROLE_ADMIN})), "PATCH", "/api/v1/whatever"
    )
    assert decision.allowed is False
    assert decision.reason == "no policy for this endpoint"


def test_authorize_requires_role() -> None:
    viewer = Principal("v", frozenset({ROLE_VIEWER}))
    assert authorize(viewer, "GET", "/api/v1/services").allowed is True
    denied = authorize(viewer, "POST", "/api/v1/services/foo/restart")
    assert denied.allowed is False
    assert denied.required_role == ROLE_OPERATOR


def test_engine_stop_is_high_risk_and_admin_only() -> None:
    operator = Principal("op", frozenset({ROLE_OPERATOR}))
    assert authorize(operator, "POST", "/api/v1/engine/stop").allowed is False
    admin = Principal("root", frozenset({ROLE_ADMIN}))
    decision = authorize(admin, "POST", "/api/v1/engine/stop")
    assert decision.allowed is True
    assert decision.requires_approval is True


def test_action_mapping_for_real_endpoints() -> None:
    assert action_for("POST", "/api/v1/services/web/restart") == "service:restart"
    assert action_for("DELETE", "/api/v1/services/web") == "service:terminate"
    assert action_for("DELETE", "/api/v1/config/tasks/t1") == "task:delete"
    assert action_for("POST", "/api/v1/engine/restart") == "engine:restart"
    assert action_for("POST", "/api/v1/external/tasks") == "external:register"
    assert action_for("POST", "/api/v1/external/tasks/t1/pause") == "external:control"
    assert (
        action_for("POST", "/api/v1/external/tasks/t1/commands/c1/ack")
        == "external:ack"
    )
    assert action_for("GET", "/api/v1/audit") == "audit:read"
    assert action_for("PATCH", "/api/v1/x") is None


# ------------------------------------------------------------------ 双人复核
def test_requester_cannot_self_approve(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "approvals.db")
    try:
        aid = store.request(
            action="engine:stop", target="/api/v1/engine/stop", requester="alice"
        )
        with pytest.raises(ApprovalError, match="cannot approve"):
            store.approve(aid, "alice")
    finally:
        store.close()


def test_approval_consumed_once(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "approvals.db")
    try:
        aid = store.request(
            action="engine:stop", target="/api/v1/engine/stop", requester="alice"
        )
        store.approve(aid, "bob")
        store.consume(
            aid, action="engine:stop", target="/api/v1/engine/stop", requester="alice"
        )
        with pytest.raises(ApprovalError, match="not approved"):
            store.consume(
                aid,
                action="engine:stop",
                target="/api/v1/engine/stop",
                requester="alice",
            )
    finally:
        store.close()


def test_approval_scope_mismatch_rejected(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "approvals.db")
    try:
        aid = store.request(
            action="task:delete", target="/api/v1/config/tasks/t1", requester="alice"
        )
        store.approve(aid, "bob")
        with pytest.raises(ApprovalError, match="scope mismatch"):
            store.consume(
                aid,
                action="task:delete",
                target="/api/v1/config/tasks/t2",
                requester="alice",
            )
    finally:
        store.close()


def test_approval_expires(tmp_path: Path) -> None:
    store = ApprovalStore(tmp_path / "approvals.db", ttl_seconds=10)
    try:
        aid = store.request(
            action="task:delete",
            target="/api/v1/config/tasks/t1",
            requester="alice",
            now=1000.0,
        )
        with pytest.raises(ApprovalError, match="expired"):
            store.approve(aid, "bob", now=1100.0)
        assert store.status(aid)["state"] == "expired"
    finally:
        store.close()


def test_approval_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "approvals.db"
    first = ApprovalStore(path)
    try:
        aid = first.request(
            action="service:terminate", target="/api/v1/services/web", requester="alice"
        )
        first.approve(aid, "bob")
    finally:
        first.close()

    second = ApprovalStore(path)
    try:
        assert second.status(aid)["state"] == "approved"
        second.consume(
            aid,
            action="service:terminate",
            target="/api/v1/services/web",
            requester="alice",
        )
        assert second.status(aid)["state"] == "consumed"
    finally:
        second.close()
