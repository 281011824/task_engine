#!/usr/bin/env python3
"""本地容量/演练证据汇总报告（M-04，只读且确定性）。

读取工作区根 ``task_io_logs/`` 下已有证据 JSON 并汇总为可复核摘要：

- ``release/jobqueue_soak_smoke.json``（soak：必须区分 smoke 与真实 4h）
- ``release/redis_catchup_smoke.json``（Redis backlog 追峰）
- ``release/job_retention_capacity_smoke.json``（终态 job 保留容量评估）
- ``drill/http_peak_slo.json``（HTTP 峰值/恢复演练）
- ``drill/capacity.json``（容量基准）

规则（fail-loud / 不伪造）：

- 缺文件、畸形 JSON、字段缺失或类型不符一律记录 errors 并返回非零；
- ``full_4h_soak_executed=false`` 只能标注为 ``smoke``，不能冒充 4h 容量基线，
  作为缺口写入 errors 并返回非零；
- 不读取系统时钟；输出键与条目顺序稳定（``sort_keys=True`` + 显式排序），
  重复执行字节级一致；
- 本脚本不产出真实集群验证结论，真实环境证据归 M12（``BLOCKED-EXTERNAL``）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = ENGINE_ROOT.parent
DEFAULT_INPUT_DIR = WORKSPACE_ROOT / "task_io_logs"
SCHEMA = "task_engine.capacity_report.v1"

SOURCES: tuple[tuple[str, str], ...] = (
    ("release/jobqueue_soak_smoke.json", "soak"),
    ("release/redis_catchup_smoke.json", "redis_catchup"),
    ("release/job_retention_capacity_smoke.json", "retention"),
    ("drill/http_peak_slo.json", "http_peak_slo"),
    ("drill/capacity.json", "capacity_baseline"),
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _require_bool(payload: dict[str, Any], key: str, label: str) -> bool | None:
    value = payload.get(key)
    if not isinstance(value, bool):
        raise ValueError(
            f"{label} 字段 {key} 必须是 bool（当前：{type(value).__name__}）"
        )
    return value


def _require_number(payload: dict[str, Any], key: str, label: str) -> float:
    value = payload.get(key)
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(
            f"{label} 字段 {key} 必须是数字（当前：{type(value).__name__}）"
        )
    return float(value)


def _require_int(payload: dict[str, Any], key: str, label: str) -> int | None:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            f"{label} 字段 {key} 必须是整数（当前：{type(value).__name__}）"
        )
    return value


def _require_str(payload: dict[str, Any], key: str, label: str) -> str | None:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} 字段 {key} 必须是非空字符串")
    return value


def _normalize_soak(
    payload: dict[str, Any], relpath: str, errors: list[str]
) -> dict[str, Any]:
    label = relpath
    profile = _require_str(payload, "profile", label)
    full_4h = _require_bool(payload, "full_4h_soak_executed", label)
    all_passed = _require_bool(payload, "all_passed", label)
    duration = _require_number(payload, "executed_duration_seconds", label)
    growth_ok = payload.get("growth_ok")
    if growth_ok is not None and not isinstance(growth_ok, bool):
        raise ValueError(f"{label} 字段 growth_ok 必须是 bool")
    assert profile is not None and full_4h is not None
    assert all_passed is not None and duration is not None
    if not full_4h:
        errors.append(
            f"{relpath}: full_4h_soak_executed=false（profile={profile}）"
            " 只能标注为 smoke，不能作为真实 4h 容量基线"
        )
    if full_4h and profile.lower() in {"smoke", "short"}:
        errors.append(
            f"{relpath}: profile={profile} 与 full_4h_soak_executed=true 矛盾"
        )
    return {
        "kind": "soak",
        "file": relpath,
        "profile": profile,
        "is_full_4h": full_4h,
        "label": "4h" if full_4h else "smoke（非 4h）",
        "duration_seconds": duration,
        "all_passed": all_passed,
        "growth_ok": growth_ok if isinstance(growth_ok, bool) else None,
        "local_only": payload.get("local_only")
        if isinstance(payload.get("local_only"), bool)
        else None,
    }


def _normalize_redis_catchup(
    payload: dict[str, Any], relpath: str, errors: list[str]
) -> dict[str, Any]:
    assert relpath
    all_passed = _require_bool(payload, "all_passed", relpath)
    pending_after = _require_int(payload, "pending_after", relpath)
    lag_after = _require_int(payload, "lag_after", relpath)
    assert (
        all_passed is not None and pending_after is not None and lag_after is not None
    )
    if pending_after < 0 or lag_after < 0:
        raise ValueError(f"{relpath}: pending_after/lag_after 不能为负")
    restart_simulated = payload.get("redis_restart_simulated")
    if restart_simulated is True:
        errors.append(
            f"{relpath}: 本地模拟值 redis_restart_simulated=true 不得当作真实重启"
        )
    return {
        "kind": "redis_catchup",
        "file": relpath,
        "all_passed": all_passed,
        "pending_after": pending_after,
        "lag_after": lag_after,
        "local_only": payload.get("local_only")
        if isinstance(payload.get("local_only"), bool)
        else None,
    }


def _normalize_retention(
    payload: dict[str, Any], relpath: str, errors: list[str]
) -> dict[str, Any]:
    assert relpath
    local_only = _require_bool(payload, "local_only", relpath)
    dry_run = _require_bool(payload, "dry_run", relpath)
    applied = payload.get("applied")
    if applied is not None and not isinstance(applied, bool):
        raise ValueError(f"{relpath} 字段 applied 必须是 bool")
    assert local_only is not None and dry_run is not None
    if not local_only and payload.get("real_cluster_validation") is True:
        errors.append(f"{relpath}: 禁止用本地/干跑数据声称真实集群验证")
    return {
        "kind": "retention",
        "file": relpath,
        "local_only": local_only,
        "dry_run": dry_run,
        "applied": applied if isinstance(applied, bool) else None,
    }


def _normalize_http_peak(
    payload: dict[str, Any], relpath: str, errors: list[str]
) -> dict[str, Any]:
    assert relpath
    all_passed = _require_bool(payload, "all_passed", relpath)
    evidence_level = _require_str(payload, "evidence_level", relpath)
    checks = payload.get("checks")
    if not isinstance(checks, list):
        raise ValueError(f"{relpath} 字段 checks 必须是列表")
    failed = sorted(
        str(check.get("name", "<unknown>"))
        for check in checks
        if isinstance(check, dict) and check.get("passed") is False
    )
    assert all_passed is not None and evidence_level is not None
    if all_passed and failed:
        errors.append(f"{relpath}: all_passed=true 但 checks 存在失败项：{failed}")
    return {
        "kind": "http_peak_slo",
        "file": relpath,
        "evidence_level": evidence_level,
        "all_passed": all_passed,
        "check_count": len(checks),
        "failed_checks": failed,
    }


def _normalize_capacity_baseline(
    payload: dict[str, Any], relpath: str, errors: list[str]
) -> dict[str, Any]:
    assert relpath
    scenarios = payload.get("scenarios")
    if not isinstance(scenarios, dict) or not scenarios:
        raise ValueError(f"{relpath} 字段 scenarios 必须是非空对象")
    names = sorted(str(name) for name in scenarios)
    throughput: dict[str, float] = {}
    for name in names:
        entry = scenarios[name]
        if not isinstance(entry, dict):
            errors.append(f"{relpath}: scenarios.{name} 必须是对象")
            continue
        value = entry.get("throughput_msg_per_s")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            throughput[name] = float(value)
    return {
        "kind": "capacity_baseline",
        "file": relpath,
        "scenario_count": len(names),
        "scenarios": names,
        "throughput_msg_per_s": dict(sorted(throughput.items())),
    }


_NORMALIZERS = {
    "soak": _normalize_soak,
    "redis_catchup": _normalize_redis_catchup,
    "retention": _normalize_retention,
    "http_peak_slo": _normalize_http_peak,
    "capacity_baseline": _normalize_capacity_baseline,
}


def build_report(input_dir: Path) -> dict[str, Any]:
    """读取 input_dir 下固定证据集合并构造确定性报告（不读系统时钟）。"""
    errors: list[str] = []
    sources: list[dict[str, Any]] = []
    for relpath, kind in SOURCES:
        path = input_dir / relpath
        if not path.is_file():
            errors.append(f"缺少证据文件：{relpath}")
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{relpath}: 读取/解析失败：{exc}")
            continue
        if not isinstance(raw, dict):
            errors.append(f"{relpath}: 顶层必须是 JSON 对象")
            continue
        try:
            normalized = _NORMALIZERS[kind](raw, relpath, errors)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        sources.append(normalized)

    gaps: list[str] = []
    soak = next((item for item in sources if item["kind"] == "soak"), None)
    if soak is not None and not soak["is_full_4h"]:
        gaps.append("soak:not_full_4h")
    for item in sources:
        if item.get("local_only") is True:
            gaps.append(f"{item['kind']}:local_only")
    if not any(item["kind"] == "capacity_baseline" for item in sources):
        gaps.append("capacity_baseline:missing")
    return {
        "schema": SCHEMA,
        "ok": not errors,
        "sources": sources,
        "gaps": sorted(set(gaps)),
        "errors": sorted(errors),
        "real_cluster_validation": "not_performed",
    }


def render_markdown(report: dict[str, Any]) -> str:
    """把报告渲染为确定性 Markdown 摘要。"""
    lines = [
        "# 容量与演练证据汇总（本地只读）",
        "",
        f"- schema: `{report['schema']}`",
        f"- ok: `{str(report['ok']).lower()}`",
        "- real_cluster_validation: `not_performed`（真实环境证据归 M12）",
        "",
        "| 类型 | 证据文件 | 结果 | 关键信息 |",
        "|---|---|---|---|",
    ]
    for item in report["sources"]:
        kind = item["kind"]
        if kind == "soak":
            detail = (
                f"profile={item['profile']}, label={item['label']}, "
                f"duration={item['duration_seconds']}s, all_passed={item['all_passed']}"
            )
            verdict = "PASS" if item["all_passed"] else "FAIL"
        elif kind == "redis_catchup":
            detail = (
                f"pending_after={item['pending_after']}, lag_after={item['lag_after']}, "
                f"all_passed={item['all_passed']}"
            )
            verdict = "PASS" if item["all_passed"] else "FAIL"
        elif kind == "http_peak_slo":
            detail = (
                f"checks={item['check_count']}, failed={len(item['failed_checks'])}, "
                f"evidence={item['evidence_level']}"
            )
            verdict = "PASS" if item["all_passed"] else "FAIL"
        elif kind == "capacity_baseline":
            detail = f"scenarios={item['scenario_count']}"
            verdict = "INFO"
        else:
            detail = f"local_only={item['local_only']}, dry_run={item['dry_run']}"
            verdict = "INFO"
        lines.append(f"| {kind} | `{item['file']}` | {verdict} | {detail} |")
    lines.extend(["", "## 缺口", ""])
    if report["gaps"]:
        lines.extend(f"- `{gap}`" for gap in report["gaps"])
    else:
        lines.append("- 无")
    lines.extend(["", "## 错误", ""])
    if report["errors"]:
        lines.extend(f"- {error}" for error in report["errors"])
    else:
        lines.append("- 无")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--input-dir",
        type=Path,
        default=DEFAULT_INPUT_DIR,
        help="证据根目录（默认工作区 task_io_logs/）",
    )
    parser.add_argument("--output", type=Path, help="输出确定性 JSON 路径")
    parser.add_argument("--markdown", type=Path, help="可选输出 Markdown 摘要路径")
    args = parser.parse_args(argv)

    report = build_report(args.input_dir)
    rendered = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    if args.markdown is not None:
        args.markdown.parent.mkdir(parents=True, exist_ok=True)
        args.markdown.write_text(render_markdown(report), encoding="utf-8")
    if not report["ok"]:
        for error in report["errors"]:
            print(f"容量报告校验失败：{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
