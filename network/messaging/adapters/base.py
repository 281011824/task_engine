"""内部适配器契约；业务模块不得依赖此包。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from task_engine.core.delivery.inbox_guard import InboxGuard
from task_engine.network.messaging.api import Message, PublishReceipt, Subscription
from task_engine.network.messaging.policy import Capabilities, ChannelPolicy


class Adapter(Protocol):
    """消息总线后端适配器协议：声明能力、发布/订阅与统计接口。"""

    backend: str
    capabilities: Capabilities

    def publish(self, message: Message) -> PublishReceipt: ...

    def subscribe(
        self,
        policy: ChannelPolicy,
        *,
        consumer_name: str = "",
        inbox: InboxGuard | None = None,
    ) -> Subscription: ...

    def can_publish(self) -> bool: ...

    def health(self) -> dict[str, Any]: ...

    def status(self) -> dict[str, Any]: ...

    def close(self) -> None: ...


AdapterMap = Mapping[str, Adapter]
