#!/usr/bin/env python3
"""确定性 CycloneDX 1.5 风格 SBOM 生成（R-P1-01 / BATCH-33）。

仅依赖标准库与同目录 ``dependency_lock.py``，从 hash-pinned 的
``requirements.lock`` 生成组件清单（名称/版本/PURL/sha256/依赖关系）：

- 组件按规范化包名排序，JSON 使用 sort_keys 固定输出，连续生成字节一致；
- ``serialNumber`` 由锁文件 sha256 与 commit 确定性派生（uuid5）；
- ``--check`` 复算并与已有 SBOM 逐字节比较，被篡改或过期时非零退出；
- 不包含密钥；锁文件缺失/非法时 fail-closed。

用法：
    python scripts/generate_sbom.py --output task_io_logs/release/sbom.cdx.json
    python scripts/generate_sbom.py --check --output task_io_logs/release/sbom.cdx.json
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import re
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from dependency_lock import LockError, normalize_name, parse_lock  # noqa: E402

DEFAULT_LOCK = ENGINE_ROOT / "requirements.lock"
DEFAULT_OUTPUT = "task_io_logs/release/sbom.cdx.json"
GENERATOR_VERSION = "1.0.0"
DEFAULT_TIMESTAMP = "1970-01-01T00:00:00Z"


class SbomError(RuntimeError):
    """SBOM 生成/校验失败。"""


def _current_commit() -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(ENGINE_ROOT),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    commit = proc.stdout.strip()
    if proc.returncode != 0 or not commit:
        return "unknown"
    return commit


def _dependency_edges(
    packages: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {name: [] for name in packages}
    for name in sorted(packages):
        record = packages[name]
        try:
            dist = importlib.metadata.distribution(str(record["name"]))
        except importlib.metadata.PackageNotFoundError:
            continue
        for requirement in dist.requires or []:
            raw_name = re.split(r"[\s<>=!~;\[(]", requirement, maxsplit=1)[0]
            dep = normalize_name(raw_name)
            if dep in packages and dep != name and dep not in edges[name]:
                edges[name].append(dep)
        edges[name].sort()
    return edges


def build_sbom(
    lock_path: Path,
    *,
    commit: str | None = None,
    timestamp: str = DEFAULT_TIMESTAMP,
    include_dependencies: bool = True,
) -> dict[str, Any]:
    packages = parse_lock(lock_path)
    lock_sha256 = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    resolved_commit = commit or _current_commit()
    components: list[dict[str, Any]] = []
    refs: dict[str, str] = {}
    for name in sorted(packages):
        record = packages[name]
        version = str(record["version"])
        purl = f"pkg:pypi/{name}@{version}"
        refs[name] = purl
        components.append(
            {
                "type": "library",
                "bom-ref": purl,
                "name": name,
                "version": version,
                "purl": purl,
                "hashes": [
                    {"alg": "SHA-256", "content": digest} for digest in record["hashes"]
                ],
            }
        )
    dependencies: list[dict[str, Any]] = []
    if include_dependencies:
        edges = _dependency_edges(packages)
        for name in sorted(packages):
            dependencies.append(
                {
                    "ref": refs[name],
                    "dependsOn": [refs[dep] for dep in edges[name]],
                }
            )
    serial_seed = f"task-engine-sbom:{lock_sha256}:{resolved_commit}"
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, serial_seed)}",
        "version": 1,
        "metadata": {
            "timestamp": timestamp,
            "tools": [
                {
                    "vendor": "task_engine",
                    "name": "generate_sbom.py",
                    "version": GENERATOR_VERSION,
                }
            ],
            "component": {
                "type": "application",
                "name": "task-engine",
                "version": resolved_commit,
            },
            "properties": [
                {"name": "task_engine:lock:file", "value": lock_path.name},
                {"name": "task_engine:lock:sha256", "value": lock_sha256},
            ],
        },
        "components": components,
        "dependencies": dependencies,
    }


def serialize_sbom(sbom: dict[str, Any]) -> str:
    return json.dumps(sbom, indent=2, ensure_ascii=False, sort_keys=True) + "\n"


def write_sbom(
    lock_path: Path,
    output_path: Path,
    *,
    commit: str | None = None,
    timestamp: str = DEFAULT_TIMESTAMP,
    include_dependencies: bool = True,
) -> dict[str, Any]:
    try:
        sbom = build_sbom(
            lock_path,
            commit=commit,
            timestamp=timestamp,
            include_dependencies=include_dependencies,
        )
    except LockError as exc:
        raise SbomError(str(exc)) from exc
    text = serialize_sbom(sbom)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(output_path)
    return sbom


def check_sbom(
    lock_path: Path,
    output_path: Path,
    *,
    commit: str | None = None,
    timestamp: str = DEFAULT_TIMESTAMP,
    include_dependencies: bool = True,
) -> list[str]:
    if not output_path.is_file():
        return [f"SBOM 文件不存在: {output_path}"]
    try:
        expected = serialize_sbom(
            build_sbom(
                lock_path,
                commit=commit,
                timestamp=timestamp,
                include_dependencies=include_dependencies,
            )
        )
    except LockError as exc:
        return [str(exc)]
    actual = output_path.read_text(encoding="utf-8")
    if actual != expected:
        return ["SBOM 与当前锁文件/参数不一致（可能过期或被篡改）"]
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="确定性 CycloneDX SBOM 生成")
    parser.add_argument("--lock", default=str(DEFAULT_LOCK))
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument("--commit", default=None, help="写入 metadata 的 commit")
    parser.add_argument(
        "--timestamp",
        default=DEFAULT_TIMESTAMP,
        help="固定时间戳以保证确定性（默认 1970-01-01T00:00:00Z）",
    )
    parser.add_argument(
        "--check", action="store_true", help="复算并与已有 SBOM 比较（不写入）"
    )
    args = parser.parse_args(argv)
    lock_path = Path(args.lock)
    output_path = Path(args.output)
    if args.check:
        problems = check_sbom(
            lock_path,
            output_path,
            commit=args.commit,
            timestamp=args.timestamp,
        )
        if problems:
            print("SBOM 校验失败：", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        print(f"SBOM 校验通过: {output_path}")
        return 0
    try:
        sbom = write_sbom(
            lock_path,
            output_path,
            commit=args.commit,
            timestamp=args.timestamp,
        )
    except SbomError as exc:
        print(f"SBOM 生成失败：{exc}", file=sys.stderr)
        return 1
    digest = hashlib.sha256(output_path.read_bytes()).hexdigest()
    print(
        f"SBOM 已生成: {output_path}；组件 {len(sbom['components'])} 个；"
        f"sha256={digest}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
