"""本地与 CI 共用的强制质量门禁。

静态检查与全量测试全部执行并汇总退出码。金融路径不允许用 pytest SKIP
代替验证；唯一豁免是仓库外的 video_samples 示例引用测试。
"""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
_EXTERNAL_EXAMPLE_TEST = "tests.test_video_reference"

# 缺失可选依赖的 skip 归类：键为类别，值为用于识别理由的关键词。
_OPTIONAL_DEPENDENCY_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("optional_dependency:pynng", ("pynng",)),
    ("optional_dependency:redis-py", ("redis-py", "redis 客户端未安装")),
    (
        "optional_dependency:video_samples",
        ("video_samples", "No module named 'video_samples'"),
    ),
)
_ENV_CONFIGURATION_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("missing_env:TASK_ENGINE_TEST_REDIS_URL", ("TASK_ENGINE_TEST_REDIS_URL",)),
    (
        "environment:redis_unavailable",
        ("Redis 不可用", "redis not available", "本地 Redis 不可用"),
    ),
)
_PLATFORM_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("platform:non_unix", ("AF_UNIX", "仅 Unix 支持", "Windows")),
)


def classify_skip_reason(reason: str) -> str:
    """把 skip 理由归一为稳定类别，便于区分可选依赖缺失与配置/平台问题。"""
    text = reason.strip()
    for category, markers in _OPTIONAL_DEPENDENCY_MARKERS:
        if any(marker.lower() in text.lower() for marker in markers):
            return category
    for category, markers in _ENV_CONFIGURATION_MARKERS:
        if any(marker.lower() in text.lower() for marker in markers):
            return category
    for category, markers in _PLATFORM_MARKERS:
        if any(marker.lower() in text.lower() for marker in markers):
            return category
    return "other"


def _run(command: list[str]) -> int:
    print(f"\n+ {shlex.join(command)}", flush=True)
    completed = subprocess.run(command, cwd=ROOT, check=False)
    return completed.returncode


def _is_optional_dependency_skip(classname: str, reason: str) -> bool:
    if classname == _EXTERNAL_EXAMPLE_TEST:
        return True
    return classify_skip_reason(reason).startswith("optional_dependency:")


def unexpected_skips(
    report_path: Path, *, allow_optional_dependencies: bool = False
) -> list[str]:
    """返回不应出现的被跳过测试及原因。

    生产门禁默认零 skip（仅仓库外 video_samples 示例豁免）；本地 reduced 开发模式
    可显式 ``allow_optional_dependencies=True`` 放行“可选依赖未安装”类 skip，
    但缺测试 Redis 配置、Redis 不可用、平台差异与其他未知 skip 仍视为失败。
    """
    root = ET.parse(report_path).getroot()
    skipped: list[str] = []
    for case in root.iter("testcase"):
        marker = case.find("skipped")
        if marker is None:
            continue
        classname = case.attrib.get("classname", "<unknown>")
        if classname == _EXTERNAL_EXAMPLE_TEST:
            continue
        name = case.attrib.get("name", "<unknown>")
        reason = marker.attrib.get("message", "未提供原因")
        if allow_optional_dependencies and _is_optional_dependency_skip(
            classname, reason
        ):
            continue
        skipped.append(f"{classname}.{name}: {reason}")
    return skipped


def missing_dependency_summary(report_path: Path) -> dict[str, int]:
    """按类别汇总 skip 数量（确定性排序），用于在门禁日志中显式列出缺口。"""
    root = ET.parse(report_path).getroot()
    counts: Counter[str] = Counter()
    for case in root.iter("testcase"):
        marker = case.find("skipped")
        if marker is None:
            continue
        reason = marker.attrib.get("message", "未提供原因")
        counts[classify_skip_reason(reason)] += 1
    return dict(sorted(counts.items()))


def junit_summary(report_path: Path) -> dict[str, Any]:
    """统计测试口径与 skip 原因分布，防止环境缺失被误读为回归/通过。"""
    root = ET.parse(report_path).getroot()
    cases = list(root.iter("testcase"))
    passed = failed = errors = skipped = 0
    skip_reasons: Counter[str] = Counter()
    for case in cases:
        if case.find("failure") is not None:
            failed += 1
        elif case.find("error") is not None:
            errors += 1
        elif case.find("skipped") is not None:
            skipped += 1
            marker = case.find("skipped")
            reason = (
                marker.attrib.get("message", "未提供原因")
                if marker is not None
                else "未提供原因"
            )
            skip_reasons[reason] += 1
        else:
            passed += 1
    return {
        "total": len(cases),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "skip_reasons": dict(sorted(skip_reasons.items())),
        "environment": {
            "redis": bool(os.environ.get("TASK_ENGINE_TEST_REDIS_URL")),
            "audit_redis": bool(os.environ.get("AUDIT_REDIS_URL")),
        },
    }


def _run_pytest(*, allow_optional_dependencies: bool = False) -> int:
    with tempfile.TemporaryDirectory(prefix="task_engine_quality_") as directory:
        report = Path(directory) / "junit.xml"
        code = _run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "tests",
                f"--junitxml={report}",
            ]
        )
        if code != 0:
            return code
        if not report.exists():
            print("质量门禁错误：pytest 成功但未生成 JUnit 报告", file=sys.stderr)
            return 2
        try:
            skipped = unexpected_skips(
                report, allow_optional_dependencies=allow_optional_dependencies
            )
            dependency_gaps = missing_dependency_summary(report)
        except (ET.ParseError, OSError) as exc:
            print(f"质量门禁错误：无法解析 JUnit 报告：{exc}", file=sys.stderr)
            return 2
        summary = junit_summary(report)
        print(
            "测试口径："
            f"total={summary['total']} passed={summary['passed']} "
            f"failed={summary['failed']} errors={summary['errors']} "
            f"skipped={summary['skipped']} "
            f"environment={summary['environment']}"
        )
        if summary["skip_reasons"]:
            print(f"skip 原因分布：{summary['skip_reasons']}")
        if dependency_gaps:
            print(f"缺失依赖/前置清单（按类别）：{dependency_gaps}")
        if allow_optional_dependencies:
            print(
                "提示：已启用 --allow-optional-skips（本地 reduced 开发模式）；"
                "缺测试 Redis 配置/平台/未知 skip 仍为失败，生产门禁不得使用该选项。"
            )
        if skipped:
            print("质量门禁失败：金融/核心测试不得以 SKIP 代替验证：", file=sys.stderr)
            for item in skipped:
                print(f"  {item}", file=sys.stderr)
            return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-optional-skips",
        action="store_true",
        help="仅本地 reduced 开发模式：允许缺失可选依赖（redis-py/pynng/video_samples）的 skip；不得用于生产门禁",
    )
    args = parser.parse_args(argv)
    if not os.environ.get("TASK_ENGINE_TEST_REDIS_URL"):
        print(
            "质量门禁错误：缺少 TASK_ENGINE_TEST_REDIS_URL，禁止以 skip 代替真实 Redis 验证",
            file=sys.stderr,
        )
        return 2

    python = sys.executable
    checks = [
        ("ruff lint", [python, "-m", "ruff", "check", "."]),
        ("ruff format", [python, "-m", "ruff", "format", "--check", "."]),
        ("core type gate", [python, "scripts/type_gate.py"]),
        ("production type gate", [python, "scripts/type_gate.py", "--production"]),
        ("audit mypy", [python, "-m", "mypy"]),
    ]
    failures: list[tuple[str, int]] = []
    for name, command in checks:
        code = _run(command)
        if code != 0:
            failures.append((name, code))

    code = _run_pytest(allow_optional_dependencies=args.allow_optional_skips)
    if code != 0:
        failures.append(("full pytest", code))

    if failures:
        for name, code in failures:
            print(f"质量门禁失败：{name} (exit={code})", file=sys.stderr)
        return 2 if any(code == 2 for _, code in failures) else 1
    print("\n质量门禁通过：Lint、格式、类型与全量测试（无金融 skip）均为绿色。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
