"""UTC 时间工具（毫秒精度 ISO 8601）。"""

from __future__ import annotations

from datetime import datetime, timezone


def utc_now() -> str:
    """当前 UTC 时间，ISO 8601 毫秒精度，以 ``Z`` 结尾。"""
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def utc_ms_now() -> str:
    """兼容旧命名：毫秒级 UTC 时间戳（ISO 8601）。"""
    return utc_now()


__all__ = ["utc_ms_now", "utc_now"]
