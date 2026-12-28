#!/usr/bin/env python3
"""Q-P2-01 本地确定性双 token 灰度轮换演练。

边界：只在临时目录内使用真实 ``ConfigStore``（env:/file: 解析）、
``parse_token_ring`` / ``token_matches``、``FileSecretProvider`` 与
``run._build_security_gate`` 验证“重建配置 + 重建 gate”的滚动重启语义；
不连接真实 Redis、不触碰真实集群/CI，也不声称完成真实环境演练。

阶段：
1. stage1：仅旧 token 生效，旧 token 放行、新 token 拒绝；
2. stage2：secret 文件为 old+new 多行 ring，重建配置与 gate 后两者都放行，
   同一主体（ops-admin）的 RBAC 双引用也都放行；
3. stage3：仅保留新 token，旧 token 被拒绝、新 token 仍放行；
4. 权限负例：0600/0640 允许，0644/0620/空文件/缺失拒绝；
5. RBAC 重复引用解析成同一 token 必须拒绝，错误信息不泄露明文 token。

证据写入确定性 JSON（固定字段与排序、固定 drill_date、不包含明文 token）。
用法：
    cd /opt/plugins/task_engine && \\
      PYTHONPATH=/opt/plugins /opt/plugins/env/bin/python \\
      scripts/drill/token_rotation_drill.py --output /tmp/token_rotation_drill.json
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, Final

_WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

from task_engine.config import ConfigError, ConfigStore  # noqa: E402
from task_engine.core.security import (  # noqa: E402
    FileSecretProvider,
    SecretError,
    parse_token_ring,
    token_matches,
)
from task_engine.run import _build_security_gate, _EngineState  # noqa: E402

DEFAULT_OUTPUT: Final = Path("task_io_logs/release/token_rotation_drill.json")
DEFAULT_DRILL_DATE: Final = "2026-12-28"

# 合成演练凭据：只写入临时 secret 文件，绝不写入证据
ENGINE_OLD_TOKEN: Final = "drill-engine-old-token-2026"
ENGINE_NEW_TOKEN: Final = "drill-engine-new-token-2026"
RBAC_OLD_TOKEN: Final = "drill-rbac-old-token-2026"
RBAC_NEW_TOKEN: Final = "drill-rbac-new-token-2026"
RBAC_VIEWER_TOKEN: Final = "drill-rbac-viewer-token-2026"
PERMISSION_SECRET_VALUE: Final = "drill-permission-secret-2026"
DRILL_REDIS_URL: Final = "redis://:drill-redis-secret-2026@127.0.0.1:6379/0"

DRILL_REDIS_ENV: Final = "TASK_ENGINE_DRILL_REDIS_URL"
DRILL_VIEWER_ENV: Final = "TASK_ENGINE_DRILL_RBAC_VIEWER_TOKEN"
ENGINE_AUTH_REF: Final = "file:secrets/engine-auth-token"
REDIS_URL_REF: Final = f"env:{DRILL_REDIS_ENV}"
RBAC_OLD_REF: Final = "file:secrets/rbac-ops-old"
RBAC_NEW_REF: Final = "file:secrets/rbac-ops-new"
RBAC_VIEWER_REF: Final = f"env:{DRILL_VIEWER_ENV}"

_SYNTHETIC_SECRETS: Final[tuple[str, ...]] = (
    ENGINE_OLD_TOKEN,
    ENGINE_NEW_TOKEN,
    RBAC_OLD_TOKEN,
    RBAC_NEW_TOKEN,
    RBAC_VIEWER_TOKEN,
    PERMISSION_SECRET_VALUE,
    DRILL_REDIS_URL,
)


class DrillError(RuntimeError):
    """演练断言失败：必须显式失败，不得输出伪造的通过证据。"""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise DrillError(message)


def _write_secret(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _principal(subject: str, roles: list[str]) -> dict[str, Any]:
    return {"subject": subject, "roles": roles}


def _load_engine_ring(config_dir: Path) -> tuple[str, ...]:
    """通过 ConfigStore 重新加载 engine.json 并解析 file:/env: secret。"""
    store = ConfigStore(config_dir)
    raw = store.load_engine_raw()
    _require(
        raw["server"]["auth_token"] == ENGINE_AUTH_REF,
        "engine 原始配置必须保留 file: 引用而不是明文 token",
    )
    _require(
        raw["coordination"]["redis_url"] == REDIS_URL_REF,
        "engine 原始配置必须保留 env: 引用而不是明文连接串",
    )
    loaded = store.load_engine()
    _require(
        loaded["coordination"]["redis_url"] == DRILL_REDIS_URL,
        "engine coordination.redis_url env: 引用解析结果不符合预期",
    )
    return parse_token_ring(str(loaded["server"]["auth_token"]))


def _build_gate(config_dir: Path, rbac_path: Path, label: str) -> Any:
    state = _EngineState(
        rbac_config=str(rbac_path),
        audit_log=str(config_dir / f"{label}-audit.db"),
        approvals_db=str(config_dir / f"{label}-approvals.db"),
    )
    gate = _build_security_gate(state)
    _require(gate is not None, "RBAC gate 未构建成功")
    return gate


def _stage_record(
    *,
    name: str,
    description: str,
    ring: tuple[str, ...],
    old_allowed: bool,
    new_allowed: bool,
    rbac_old_allowed: bool,
    rbac_new_allowed: bool,
    viewer_read_allowed: bool,
    viewer_write_allowed: bool,
    rbac_same_subject: bool | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "name": name,
        "description": description,
        "active_token_count": len(ring),
        "old_token_allowed": old_allowed,
        "new_token_allowed": new_allowed,
        "rbac_old_token_allowed": rbac_old_allowed,
        "rbac_new_token_allowed": rbac_new_allowed,
        "viewer_read_allowed": viewer_read_allowed,
        "viewer_write_allowed": viewer_write_allowed,
        "passed": True,
    }
    if rbac_same_subject is not None:
        record["rbac_gray_same_subject"] = rbac_same_subject
    return record


def _run_permission_checks(perm_dir: Path) -> list[dict[str, Any]]:
    provider = FileSecretProvider()
    cases: list[tuple[str, str, int | None, bool]] = [
        ("mode_0600", "0600", 0o600, True),
        ("mode_0640", "0640", 0o640, True),
        ("mode_0644", "0644", 0o644, False),
        ("mode_0620", "0620", 0o620, False),
        ("empty_file", "0600", 0o600, False),
        ("missing_file", "missing", None, False),
    ]
    checks: list[dict[str, Any]] = []
    for case, mode_label, mode, expected in cases:
        path = perm_dir / f"secret-{case}.txt"
        if mode is not None:
            content = "\n" if case == "empty_file" else PERMISSION_SECRET_VALUE
            _write_secret(path, content, mode)
        leaked = False
        if mode is None:
            accepted = False
            try:
                provider.resolve(str(path))
                accepted = True
            except SecretError as exc:
                leaked = any(secret in str(exc) for secret in _SYNTHETIC_SECRETS)
        else:
            try:
                resolved = provider.resolve(str(path))
                accepted = True
                _require(
                    resolved == PERMISSION_SECRET_VALUE,
                    f"secret 文件解析结果不符合预期（{case}）",
                )
            except SecretError as exc:
                accepted = False
                leaked = any(secret in str(exc) for secret in _SYNTHETIC_SECRETS)
        _require(
            accepted == expected,
            f"secret 权限检查 {case} 期望 accepted={expected}，实际 {accepted}",
        )
        _require(not leaked, f"secret 权限错误信息泄露了明文值（{case}）")
        checks.append(
            {
                "case": case,
                "mode": mode_label,
                "accepted": accepted,
                "expected_accepted": expected,
                "error_leaked_secret": False,
            }
        )
    return checks


def run_drill(drill_date: str = DEFAULT_DRILL_DATE) -> dict[str, Any]:
    """执行本地确定性轮换演练并返回可序列化证据。"""
    previous_env = {
        name: os.environ.get(name) for name in (DRILL_REDIS_ENV, DRILL_VIEWER_ENV)
    }
    os.environ[DRILL_REDIS_ENV] = DRILL_REDIS_URL
    os.environ[DRILL_VIEWER_ENV] = RBAC_VIEWER_TOKEN
    try:
        with tempfile.TemporaryDirectory(
            prefix="task_engine_token_rotation_"
        ) as raw_tmp:
            tmp = Path(raw_tmp)
            config_dir = tmp / "config"
            secrets_dir = config_dir / "secrets"
            secrets_dir.mkdir(parents=True)

            engine_secret = secrets_dir / "engine-auth-token"
            rbac_old_file = secrets_dir / "rbac-ops-old"
            rbac_new_file = secrets_dir / "rbac-ops-new"
            engine_json = config_dir / "engine.json"
            rbac_json = config_dir / "rbac.json"

            _write_json(
                engine_json,
                {
                    "server": {"auth_token": ENGINE_AUTH_REF},
                    "coordination": {
                        "enabled": False,
                        "redis_url": REDIS_URL_REF,
                    },
                },
            )

            # stage1：仅旧 token
            _write_secret(engine_secret, ENGINE_OLD_TOKEN, 0o640)
            _write_secret(rbac_old_file, RBAC_OLD_TOKEN, 0o600)
            _write_secret(rbac_new_file, RBAC_NEW_TOKEN, 0o640)
            _write_json(
                rbac_json,
                {
                    "tokens": {
                        RBAC_OLD_REF: _principal("ops-admin", ["admin"]),
                        RBAC_VIEWER_REF: _principal("viewer", ["viewer"]),
                    }
                },
            )
            ring1 = _load_engine_ring(config_dir)
            _require(ring1 == (ENGINE_OLD_TOKEN,), "stage1 ring 应只含旧 token")
            old_allowed1 = token_matches(ENGINE_OLD_TOKEN, ring1)
            new_allowed1 = token_matches(ENGINE_NEW_TOKEN, ring1)
            gate1 = _build_gate(config_dir, rbac_json, "stage1")
            try:
                d_rbac_old1 = gate1.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_OLD_TOKEN
                )
                d_rbac_new1 = gate1.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_NEW_TOKEN
                )
                v_read1 = gate1.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_VIEWER_TOKEN
                )
                v_write1 = gate1.evaluate(
                    method="POST", path="/api/v1/run", token=RBAC_VIEWER_TOKEN
                )
            finally:
                gate1.close()
            _require(old_allowed1, "stage1 旧 token 必须放行")
            _require(not new_allowed1, "stage1 新 token 不得提前生效")
            _require(
                d_rbac_old1.allowed is True and d_rbac_new1.allowed is False,
                "stage1 RBAC 仅旧引用可用、新引用不得生效",
            )
            _require(
                d_rbac_old1.subject == "ops-admin",
                "stage1 旧 token 主体识别错误",
            )
            _require(
                v_read1.allowed is True and v_write1.allowed is False,
                "stage1 viewer 权限边界不符合预期",
            )
            stage1 = _stage_record(
                name="stage1_old_only",
                description="仅旧 token 生效；旧 token 放行，新 token 尚未生效",
                ring=ring1,
                old_allowed=old_allowed1,
                new_allowed=new_allowed1,
                rbac_old_allowed=bool(d_rbac_old1.allowed),
                rbac_new_allowed=bool(d_rbac_new1.allowed),
                viewer_read_allowed=bool(v_read1.allowed),
                viewer_write_allowed=bool(v_write1.allowed),
            )

            # stage2：灰度 ring（old+new）+ RBAC 同一主体双引用
            _write_secret(
                engine_secret,
                f"{ENGINE_OLD_TOKEN}\n{ENGINE_NEW_TOKEN}\n",
                0o640,
            )
            _write_json(
                rbac_json,
                {
                    "tokens": {
                        RBAC_OLD_REF: _principal("ops-admin", ["admin"]),
                        RBAC_NEW_REF: _principal("ops-admin", ["admin"]),
                        RBAC_VIEWER_REF: _principal("viewer", ["viewer"]),
                    }
                },
            )
            ring2 = _load_engine_ring(config_dir)
            _require(
                ring2 == (ENGINE_OLD_TOKEN, ENGINE_NEW_TOKEN),
                "stage2 ring 应包含旧+新 token",
            )
            old_allowed2 = token_matches(ENGINE_OLD_TOKEN, ring2)
            new_allowed2 = token_matches(ENGINE_NEW_TOKEN, ring2)
            gate2 = _build_gate(config_dir, rbac_json, "stage2")
            try:
                d_rbac_old2 = gate2.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_OLD_TOKEN
                )
                d_rbac_new2 = gate2.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_NEW_TOKEN
                )
                v_read2 = gate2.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_VIEWER_TOKEN
                )
                v_write2 = gate2.evaluate(
                    method="POST", path="/api/v1/run", token=RBAC_VIEWER_TOKEN
                )
            finally:
                gate2.close()
            _require(
                old_allowed2 and new_allowed2,
                "stage2 灰度 ring 必须同时允许旧/新 token",
            )
            _require(
                d_rbac_old2.allowed is True and d_rbac_new2.allowed is True,
                "stage2 RBAC 双引用必须同时放行",
            )
            same_subject = (
                d_rbac_old2.subject == "ops-admin"
                and d_rbac_new2.subject == "ops-admin"
            )
            _require(same_subject, "stage2 RBAC 双引用应映射到同一主体 ops-admin")
            _require(
                v_read2.allowed is True and v_write2.allowed is False,
                "stage2 viewer 权限边界不符合预期",
            )
            stage2 = _stage_record(
                name="stage2_dual_token_gray",
                description="灰度期 old+new 同时生效；RBAC 同一主体双引用均放行",
                ring=ring2,
                old_allowed=old_allowed2,
                new_allowed=new_allowed2,
                rbac_old_allowed=bool(d_rbac_old2.allowed),
                rbac_new_allowed=bool(d_rbac_new2.allowed),
                viewer_read_allowed=bool(v_read2.allowed),
                viewer_write_allowed=bool(v_write2.allowed),
                rbac_same_subject=same_subject,
            )

            # stage3：仅保留新 token，撤下旧 token 与旧 RBAC 引用
            _write_secret(engine_secret, ENGINE_NEW_TOKEN, 0o640)
            _write_json(
                rbac_json,
                {
                    "tokens": {
                        RBAC_NEW_REF: _principal("ops-admin", ["admin"]),
                        RBAC_VIEWER_REF: _principal("viewer", ["viewer"]),
                    }
                },
            )
            ring3 = _load_engine_ring(config_dir)
            _require(ring3 == (ENGINE_NEW_TOKEN,), "stage3 ring 应只含新 token")
            old_allowed3 = token_matches(ENGINE_OLD_TOKEN, ring3)
            new_allowed3 = token_matches(ENGINE_NEW_TOKEN, ring3)
            gate3 = _build_gate(config_dir, rbac_json, "stage3")
            try:
                d_rbac_old3 = gate3.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_OLD_TOKEN
                )
                d_rbac_new3 = gate3.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_NEW_TOKEN
                )
                v_read3 = gate3.evaluate(
                    method="GET", path="/api/v1/services", token=RBAC_VIEWER_TOKEN
                )
                v_write3 = gate3.evaluate(
                    method="POST", path="/api/v1/run", token=RBAC_VIEWER_TOKEN
                )
            finally:
                gate3.close()
            _require(
                not old_allowed3 and new_allowed3,
                "stage3 只能允许新 token",
            )
            _require(
                d_rbac_old3.allowed is False and d_rbac_new3.allowed is True,
                "stage3 旧 RBAC 引用必须被拒绝、新引用仍放行",
            )
            _require(
                v_read3.allowed is True and v_write3.allowed is False,
                "stage3 viewer 权限边界不符合预期",
            )
            stage3 = _stage_record(
                name="stage3_new_only",
                description="旧 token 与旧 RBAC 引用撤下后被拒绝；新 token 仍放行",
                ring=ring3,
                old_allowed=old_allowed3,
                new_allowed=new_allowed3,
                rbac_old_allowed=bool(d_rbac_old3.allowed),
                rbac_new_allowed=bool(d_rbac_new3.allowed),
                viewer_read_allowed=bool(v_read3.allowed),
                viewer_write_allowed=bool(v_write3.allowed),
            )

            # RBAC 重复引用：两个引用解析成同一 token 必须拒绝且不泄露明文
            dup_a = secrets_dir / "rbac-dup-a"
            dup_b = secrets_dir / "rbac-dup-b"
            _write_secret(dup_a, RBAC_OLD_TOKEN, 0o640)
            _write_secret(dup_b, RBAC_OLD_TOKEN, 0o600)
            rbac_dup_json = config_dir / "rbac-dup.json"
            _write_json(
                rbac_dup_json,
                {
                    "tokens": {
                        "file:secrets/rbac-dup-a": _principal("ops-admin", ["admin"]),
                        "file:secrets/rbac-dup-b": _principal("ops-admin", ["admin"]),
                    }
                },
            )
            duplicate_error: str | None = None
            duplicate_gate: Any = None
            try:
                duplicate_gate = _build_gate(config_dir, rbac_dup_json, "duplicate")
            except RuntimeError as exc:
                duplicate_error = str(exc)
            finally:
                if duplicate_gate is not None:
                    duplicate_gate.close()
            _require(
                duplicate_error is not None and "duplicate token" in duplicate_error,
                "RBAC 重复引用必须被拒绝",
            )
            duplicate_leaked = any(
                secret in (duplicate_error or "") for secret in _SYNTHETIC_SECRETS
            )
            _require(
                not duplicate_leaked,
                "RBAC 重复引用错误信息泄露了明文 token",
            )

            permission_checks = _run_permission_checks(tmp / "permissions")

            evidence: dict[str, Any] = {
                "batch": "BATCH-36",
                "task": "Q-P2-01",
                "drill_date": drill_date,
                "outcome": "local_drill_passed",
                "local_only": True,
                "real_cluster_validation": "not_performed",
                "real_ci_validation": "not_performed",
                "reload_semantics": (
                    "per-stage reconstruct ConfigStore and SecurityGate "
                    "(equivalent to rolling restart; no SIGHUP hot reload)"
                ),
                "reference_forms": {
                    "engine_auth_token": ENGINE_AUTH_REF,
                    "engine_redis_url": REDIS_URL_REF,
                    "rbac_old": RBAC_OLD_REF,
                    "rbac_new": RBAC_NEW_REF,
                    "rbac_viewer": RBAC_VIEWER_REF,
                },
                "stages": [stage1, stage2, stage3],
                "permission_checks": permission_checks,
                "rbac_multi_refs": {
                    "subject": "ops-admin",
                    "gray_file_references": 2,
                    "old_ref_allowed_in_gray": stage2["rbac_old_token_allowed"],
                    "new_ref_allowed_in_gray": stage2["rbac_new_token_allowed"],
                    "gray_resolved_same_subject": same_subject,
                    "old_ref_allowed_after_retirement": stage3[
                        "rbac_old_token_allowed"
                    ],
                    "new_ref_allowed_after_retirement": stage3[
                        "rbac_new_token_allowed"
                    ],
                    "old_ref_revoked": not stage3["rbac_old_token_allowed"],
                    "viewer_env_ref_read_allowed": stage2["viewer_read_allowed"],
                    "viewer_env_ref_write_denied": not stage2["viewer_write_allowed"],
                    "duplicate_reference_rejected": True,
                    "duplicate_error_leaked_plaintext": False,
                },
                "redaction": {
                    "evidence_contains_plaintext_secret": False,
                    "error_messages_contain_plaintext_secret": False,
                },
                "note": (
                    "本地临时目录确定性演练，覆盖 ConfigStore 的 env:/file: 解析、"
                    "token ring 灰度、RBAC 同一主体双引用、旧 token 撤下失效与 "
                    "secret 文件权限负例；未执行真实集群/CI 滚动重启验证。"
                ),
            }
            serialized = json.dumps(
                evidence, ensure_ascii=False, indent=2, sort_keys=True
            )
            _require(
                all(secret not in serialized for secret in _SYNTHETIC_SECRETS),
                "演练证据包含明文模拟 token/secret，已拒绝输出",
            )
            return evidence
    finally:
        for name, previous in previous_env.items():
            if previous is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = previous


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Q-P2-01 双 token 灰度轮换本地确定性演练"
    )
    parser.add_argument(
        "--output",
        default=str(DEFAULT_OUTPUT),
        help="演练证据 JSON 输出路径",
    )
    parser.add_argument(
        "--drill-date",
        default=DEFAULT_DRILL_DATE,
        help="证据中的固定演练日期（YYYY-MM-DD，默认 2026-12-28）",
    )
    args = parser.parse_args(argv)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.drill_date):
        print(f"演练日期非法（需 YYYY-MM-DD）: {args.drill_date!r}", file=sys.stderr)
        return 1
    try:
        evidence = run_drill(drill_date=args.drill_date)
    except (ConfigError, DrillError, OSError, RuntimeError, SecretError) as exc:
        print(f"轮换演练失败: {exc}", file=sys.stderr)
        return 1
    serialized = (
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )
    if any(secret in serialized for secret in _SYNTHETIC_SECRETS):
        print("轮换演练失败: 证据序列化后包含明文模拟 token/secret", file=sys.stderr)
        return 1
    output = Path(args.output)
    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(serialized, encoding="utf-8")
    except OSError as exc:
        print(f"演练证据写入失败: {exc}", file=sys.stderr)
        return 1
    print(
        f"轮换演练证据已生成: {output} outcome={evidence['outcome']} "
        f"stages={len(evidence['stages'])}"
    )
    print("边界声明：仅本地临时目录演练，未连接真实集群/CI；真实环境须滚动重启演练复核")
    return 0


if __name__ == "__main__":
    sys.exit(main())
