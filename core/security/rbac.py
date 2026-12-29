"""RBAC：主体身份 + 动作到最小角色的映射。

原则：
- 角色有严格强弱关系（viewer < operator < approver < admin），高角色隐含低角色能力；
- 动作表是白名单：未登记的动作一律拒绝（fail-closed），新增端点必须先加策略；
- 高风险动作单独标记，必须叠加双人审批（见 ``approval``）。

本模块不读环境变量、不做 I/O，判定是纯函数，便于在测试里穷举。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Final, Literal

Role = Literal["viewer", "operator", "approver", "admin"]

ROLE_VIEWER: Final = "viewer"
ROLE_OPERATOR: Final = "operator"
ROLE_APPROVER: Final = "approver"
ROLE_ADMIN: Final = "admin"

# 强度：数值越大权限越高
_ROLE_RANK: Final[dict[str, int]] = {
    ROLE_VIEWER: 1,
    ROLE_OPERATOR: 2,
    ROLE_APPROVER: 3,
    ROLE_ADMIN: 4,
}

# 动作白名单：action → 所需最低角色
ACTION_POLICY: Final[dict[str, str]] = {
    "task:read": ROLE_VIEWER,
    "task:run": ROLE_OPERATOR,
    "task:create": ROLE_OPERATOR,
    "task:delete": ROLE_APPROVER,
    "service:pause": ROLE_OPERATOR,
    "service:resume": ROLE_OPERATOR,
    "service:restart": ROLE_OPERATOR,
    "service:terminate": ROLE_APPROVER,
    "config:write": ROLE_OPERATOR,
    "setting:write": ROLE_OPERATOR,
    "external:register": ROLE_OPERATOR,
    "external:control": ROLE_OPERATOR,
    "external:ack": ROLE_OPERATOR,
    "external:delete": ROLE_APPROVER,
    "engine:stop": ROLE_ADMIN,
    "engine:restart": ROLE_ADMIN,
    "audit:read": ROLE_APPROVER,
}

# 高风险：除角色外还必须有一次“他人复核”的有效审批
HIGH_RISK_ACTIONS: Final[frozenset[str]] = frozenset(
    {
        "task:delete",
        "service:terminate",
        "external:delete",
        "engine:stop",
        "engine:restart",
    }
)


@dataclass(frozen=True)
class Principal:
    """调用主体：subject 用于审计与“申请人≠审批人”判定。"""

    subject: str
    roles: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if not isinstance(self.subject, str) or not self.subject.strip():
            raise ValueError("principal subject must be a non-empty string")
        unknown = set(self.roles) - set(_ROLE_RANK)
        if unknown:
            raise ValueError(f"unknown roles: {sorted(unknown)}")

    def has(self, role: str) -> bool:
        """是否具备某角色能力（高角色隐含低角色）。"""
        need = _ROLE_RANK.get(role)
        if need is None:
            raise ValueError(f"unknown role: {role}")
        return any(_ROLE_RANK.get(r, 0) >= need for r in self.roles)


@dataclass(frozen=True)
class Decision:
    """RBAC 动作判决：是否允许、动作名与所需最低角色。"""

    allowed: bool
    action: str
    required_role: str
    reason: str
    requires_approval: bool


def action_for(method: str, path: str) -> str | None:
    """把 HTTP 方法与路径映射为动作；无法映射返回 None（调用方按拒绝处理）。

    只覆盖本项目真实存在的写路径，未列出的路径不会被“猜”成某个低风险动作。
    """
    method = method.upper()
    if method == "GET":
        if path.startswith("/api/v1/audit"):
            return "audit:read"
        return "task:read"
    if method == "POST":
        if path in ("/api/v1/engine/stop", "/api/v1/engine/restart"):
            return "engine:stop" if path.endswith("/stop") else "engine:restart"
        if path.startswith("/api/v1/config/tasks/"):
            return "config:write"
        if path.startswith("/api/v1/settings"):
            return "setting:write"
        if path == "/api/v1/external/tasks":
            return "external:register"
        if path.startswith("/api/v1/external/tasks/"):
            rest = path[len("/api/v1/external/tasks/") :]
            if rest.endswith("/heartbeat"):
                return "external:register"
            if "/commands/" in rest and rest.endswith("/ack"):
                return "external:ack"
            if rest.endswith(("/pause", "/resume", "/terminate", "/stop")):
                return "external:control"
            return None
        if path == "/api/v1/services":
            return "task:create"
        if path.startswith("/api/v1/services/"):
            if path.endswith("/restart"):
                return "service:restart"
            if path.endswith("/pause"):
                return "service:pause"
            if path.endswith("/resume"):
                return "service:resume"
            if path.endswith("/terminate"):
                return "service:terminate"
            return "service:restart"
        if path in ("/api/v1/run", "/api/v1/runs"):
            return "task:run"
        if path.startswith("/api/v1/runs"):
            return "task:run"
        if path.startswith("/api/v1/jobs/"):
            return "task:run"
        if path.startswith("/api/v1/tasks"):
            return "task:create"
        if path == "/api/v1/discover":
            return "config:write"
        if path.startswith("/api/v1/messaging"):
            return "setting:write"
        return None
    if method == "DELETE":
        if path.startswith("/api/v1/external/tasks/"):
            return "external:delete"
        if path.startswith("/api/v1/config/tasks/"):
            return "task:delete"
        if path.startswith("/api/v1/services/"):
            return "service:terminate"
        return None
    return None


def authorize(principal: Principal, method: str, path: str) -> Decision:
    """判定一次请求；默认拒绝。"""
    action = action_for(method, path)
    if action is None:
        return Decision(
            allowed=False,
            action="unknown",
            required_role="-",
            reason="no policy for this endpoint",
            requires_approval=False,
        )
    required = ACTION_POLICY[action]
    if not principal.has(required):
        return Decision(
            allowed=False,
            action=action,
            required_role=required,
            reason=f"principal {principal.subject!r} lacks role {required}",
            requires_approval=action in HIGH_RISK_ACTIONS,
        )
    return Decision(
        allowed=True,
        action=action,
        required_role=required,
        reason="ok",
        requires_approval=action in HIGH_RISK_ACTIONS,
    )
