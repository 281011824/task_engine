"""安全网关：把鉴权 → 审批 → 审计编排成一次判定。

调用方只需 ``evaluate()``，并按返回值决定放行或拒绝。三条硬规则：

1. **默认拒绝**：token 解析不出主体、动作不在白名单、角色不足，全部拒绝；
2. **审批不可绕过**：高风险动作缺少有效审批时返回 403，且审批核销与判定在同一路径完成；
3. **审计先落库再放行**：审计写入失败直接抛出，请求随之失败（不允许“业务成功、无审计”）。
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from task_engine.core.security.approval import ApprovalError, ApprovalStore
from task_engine.core.security.audit import AuditLog
from task_engine.core.security.rbac import (
    HIGH_RISK_ACTIONS,
    Decision,
    Principal,
    authorize,
)

log = logging.getLogger(__name__)

STATUS_OK = 200
STATUS_UNAUTHORIZED = 401
STATUS_FORBIDDEN = 403


@dataclass(frozen=True)
class SecurityDecision:
    """鉴权/RBAC/审批统一判决结果；status 用于映射 401/403。"""

    allowed: bool
    status: int
    reason: str
    action: str
    subject: str


class SecurityGate:
    """RBAC + 双人审批 + 审计的单一入口。"""

    def __init__(
        self,
        *,
        audit: AuditLog,
        approvals: ApprovalStore,
        token_principals: Mapping[str, Principal],
        audit_reads: bool = True,
    ) -> None:
        if not token_principals:
            raise ValueError(
                "token_principals must not be empty; use a single-token mapping "
                "if you only need one operator"
            )
        for token in token_principals:
            if not token:
                raise ValueError("token_principals contains an empty token")
        self._audit = audit
        self._approvals = approvals
        self._principals = dict(token_principals)
        self._audit_reads = audit_reads

    # ------------------------------------------------------------- 主体
    def principal_for(self, token: str) -> Principal | None:
        """token → 主体；未知 token 返回 None（调用方按 401 处理）。"""
        if not token:
            return None
        return self._principals.get(token)

    # ------------------------------------------------------------- 判定
    def evaluate(
        self,
        *,
        method: str,
        path: str,
        token: str,
        approval_id: str = "",
        target: str | None = None,
    ) -> SecurityDecision:
        principal = self.principal_for(token)
        if principal is None:
            # 未识别主体：记拒绝审计（不记录 token 本身）
            self._audit.record(
                actor="<unknown>",
                roles=(),
                action="auth:reject",
                target=target or path,
                outcome="denied",
                detail={"method": method, "path": path, "reason": "unknown token"},
            )
            return SecurityDecision(
                False, STATUS_UNAUTHORIZED, "unknown token", "-", "<unknown>"
            )

        decision: Decision = authorize(principal, method, path)
        actual_target = target or path

        if not decision.allowed:
            self._audit.record(
                actor=principal.subject,
                roles=tuple(principal.roles),
                action=decision.action,
                target=actual_target,
                outcome="denied",
                detail={
                    "method": method,
                    "path": path,
                    "required_role": decision.required_role,
                    "reason": decision.reason,
                },
            )
            return SecurityDecision(
                False,
                STATUS_FORBIDDEN,
                decision.reason,
                decision.action,
                principal.subject,
            )

        if decision.requires_approval:
            if not approval_id:
                self._audit.record(
                    actor=principal.subject,
                    roles=tuple(principal.roles),
                    action=decision.action,
                    target=actual_target,
                    outcome="denied",
                    detail={
                        "method": method,
                        "path": path,
                        "reason": "approval required but X-Approval-Id missing",
                    },
                )
                return SecurityDecision(
                    False,
                    STATUS_FORBIDDEN,
                    "approval required for high-risk action",
                    decision.action,
                    principal.subject,
                )
            try:
                self._approvals.consume(
                    approval_id,
                    action=decision.action,
                    target=actual_target,
                    requester=principal.subject,
                )
            except ApprovalError as exc:
                self._audit.record(
                    actor=principal.subject,
                    roles=tuple(principal.roles),
                    action=decision.action,
                    target=actual_target,
                    outcome="denied",
                    detail={
                        "method": method,
                        "path": path,
                        "approval_id": approval_id,
                        "reason": str(exc),
                    },
                )
                return SecurityDecision(
                    False,
                    STATUS_FORBIDDEN,
                    f"approval rejected: {exc}",
                    decision.action,
                    principal.subject,
                )

        # 读审计默认开启，但跳过面板 1s 轮询这类高频只读端点，避免 FULL fsync
        # 被观测流量放大；敏感读（审计/配置/任务结果）仍保留审计。
        read_audited = self._audit_reads and not path.startswith("/api/v1/panel/")
        if method.upper() != "GET" or read_audited:
            self._audit.record(
                actor=principal.subject,
                roles=tuple(principal.roles),
                action=decision.action,
                target=actual_target,
                outcome="allowed",
                detail={
                    "method": method,
                    "path": path,
                    "approval_id": approval_id or None,
                },
            )
        return SecurityDecision(
            True, STATUS_OK, "ok", decision.action, principal.subject
        )

    def record_event(
        self,
        *,
        token: str,
        action: str,
        target: str,
        outcome: str,
        detail: dict[str, Any],
    ) -> dict[str, Any]:
        """为已通过网关的请求追加领域事件；写失败原样抛出使请求失败。"""
        principal = self.principal_for(token)
        if principal is None:
            raise ValueError("cannot record audit event for an unknown principal")
        return self._audit.record(
            actor=principal.subject,
            roles=tuple(principal.roles),
            action=action,
            target=target,
            outcome=outcome,
            detail=detail,
        )

    def record_system_event(
        self,
        *,
        actor: str,
        action: str,
        target: str,
        outcome: str,
        detail: dict[str, Any],
    ) -> dict[str, Any]:
        """记录系统自身事件（如 secret 轮换），不含请求主体与 secret 值。"""
        return self._audit.record(
            actor=actor,
            roles=(),
            action=action,
            target=target,
            outcome=outcome,
            detail=detail,
        )

    # ------------------------------------------------------------- 观测
    def audit_events(
        self, *, limit: int = 100, action: str | None = None, actor: str | None = None
    ) -> list[dict[str, Any]]:
        return self._audit.events(limit=limit, action=action, actor=actor)

    def audit_stats(self) -> dict[str, Any]:
        return self._audit.stats()

    def close(self) -> None:
        """关闭底层台账（幂等由调用方保证；重复 close 会抛 sqlite 错误）。"""
        self._audit.close()
        self._approvals.close()

    def stats(self) -> dict[str, Any]:
        return {
            "audit": self._audit.stats(),
            "approvals": self._approvals.counts(),
            "subjects": sorted({p.subject for p in self._principals.values()}),
            "high_risk_actions": sorted(HIGH_RISK_ACTIONS),
        }
