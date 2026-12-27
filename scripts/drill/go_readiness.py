#!/usr/bin/env python3
"""GO 准入门禁（P1-6）：把“业务签字”变成可执行检查，而不是口头约定。

检查项（全部满足才返回 0）：

1. §5.1 的 P0 条目状态全部为 `CLOSED`（`CLOSED-PENDING-REVIEW` / `PARTIAL` / `OPEN` 都算阻断）；
2. §6.0.1 复核记录表已填写（不含“（待填）”占位）；
3. 证据目录 `manifest --verify` 通过；
4. `docs/go-approval.json` 已由业务/风控签字：决策、签字人、日期、范围、
   阈值（吞吐 / 延迟 / 台账写延迟 / RTO / RPO）、变更与回滚责任人全部非空。

设计原则：**宁可拦住，也不替业务签字**。脚本只回答“材料是否齐备”，
不产出 GO 结论；`decision` 字段必须由人填写。

用法：
    python scripts/drill/go_readiness.py            # 检查并列出阻断项
    python scripts/drill/go_readiness.py --json     # 机器可读输出
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent.parent
DOC_PATH = ENGINE_ROOT / "docs" / "financial-production-guidance.md"
APPROVAL_PATH = ENGINE_ROOT / "docs" / "go-approval.json"
DEFAULT_EVIDENCE_DIR = ENGINE_ROOT.parent / "task_io_logs" / "drill"

P0_ROW = re.compile(r"^\|\s*`?([A-Z]+-P0-\d+)`?\s*\|")
APPROVAL_REQUIRED = (
    ("decision",),
    ("approver",),
    ("approved_at",),
    ("scope",),
    ("evidence_commit",),
    ("thresholds", "throughput_msg_per_s"),
    ("thresholds", "dispatch_p99_ms"),
    ("thresholds", "ledger_write_p50_ms"),
    ("thresholds", "rto_s"),
    ("thresholds", "rpo_s"),
    ("owners", "change"),
    ("owners", "rollback"),
    ("owners", "oncall"),
)


def _section(text: str, start: str, end: str) -> str:
    begin = text.find(start)
    if begin < 0:
        return ""
    finish = text.find(end, begin + len(start))
    return text[begin : finish if finish >= 0 else len(text)]


def parse_p0_statuses(text: str) -> dict[str, str]:
    """解析 §5.1 P0 表格的 ID → 状态（去掉 markdown 加粗）。"""
    block = _section(text, "### 5.1", "### 5.2")
    statuses: dict[str, str] = {}
    for line in block.splitlines():
        match = P0_ROW.match(line.strip())
        if not match:
            continue
        cells = [cell.strip().strip("*") for cell in line.strip().strip("|").split("|")]
        if len(cells) < 3:
            continue
        statuses[match.group(1)] = cells[2].replace("*", "").strip()
    return statuses


def blocking_p0(statuses: dict[str, str]) -> list[str]:
    """返回仍未 CLOSED 的 P0 条目。"""
    problems: list[str] = []
    if not statuses:
        problems.append("未能解析 §5.1 的 P0 状态表")
        return problems
    for item, status in sorted(statuses.items()):
        head = status.split("/")[0].strip().upper()
        if head != "CLOSED":
            problems.append(f"{item} 状态为 {status!r}，不是 CLOSED")
    return problems


def review_table_filled(text: str) -> bool:
    """§6.0.1 复核记录表已填写（无“（待填）”占位）。"""
    block = _section(text, "### 6.0.1", "### BATCH-0")
    return bool(block) and "（待填）" not in block


def validate_approval(data: dict[str, Any]) -> list[str]:
    """签字文件必填项校验；返回缺失字段路径。"""
    missing: list[str] = []
    for path in APPROVAL_REQUIRED:
        node: Any = data
        for key in path:
            if not isinstance(node, dict) or key not in node:
                node = None
                break
            node = node[key]
        if node is None or (isinstance(node, str) and not node.strip()):
            missing.append(".".join(path))
    decision = str(data.get("decision") or "").strip().upper()
    if decision and decision != "GO":
        missing.append(f"decision={decision!r}（当前只接受 GO；NO-GO 无需走本门禁）")
    return missing


def verify_manifest(evidence_dir: Path) -> tuple[bool, str]:
    script = ENGINE_ROOT / "scripts" / "drill" / "evidence_manifest.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--dir", str(evidence_dir), "--verify"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    detail = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, detail


def evaluate(
    doc_text: str, approval: dict[str, Any], evidence_dir: Path
) -> dict[str, Any]:
    """汇总所有检查；返回结构化结果（不产出 GO 结论）。"""
    statuses = parse_p0_statuses(doc_text)
    p0_problems = blocking_p0(statuses)
    review_ok = review_table_filled(doc_text)
    manifest_ok, manifest_detail = verify_manifest(evidence_dir)
    missing = validate_approval(approval)

    blockers: list[str] = []
    blockers.extend(p0_problems)
    if not review_ok:
        blockers.append(
            "§6.0.1 复核记录仍为“（待填）”，CLOSED-PENDING-REVIEW 不能转 CLOSED"
        )
    if not manifest_ok:
        detail = (
            manifest_detail.replace("清单校验失败：", "").strip() or manifest_detail
        )
        blockers.append(f"证据清单校验失败：{detail}")
    if missing:
        blockers.append("业务签字缺失字段：" + ", ".join(missing))

    return {
        "ready": not blockers,
        "p0_total": len(statuses),
        "p0_statuses": statuses,
        "review_table_filled": review_ok,
        "manifest_ok": manifest_ok,
        "manifest_detail": manifest_detail,
        "approval_missing": missing,
        "blockers": blockers,
        "note": "本脚本只校验材料齐备；GO/NO-GO 结论必须由签字人填写 decision 字段",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="GO 准入门禁")
    parser.add_argument("--doc", default=str(DOC_PATH))
    parser.add_argument("--approval", default=str(APPROVAL_PATH))
    parser.add_argument("--evidence-dir", default=str(DEFAULT_EVIDENCE_DIR))
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    args = parser.parse_args()

    doc_path = Path(args.doc)
    if not doc_path.exists():
        print(f"台账不存在: {doc_path}", file=sys.stderr)
        return 2
    approval_path = Path(args.approval)
    if not approval_path.exists():
        print(f"签字文件不存在: {approval_path}", file=sys.stderr)
        return 2

    try:
        approval = json.loads(approval_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        print(f"签字文件不是合法 JSON: {exc}", file=sys.stderr)
        return 2

    result = evaluate(
        doc_path.read_text(encoding="utf-8"), approval, Path(args.evidence_dir)
    )

    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"P0 条目: {result['p0_total']} 个")
        print(f"复核表已填: {result['review_table_filled']}")
        print(f"证据清单: {'通过' if result['manifest_ok'] else '失败'}")
        if result["blockers"]:
            print("\n阻断项：")
            for item in result["blockers"]:
                print(f"  - {item}")
        else:
            print("\n材料齐备；GO/NO-GO 结论仍需签字人在 go-approval.json 中填写。")
    return 0 if result["ready"] else 1


if __name__ == "__main__":
    sys.exit(main())
