"""P1-6：GO 准入门禁（把业务签字变成可执行检查）。

这些用例断言的是“门禁会拦住未齐备的材料”，而不是“系统已经 GO”：
- P0 状态含 CLOSED-PENDING-REVIEW / PARTIAL / OPEN 时必须阻断；
- §6.0.1 复核表仍为“（待填）”时必须阻断；
- 签字文件缺字段时必须阻断；
- 只有全部齐备才 ready=True，且脚本自身不产出 GO 结论。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent / "scripts" / "drill" / "go_readiness.py"
)


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("go_readiness", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


go = _load_module()


def _doc(p0_rows: str, review_row: str = "| （待填） | | | | |") -> str:
    return f"""# 台账

### 5.1 P0：金融生产阻断

| ID | 问题 | 状态 | 关闭要求 |
|---|---|---|---|
{p0_rows}

### 5.2 P1：高优先级工程与运维风险

| ID | 问题 | 状态 | 关闭要求 |
|---|---|---|---|
| L-P1-01 | 示例 | OPEN | x |

### 6.0.1 状态机与复核记录（BATCH-6 新增）

| 问题 ID | 复核人 | 复核日期 | 证据 | 结论 |
|---|---|---|---|---|
{review_row}

### BATCH-0：基线冻结与业务确认
"""


CLOSED_ROW = "| F-P0-01 | 示例 | **CLOSED / BATCH-1** | x |"
PENDING_ROW = "| S-P0-01 | 示例 | **CLOSED-PENDING-REVIEW / BATCH-5** | x |"
PARTIAL_ROW = "| M-P0-03 | 示例 | **PARTIAL / BATCH-2C** | x |"
OPEN_ROW = "| D-P0-01 | 示例 | OPEN | x |"

FILLED_APPROVAL = {
    "decision": "GO",
    "approver": "风控-张三",
    "approved_at": "2026-12-28",
    "scope": "task_engine 单机金融生产",
    "evidence_commit": "882e9ab",
    "thresholds": {
        "throughput_msg_per_s": 250,
        "dispatch_p99_ms": 1.0,
        "ledger_write_p50_ms": 10,
        "rto_s": 60,
        "rpo_s": 5,
    },
    "owners": {"change": "李四", "rollback": "王五", "oncall": "赵六"},
}


def test_parse_p0_statuses() -> None:
    statuses = go.parse_p0_statuses(_doc("\n".join([CLOSED_ROW, PENDING_ROW])))
    assert statuses["F-P0-01"].startswith("CLOSED")
    assert statuses["S-P0-01"].startswith("CLOSED-PENDING-REVIEW")


def test_pending_review_blocks_go() -> None:
    problems = go.blocking_p0(go.parse_p0_statuses(_doc(PENDING_ROW)))
    assert problems and "S-P0-01" in problems[0]


@pytest.mark.parametrize("row", [PARTIAL_ROW, OPEN_ROW])
def test_partial_and_open_block_go(row: str) -> None:
    problems = go.blocking_p0(go.parse_p0_statuses(_doc(row)))
    assert problems, f"{row} 必须阻断"


def test_all_closed_gives_no_p0_blocker() -> None:
    assert go.blocking_p0(go.parse_p0_statuses(_doc(CLOSED_ROW))) == []


def test_review_table_placeholder_blocks() -> None:
    assert go.review_table_filled(_doc(CLOSED_ROW)) is False
    filled = "| S-P0-01 | 张三 | 2026-12-28 | manifest#abc123 | 通过 |"
    assert go.review_table_filled(_doc(CLOSED_ROW, filled)) is True


def test_blank_approval_reports_missing_fields() -> None:
    blank = {"decision": None, "thresholds": {}, "owners": {}}
    missing = go.validate_approval(blank)
    assert "decision" in missing
    assert "thresholds.rto_s" in missing
    assert "owners.change" in missing

    actual = json.loads(
        (
            Path(__file__).resolve().parent.parent / "docs" / "go-approval.json"
        ).read_text(encoding="utf-8")
    )
    assert go.validate_approval(actual) == []


def test_non_go_decision_is_rejected() -> None:
    data = dict(FILLED_APPROVAL, decision="NO-GO")
    assert any("decision" in item for item in go.validate_approval(data))


def test_filled_approval_passes() -> None:
    assert go.validate_approval(FILLED_APPROVAL) == []


def test_evaluate_blocks_until_everything_ready(tmp_path: Path) -> None:
    """端到端：只要有一项没齐备就 ready=False，且不自行给出 GO。"""
    evidence = tmp_path / "drill"
    evidence.mkdir()
    (evidence / "sample.json").write_text('{"ok": true}', encoding="utf-8")

    result = go.evaluate(_doc(PENDING_ROW), {"decision": None}, evidence)
    assert result["ready"] is False
    blocked = " ".join(result["blockers"])
    assert "S-P0-01" in blocked
    assert "复核记录" in blocked
    assert "业务签字" in blocked

    # 证据清单未生成时也必须阻断
    result_no_manifest = go.evaluate(_doc(CLOSED_ROW), FILLED_APPROVAL, evidence)
    assert result_no_manifest["manifest_ok"] is False
    assert result_no_manifest["ready"] is False
