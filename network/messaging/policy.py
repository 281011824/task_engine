"""通道语义与后端能力；路由只读取这些声明，不检查 topic 内容或负载。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Guarantee(str, Enum):
    REALTIME = "realtime"
    RELIABLE = "reliable"


class Scope(str, Enum):
    IN_PROCESS = "in_process"
    CROSS_PROCESS = "cross_process"


class Backend(str, Enum):
    AUTO = "auto"
    NNG = "nng"
    REDIS = "redis"
    LOCAL = "local"  # 仅既有进程内项目兼容；AUTO 永不选择它


@dataclass(frozen=True)
class ChannelPolicy:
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
