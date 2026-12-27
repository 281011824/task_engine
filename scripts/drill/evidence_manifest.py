#!/usr/bin/env python3
"""证据清单：为演练证据生成可校验的 sha256 manifest。

目的（台账 §6 BATCH-5 复核意见 R-12 / §6.1 P0-5、P2-3）：
本地 JSON 证据只能算“演练记录”，必须绑定“生成命令 + 代码提交 + 内容哈希”，
才能作为 `CLOSED-PENDING-REVIEW → CLOSED` 的复核输入。

用法：
    # 生成/覆盖清单
    python scripts/drill/evidence_manifest.py --dir task_io_logs/drill
    # 校验既有清单（任一文件被改/缺失即非零退出）
    python scripts/drill/evidence_manifest.py --dir task_io_logs/drill --verify
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MANIFEST_NAME = "manifest.json"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git(args: list[str]) -> str:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip()


def build(dir_path: Path) -> dict[str, Any]:
    """按文件名排序构建清单，保证同一输入产出同一份 manifest。"""
    entries = []
    for path in sorted(dir_path.glob("*.json"), key=lambda p: p.name):
        if path.name == MANIFEST_NAME:
            continue
        entries.append(
            {
                "file": path.name,
                "sha256": _sha256(path),
                "bytes": path.stat().st_size,
            }
        )
    status = _git(["status", "--porcelain"])
    return {
        "generated_at": datetime.now().isoformat(),
        "git_commit": _git(["rev-parse", "HEAD"]) or "unknown",
        "git_dirty": bool(status),
        "git_dirty_files": len([line for line in status.splitlines() if line.strip()]),
        "python": sys.version.split()[0],
        "directory": str(dir_path),
        "files": entries,
    }


def verify(dir_path: Path) -> int:
    manifest_path = dir_path / MANIFEST_NAME
    if not manifest_path.exists():
        print(f"缺少清单: {manifest_path}", file=sys.stderr)
        return 1
    recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected = {item["file"]: item["sha256"] for item in recorded.get("files", [])}

    problems: list[str] = []
    for name, digest in sorted(expected.items()):
        path = dir_path / name
        if not path.exists():
            problems.append(f"缺失: {name}")
        elif _sha256(path) != digest:
            problems.append(f"内容变更: {name}")

    actual = {p.name for p in dir_path.glob("*.json") if p.name != MANIFEST_NAME}
    for extra in sorted(actual - set(expected)):
        problems.append(f"未登记: {extra}")

    if problems:
        print("清单校验失败：", file=sys.stderr)
        for item in problems:
            print(f"  - {item}", file=sys.stderr)
        return 1
    print(f"清单校验通过：{len(expected)} 个文件，commit={recorded.get('git_commit')}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="演练证据清单")
    parser.add_argument("--dir", default="task_io_logs/drill")
    parser.add_argument("--verify", action="store_true", help="校验既有清单")
    args = parser.parse_args()

    dir_path = Path(args.dir)
    if not dir_path.is_absolute():
        # 相对路径按“当前工作目录 → 引擎仓库 → 工作区根”依次尝试，避免依赖启动目录
        for base in (Path.cwd(), REPO_ROOT, REPO_ROOT.parent):
            candidate = base / args.dir
            if candidate.exists():
                dir_path = candidate
                break
        else:
            dir_path = Path.cwd() / args.dir
    if not dir_path.exists():
        print(f"目录不存在: {dir_path}", file=sys.stderr)
        return 1

    if args.verify:
        return verify(dir_path)

    manifest = build(dir_path)
    if not manifest["files"]:
        print("目录内没有证据文件，拒绝生成空清单", file=sys.stderr)
        return 1
    target = dir_path / MANIFEST_NAME
    target.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    print(f"清单已生成: {target}")
    for item in manifest["files"]:
        print(f"  {item['file']}: {item['sha256'][:12]}… ({item['bytes']} bytes)")
    if manifest["git_dirty"]:
        print(
            f"提醒：工作树有 {manifest['git_dirty_files']} 个未提交改动，"
            "证据尚未绑定唯一制品（台账 R-P1-01）"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
