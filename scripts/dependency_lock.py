#!/usr/bin/env python3
"""Hash-pinned 依赖锁校验（R-P1-01 / BATCH-33）。

``requirements.lock`` 中每一行必须是精确版本并带至少一个 sha256 哈希：

    package==version --hash=sha256:<64hex>

``requirements-optional.txt`` 保留人类可读的版本区间意图；``--check`` 离线校验
锁格式、包名排序、必需顶级包（redis/pynng/pytest/mypy/ruff）与意图区间一致；
``--check-installed`` 额外校验当前 Python 环境安装版本与锁完全一致。

用法：
    python scripts/dependency_lock.py --check
    python scripts/dependency_lock.py --check --check-installed
"""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import sys
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_LOCK = ENGINE_ROOT / "requirements.lock"
DEFAULT_REQUIREMENTS = ENGINE_ROOT / "requirements-optional.txt"
REQUIRED_PACKAGES = ("redis", "pynng", "pytest", "mypy", "ruff")

_LINE_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9._+-]*)"
    r"((?:\s+--hash=sha256:[0-9a-f]{64})+)$"
)
_HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})")
_SPEC_RE = re.compile(r"^(>=|<=|==|>|<)([A-Za-z0-9][A-Za-z0-9._+-]*)$")
_INTENT_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(.*)$")


class LockError(RuntimeError):
    """依赖锁格式、哈希或约束不满足；调用方必须非零退出。"""


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _version_key(version: str) -> tuple[tuple[int, Any], ...]:
    parts = [part for part in re.split(r"[.\-+]", version) if part]
    key: list[tuple[int, Any]] = []
    for part in parts:
        if part.isdigit():
            key.append((0, int(part)))
        else:
            key.append((1, part))
    return tuple(key)


def _satisfies(version: str, spec: str) -> bool:
    match = _SPEC_RE.match(spec)
    if match is None:
        raise LockError(f"不支持的版本约束: {spec!r}")
    operator, target = match.groups()
    left = _version_key(version)
    right = _version_key(target)
    if operator == ">=":
        return left >= right
    if operator == "<=":
        return left <= right
    if operator == "==":
        return left == right
    if operator == ">":
        return left > right
    return left < right


def parse_lock(lock_path: Path) -> dict[str, dict[str, Any]]:
    if not lock_path.is_file():
        raise LockError(f"依赖锁文件不存在: {lock_path}")
    text = lock_path.read_text(encoding="utf-8")
    packages: dict[str, dict[str, Any]] = {}
    ordered: list[str] = []
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE_RE.match(line)
        if match is None:
            raise LockError(
                f"第 {lineno} 行不是带 sha256 哈希的精确锁行: {line[:100]!r}"
            )
        name, version, hashes_raw = match.groups()
        normalized = normalize_name(name)
        if normalized in packages:
            raise LockError(f"第 {lineno} 行重复锁定包: {normalized}")
        hashes = sorted(set(_HASH_RE.findall(hashes_raw)))
        if not hashes:
            raise LockError(f"第 {lineno} 行缺少 sha256 哈希")
        packages[normalized] = {
            "name": normalized,
            "version": version,
            "hashes": hashes,
        }
        ordered.append(normalized)
    if not packages:
        raise LockError("依赖锁文件为空")
    if ordered != sorted(ordered):
        raise LockError("依赖锁包名必须按规范化名称升序排列")
    return packages


def parse_intent(requirements_path: Path) -> dict[str, list[str]]:
    if not requirements_path.is_file():
        raise LockError(f"依赖意图文件不存在: {requirements_path}")
    intents: dict[str, list[str]] = {}
    for lineno, raw in enumerate(
        requirements_path.read_text(encoding="utf-8").splitlines(), 1
    ):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = _INTENT_NAME_RE.match(line)
        if match is None:
            raise LockError(f"第 {lineno} 行依赖声明非法: {raw!r}")
        name = normalize_name(match.group(1))
        specs = re.findall(r"(?:>=|<=|==|>|<)[A-Za-z0-9][A-Za-z0-9._+-]*", line)
        if not specs:
            raise LockError(f"第 {lineno} 行缺少版本约束: {raw!r}")
        if name in intents:
            raise LockError(f"第 {lineno} 行重复声明: {name}")
        intents[name] = specs
    if not intents:
        raise LockError("依赖意图文件为空")
    return intents


def validate_lock(
    lock_path: Path,
    requirements_path: Path,
    *,
    check_installed: bool = False,
) -> list[str]:
    """返回问题列表；空列表表示通过。"""
    try:
        packages = parse_lock(lock_path)
    except LockError as exc:
        return [str(exc)]
    problems: list[str] = []
    try:
        intents = parse_intent(requirements_path)
    except LockError as exc:
        problems.append(str(exc))
        intents = {}

    for name, specs in sorted(intents.items()):
        record = packages.get(name)
        if record is None:
            problems.append(f"锁文件缺少意图依赖: {name}")
            continue
        version = str(record["version"])
        for spec in specs:
            try:
                if not _satisfies(version, spec):
                    problems.append(
                        f"锁定版本不满足意图约束: {name}=={version} 不满足 {spec}"
                    )
            except LockError as exc:
                problems.append(f"{name}: {exc}")

    for required in REQUIRED_PACKAGES:
        if required not in packages:
            problems.append(f"锁文件缺少必需顶级包: {required}")

    if check_installed:
        installed: dict[str, str] = {}
        for dist in importlib.metadata.distributions():
            dist_name = dist.metadata["Name"]
            if dist_name:
                installed[normalize_name(dist_name)] = dist.version
        for name, record in sorted(packages.items()):
            actual = installed.get(name)
            if actual is None:
                problems.append(f"环境未安装锁定依赖: {name}=={record['version']}")
            elif actual != record["version"]:
                problems.append(
                    f"环境版本与锁不一致: {name} 环境 {actual} != 锁 {record['version']}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="hash-pinned 依赖锁校验")
    parser.add_argument("--lock", default=str(DEFAULT_LOCK))
    parser.add_argument("--requirements", default=str(DEFAULT_REQUIREMENTS))
    parser.add_argument(
        "--check", action="store_true", help="校验锁格式/哈希/意图约束（默认动作）"
    )
    parser.add_argument(
        "--check-installed", action="store_true", help="额外校验当前环境安装版本"
    )
    args = parser.parse_args(argv)
    lock_path = Path(args.lock)
    requirements_path = Path(args.requirements)
    problems = validate_lock(
        lock_path,
        requirements_path,
        check_installed=args.check_installed,
    )
    if problems:
        print("依赖锁校验失败：", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    packages = parse_lock(lock_path)
    suffix = "（含环境一致性）" if args.check_installed else ""
    print(f"依赖锁校验通过{suffix}：{len(packages)} 个包，全部精确版本且带 sha256 哈希")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
