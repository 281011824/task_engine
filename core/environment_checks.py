"""启动环境校验：POSIX、cwd 与关键持久化路径。

生产（非回环监听）必须使用 POSIX 平台、可用 cwd 和绝对持久化路径；回环开发模式
允许相对路径，但会显式解析到 cwd 并在启动日志中记录，避免“以为写到了别处”。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

_OFF_VALUES = frozenset({"", "0", "off", "none", "false"})


class StartupEnvironmentError(RuntimeError):
    """启动环境不满足要求（平台/cwd/路径），必须拒绝启动。"""


def is_loopback_bind(host: str) -> bool:
    """与 run.py 同口径判断是否回环监听。"""
    normalized = (host or "").strip().lower()
    return normalized in ("localhost", "::1", "127.0.0.1") or normalized.startswith(
        "127."
    )


def _normalize(raw: Any) -> str:
    return str(raw or "").strip()


def validate_startup_environment(
    *,
    http_host: str,
    paths: dict[str, Any] | None = None,
    platform_name: str | None = None,
    cwd: str | None = None,
) -> dict[str, Any]:
    """校验平台与路径；不满足时抛 :class:`StartupEnvironmentError`。

    返回 ``{"cwd": str, "paths": {label: resolved}, "warnings": [...]}``：
    开发模式相对路径会被解析为绝对路径并在 warnings 中记录。
    """
    platform = os.name if platform_name is None else platform_name
    if platform != "posix":
        raise StartupEnvironmentError(
            f"当前平台 {platform!r} 不是 POSIX；task_engine 仅支持 Linux/POSIX 部署，"
            "请使用 Linux 主机或容器，不支持 Windows 原生运行。"
        )

    if cwd is None:
        try:
            current_dir = Path(os.getcwd())
        except OSError as exc:
            raise StartupEnvironmentError(
                f"当前工作目录不可用（{type(exc).__name__}: {exc}）；"
                "请从存在的目录启动引擎，或为服务配置 WorkingDirectory。"
            ) from exc
    else:
        current_dir = Path(cwd)
    if not current_dir.exists() or not current_dir.is_dir():
        raise StartupEnvironmentError(
            f"当前工作目录不存在或不是目录：{current_dir}；请检查启动路径/WorkingDirectory。"
        )
    if not os.access(current_dir, os.R_OK | os.X_OK):
        raise StartupEnvironmentError(
            f"当前工作目录不可读或不可进入：{current_dir}；请修正权限（至少 r-x）。"
        )

    production = not is_loopback_bind(http_host)
    resolved_paths: dict[str, str] = {}
    problems: list[str] = []
    warnings: list[str] = []
    for label, raw_value in (paths or {}).items():
        text = _normalize(raw_value)
        if text.lower() in _OFF_VALUES:
            continue
        candidate = Path(text).expanduser()
        if candidate.is_absolute():
            resolved_paths[label] = str(candidate)
            continue
        absolute = (current_dir / candidate).resolve()
        if production:
            problems.append(
                f"{label}={text!r} 是相对路径（解析为 {absolute}）；生产模式（监听 {http_host!r}）"
                "必须配置绝对路径，避免 cwd 变化导致写错账本/日志目录"
            )
        else:
            resolved_paths[label] = str(absolute)
            warnings.append(
                f"{label}={text!r} 按当前 cwd {current_dir} 解析为 {absolute}（回环开发模式允许；生产请用绝对路径）"
            )

    if problems:
        raise StartupEnvironmentError("；".join(problems))
    for item in warnings:
        log.info("启动路径解析：%s", item)
    return {
        "cwd": str(current_dir),
        "paths": resolved_paths,
        "warnings": warnings,
    }


__all__ = [
    "StartupEnvironmentError",
    "is_loopback_bind",
    "validate_startup_environment",
]
