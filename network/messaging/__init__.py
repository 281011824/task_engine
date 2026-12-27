"""统一消息门面公共 API。"""

from task_engine.network.messaging.api import Message, PublishReceipt, Subscription
from task_engine.network.messaging.bus import MessageBus
from task_engine.network.messaging.errors import (
    AcknowledgementError,
    BackpressureError,
    CapabilityError,
    MessagingError,
    PermanentMessageError,
    RouteUnavailable,
    UnknownChannel,
)
from task_engine.network.messaging.policy import (
    Backend,
    Capabilities,
    ChannelPolicy,
    Guarantee,
    Scope,
)

__all__ = [
    "AcknowledgementError",
    "Backend",
    "BackpressureError",
    "Capabilities",
    "CapabilityError",
    "ChannelPolicy",
    "Guarantee",
    "Message",
    "MessageBus",
    "MessagingError",
    "PermanentMessageError",
    "PublishReceipt",
    "RouteUnavailable",
    "Scope",
    "Subscription",
    "UnknownChannel",
]
