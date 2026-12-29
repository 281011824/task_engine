"""确定性路由：AUTO 只看 Guarantee，手动覆盖仍受能力约束。"""

from __future__ import annotations

import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from task_engine.network.messaging.errors import (
    CapabilityError,
    RouteUnavailable,
    UnknownChannel,
)
from task_engine.network.messaging.policy import (
    LOCAL_CAPABILITIES,
    NNG_CAPABILITIES,
    REDIS_CAPABILITIES,
    Backend,
    Capabilities,
    ChannelPolicy,
    Guarantee,
    Scope,
    delivery_sla,
    is_critical_topic,
)


@dataclass(frozen=True)
class RouteDecision:
    """路由判决：请求后端与实际选中后端及策略快照。"""

    policy: ChannelPolicy
    requested: Backend
    selected: Backend
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.policy.to_dict(),
            "requested_backend": self.requested.value,
            "selected_backend": self.selected.value,
            "reason": self.reason,
            "delivery_sla": delivery_sla(self.policy.guarantee),
        }


class Router:
    """按策略与能力把 topic 路由到 NNG/Redis/local 后端。"""

    def __init__(
        self,
        policies: Iterable[ChannelPolicy],
        capabilities: Mapping[str, Capabilities],
        *,
        overrides: Mapping[str, str] | None = None,
    ) -> None:
        self._policies: dict[str, ChannelPolicy] = {}
        for policy in policies:
            if policy.topic in self._policies:
                raise ValueError(f"duplicate channel policy: {policy.topic}")
            if (
                is_critical_topic(policy.topic)
                and policy.guarantee != Guarantee.RELIABLE
            ):
                raise CapabilityError(
                    f"{policy.topic}: 关键业务通道强制 RELIABLE Redis Stream，"
                    f"禁止声明为 {policy.guarantee.value}"
                )
            self._policies[policy.topic] = policy
        self._capabilities = dict(capabilities)
        self._overrides = dict(overrides or {})
        self._pending: dict[str, Backend] = {}
        self._decisions: dict[str, RouteDecision] = {}
        self._lock = threading.RLock()
        for topic, policy in self._policies.items():
            raw_requested = self._overrides.get(topic, Backend.AUTO.value)
            requested = Backend(
                raw_requested.value
                if isinstance(raw_requested, Backend)
                else str(raw_requested).lower()
            )
            self._decisions[topic] = self._decide(policy, requested)

    def _decide(
        self,
        policy: ChannelPolicy,
        requested: Backend,
        *,
        require_configured: bool = True,
    ) -> RouteDecision:
        if requested == Backend.AUTO:
            selected = (
                Backend.REDIS if policy.guarantee == Guarantee.RELIABLE else Backend.NNG
            )
            reason = f"AUTO: {policy.guarantee.value} -> {selected.value}"
        else:
            selected = requested
            reason = f"manual override: {requested.value}"
        if selected == Backend.LOCAL and (
            requested != Backend.LOCAL or policy.scope != Scope.IN_PROCESS
        ):
            raise CapabilityError(
                f"{policy.topic}: local 只允许显式用于 in_process 兼容通道"
            )
        capabilities = self._capabilities.get(selected.value)
        if capabilities is None:
            if require_configured:
                raise RouteUnavailable(
                    f"{policy.topic}: 通路 {selected.value} 未配置，不做降级"
                )
            capabilities = {
                Backend.NNG.value: NNG_CAPABILITIES,
                Backend.REDIS.value: REDIS_CAPABILITIES,
                Backend.LOCAL.value: LOCAL_CAPABILITIES,
            }[selected.value]
        if policy.guarantee == Guarantee.RELIABLE and not capabilities.reliable:
            raise CapabilityError(
                f"{policy.topic}: RELIABLE 不能使用 {selected.value}；只允许可靠通路"
            )
        if policy.guarantee == Guarantee.REALTIME and not capabilities.realtime:
            raise CapabilityError(f"{policy.topic}: {selected.value} 不支持 REALTIME")
        if policy.scope == Scope.CROSS_PROCESS and not capabilities.cross_process:
            raise CapabilityError(f"{policy.topic}: {selected.value} 不支持跨进程")
        return RouteDecision(policy, requested, selected, reason)

    def decision(self, topic: str) -> RouteDecision:
        with self._lock:
            try:
                return self._decisions[topic]
            except KeyError:
                raise UnknownChannel(f"未声明消息通道：{topic}") from None

    def validate_override(self, topic: str, backend: str) -> RouteDecision:
        decision = self.decision(topic)
        raw_backend = backend.value if isinstance(backend, Backend) else str(backend)
        return self._decide(
            decision.policy, Backend(raw_backend.lower()), require_configured=False
        )

    def stage_override(self, topic: str, backend: str) -> dict[str, Any]:
        """只暂存下一代路由；当前发布/订阅代际保持完全一致。"""
        decision = self.decision(topic)
        candidate = self.validate_override(topic, backend)
        requested = candidate.requested
        with self._lock:
            if requested == decision.requested:
                self._pending.pop(topic, None)
            else:
                self._pending[topic] = requested
        return self.explain(topic) | {
            "pending_selected_backend": candidate.selected.value,
            "restart_required": requested != decision.requested,
        }

    def explain(self, topic: str) -> dict[str, Any]:
        decision = self.decision(topic)
        with self._lock:
            pending = self._pending.get(topic)
        result = decision.to_dict()
        result["pending_backend"] = pending.value if pending is not None else None
        result["restart_required"] = pending is not None
        if pending is not None:
            result["pending_selected_backend"] = self._decide(
                decision.policy, pending, require_configured=False
            ).selected.value
        return result

    def channels(self) -> list[dict[str, Any]]:
        return [self.explain(topic) for topic in sorted(self._policies)]
