"""声明式 JSON 配置；仅在系统边界做结构与取值校验。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from task_engine.messages.compat import normalize_protocol_options
from task_engine.network.messaging.adapters.nng import LocalAdapter, NngAdapter
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.bus import MessageBus
from task_engine.network.messaging.errors import CapabilityError, RouteUnavailable
from task_engine.network.messaging.policy import (
    Backend,
    ChannelPolicy,
    Guarantee,
    Scope,
    is_critical_topic,
)


def read_config(path: str | Path) -> dict[str, Any]:
    """读取并解析消息总线 JSON 配置；文件/JSON 非法时显式抛错。"""
    config_path = Path(path)
    with config_path.open(encoding="utf-8") as handle:
        raw = json.load(handle)
    if not isinstance(raw, dict):
        raise ValueError("messaging config must be a JSON object")
    channels = raw.get("channels")
    if not isinstance(channels, list) or not channels:
        raise ValueError("messaging config requires a non-empty channels list")
    for index, channel in enumerate(channels):
        if not isinstance(channel, dict):
            raise ValueError(f"channels[{index}] must be an object")
        unknown = set(channel) - {"topic", "guarantee", "scope", "backend"}
        if unknown:
            raise ValueError(f"channels[{index}] unknown keys: {sorted(unknown)}")
        topic = str(channel.get("topic", ""))
        if is_critical_topic(topic):
            guarantee = str(channel.get("guarantee", "realtime")).lower()
            if guarantee != Guarantee.RELIABLE.value:
                raise CapabilityError(
                    f"{topic}: 关键业务通道强制 guarantee=reliable（Redis Stream），"
                    f"当前为 {guarantee}"
                )
            backend = str(channel.get("backend", "auto")).lower()
            if backend not in (Backend.AUTO.value, Backend.REDIS.value):
                raise CapabilityError(
                    f"{topic}: 关键业务通道 backend 只能是 auto/redis，不能是 {backend}"
                )
    protocol, protocol_overrides = normalize_protocol_options(
        raw.get("protocol", "json"), raw.get("protocol_overrides")
    )
    if protocol == "protobuf.v1" or protocol_overrides:
        # 迁移期仅做显式声明校验；旧 JSON 入口在兼容窗口内保持可用
        raw["protocol"] = protocol
        raw["protocol_overrides"] = protocol_overrides
    return raw


def _selection(policy: ChannelPolicy, requested: Backend) -> Backend:
    if requested == Backend.AUTO:
        return Backend.REDIS if policy.guarantee == Guarantee.RELIABLE else Backend.NNG
    if policy.guarantee == Guarantee.RELIABLE and requested != Backend.REDIS:
        raise CapabilityError(
            f"{policy.topic}: RELIABLE 手动通路只能是 redis，不能降级到 {requested.value}"
        )
    if requested == Backend.LOCAL and policy.scope != Scope.IN_PROCESS:
        raise CapabilityError(f"{policy.topic}: local 仅允许 in_process")
    return requested


def _parse_channel_policies(
    raw: dict[str, Any],
) -> tuple[list[ChannelPolicy], dict[str, str], set[Backend]]:
    """解析通道策略、后端覆盖与最终选中的后端集合（关键通道强制 RELIABLE）。"""
    policies: list[ChannelPolicy] = []
    overrides: dict[str, str] = {}
    selected: set[Backend] = set()
    for item in raw["channels"]:
        policy = ChannelPolicy(
            topic=str(item.get("topic", "")),
            guarantee=Guarantee(str(item.get("guarantee", "realtime")).lower()),
            scope=Scope(str(item.get("scope", "cross_process")).lower()),
        )
        if is_critical_topic(policy.topic) and policy.guarantee != Guarantee.RELIABLE:
            raise CapabilityError(
                f"{policy.topic}: 关键业务通道强制 RELIABLE Redis Stream，"
                f"禁止声明为 {policy.guarantee.value}"
            )
        requested = Backend(str(item.get("backend", "auto")).lower())
        policies.append(policy)
        overrides[policy.topic] = requested.value
        selected.add(_selection(policy, requested))
    return policies, overrides, selected


def _build_default_adapters(
    raw: dict[str, Any],
    selected: set[Backend],
    protocol: str,
    protocol_overrides: dict[str, str],
) -> dict[str, Any]:
    """按所选后端创建默认适配器；任一失败时关闭已建适配器并原样上抛。"""
    available: dict[str, Any] = {}
    try:
        if Backend.NNG in selected:
            settings = raw.get("nng", {})
            if not isinstance(settings, dict):
                raise ValueError("nng settings must be an object")
            available[Backend.NNG.value] = NngAdapter(
                pub_address=str(settings.get("pub_address", "")),
                sub_address=str(settings.get("sub_address", "")),
                protocol=protocol,
                protocol_overrides=protocol_overrides,
            )
        if Backend.REDIS in selected:
            settings = raw.get("redis", {})
            if not isinstance(settings, dict):
                raise ValueError("redis settings must be an object")
            options = {
                key: settings[key]
                for key in (
                    "url",
                    "stream_prefix",
                    "group",
                    "consumer_name",
                    "maxlen",
                    "dead_letter_maxlen",
                    "max_delivery",
                    "claim_min_idle_ms",
                    "claim_interval",
                )
                if key in settings
            }
            options["protocol"] = protocol
            options["protocol_overrides"] = protocol_overrides
            available[Backend.REDIS.value] = RedisStreamAdapter(**options)
        if Backend.LOCAL in selected:
            available[Backend.LOCAL.value] = LocalAdapter(
                protocol=protocol,
                protocol_overrides=protocol_overrides,
            )
    except Exception:
        for adapter in available.values():
            adapter.close()
        raise
    return available


def create_bus(
    raw: dict[str, Any], *, adapters: dict[str, Any] | None = None
) -> MessageBus:
    """根据配置创建总线：校验关键通道强制 RELIABLE 并装配后端适配器。"""
    policies, overrides, selected = _parse_channel_policies(raw)
    available = dict(adapters or {})
    protocol, protocol_overrides = normalize_protocol_options(
        raw.get("protocol", "json"), raw.get("protocol_overrides")
    )
    if adapters is None:
        available = _build_default_adapters(raw, selected, protocol, protocol_overrides)
    missing = [item.value for item in selected if item.value not in available]
    if missing:
        raise RouteUnavailable(f"以下所选通路未配置：{sorted(missing)}")
    return MessageBus(policies, available, overrides=overrides)


def load_bus(path: str | Path) -> MessageBus:
    """从 JSON 配置文件加载并创建消息总线。"""
    return create_bus(read_config(path))


def validate_backend_config(raw: dict[str, Any], backend: str) -> None:
    """校验下一代通路声明；当前代际无需提前创建它的网络连接。"""
    selected = Backend(str(backend).lower())
    if selected == Backend.NNG:
        settings = raw.get("nng", {})
        if not isinstance(settings, dict) or not (
            str(settings.get("pub_address", "")).strip()
            or str(settings.get("sub_address", "")).strip()
        ):
            raise RouteUnavailable("下一代 NNG 通路需要 pub_address 或 sub_address")
    elif selected == Backend.REDIS:
        settings = raw.get("redis", {})
        if not isinstance(settings, dict) or not str(settings.get("url", "")).strip():
            raise RouteUnavailable("下一代 Redis 通路需要 url")


def persist_override(path: str | Path, topic: str, backend: str) -> dict[str, Any]:
    """原子更新配置文件；运行中通道仍使用旧代际，重启后才读取此值。"""
    config_path = Path(path)
    raw = read_config(config_path)
    requested = Backend(str(backend).lower()).value
    for channel in raw["channels"]:
        if channel.get("topic") == topic:
            policy = ChannelPolicy(
                topic=topic,
                guarantee=Guarantee(str(channel.get("guarantee", "realtime")).lower()),
                scope=Scope(str(channel.get("scope", "cross_process")).lower()),
            )
            _selection(policy, Backend(requested))
            channel["backend"] = requested
            break
    else:
        raise KeyError(topic)
    temporary = config_path.with_name(f".{config_path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(raw, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, config_path)
    return raw
