"""跨模块/跨进程通信消息协议（ProtoBuf 单一真源）。

协议定义位于 ``protocol.proto``，Python 绑定为 ``protocol_pb2.py``。
后续新增协议必须在本目录维护并重新生成绑定；不得在业务模块内另起协议格式。
"""

from task_engine.messages.codec import (
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    MessageCodecError,
    decode_envelope,
    decode_message,
    encode_envelope,
    encode_message,
    make_envelope,
    payload_kind,
    validate_envelope,
)
from task_engine.messages.protocol_pb2 import (
    CommandAction,
    MarketSnapshot,
    MessageEnvelope,
    MonitorLevel,
    MonitorStatus,
    OrderType,
    Side,
    TradingCommand,
)

__all__ = [
    "MAX_MESSAGE_BYTES",
    "PROTOCOL_VERSION",
    "CommandAction",
    "MarketSnapshot",
    "MessageCodecError",
    "MessageEnvelope",
    "MonitorLevel",
    "MonitorStatus",
    "OrderType",
    "Side",
    "TradingCommand",
    "decode_envelope",
    "decode_message",
    "encode_envelope",
    "encode_message",
    "make_envelope",
    "payload_kind",
    "validate_envelope",
]
