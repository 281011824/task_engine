"""安全与审计子包：主体身份、最小权限、双人复核、脱敏、防篡改审计。

设计边界（详见 docs/financial-production-guidance.md BATCH-4）：

- ``rbac`` / ``redaction`` 是纯函数，无 I/O，便于穷举测试；
- ``audit`` / ``approval`` 是 SQLite 持久台账，``synchronous=FULL``；
- ``gate`` 只做编排，不持有业务规则。
"""

from task_engine.common.redaction import (
    REDACTED,
    is_sensitive_key,
    redact,
    redact_headers,
    redact_text,
)
from task_engine.core.security.approval import (
    APPROVAL_STATES,
    ApprovalError,
    ApprovalStore,
)
from task_engine.core.security.audit import AuditLog
from task_engine.core.security.gate import SecurityDecision, SecurityGate
from task_engine.core.security.rbac import (
    ACTION_POLICY,
    HIGH_RISK_ACTIONS,
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    Decision,
    Principal,
    action_for,
    authorize,
)
from task_engine.core.security.retention import AuditArchive, month_start
from task_engine.core.security.secrets import (
    EnvSecretProvider,
    FileSecretProvider,
    SecretError,
    SecretProvider,
    SecretResolver,
    SecretRotationMetrics,
    parse_token_ring,
    record_old_token_rejection,
    record_rotation_attempt,
    record_rotation_failure,
    record_rotation_success,
    reset_rotation_metrics,
    resolve_secret_fields,
    rotation_metrics_prometheus,
    rotation_metrics_snapshot,
    token_matches,
)

__all__ = [
    "AuditArchive",
    "month_start",
    "EnvSecretProvider",
    "FileSecretProvider",
    "SecretError",
    "SecretProvider",
    "SecretResolver",
    "SecretRotationMetrics",
    "parse_token_ring",
    "record_old_token_rejection",
    "record_rotation_attempt",
    "record_rotation_failure",
    "record_rotation_success",
    "reset_rotation_metrics",
    "resolve_secret_fields",
    "rotation_metrics_prometheus",
    "rotation_metrics_snapshot",
    "token_matches",
    "ACTION_POLICY",
    "APPROVAL_STATES",
    "HIGH_RISK_ACTIONS",
    "REDACTED",
    "ROLE_ADMIN",
    "ROLE_APPROVER",
    "ROLE_OPERATOR",
    "ROLE_VIEWER",
    "ApprovalError",
    "ApprovalStore",
    "AuditLog",
    "Decision",
    "Principal",
    "SecurityDecision",
    "SecurityGate",
    "action_for",
    "authorize",
    "is_sensitive_key",
    "redact",
    "redact_headers",
    "redact_text",
]
