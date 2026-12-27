#!/usr/bin/env python3
"""运行配置与制品冻结：把干净提交、源码树与运行配置绑定到唯一摘要。

目的（台账 Q-P1-03 / R-P1-01）：
- 只允许在干净工作树生成，工作树有未提交改动时拒绝，禁止把本地脏状态称为制品；
- 记录 commit/tree、全部受控文件的 sha256、运行配置（engine.json + tasks/*.json）
  的 sha256 与脱敏视图、依赖清单哈希，并计算确定性 ``artifact_digest`` 与唯一
  ``artifact_id = task-engine-<commit12>-<digest12>``；
- 可选 ``--sbom`` 绑定 SBOM 摘要到制品清单，保证同一制品/SBOM 组合可追溯；
- 输出只含哈希与脱敏后的配置，不落盘 token/连接串密码等敏感值；
- ``--verify`` 可在部署前校验目标检出与配置是否仍与该冻结制品一致。

运行期生成的 ``config/registry.json`` 含时间戳与运行计数，不属于冻结配置。

用法：
    python scripts/freeze_artifact.py
    python scripts/freeze_artifact.py --output task_io_logs/release/artifact.json
    python scripts/freeze_artifact.py --sbom task_io_logs/release/sbom.cdx.json
    python scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json \
        --sbom task_io_logs/release/sbom.cdx.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ENGINE_ROOT = Path(__file__).resolve().parent.parent
WORKSPACE_ROOT = ENGINE_ROOT.parent
if str(WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(WORKSPACE_ROOT))

from task_engine.core.security.redaction import redact  # noqa: E402

SCHEMA_VERSION = 1
DEFAULT_OUTPUT = "task_io_logs/release/artifact.json"
CONFIG_VOLATILE_FILES = {"registry.json"}
DEPENDENCY_NAMES = {"pyproject.toml"}


class FreezeError(RuntimeError):
    """冻结/校验前置条件不满足；调用方必须非零退出而不是继续发布。"""


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_digest(payload: dict[str, Any]) -> str:
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return _sha256_bytes(raw)


def _run_git(repo_root: Path, args: list[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise FreezeError(f"无法执行 git {' '.join(args)}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise FreezeError(f"git {' '.join(args)} 失败: {detail or 'unknown error'}")
    return proc.stdout


def dirty_entries(repo_root: Path) -> list[str]:
    """返回 git 工作树未提交/未跟踪条目；空列表代表干净。"""
    raw = _run_git(repo_root, ["status", "--porcelain", "--untracked-files=all"])
    return [line for line in raw.splitlines() if line.strip()]


def tracked_files(repo_root: Path) -> list[str]:
    raw = _run_git(repo_root, ["ls-files", "-z"])
    return sorted(item for item in raw.split("\0") if item)


def _file_entries(base: Path, relative_paths: list[str]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for relative in relative_paths:
        path = base / relative
        if not path.is_file():
            raise FreezeError(f"受控文件缺失或不是普通文件: {relative}")
        entries.append(
            {
                "path": relative.replace("\\", "/"),
                "sha256": _sha256_file(path),
                "bytes": path.stat().st_size,
            }
        )
    return entries


def _config_relative_paths(config_dir: Path) -> list[str]:
    if not config_dir.is_dir():
        raise FreezeError(f"运行配置目录不存在: {config_dir}")
    found: list[str] = []
    for path in config_dir.rglob("*.json"):
        if not path.is_file():
            continue
        relative = path.relative_to(config_dir).as_posix()
        if relative in CONFIG_VOLATILE_FILES:
            continue
        found.append(relative)
    if "engine.json" not in found:
        raise FreezeError(f"运行配置目录缺少 engine.json: {config_dir}")
    return sorted(found)


def _config_snapshot(
    config_dir: Path,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    relative_paths = _config_relative_paths(config_dir)
    entries = _file_entries(config_dir, relative_paths)
    redacted: dict[str, Any] = {}
    for relative in relative_paths:
        path = config_dir / relative
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise FreezeError(f"运行配置不是合法 JSON: {relative}: {exc}") from exc
        redacted[relative] = redact(raw)
    return entries, redacted


def _dependency_files(source_entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    dependencies: list[dict[str, Any]] = []
    for entry in source_entries:
        name = Path(str(entry["path"])).name
        if name in DEPENDENCY_NAMES or (
            name.startswith("requirements") and name.endswith((".txt", ".lock"))
        ):
            dependencies.append(entry)
    return dependencies


def artifact_id_for(commit: str, digest: str) -> str:
    """确定性唯一制品标识：commit 与制品摘要各取前 12 位。"""
    return f"task-engine-{commit[:12]}-{digest[:12]}"


def _sbom_sha256(sbom_path: Path | None) -> str | None:
    if sbom_path is None:
        return None
    if not sbom_path.is_file():
        raise FreezeError(f"SBOM 文件不存在: {sbom_path}")
    return _sha256_file(sbom_path)


def _collect_payload(
    repo_root: Path,
    config_dir: Path,
    sbom_path: Path | None = None,
) -> dict[str, Any]:
    commit = _run_git(repo_root, ["rev-parse", "HEAD"]).strip()
    tree = _run_git(repo_root, ["rev-parse", "HEAD^{tree}"]).strip()
    if not commit or not tree:
        raise FreezeError("无法读取 HEAD commit/tree")
    source_entries = _file_entries(repo_root, tracked_files(repo_root))
    config_entries, redacted = _config_snapshot(config_dir)
    try:
        config_root = config_dir.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        config_root = str(config_dir.resolve())
    return {
        "schema_version": SCHEMA_VERSION,
        "git_commit": commit,
        "git_tree": tree,
        "source_files": source_entries,
        "config": {
            "root": config_root,
            "files": config_entries,
            "redacted": redacted,
        },
        "dependency_files": _dependency_files(source_entries),
        "sbom_sha256": _sbom_sha256(sbom_path),
    }


def build_manifest(
    repo_root: Path,
    config_dir: Path,
    sbom_path: Path | None = None,
) -> dict[str, Any]:
    """在干净工作树上生成确定性制品清单（同输入必得同 digest/id）。"""
    dirty = dirty_entries(repo_root)
    if dirty:
        sample = "; ".join(dirty[:5])
        suffix = f"（共 {len(dirty)} 项）" if len(dirty) > 5 else ""
        raise FreezeError(f"工作树不干净，拒绝冻结: {sample}{suffix}")
    payload = _collect_payload(repo_root, config_dir, sbom_path)
    digest = _canonical_digest(payload)
    payload["artifact_digest"] = digest
    payload["artifact_id"] = artifact_id_for(str(payload["git_commit"]), digest)
    return payload


def _diff_entries(
    label: str, expected: list[dict[str, Any]], actual: list[dict[str, Any]]
) -> list[str]:
    expected_map = {str(item.get("path")): item.get("sha256") for item in expected}
    actual_map = {str(item.get("path")): item.get("sha256") for item in actual}
    problems: list[str] = []
    for path, digest in sorted(expected_map.items()):
        if path not in actual_map:
            problems.append(f"{label} 缺失: {path}")
        elif actual_map[path] != digest:
            problems.append(f"{label} 内容变更: {path}")
    for path in sorted(set(actual_map) - set(expected_map)):
        problems.append(f"{label} 未登记: {path}")
    return problems


def verify_manifest(
    manifest_path: Path,
    repo_root: Path,
    config_dir: Path,
    sbom_path: Path | None = None,
) -> list[str]:
    """校验既有清单与当前检出/配置；返回问题列表，空列表表示通过。"""
    if not manifest_path.is_file():
        return [f"制品清单不存在: {manifest_path}"]
    try:
        recorded = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"制品清单无法解析: {exc}"]
    if not isinstance(recorded, dict):
        return ["制品清单顶层必须是 JSON object"]
    problems: list[str] = []
    if recorded.get("schema_version") != SCHEMA_VERSION:
        problems.append(
            f"schema_version 不匹配: {recorded.get('schema_version')!r} "
            f"!= {SCHEMA_VERSION}"
        )
    recorded_digest = recorded.get("artifact_digest")
    payload = {
        key: value
        for key, value in recorded.items()
        if key not in ("artifact_digest", "artifact_id")
    }
    if not isinstance(recorded_digest, str) or not recorded_digest:
        problems.append("缺少 artifact_digest")
    elif _canonical_digest(payload) != recorded_digest:
        problems.append("artifact_digest 与清单内容不一致（清单被篡改或损坏）")
    recorded_artifact_id = recorded.get("artifact_id")
    expected_artifact_id = artifact_id_for(
        str(recorded.get("git_commit") or ""),
        str(recorded_digest or ""),
    )
    if not isinstance(recorded_artifact_id, str) or not recorded_artifact_id:
        problems.append("缺少 artifact_id")
    elif recorded_artifact_id != expected_artifact_id:
        problems.append(
            f"artifact_id 不一致: {recorded_artifact_id} != {expected_artifact_id}"
        )

    dirty = dirty_entries(repo_root)
    if dirty:
        problems.append(f"工作树不干净（{len(dirty)} 项未提交改动）")

    try:
        current = _collect_payload(repo_root, config_dir, sbom_path)
    except FreezeError as exc:
        problems.append(f"无法读取当前制品状态: {exc}")
        return problems

    if current.get("sbom_sha256") != recorded.get("sbom_sha256"):
        problems.append(
            f"SBOM 摘要不一致: 当前 {current.get('sbom_sha256')} "
            f"!= 清单 {recorded.get('sbom_sha256')}"
        )

    if current["git_commit"] != recorded.get("git_commit"):
        problems.append(
            f"git_commit 不一致: 当前 {current['git_commit']} "
            f"!= 清单 {recorded.get('git_commit')}"
        )
    if current["git_tree"] != recorded.get("git_tree"):
        problems.append(
            f"git_tree 不一致: 当前 {current['git_tree']} != 清单 {recorded.get('git_tree')}"
        )
    problems.extend(
        _diff_entries(
            "源码",
            recorded.get("source_files", [])
            if isinstance(recorded.get("source_files"), list)
            else [],
            current["source_files"],
        )
    )
    recorded_config = recorded.get("config")
    recorded_config_files = (
        recorded_config.get("files", [])
        if isinstance(recorded_config, dict)
        and isinstance(recorded_config.get("files"), list)
        else []
    )
    problems.extend(
        _diff_entries("运行配置", recorded_config_files, current["config"]["files"])
    )
    if current["git_commit"] == recorded.get("git_commit"):
        current_digest = _canonical_digest(current)
        if isinstance(recorded_digest, str) and recorded_digest != current_digest:
            if not problems:
                problems.append(
                    f"artifact_digest 与当前制品不一致: "
                    f"{current_digest} != {recorded_digest}"
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="运行配置与制品冻结")
    parser.add_argument("--repo-root", default=str(ENGINE_ROOT))
    parser.add_argument("--config-dir", default="config")
    parser.add_argument("--output", default=DEFAULT_OUTPUT)
    parser.add_argument(
        "--sbom", default=None, help="绑定 SBOM 文件的 sha256（可选但 CI 必须）"
    )
    parser.add_argument("--verify", default=None, help="校验既有制品清单")
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    config_dir = Path(args.config_dir)
    if not config_dir.is_absolute():
        config_dir = repo_root / config_dir
    config_dir = config_dir.resolve()
    sbom_path: Path | None = None
    if args.sbom:
        sbom_path = Path(args.sbom)
        if not sbom_path.is_absolute():
            sbom_path = Path.cwd() / sbom_path
        sbom_path = sbom_path.resolve()

    if args.verify:
        verify_path = Path(args.verify)
        if not verify_path.is_absolute():
            verify_path = Path.cwd() / verify_path
        problems = verify_manifest(
            verify_path, repo_root, config_dir, sbom_path=sbom_path
        )
        if problems:
            print("制品校验失败：", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        recorded = json.loads(verify_path.read_text(encoding="utf-8"))
        print(
            f"制品校验通过：commit={recorded.get('git_commit')} "
            f"digest={recorded.get('artifact_digest')} "
            f"artifact_id={recorded.get('artifact_id')}"
        )
        return 0

    try:
        manifest = build_manifest(repo_root, config_dir, sbom_path=sbom_path)
    except FreezeError as exc:
        print(f"冻结失败：{exc}", file=sys.stderr)
        return 1
    output_path = Path(args.output)
    if not output_path.is_absolute():
        output_path = Path.cwd() / output_path
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = output_path.with_name(f".{output_path.name}.tmp")
    tmp_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(output_path)
    print(f"制品清单已冻结: {output_path}")
    print(f"  commit: {manifest['git_commit']}")
    print(f"  artifact_id: {manifest['artifact_id']}")
    print(f"  digest: {manifest['artifact_digest']}")
    print(f"  sbom_sha256: {manifest.get('sbom_sha256')}")
    print(
        f"  源码文件: {len(manifest['source_files'])}，"
        f"运行配置: {len(manifest['config']['files'])}，"
        f"依赖清单: {len(manifest['dependency_files'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
