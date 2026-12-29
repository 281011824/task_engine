#!/usr/bin/env python3
"""安全演练（BATCH-5 进程内 → BATCH-7 真实 HTTP）。

按台账 §6.1 复核意见 R-9 修正：全部场景走真实 HTTP（`urllib` + 真实 `APIServer`），
不再只调用进程内 `SecurityGate`：

1. 未授权：无 token / 错误 token → 401
2. 越权：viewer 写 → 403，operator 高风险 → 403，且都留审计
3. 审批：无审批 → 403；有审批 → 202；**同一 `X-Approval-Id` 网络重放 → 403**；
   跨动作复用 → 403；自审 → 审批创建即被拒
4. 弱 token 猜测：10 个常见弱 token 全部 401
5. 凭据不落库：审计 DB 原始字节中不得出现任何 token 明文
6. 审计链：全部拒绝/放行后链仍完整

已知缺口（如实记录，不伪造通过）：APIServer 目前**没有**限速/连接预算
（台账 PERF-P1-01），因此“暴力破解限速”无法断言，只记录该缺口。

用法：
    python scripts/drill/security_drill.py --output task_io_logs/drill/security.json
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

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
from task_engine.network.http.api_server import APIServer

TOKENS = {
    "tok-viewer": "viewer-1",
    "tok-operator": "op-1",
    "tok-approver": "appr-1",
    "tok-admin": "admin-1",
}
WEAK_TOKENS = [
    "admin",
    "password",
    "123456",
    "test",
    "token",
    "secret",
    "changeme",
    "default",
    "root",
    "toor",
]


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
        with urllib.request.urlopen(request, timeout=5) as response:  # nosec B310 - security drill localhost http + timeout
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


def _scan_plaintext_tokens(db_path: Path) -> list[str]:
    """在审计库原始字节里找 token 明文（红队视角的“落库泄露”检查）。"""
    raw = db_path.read_bytes()
    return [token for token in TOKENS if token.encode() in raw]


def main() -> int:
    parser = argparse.ArgumentParser(description="安全演练（真实 HTTP）")
    parser.add_argument("--output", default="task_io_logs/drill/security.json")
    args = parser.parse_args()

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "evidence_level": "real-http",
        "scenarios": {},
        "gaps": [],
        "all_passed": True,
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        root = Path(tmpdir)
        audit_db = root / "audit.db"
        approvals_db = root / "approvals.db"
        audit = AuditLog(audit_db)
        approvals = ApprovalStore(approvals_db)
        gate = SecurityGate(
            audit=audit,
            approvals=approvals,
            token_principals={
                "tok-viewer": Principal("viewer-1", frozenset({ROLE_VIEWER})),
                "tok-operator": Principal("op-1", frozenset({ROLE_OPERATOR})),
                "tok-approver": Principal("appr-1", frozenset({ROLE_APPROVER})),
                "tok-admin": Principal("admin-1", frozenset({ROLE_ADMIN})),
            },
            audit_reads=False,
        )
        port = _free_port()
        server = APIServer(
            services=[],
            host="127.0.0.1",
            port=port,
            auth_token="tok-viewer",
            security=gate,
            # 前序功能场景的失败次数（2+10）需低于阈值，避免锁 IP 影响后续审批场景；
            # 进入限速场景时会先成功认证一次清空计数，再触发 15→429。
            auth_failure_limit=15,
            engine_control={"stop": lambda: None, "restart": lambda: None},
            service_control={"restart": lambda name: (True, "restarted")},
        )
        base = f"http://127.0.0.1:{port}"
        server.start()
        try:
            # ① 未授权
            print("=== 未授权访问（真实 HTTP）===")
            checks: dict[str, Any] = {}
            status, body = _call("GET", f"{base}/api/v1/services")
            assert status == 401, (status, body)
            checks["no_token_401"] = True
            status, body = _call(
                "GET", f"{base}/api/v1/services", headers={"X-API-Token": "bogus"}
            )
            assert status == 401, (status, body)
            checks["bad_token_401"] = True
            print("  无 token / 错误 token → 401")

            # ② 弱 token 猜测
            print("=== 弱 token 猜测 ===")
            for weak in WEAK_TOKENS:
                status, body = _call(
                    "GET", f"{base}/api/v1/services", headers={"X-API-Token": weak}
                )
                assert status == 401, f"弱 token {weak!r} 不应通过: {status} {body}"
            checks["weak_tokens_rejected"] = len(WEAK_TOKENS)
            print(f"  {len(WEAK_TOKENS)} 个弱 token 全部 401")

            # ③ 越权
            print("=== 越权（角色）===")
            status, body = _call(
                "POST",
                f"{base}/api/v1/services/web/restart",
                headers={"X-API-Token": "tok-viewer"},
            )
            assert status == 403, (status, body)
            checks["viewer_write_403"] = True
            status, body = _call(
                "POST",
                f"{base}/api/v1/engine/stop",
                headers={"X-API-Token": "tok-operator"},
            )
            assert status == 403, (status, body)
            checks["operator_high_risk_403"] = True
            denied = [e for e in audit.events(limit=50) if e["outcome"] == "denied"]
            assert len(denied) >= 2, f"拒绝必须留审计，实际 {denied}"
            checks["denied_audited"] = len(denied)
            print(f"  viewer 写 403、operator 高风险 403；拒绝审计 {len(denied)} 条")

            # ④ 审批：缺审批 → 403
            print("=== 审批（真实 HTTP）===")
            status, body = _call(
                "POST",
                f"{base}/api/v1/engine/stop",
                headers={"X-API-Token": "tok-admin"},
            )
            assert status == 403, (status, body)
            checks["no_approval_403"] = True

            # 自审必须被拒
            aid = approvals.request(
                action="engine:stop", target="/api/v1/engine/stop", requester="admin-1"
            )
            try:
                approvals.approve(aid, "admin-1")
                raise AssertionError("自审应被拒绝")
            except ApprovalError:
                checks["self_approval_rejected"] = True

            approvals.approve(aid, "appr-1")
            status, _ = _call(
                "POST",
                f"{base}/api/v1/engine/stop",
                headers={"X-API-Token": "tok-admin", "X-Approval-Id": aid},
            )
            assert status == 202, f"审批通过后应 202，实际 {status}"
            checks["approved_202"] = True

            # 同一审批 ID 网络重放 → 403
            status, body = _call(
                "POST",
                f"{base}/api/v1/engine/stop",
                headers={"X-API-Token": "tok-admin", "X-Approval-Id": aid},
            )
            assert status == 403, f"审批重放必须 403，实际 {status} {body}"
            checks["approval_replay_403"] = True

            # 跨动作复用 → 403
            aid2 = approvals.request(
                action="config:write",
                target="/api/v1/config/tasks/t1",
                requester="admin-1",
            )
            approvals.approve(aid2, "appr-1")
            status, body = _call(
                "POST",
                f"{base}/api/v1/engine/stop",
                headers={"X-API-Token": "tok-admin", "X-Approval-Id": aid2},
            )
            assert status == 403, f"跨动作复用必须 403，实际 {status} {body}"
            checks["cross_action_403"] = True
            print("  无审批 403 → 审批通过 202 → 重放 403 → 跨动作 403；自审被拒")

            # ⑤ 审计链与凭据不落库
            print("=== 审计完整性与凭据 ===")
            intact, broken = audit.verify_chain()
            assert intact, f"审计链损坏，首个损坏序号 {broken}"
            checks["audit_chain_intact"] = True
            leaked = _scan_plaintext_tokens(audit_db) + _scan_plaintext_tokens(
                approvals_db
            )
            assert not leaked, f"审计/审批库出现 token 明文: {leaked}"
            checks["no_token_in_db"] = True
            print("  审计链完整；审计库与审批库中无 token 明文")

            # ⑥ 限速缺口（如实记录）
            statuses = []
            for _ in range(20):
                status, _ = _call(
                    "GET",
                    f"{base}/api/v1/services",
                    headers={"X-API-Token": "bad-token"},
                )
                statuses.append(status)
            limited = any(code == 429 for code in statuses)
            if not limited:
                output["gaps"].append(
                    {
                        "gap": "no-rate-limit",
                        "detail": "20 次失败鉴权未触发 429；APIServer 无限速/连接预算（PERF-P1-01）",
                        "attempts": len(statuses),
                    }
                )
                checks["rate_limit_present"] = False
                print("  限速：未实现（20 次失败鉴权均 401，无 429）→ 记入 gaps")
            else:
                checks["rate_limit_present"] = True

            output["scenarios"] = checks
        except Exception as exc:  # noqa: BLE001 - 演练失败必须留下证据
            output["all_passed"] = False
            output["error"] = f"{type(exc).__name__}: {exc}"
            print(f"  FAIL: {type(exc).__name__}: {exc}")
        finally:
            server.stop()
            gate.close()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
