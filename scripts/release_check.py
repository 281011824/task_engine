#!/usr/bin/env python3
"""发布前统一检查 release_check（REL-AUTO-01 / G3-EVIDENCE）。

把分散的发布前校验串成单命令，任一步失败都返回非零，并聚合展示全部失败项：

1. 依赖锁格式/意图/当前环境版本（``--skip-installed`` 可跳过环境一致性）；
2. SBOM 确定性复算（按制品记录的 commit 对齐）；
3. 制品清单 ``--verify --sbom`` 绑定当前检出与运行配置；
4. detached 签名验签（默认要求；``--skip-signature`` 显式跳过并标注）；
5. 演练证据清单 ``--verify``；
6. 告警规则结构校验（``--require-promtool`` 时叠加 promtool）；
7. 生产引擎/RBAC 模板静态校验；
8. 安全默认值（生产/K8s ``allow_engine_control=false``、systemd 崩溃循环限制）；
9. 准入材料检查（仅表示材料齐备，不产出 GO 结论）。

默认路径统一落在工作区根 ``/opt/plugins/task_io_logs/``，可用显式参数覆盖。
本脚本只做检查，不修改任何文件、不签名、不重冻结、不替责任人签字。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = ENGINE_ROOT.parent
SCRIPTS_DIR = ENGINE_ROOT / "scripts"
DRILL_DIR = SCRIPTS_DIR / "drill"
DEFAULT_ARTIFACT = WORKSPACE_ROOT / "task_io_logs" / "release" / "artifact.json"
DEFAULT_SBOM = WORKSPACE_ROOT / "task_io_logs" / "release" / "sbom.cdx.json"
DEFAULT_PUBLIC_KEY = (
    WORKSPACE_ROOT / "task_io_logs" / "release" / "release_public_key.pem"
)
DEFAULT_EVIDENCE_DIR = WORKSPACE_ROOT / "task_io_logs" / "drill"
PRODUCTION_ENGINE = ENGINE_ROOT / "config" / "engine.production.json"
K8S_TEMPLATE = SCRIPTS_DIR / "deploy" / "k8s" / "task-engine.statefulset.template.json"
SYSTEMD_TEMPLATE = SCRIPTS_DIR / "deploy" / "task-engine.service.example"
ALERTS_EXAMPLE = SCRIPTS_DIR / "deploy" / "alerts.yml.example"
OUTPUT_TAIL_CHARS = 600

Runner = Callable[[list[str]], tuple[int, str]]


@dataclass(frozen=True)
class StepResult:
    """单步检查结果；ok=False 时 detail 必须包含可诊断信息。"""

    name: str
    ok: bool
    detail: str
    suggestion: str = ""
    command: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _tail(text: str) -> str:
    stripped = text.strip()
    if len(stripped) <= OUTPUT_TAIL_CHARS:
        return stripped
    return "…" + stripped[-OUTPUT_TAIL_CHARS:]


def _default_runner(command: list[str]) -> tuple[int, str]:
    try:
        completed = subprocess.run(
            command,
            cwd=str(ENGINE_ROOT),
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 2, f"执行失败（{type(exc).__name__}: {exc}）"
    output = "\n".join(part for part in (completed.stdout, completed.stderr) if part)
    return completed.returncode, output


def _run_step(
    name: str,
    command: list[str],
    runner: Runner,
    *,
    suggestion: str,
) -> StepResult:
    code, output = runner(command)
    ok = code == 0
    detail = _tail(output) if output else f"退出码={code}"
    return StepResult(
        name=name,
        ok=ok,
        detail=detail,
        suggestion="" if ok else suggestion,
        command=command,
    )


def _missing_file_step(name: str, path: Path, suggestion: str) -> StepResult:
    return StepResult(
        name=name,
        ok=False,
        detail=f"文件不存在: {path}",
        suggestion=suggestion,
    )


def _artifact_commit(artifact_path: Path) -> tuple[str | None, str]:
    if not artifact_path.is_file():
        return None, f"制品清单不存在: {artifact_path}"
    try:
        payload = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"制品清单无法解析（{type(exc).__name__}）"
    if not isinstance(payload, dict):
        return None, "制品清单顶层必须是 JSON object"
    commit = payload.get("git_commit")
    if isinstance(commit, str) and commit.strip():
        return commit.strip(), ""
    return None, "制品清单缺少 git_commit"


def _security_default_problems() -> list[str]:
    problems: list[str] = []
    if not PRODUCTION_ENGINE.is_file():
        problems.append(f"缺少生产模板: {PRODUCTION_ENGINE}")
    else:
        try:
            data = json.loads(PRODUCTION_ENGINE.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            problems.append(f"生产模板无法解析: {type(exc).__name__}")
        else:
            panel = data.get("panel", {}) if isinstance(data, dict) else {}
            if (
                not isinstance(panel, dict)
                or panel.get("allow_engine_control") is not False
            ):
                problems.append(
                    "engine.production.json: panel.allow_engine_control 必须为 false"
                )

    if not K8S_TEMPLATE.is_file():
        problems.append(f"缺少 K8s 模板: {K8S_TEMPLATE}")
    else:
        try:
            template = json.loads(K8S_TEMPLATE.read_text(encoding="utf-8"))
            items = template.get("items", []) if isinstance(template, dict) else []
            engine_text = ""
            for item in items:
                if isinstance(item, dict) and item.get("kind") == "ConfigMap":
                    data = item.get("data", {})
                    if isinstance(data, dict):
                        engine_text = str(data.get("engine.json", ""))
                        break
            if not engine_text:
                problems.append("K8s 模板未找到 ConfigMap.data['engine.json']")
            else:
                engine = json.loads(engine_text)
                panel = engine.get("panel", {}) if isinstance(engine, dict) else {}
                if (
                    not isinstance(panel, dict)
                    or panel.get("allow_engine_control") is not False
                ):
                    problems.append(
                        "K8s engine.json: panel.allow_engine_control 必须为 false"
                    )
        except (OSError, ValueError) as exc:
            problems.append(f"K8s 模板无法解析: {type(exc).__name__}")

    if not SYSTEMD_TEMPLATE.is_file():
        problems.append(f"缺少 systemd 模板: {SYSTEMD_TEMPLATE}")
    else:
        text = SYSTEMD_TEMPLATE.read_text(encoding="utf-8")
        for key in ("StartLimitIntervalSec=", "StartLimitBurst="):
            if key not in text:
                problems.append(f"systemd 模板缺少 {key.rstrip('=')}")
    return problems


def run_release_checks(
    *,
    workspace_root: Path | str = WORKSPACE_ROOT,
    artifact: Path | str | None = None,
    sbom: Path | str | None = None,
    signature: Path | str | None = None,
    public_key: Path | str | None = None,
    evidence_dir: Path | str | None = None,
    skip_installed: bool = False,
    skip_signature: bool = False,
    require_promtool: bool = False,
    runner: Runner | None = None,
) -> list[StepResult]:
    """执行全部发布前检查，顺序固定；失败不短路以便一次看到全部阻断项。"""
    root = Path(workspace_root).expanduser().resolve()
    artifact_path = (
        Path(artifact).expanduser().resolve()
        if artifact is not None
        else root / "task_io_logs" / "release" / "artifact.json"
    )
    sbom_path = (
        Path(sbom).expanduser().resolve()
        if sbom is not None
        else root / "task_io_logs" / "release" / "sbom.cdx.json"
    )
    signature_path = (
        Path(signature).expanduser().resolve()
        if signature is not None
        else Path(str(artifact_path) + ".sig")
    )
    public_key_path = (
        Path(public_key).expanduser().resolve()
        if public_key is not None
        else DEFAULT_PUBLIC_KEY
    )
    evidence_path = (
        Path(evidence_dir).expanduser().resolve()
        if evidence_dir is not None
        else root / "task_io_logs" / "drill"
    )
    active_runner = runner or _default_runner
    python = sys.executable
    results: list[StepResult] = []

    # 1) 依赖锁
    dep_cmd = [python, str(SCRIPTS_DIR / "dependency_lock.py"), "--check"]
    if not skip_installed:
        dep_cmd.append("--check-installed")
    results.append(
        _run_step(
            "dependency_lock",
            dep_cmd,
            active_runner,
            suggestion="修正 requirements.lock 或安装与锁一致的依赖（pip install --require-hashes）",
        )
    )

    # 2) SBOM 复算（必须与制品记录的 commit 对齐）
    if not sbom_path.is_file():
        results.append(
            _missing_file_step(
                "sbom_check",
                sbom_path,
                "在目标提交上执行 scripts/generate_sbom.py 生成 SBOM",
            )
        )
    else:
        commit, problem = _artifact_commit(artifact_path)
        if problem:
            results.append(
                StepResult(
                    "sbom_check",
                    False,
                    f"无法确定 SBOM 校验 commit：{problem}",
                    "先重新冻结 artifact.json 或修复制品清单",
                )
            )
        else:
            results.append(
                _run_step(
                    "sbom_check",
                    [
                        python,
                        str(SCRIPTS_DIR / "generate_sbom.py"),
                        "--check",
                        "--output",
                        str(sbom_path),
                        "--commit",
                        str(commit),
                    ],
                    active_runner,
                    suggestion="SBOM 已过期或被篡改；在目标提交上重新生成 SBOM 并更新制品",
                )
            )

    # 3) 制品验真（绑定当前检出/配置/SBOM）
    if not artifact_path.is_file():
        results.append(
            _missing_file_step(
                "artifact_verify",
                artifact_path,
                "在干净提交上执行 scripts/freeze_artifact.py 生成制品清单",
            )
        )
    elif not sbom_path.is_file():
        results.append(
            StepResult(
                "artifact_verify",
                False,
                "缺少 SBOM，无法执行 --sbom 绑定校验",
                "先生成 SBOM 再执行 freeze_artifact.py --verify --sbom",
            )
        )
    else:
        results.append(
            _run_step(
                "artifact_verify",
                [
                    python,
                    str(SCRIPTS_DIR / "freeze_artifact.py"),
                    "--verify",
                    str(artifact_path),
                    "--sbom",
                    str(sbom_path),
                ],
                active_runner,
                suggestion="当前检出/配置与制品不一致；在目标提交上重新冻结并归档旧制品",
            )
        )

    # 4) 签名验签
    if skip_signature:
        results.append(
            StepResult(
                "signature_verify",
                True,
                "已按 --skip-signature 显式跳过；正式发布不得跳过验签",
            )
        )
    elif not public_key_path.is_file():
        results.append(
            _missing_file_step(
                "signature_verify",
                public_key_path,
                "提供 --public-key 指向受控验签公钥",
            )
        )
    elif not signature_path.is_file():
        results.append(
            _missing_file_step(
                "signature_verify",
                signature_path,
                "使用受控私钥对制品签名并归档 .sig 文件",
            )
        )
    else:
        sig_cmd = [
            python,
            str(SCRIPTS_DIR / "sign_artifact.py"),
            "verify",
            "--artifact",
            str(artifact_path),
            "--signature",
            str(signature_path),
            "--public-key",
            str(public_key_path),
        ]
        if sbom_path.is_file():
            sig_cmd.extend(["--sbom", str(sbom_path)])
        results.append(
            _run_step(
                "signature_verify",
                sig_cmd,
                active_runner,
                suggestion="验签失败：确认公钥与签名匹配、制品未被篡改",
            )
        )

    # 5) 证据清单
    if not evidence_path.is_dir():
        results.append(
            StepResult(
                "evidence_manifest",
                False,
                f"证据目录不存在: {evidence_path}",
                "按部署清单生成演练证据并执行 evidence_manifest.py 生成清单",
            )
        )
    else:
        results.append(
            _run_step(
                "evidence_manifest",
                [
                    python,
                    str(DRILL_DIR / "evidence_manifest.py"),
                    "--dir",
                    str(evidence_path),
                    "--verify",
                ],
                active_runner,
                suggestion="证据缺失/变更/未登记；重新生成或恢复证据后重建 manifest",
            )
        )

    # 6) 告警规则
    alerts_cmd = [python, str(SCRIPTS_DIR / "validate_alerts.py"), str(ALERTS_EXAMPLE)]
    if require_promtool:
        alerts_cmd.append("--require-promtool")
    results.append(
        _run_step(
            "alerts_validate",
            alerts_cmd,
            active_runner,
            suggestion="修复告警规则结构；如需语法检查请安装 promtool 并使用 --require-promtool",
        )
    )

    # 7) 生产模板
    results.append(
        _run_step(
            "production_templates",
            [python, str(SCRIPTS_DIR / "check_production_templates.py")],
            active_runner,
            suggestion="修复生产引擎/RBAC 模板（secret 引用、schema、路径约束）",
        )
    )

    # 8) 安全默认值
    default_problems = _security_default_problems()
    if default_problems:
        results.append(
            StepResult(
                "security_defaults",
                False,
                "；".join(default_problems),
                "恢复最小权限默认值：allow_engine_control=false 与 systemd StartLimit 限制",
            )
        )
    else:
        results.append(
            StepResult(
                "security_defaults", True, "生产/K8s 默认最小权限与 systemd 限制通过"
            )
        )

    # 9) 准入材料（不产出 GO 结论）
    results.append(
        _run_step(
            "go_readiness_material",
            [
                python,
                str(DRILL_DIR / "go_readiness.py"),
                "--json",
                "--evidence-dir",
                str(evidence_path),
            ],
            active_runner,
            suggestion="按 go_readiness 输出的 blockers 补齐材料；ready=true 仅代表材料齐备",
        )
    )
    return results


def report_is_ok(results: list[StepResult]) -> bool:
    return all(item.ok for item in results)


def render_text(results: list[StepResult]) -> str:
    lines: list[str] = []
    for item in results:
        label = "PASS" if item.ok else "FAIL"
        lines.append(f"[{label}] {item.name}: {item.detail}")
        if item.suggestion:
            lines.append(f"       修复建议: {item.suggestion}")
    failed = [item.name for item in results if not item.ok]
    if failed:
        lines.append(f"\n发布检查未通过：{', '.join(failed)}")
    else:
        lines.append(
            "\n发布检查通过（仅代表本地材料与制品校验通过，不代表 GO 决策或外部证据完成）"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task_engine release_check",
        description="发布前统一检查（依赖锁/SBOM/制品/签名/证据/告警/模板/准入材料）",
    )
    parser.add_argument(
        "--workspace-root",
        default=str(WORKSPACE_ROOT),
        help=f"工作区根目录（默认 {WORKSPACE_ROOT}）",
    )
    parser.add_argument("--artifact", default=None, help="制品清单 artifact.json 路径")
    parser.add_argument("--sbom", default=None, help="SBOM 文件路径")
    parser.add_argument("--signature", default=None, help="制品 detached 签名路径")
    parser.add_argument("--public-key", default=None, help="验签公钥路径")
    parser.add_argument("--evidence-dir", default=None, help="演练证据目录")
    parser.add_argument(
        "--skip-installed",
        action="store_true",
        help="只校验依赖锁格式/约束，不校验环境安装版本",
    )
    parser.add_argument(
        "--skip-signature",
        action="store_true",
        help="显式跳过签名验签（仅限本地预检；正式发布不得跳过）",
    )
    parser.add_argument(
        "--require-promtool",
        action="store_true",
        help="告警规则校验同时要求 promtool",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    results = run_release_checks(
        workspace_root=args.workspace_root,
        artifact=args.artifact,
        sbom=args.sbom,
        signature=args.signature,
        public_key=args.public_key,
        evidence_dir=args.evidence_dir,
        skip_installed=args.skip_installed,
        skip_signature=args.skip_signature,
        require_promtool=args.require_promtool,
    )
    if args.json:
        payload = {
            "ok": report_is_ok(results),
            "steps": [item.to_dict() for item in results],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(results))
    return 0 if report_is_ok(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
