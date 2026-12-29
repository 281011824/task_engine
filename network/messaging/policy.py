"""通道语义与后端能力；路由只读取这些声明，不检查 topic 内容或负载。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any

CRITICAL_TOPIC_PREFIXES = (
    "trading.",
    "trade.",
    "order.",
    "orders.",
    "command.",
    "commands.",
)
CRITICAL_TOPICS = frozenset({"task_engine.run_requests"})


def is_critical_topic(topic: str) -> bool:
    """关键业务主题必须走 RELIABLE Redis Stream，禁止被配置成允许丢失链路。"""
    return topic in CRITICAL_TOPICS or any(
        topic.startswith(prefix) for prefix in CRITICAL_TOPIC_PREFIXES
    )


def delivery_sla(guarantee: Guarantee) -> dict[str, Any]:
    """返回通道投递语义/SLA 声明，供路由决策与快照统一展示。"""
    if guarantee == Guarantee.RELIABLE:
        return {
            "delivery": "at_least_once",
            "allowed_loss": False,
            "duplicates": "possible; consumer must dedupe/idempotent",
            "ordering": "per_stream_fifo; cross_retry_or_multi_instance ordering not guaranteed",
            "loss_sla": "no loss after publish accepted; requires Redis Stream >=6.2, XACK/PENDING handling and business idempotency",
        }
    return {
        "delivery": "at_most_once_best_effort",
        "allowed_loss": True,
        "duplicates": "none_guaranteed",
        "ordering": "not_guaranteed",
        "loss_sla": "loss allowed: NNG/EventBus is not persisted; crash, slow subscriber or disconnect may drop messages",
    }


class Guarantee(str, Enum):
    """通道交付语义：实时（尽力而为）或可靠（持久）。"""

    REALTIME = "realtime"
    RELIABLE = "reliable"


class Scope(str, Enum):
    """通道作用域：进程内或跨进程。"""

    IN_PROCESS = "in_process"
    CROSS_PROCESS = "cross_process"


class Backend(str, Enum):
    """消息后端选择：auto/nng/redis/local。"""

    AUTO = "auto"
    NNG = "nng"
    REDIS = "redis"
    LOCAL = "local"  # 仅既有进程内项目兼容；AUTO 永不选择它


@dataclass(frozen=True)
class ChannelPolicy:
    """单 topic 的交付语义、作用域与后端策略声明。"""

    topic: str
    guarantee: Guarantee = Guarantee.REALTIME
    scope: Scope = Scope.CROSS_PROCESS

    def __post_init__(self) -> None:
        if not self.topic or any(char.isspace() for char in self.topic):
            raise ValueError(f"invalid channel topic: {self.topic!r}")
        guarantee = (
            self.guarantee.value
            if isinstance(self.guarantee, Guarantee)
            else str(self.guarantee)
        )
        scope = self.scope.value if isinstance(self.scope, Scope) else str(self.scope)
        object.__setattr__(self, "guarantee", Guarantee(guarantee.lower()))
        object.__setattr__(self, "scope", Scope(scope.lower()))

    def to_dict(self) -> dict[str, str]:
        return {
            "topic": self.topic,
            "guarantee": self.guarantee.value,
            "scope": self.scope.value,
        }


@dataclass(frozen=True)
class Capabilities:
    """消息后端能力声明：是否支持实时/可靠/跨进程。"""

    realtime: bool
    reliable: bool
    cross_process: bool
    consumer_groups: bool
    replay: bool


NNG_CAPABILITIES = Capabilities(
    realtime=True,
    reliable=False,
    cross_process=True,
    consumer_groups=False,
    replay=False,
)
REDIS_CAPABILITIES = Capabilities(
    realtime=True,
    reliable=True,
    cross_process=True,
    consumer_groups=True,
    replay=True,
)
LOCAL_CAPABILITIES = Capabilities(
    realtime=True,
    reliable=False,
    cross_process=False,
    consumer_groups=False,
    replay=False,
)
