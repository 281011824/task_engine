"""跨进程数据面指标：上报契约、归一化与去重聚合。

为什么需要这一层：

* 每个 project 是独立进程，各自持有 ``MessageBus``；引擎控制面只看到自己的
  通道，直接按 topic 合并会把「同一 topic 的多个实例」加成一个数，看起来像
  吞吐翻倍，实际是重复计数。
* 因此聚合键必须是 ``实例 + 代际 + topic``；``totals`` 只对唯一键求和，并显式
  给出贡献来源数。键冲突不静默覆盖，而是标记 ``complete=False``。

上报契约（心跳 ``messaging`` 字段）::

    {"channels": [
        {"topic": "market.tick", "backend": "nng",
         "pending": 0, "retries": 2, "dead_letters": 0}
    ]}

计数器可省略（表示该后端不提供该指标），但出现时必须是 >= 0 的整数。
"""

from __future__ import annotations

from typing import Any

CONTRACT_VERSION = 1
MAX_CHANNELS = 64
COUNTERS = ("pending", "retries", "dead_letters")
_CHANNEL_KEYS = frozenset({"topic", "backend", *COUNTERS})
_REPORT_KEYS = frozenset({"channels", "contract_version"})
#: 适配器状态里不同后端使用的同义字段；只取真实存在的数值，不补 0
_PENDING_KEYS = ("pending", "queue_depth")
_RETRY_KEYS = ("retries", "failures")


def _clean_topic(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("channel.topic must be a string")
    topic = value.strip()
    if not topic or any(char.isspace() for char in topic):
        raise ValueError(f"invalid topic: {value!r}")
    return topic


def _clean_counter(value: Any, *, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if value < 0:
        raise ValueError(f"{field} must be >= 0, got {value}")
    return value


def parse_report(payload: Any) -> dict[str, Any]:
    """校验并归一化一次数据面上报；非法输入直接抛 ValueError（fail-closed）。"""
    if not isinstance(payload, dict):
        raise ValueError("messaging report must be an object")
    unknown = set(payload) - _REPORT_KEYS
    if unknown:
        raise ValueError(f"unknown messaging report fields: {sorted(unknown)}")
    version = payload.get("contract_version", CONTRACT_VERSION)
    if version != CONTRACT_VERSION:
        raise ValueError(
            f"unsupported messaging report version: {version!r} "
            f"(expected {CONTRACT_VERSION})"
        )
    channels = payload.get("channels")
    if not isinstance(channels, list):
        raise ValueError("messaging report requires a channels list")
    if len(channels) > MAX_CHANNELS:
        raise ValueError(
            f"too many channels in one report ({len(channels)}>{MAX_CHANNELS})"
        )
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for index, item in enumerate(channels):
        if not isinstance(item, dict):
            raise ValueError(f"channel[{index}] must be an object")
        unknown_keys = set(item) - _CHANNEL_KEYS
        if unknown_keys:
            raise ValueError(
                f"channel[{index}] has unknown fields: {sorted(unknown_keys)}"
            )
        topic = _clean_topic(item.get("topic"))
        if topic in seen:
            raise ValueError(f"duplicate topic in one report: {topic!r}")
        seen.add(topic)
        backend = item.get("backend")
        if not isinstance(backend, str) or not backend.strip():
            raise ValueError(f"channel[{index}].backend must be a non-empty string")
        row: dict[str, Any] = {"topic": topic, "backend": backend.strip().lower()}
        for counter in COUNTERS:
            if counter in item:
                row[counter] = _clean_counter(
                    item[counter], field=f"channel[{index}].{counter}"
                )
        cleaned.append(row)
    return {"contract_version": CONTRACT_VERSION, "channels": cleaned}


def _sum_first(subscriptions: list[Any], keys: tuple[str, ...]) -> int | None:
    total: int | None = None
    for item in subscriptions:
        if not isinstance(item, dict):
            continue
        for key in keys:
            value = item.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                total = (total or 0) + value
                break
    return total


def summarize_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """把本进程 ``MessageBus.snapshot()`` 压成上报契约。

    只搬运适配器真实暴露的计数：拿不到就省略该字段，而不是用 0 冒充。
    """
    channels: list[dict[str, Any]] = []
    for channel in snapshot.get("channels") or []:
        if not isinstance(channel, dict):
            continue
        metrics = channel.get("metrics")
        if not isinstance(metrics, dict):
            continue
        subscriptions = metrics.get("subscriptions")
        if not isinstance(subscriptions, list):
            subscriptions = []
        row: dict[str, Any] = {
            "topic": _clean_topic(channel.get("topic")),
            "backend": str(channel.get("selected_backend") or "unknown"),
        }
        pending = _sum_first(subscriptions, _PENDING_KEYS)
        retries = _sum_first(subscriptions, _RETRY_KEYS)
        dead = _sum_first(subscriptions, ("dead_letters",))
        if pending is not None:
            row["pending"] = pending
        if retries is not None:
            row["retries"] = retries
        if dead is not None:
            row["dead_letters"] = dead
        channels.append(row)
    return {"contract_version": CONTRACT_VERSION, "channels": channels}


def aggregate(
    tasks: list[dict[str, Any]],
    *,
    engine_channels: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """按「实例 + 代际 + topic」唯一键聚合；键冲突显式暴露，不覆盖不吞掉。"""
    rows: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []
    instances: list[dict[str, Any]] = []
    stale_instances: list[str] = []

    for task in tasks:
        instance_id = str(task.get("task_id") or "")
        if not instance_id:
            continue
        generation = int(task.get("generation") or 0)
        report = task.get("data_plane")
        reported_at = task.get("data_plane_reported_at")
        channels: list[dict[str, Any]] = []
        if isinstance(report, dict):
            channels = report.get("channels") or []
        elif report is not None:
            stale_instances.append(instance_id)
            continue
        instances.append(
            {
                "instance_id": instance_id,
                "name": str(task.get("name") or ""),
                "generation": generation,
                "target_generation": generation,
                "status": str(task.get("status") or ""),
                "alive": bool(task.get("alive")),
                "reported_at": reported_at,
                "report_age_seconds": task.get("heartbeat_age_seconds")
                if reported_at is not None
                else None,
                "channels": len(channels),
            }
        )
        for channel in channels:
            topic = str(channel.get("topic") or "")
            if not topic:
                continue
            key = f"{instance_id}#{generation}|{topic}"
            row: dict[str, Any] = {
                "metric_key": key,
                "instance_id": instance_id,
                "name": str(task.get("name") or ""),
                "generation": generation,
                "topic": topic,
                "backend": str(channel.get("backend") or ""),
                "counters": {
                    name: channel[name] for name in COUNTERS if name in channel
                },
            }
            if key in rows:
                # 同一唯一键出现两次说明聚合输入被重复喂入；不静默覆盖
                duplicates.append(key)
                continue
            rows[key] = row

    engine_rows: list[dict[str, Any]] = []
    for channel in engine_channels or []:
        topic = str(channel.get("topic") or "")
        if not topic:
            continue
        key = f"engine#0|{topic}"
        row = {
            "metric_key": key,
            "instance_id": "engine",
            "name": "engine",
            "generation": 0,
            "topic": topic,
            "backend": str(channel.get("backend") or ""),
            "counters": {name: channel[name] for name in COUNTERS if name in channel},
        }
        if key in rows:
            duplicates.append(key)
            continue
        rows[key] = row
        engine_rows.append(row)

    totals: dict[str, dict[str, Any]] = {}
    for row in rows.values():
        entry = totals.setdefault(row["topic"], {"sources": 0})
        entry["sources"] += 1
        for name in COUNTERS:
            if name in row["counters"]:
                entry[name] = entry.get(name, 0) + row["counters"][name]

    return {
        "contract_version": CONTRACT_VERSION,
        "complete": not duplicates and not stale_instances,
        "instances": sorted(instances, key=lambda item: item["instance_id"]),
        "channels": sorted(rows.values(), key=lambda item: item["metric_key"]),
        "totals": {topic: totals[topic] for topic in sorted(totals)},
        "duplicate_keys": sorted(set(duplicates)),
        "stale_instances": sorted(set(stale_instances)),
    }


__all__ = [
    "CONTRACT_VERSION",
    "COUNTERS",
    "MAX_CHANNELS",
    "aggregate",
    "parse_report",
    "summarize_snapshot",
]
