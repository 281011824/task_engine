"""告警规则结构校验；有 promtool 时叠加执行官方 rules 语法检查。"""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

REQUIRED_FIELDS = ("expr:", "for:", "severity:", "summary:", "runbook:")
EXPECTED_ALERTS = frozenset(
    {
        "TaskEngineDown",
        "TaskEngineNotReady",
        "TaskServiceDead",
        "TaskQueueBacklog",
        "TaskDeadLetterGrowing",
        "TaskExternalLost",
        "TaskWorkerRestarting",
        "TaskOrderStreamUnavailable",
        "TaskOrderStreamCritical",
        "TaskOrderStreamWarning",
        "TaskControlApiShedding",
        "TaskControlAuthThrottled",
    }
)


def validate_alerts_text(text: str) -> list[str]:
    """返回结构错误列表；空列表表示通过。"""
    errors: list[str] = []
    if "\t" in text:
        errors.append("YAML contains tab characters (invalid indentation)")
    blocks = re.split(r"\n\s*- alert: ", text)[1:]
    if len(blocks) != len(EXPECTED_ALERTS):
        errors.append(
            f"expected {len(EXPECTED_ALERTS)} alert rules, found {len(blocks)}"
        )
    names: list[str] = []
    for block in blocks:
        name = block.splitlines()[0].strip()
        names.append(name)
        for field in REQUIRED_FIELDS:
            if field not in block:
                errors.append(f"rule {name!r} missing field {field}")
        expr_lines = [
            line.strip()
            for line in block.splitlines()
            if line.strip().startswith("expr:")
        ]
        if not expr_lines:
            errors.append(f"rule {name!r} missing single-line expr")
            continue
        expr = expr_lines[0]
        if "up{" not in expr and not re.search(r"\btask_[a-z0-9_]+", expr):
            errors.append(f"rule {name!r} expr references no known metric")
    if len(set(names)) != len(names):
        errors.append("duplicate alert names found")
    missing = EXPECTED_ALERTS - set(names)
    extra = set(names) - EXPECTED_ALERTS
    if missing:
        errors.append(f"missing expected alerts: {sorted(missing)}")
    if extra:
        errors.append(f"unexpected alerts: {sorted(extra)}")
    return errors


def run_promtool(path: Path, promtool: str) -> int:
    try:
        completed = subprocess.run(
            [promtool, "check", "rules", str(path)],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        print(f"promtool invoke failed: {exc}", file=sys.stderr)
        return 2
    if completed.stdout:
        print(completed.stdout.rstrip())
    if completed.stderr:
        print(completed.stderr.rstrip(), file=sys.stderr)
    return completed.returncode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "path", type=Path, nargs="?", default=Path("scripts/deploy/alerts.yml.example")
    )
    parser.add_argument("--promtool", default="promtool")
    parser.add_argument("--require-promtool", action="store_true")
    args = parser.parse_args(argv)
    try:
        text = args.path.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"cannot read alert file: {exc}", file=sys.stderr)
        return 2
    errors = validate_alerts_text(text)
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(f"structural validation passed: {len(EXPECTED_ALERTS)} alert rules")
    promtool = shutil.which(args.promtool)
    if promtool is None:
        message = (
            f"promtool not found ({args.promtool!r}); "
            "official YAML/rule syntax check NOT executed"
        )
        if args.require_promtool:
            print(f"ERROR: {message}", file=sys.stderr)
            return 2
        print(f"WARNING: {message}", file=sys.stderr)
        return 0
    return run_promtool(args.path, promtool)


if __name__ == "__main__":
    raise SystemExit(main())
