"""任务等级定义。

四个等级按重要程度递增：low < normal < high < emg。
API 使用 level 表达业务语义，内部仍用整数 priority 排序，便于兼容自定义优先级。
"""

from __future__ import annotations

TASK_LEVELS = ("low", "normal", "high", "emg")
DEFAULT_LEVEL = "normal"

LEVEL_PRIORITY: dict[str, int] = {
    "low": 10,
    "normal": 0,
    "high": 20,
    "emg": 30,
}


def normalize_level(level: object) -> str:
    if not isinstance(level, str):
        raise ValueError("level must be a string")
    normalized = level.strip().lower()
    if normalized not in LEVEL_PRIORITY:
        raise ValueError(
            f"level must be one of {', '.join(TASK_LEVELS)}, got {level!r}"
        )
    return normalized


def priority_for_level(level: object) -> int:
    return LEVEL_PRIORITY[normalize_level(level)]


def level_for_priority(priority: int) -> str:
    """把旧版整数优先级映射到等级（用于兼容未传 level 的调用）。

    显式 level 始终以 LEVEL_PRIORITY 为准；这里只处理历史 priority：
    >=30 emg、>=20 high、1..19 low、<=0 normal。
    """
    if priority >= LEVEL_PRIORITY["emg"]:
        return "emg"
    if priority >= LEVEL_PRIORITY["high"]:
        return "high"
    if priority >= 1:
        return "low"
    return DEFAULT_LEVEL
