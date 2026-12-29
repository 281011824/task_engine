"""Redis 版本基线与回退路径的统一口径。

生产部署基线为 **Redis 7.2**；6.0.x 仅作为保留回退路径，且必须通过实际能力探针
（XAUTOCLAIM 或 XPENDING+XCLAIM）后才能降级，不能仅凭版本字符串放行。
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

REDIS_BASELINE = (7, 2)
REDIS_FALLBACK_FLOOR = (6, 0)


def parse_redis_version(version: str) -> tuple[int, int] | None:
    """解析 ``major.minor``；无法解析返回 ``None``。"""
    parts = str(version or "").strip().split(".")
    if len(parts) < 2:
        return None
    try:
        return int(parts[0]), int(parts[1])
    except ValueError:
        logger.debug("redis_compat: unparsable version %r", version)
        return None


def classify_redis_version(version: str) -> str:
    """返回 baseline / legacy_fallback / unsupported / unknown。"""
    parsed = parse_redis_version(version)
    if parsed is None:
        return "unknown"
    if parsed >= REDIS_BASELINE:
        return "baseline"
    if parsed >= REDIS_FALLBACK_FLOOR:
        return "legacy_fallback"
    return "unsupported"


def redis_version_note(version: str) -> str:
    """统一的版本说明，用于日志与 fail-closed 错误信息。"""
    raw = str(version or "").strip() or "unknown"
    category = classify_redis_version(raw)
    if category == "baseline":
        return f"Redis {raw}（生产基线 {REDIS_BASELINE[0]}.{REDIS_BASELINE[1]}）"
    if category == "legacy_fallback":
        return (
            f"Redis {raw}（低于生产基线 {REDIS_BASELINE[0]}.{REDIS_BASELINE[1]}，"
            "仅保留 6.0 回退路径：必须通过能力探针后才能降级运行）"
        )
    if category == "unsupported":
        return (
            f"Redis {raw}（低于回退下限 {REDIS_FALLBACK_FLOOR[0]}."
            f"{REDIS_FALLBACK_FLOOR[1]}，不属于 {REDIS_BASELINE[0]}."
            f"{REDIS_BASELINE[1]} 基线/6.0 回退路径，请升级）"
        )
    return (
        f"Redis {raw}（无法解析版本；生产基线 {REDIS_BASELINE[0]}.{REDIS_BASELINE[1]}）"
    )


__all__ = [
    "REDIS_BASELINE",
    "REDIS_FALLBACK_FLOOR",
    "classify_redis_version",
    "parse_redis_version",
    "redis_version_note",
]
