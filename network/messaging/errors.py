"""统一消息层的可预期异常；业务可据此区分永久失败与临时故障。"""


class MessagingError(RuntimeError):
    """消息层基础异常。"""


class UnknownChannel(MessagingError):
    """主题没有声明式通道策略。"""


class RouteUnavailable(MessagingError):
    """所选通路未配置或当前不可用。"""


class CapabilityError(MessagingError):
    """通路能力不满足通道语义。"""


class PermanentMessageError(MessagingError):
    """毒消息：写入死信后确认，不再进行无意义重试。"""


class AcknowledgementError(MessagingError):
    """确认失败：消息保留在 PENDING，调用方必须看到错误。"""


class BackpressureError(MessagingError):
    """容量水位已满且无法安全回收；调用方必须降速或扩容，不得静默丢弃。"""
