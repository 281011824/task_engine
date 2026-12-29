#!/usr/bin/env python3
"""单命令环境自检 doctor（M-02）。

检查项（只读，不修改运行环境）：

1. Python 版本 >= 3.10；
2. ``requirements.lock`` 格式/意图约束及当前环境安装版本（可 ``--skip-installed``）；
3. ``config/engine.json`` schema 与任务注册表（存在时）校验；
4. Secret 引用（``env:``/``file:``）可解析、文件权限/空值校验；
5. HTTP 端口（health / api）是否可绑定；
6. 数据目录（jobs.db / 日志）最近存在祖先目录可写；
7. 工作区磁盘剩余空间（默认至少 1024 MB）；
8. 已配置 Redis 的连通性（不输出连接串或口令）。

退出码：0 全部通过（允许 WARN），1 存在 FAIL。失败时输出明确修复建议；``--json``
输出稳定排序的机器可读结构。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_WORKSPACE_ROOT = _ENGINE_ROOT.parent
_SCRIPTS_DIR = Path(__file__).resolve().parent
for _path in (_WORKSPACE_ROOT, _SCRIPTS_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from dependency_lock import validate_lock  # noqa: E402
from task_engine.config.store import ConfigError, ConfigStore, validate_registry  # noqa: E402

ENGINE_ROOT = _ENGINE_ROOT
WORKSPACE_ROOT = _WORKSPACE_ROOT
DEFAULT_CONFIG_DIR = ENGINE_ROOT / "config"
DEFAULT_LOCK = ENGINE_ROOT / "requirements.lock"
DEFAULT_REQUIREMENTS = ENGINE_ROOT / "requirements-optional.txt"
DEFAULT_MIN_FREE_MB = 1024
MIN_PYTHON = (3, 10)

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"


@dataclass(frozen=True)
class CheckResult:
    """单项检查结果；status 仅取 ok/warn/fail。"""

    name: str
    status: str
    detail: str
    suggestion: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


DependencyProbe = Callable[[bool], list[str]]
PortProbe = Callable[[str, int], bool]
RedisProbe = Callable[[str], tuple[bool, str]]
DiskProbe = Callable[[Path], int]


def _default_dependency_probe(check_installed: bool) -> list[str]:
    return validate_lock(
        DEFAULT_LOCK,
        DEFAULT_REQUIREMENTS,
        check_installed=check_installed,
    )


def _default_port_probe(host: str, port: int) -> bool:
    """端口可绑定返回 True；被占用或无权限返回 False。"""
    bind_host = host or "127.0.0.1"
    family = socket.AF_INET6 if ":" in bind_host else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((bind_host, port))
    except OSError:
        return False
    return True


def _default_redis_probe(url: str) -> tuple[bool, str]:
    try:
        import redis
    except ImportError as exc:
        return False, f"缺少 redis 客户端依赖（{type(exc).__name__}）"
    try:
        client = redis.Redis.from_url(
            url, socket_connect_timeout=2.0, socket_timeout=2.0
        )
        try:
            client.ping()
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001 - 边界自检需把任意客户端错误转成可诊断结果
        return False, f"Redis 连接失败（{type(exc).__name__}）"
    return True, "PING 成功"


def _default_disk_probe(path: Path) -> int:
    return int(shutil.disk_usage(path).free)


def _nearest_existing(path: Path) -> Path:
    current = path
    while not current.exists() and current.parent != current:
        current = current.parent
    return current if current.exists() else Path.cwd()


def _check_python() -> CheckResult:
    version = ".".join(str(part) for part in sys.version_info[:3])
    if sys.version_info[:2] >= MIN_PYTHON:
        return CheckResult("python", STATUS_OK, f"Python {version}")
    required = ".".join(str(part) for part in MIN_PYTHON)
    return CheckResult(
        "python",
        STATUS_FAIL,
        f"Python {version} 低于要求的 {required}",
        f"升级到 Python {required}+ 并使用受控虚拟环境运行引擎",
    )


def _check_dependencies(probe: DependencyProbe, check_installed: bool) -> CheckResult:
    try:
        problems = probe(check_installed)
    except Exception as exc:  # noqa: BLE001 - 把探测异常折叠为 FAIL 而非静默通过
        return CheckResult(
            "dependencies",
            STATUS_FAIL,
            f"依赖检查异常（{type(exc).__name__}: {exc}）",
            "检查 requirements.lock / requirements-optional.txt 是否完整可读",
        )
    if problems:
        preview = "；".join(problems[:3])
        more = f"（共 {len(problems)} 项）" if len(problems) > 3 else ""
        return CheckResult(
            "dependencies",
            STATUS_FAIL,
            f"{preview}{more}",
            "pip install --require-hashes -r requirements.lock，核对当前 Python 环境",
        )
    scope = "含环境安装版本" if check_installed else "仅锁文件格式/约束"
    return CheckResult("dependencies", STATUS_OK, f"依赖锁校验通过（{scope}）")


def _check_config(
    config_root: Path, workspace_root: Path
) -> tuple[list[CheckResult], dict[str, Any]]:
    results: list[CheckResult] = []
    if not config_root.is_dir():
        results.append(
            CheckResult(
                "config",
                STATUS_FAIL,
                f"配置目录不存在: {config_root}",
                "传入 --config-dir 指向包含 engine.json 的目录，或从 config/ 拷贝出厂配置",
            )
        )
        return results, {}
    store = ConfigStore(config_root)
    engine_file = config_root / "engine.json"
    if not engine_file.is_file():
        results.append(
            CheckResult(
                "config",
                STATUS_FAIL,
                f"缺少引擎配置: {engine_file}",
                "从 config/engine.json 或 config/engine.production.json 生成配置后再启动",
            )
        )
        return results, {}
    try:
        raw = store.load_engine_raw()
    except ConfigError as exc:
        results.append(
            CheckResult(
                "config",
                STATUS_FAIL,
                f"配置 schema 校验失败: {exc}",
                "按 config/store.py 的 ENGINE_SCHEMA 修正未知分组/未知键/类型错误",
            )
        )
        return results, {}
    results.append(
        CheckResult(
            "config", STATUS_OK, f"engine.json schema 校验通过（{len(raw)} 个分组）"
        )
    )

    try:
        resolved = store.load_engine()
    except (ConfigError, OSError) as exc:
        results.append(
            CheckResult(
                "secrets",
                STATUS_FAIL,
                f"Secret 引用解析失败: {type(exc).__name__}: {exc}",
                "确认 env: 引用的环境变量已导出、file: 引用文件存在且权限为 0600/0640",
            )
        )
    else:
        results.append(
            CheckResult(
                "secrets", STATUS_OK, f"Secret 引用可解析（{len(resolved)} 个分组）"
            )
        )

    registry = config_root / "registry.json"
    if registry.is_file():
        issues = validate_registry(registry)
        if issues:
            results.append(
                CheckResult(
                    "registry",
                    STATUS_FAIL,
                    f"任务注册表校验失败: {'；'.join(issues[:3])}",
                    "删除损坏的 registry.json 或重新执行热扫描以重建注册表",
                )
            )
        else:
            results.append(CheckResult("registry", STATUS_OK, "registry.json 校验通过"))
    else:
        results.append(
            CheckResult(
                "registry",
                STATUS_WARN,
                "registry.json 尚未生成",
                "首次启动引擎或执行热扫描后会自动生成；确认配置目录可写",
            )
        )

    if not os.access(config_root, os.W_OK):
        results.append(
            CheckResult(
                "config-writable",
                STATUS_FAIL,
                f"配置目录不可写: {config_root}",
                "调整配置目录属主/权限（引擎需要写入 registry.json 与原子替换配置）",
            )
        )
    else:
        results.append(
            CheckResult("config-writable", STATUS_OK, f"配置目录可写: {config_root}")
        )

    # 工作区写权限：jobs.db 与日志目录的最近存在祖先必须可写
    paths_to_check: list[tuple[str, Path]] = []
    jobs_db = str(raw.get("jobs", {}).get("db", "") or "").strip()
    if jobs_db:
        jobs_path = Path(jobs_db).expanduser()
        if not jobs_path.is_absolute():
            jobs_path = workspace_root / jobs_path
        paths_to_check.append(("jobs.db", jobs_path.parent))
    log_file = str(raw.get("logging", {}).get("log_file", "") or "").strip()
    if log_file:
        log_path = Path(log_file).expanduser()
        if not log_path.is_absolute():
            log_path = workspace_root / log_path
        paths_to_check.append(("logging", log_path.parent))
    if not paths_to_check:
        paths_to_check.append(("workspace", workspace_root / "task_io_logs"))

    for label, target_dir in paths_to_check:
        existing = _nearest_existing(target_dir)
        if not os.access(existing, os.W_OK):
            results.append(
                CheckResult(
                    "storage-writable",
                    STATUS_FAIL,
                    f"{label} 目录不可写: {target_dir}（最近存在祖先 {existing}）",
                    "调整目录权限或通过配置指向可写路径",
                )
            )
        else:
            results.append(
                CheckResult(
                    "storage-writable",
                    STATUS_OK,
                    f"{label} 路径可写: {target_dir}",
                )
            )
    return results, raw


def _check_ports(raw: dict[str, Any], port_probe: PortProbe) -> list[CheckResult]:
    if not raw:
        return []
    server = raw.get("server", {})
    host = str(server.get("http_host", "127.0.0.1") or "127.0.0.1")
    results: list[CheckResult] = []
    for label, key in (("http", "http_port"), ("api", "api_port")):
        port = server.get(key)
        if port is None:
            continue
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not (0 <= port <= 65535)
        ):
            results.append(
                CheckResult(
                    f"port-{label}",
                    STATUS_FAIL,
                    f"{key} 非法: {port!r}",
                    "端口必须是 0..65535 的整数（0 表示随机端口）",
                )
            )
            continue
        if port == 0:
            results.append(
                CheckResult(f"port-{label}", STATUS_OK, f"{host}:0（随机端口）")
            )
            continue
        if port_probe(host, port):
            results.append(
                CheckResult(f"port-{label}", STATUS_OK, f"{host}:{port} 可绑定")
            )
        else:
            results.append(
                CheckResult(
                    f"port-{label}",
                    STATUS_FAIL,
                    f"{host}:{port} 不可绑定（被占用或权限不足）",
                    f"停止占用 {port} 的进程，或通过 --{key.replace('_', '-')} / 配置更换端口",
                )
            )
    return results


def _check_disk(
    workspace_root: Path, min_free_mb: int, disk_probe: DiskProbe
) -> CheckResult:
    if min_free_mb <= 0:
        return CheckResult(
            "disk",
            STATUS_FAIL,
            f"min_free_mb 必须为正整数，当前 {min_free_mb}",
            "传入 --min-free-mb 大于 0 的阈值",
        )
    target = _nearest_existing(workspace_root)
    try:
        free_bytes = disk_probe(target)
    except OSError as exc:
        return CheckResult(
            "disk",
            STATUS_FAIL,
            f"无法读取磁盘余量（{type(exc).__name__}）",
            f"检查路径 {target} 是否存在且可访问",
        )
    free_mb = free_bytes // (1024 * 1024)
    if free_mb < min_free_mb:
        return CheckResult(
            "disk",
            STATUS_FAIL,
            f"可用空间 {free_mb} MB 低于阈值 {min_free_mb} MB（{target}）",
            "清理磁盘/归档旧证据与日志，或将数据目录迁移到更大分区",
        )
    return CheckResult(
        "disk", STATUS_OK, f"可用空间 {free_mb} MB（阈值 {min_free_mb} MB，{target}）"
    )


def _check_redis(
    raw: dict[str, Any],
    redis_probe: RedisProbe,
    redis_url_override: str | None,
) -> CheckResult:
    coordination = raw.get("coordination", {})
    configured_url = str(coordination.get("redis_url", "") or "").strip()
    url = (redis_url_override or configured_url).strip()
    enabled = bool(coordination.get("enabled", False))
    if not url:
        if enabled:
            return CheckResult(
                "redis",
                STATUS_FAIL,
                "coordination 已启用但未配置 redis_url",
                "在 engine.json 的 coordination.redis_url 配置 Redis（推荐 env:/file: 引用）",
            )
        return CheckResult("redis", STATUS_OK, "未配置 Redis（本地模式）")
    ok, detail = redis_probe(url)
    if ok:
        return CheckResult("redis", STATUS_OK, detail)
    return CheckResult(
        "redis",
        STATUS_FAIL,
        detail,
        "确认 Redis 已启动、地址/库号正确、认证凭据有效、网络可达",
    )


def run_doctor(
    config_dir: Path | str = DEFAULT_CONFIG_DIR,
    *,
    workspace_root: Path | str = WORKSPACE_ROOT,
    check_installed: bool = True,
    check_ports: bool = True,
    min_free_mb: int = DEFAULT_MIN_FREE_MB,
    redis_url_override: str | None = None,
    dependency_probe: DependencyProbe | None = None,
    port_probe: PortProbe | None = None,
    redis_probe: RedisProbe | None = None,
    disk_probe: DiskProbe | None = None,
) -> list[CheckResult]:
    """执行全部自检并返回结果列表（顺序固定，便于确定性输出）。"""
    config_root = Path(config_dir).expanduser().resolve()
    root = Path(workspace_root).expanduser().resolve()
    dependency_probe = dependency_probe or _default_dependency_probe
    port_probe = port_probe or _default_port_probe
    redis_probe = redis_probe or _default_redis_probe
    disk_probe = disk_probe or _default_disk_probe

    results: list[CheckResult] = [_check_python()]
    results.append(_check_dependencies(dependency_probe, check_installed))
    config_results, raw = _check_config(config_root, root)
    results.extend(config_results)
    if check_ports:
        results.extend(_check_ports(raw, port_probe))
    results.append(_check_disk(root, min_free_mb, disk_probe))
    results.append(_check_redis(raw, redis_probe, redis_url_override))
    return results


def report_is_ok(results: list[CheckResult]) -> bool:
    return all(item.status != STATUS_FAIL for item in results)


def render_text(results: list[CheckResult]) -> str:
    lines: list[str] = []
    for item in results:
        label = item.status.upper()
        lines.append(f"[{label}] {item.name}: {item.detail}")
        if item.suggestion:
            lines.append(f"       修复建议: {item.suggestion}")
    failed = [item.name for item in results if item.status == STATUS_FAIL]
    if failed:
        lines.append(f"\n自检未通过：{', '.join(failed)}")
    else:
        lines.append(f"\n自检通过（{len(results)} 项检查）")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="task_engine doctor",
        description="单命令环境自检（Python/依赖/配置/secret/端口/磁盘/Redis）",
    )
    parser.add_argument(
        "--config-dir",
        default=str(DEFAULT_CONFIG_DIR),
        help=f"配置目录（默认 {DEFAULT_CONFIG_DIR}）",
    )
    parser.add_argument(
        "--workspace-root",
        default=str(WORKSPACE_ROOT),
        help=f"工作区根目录（默认 {WORKSPACE_ROOT}）",
    )
    parser.add_argument(
        "--skip-installed",
        action="store_true",
        help="只校验依赖锁格式/约束，不校验当前环境安装版本",
    )
    parser.add_argument(
        "--skip-ports",
        action="store_true",
        help="跳过 HTTP/API 端口可绑定检查",
    )
    parser.add_argument(
        "--redis-url",
        default=None,
        help="覆盖配置中的 Redis 地址进行连通性检查（输出不回显连接串）",
    )
    parser.add_argument(
        "--min-free-mb",
        type=int,
        default=DEFAULT_MIN_FREE_MB,
        help=f"磁盘最小可用空间 MB（默认 {DEFAULT_MIN_FREE_MB}）",
    )
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    results = run_doctor(
        args.config_dir,
        workspace_root=args.workspace_root,
        check_installed=not args.skip_installed,
        check_ports=not args.skip_ports,
        min_free_mb=args.min_free_mb,
        redis_url_override=args.redis_url,
    )
    if args.json:
        payload = {
            "ok": report_is_ok(results),
            "checks": [item.to_dict() for item in results],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        print(render_text(results))
    return 0 if report_is_ok(results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
