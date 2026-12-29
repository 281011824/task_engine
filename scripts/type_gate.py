"""mypy 增量门禁：只卡"新增"类型错误，不要求历史错误清零。

背景：`[tool.mypy] files` 只包含 tests/audit，18k 行生产代码长期零类型检查。
一次性开闸会因为历史错误太多而被迫放弃，所以这里改成"基线 + 只许减少"：
每个文件的错误数记录在 `type_baseline.json`，数量不增加即通过。

用法：
  python scripts/type_gate.py            # 对比基线，出现新增错误则非零退出
  python scripts/type_gate.py --update   # 重写基线（修掉错误后顺手收紧）
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = "core"
PRODUCTION_TARGET = "task_engine"
PRODUCTION_EXCLUDES = (
    "task_engine/tests",
    "task_engine/scaffold/templates",
    "task_engine/messages/protocol_pb2.py",
)
BASELINE = Path(__file__).resolve().parent / "type_baseline.json"
_ERROR_LINE = re.compile(r"^(\S+\.py):\d+: error: ")


def _mypy_command(target: str) -> list[str]:
    command = [sys.executable, "-m", "mypy", target]
    if target == PRODUCTION_TARGET:
        for exclude in PRODUCTION_EXCLUDES:
            command.extend(["--exclude", exclude])
        command.extend(
            [
                "--ignore-missing-imports",
                "--follow-imports=silent",
                "--python-version",
                "3.10",
            ]
        )
    return command


def _parse_counts(output: str) -> dict[str, int]:
    """从 mypy 输出统计 {文件: 错误数}。

    键统一成正斜杠：Windows 上 mypy 输出 ``core\\base.py``，与基线里的
    ``core/base.py`` 不一致会导致每个文件都被误判成新增回归。
    """
    counts: dict[str, int] = {}
    for line in output.splitlines():
        match = _ERROR_LINE.match(line)
        if match:
            file = match.group(1).replace("\\", "/")
            counts[file] = counts.get(file, 0) + 1
    return counts


def run_mypy(target: str = TARGET) -> dict[str, int]:
    """跑一次 mypy，返回 {文件: 错误数}；mypy 自身异常时以退出码 2 结束。"""
    cwd = ROOT.parent if target == PRODUCTION_TARGET else ROOT
    proc = subprocess.run(
        _mypy_command(target),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode not in (0, 1):
        print(proc.stdout or proc.stderr, file=sys.stderr)
        raise SystemExit(2)

    counts = _parse_counts(proc.stdout)
    if not proc.stdout.strip() or (proc.returncode == 1 and not counts):
        print(
            "类型门禁失败：mypy 未返回可解析的检查报告，禁止按 0 errors 通过。",
            file=sys.stderr,
        )
        detail = (proc.stderr or proc.stdout).strip()
        if detail:
            print(detail, file=sys.stderr)
        print(
            f"请确认当前解释器已安装 mypy：{sys.executable} -m pip install mypy",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return counts


def load_baseline() -> dict[str, int]:
    if not BASELINE.exists():
        return {}
    return json.loads(BASELINE.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="mypy 增量门禁（core 目录）或生产包零错误门禁"
    )
    parser.add_argument("--update", action="store_true", help="用当前结果重写基线")
    parser.add_argument(
        "--production",
        action="store_true",
        help="检查生产包（排除 tests/templates）并要求 0 类型错误",
    )
    args = parser.parse_args(argv)

    if args.production:
        counts = run_mypy(PRODUCTION_TARGET)
        total = sum(counts.values())
        print(
            f"mypy {PRODUCTION_TARGET}: {total} errors / {len(counts)} files "
            "(required 0)"
        )
        if total:
            for file, count in sorted(counts.items()):
                print(f"  ✗ {file}: {count}")
            print("生产包存在类型错误；必须修复而不是降低标准")
            return 1
        return 0

    counts = run_mypy()
    total = sum(counts.values())

    if args.update:
        payload = json.dumps(dict(sorted(counts.items())), indent=2, ensure_ascii=False)
        BASELINE.write_text(payload + "\n", encoding="utf-8")
        print(f"baseline updated: {total} errors / {len(counts)} files")
        return 0

    baseline = load_baseline()
    regressions = [
        (file, baseline.get(file, 0), count)
        for file, count in sorted(counts.items())
        if count > baseline.get(file, 0)
    ]
    print(
        f"mypy {TARGET}: {total} errors / {len(counts)} files "
        f"(baseline {sum(baseline.values())})"
    )
    if regressions:
        for file, allowed, count in regressions:
            print(f"  ✗ {file}: {allowed} -> {count}")
        print("新增类型错误会导致 CI 失败；修好或显式 --update 收紧基线")
        return 1

    improved = [f for f, n in baseline.items() if counts.get(f, 0) < n]
    if improved:
        print(f"  ℹ {len(improved)} 个文件错误减少，可跑 --update 收紧基线")
    return 0


if __name__ == "__main__":
    sys.exit(main())
