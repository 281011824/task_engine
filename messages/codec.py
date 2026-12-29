"""ProtoBuf 消息编解码与信封校验。

统一约定：
- 所有跨模块/跨进程消息使用 ``messages/protocol.proto`` 定义的 ProtoBuf；
- 信封必须携带 ``protocol_version``、``message_id``、``topic``、``published_at``
  以及唯一的 ``payload``；
- 序列化使用 deterministic 模式，保证同一消息字节稳定，便于审计/测试；
- 编解码失败显式抛出 ``MessageCodecError``，不返回半成品或伪造数据。
"""

from __future__ import annotations

from typing import Any, Final, TypeVar, cast

from google.protobuf.message import DecodeError, Message

from task_engine.messages import protocol_pb2 as pb

PROTOCOL_VERSION: Final = 1
MAX_MESSAGE_BYTES: Final = 4 * 1024 * 1024

_TMessage = TypeVar("_TMessage", bound=Message)

_PAYLOAD_FIELDS: dict[type[Any], str] = {
    pb.MarketSnapshot: "market_snapshot",
    pb.TradingCommand: "trading_command",
    pb.MonitorStatus: "monitor_status",
}


class MessageCodecError(ValueError):
    """ProtoBuf 编解码/信封校验失败。"""


def encode_message(message: Message) -> bytes:
    """确定性地序列化单条 ProtoBuf 消息，并限制最大消息字节数。"""
    if not isinstance(message, Message):
        raise TypeError(f"expected protobuf Message, got {type(message).__name__}")
    data = message.SerializeToString(deterministic=True)
    if len(data) > MAX_MESSAGE_BYTES:
        raise MessageCodecError(
            f"encoded message too large: {len(data)} > {MAX_MESSAGE_BYTES}"
        )
    return data


def decode_message(data: bytes | bytearray, message_type: type[_TMessage]) -> _TMessage:
    """解析 ProtoBuf 消息；非法数据/截断数据 fail-loud。"""
    if not isinstance(data, (bytes, bytearray)):
        raise TypeError(f"data must be bytes, got {type(data).__name__}")
    if len(data) > MAX_MESSAGE_BYTES:
        raise MessageCodecError(
            f"encoded message too large: {len(data)} > {MAX_MESSAGE_BYTES}"
        )
    message = message_type()
    try:
        consumed = message.ParseFromString(bytes(data))
    except DecodeError as exc:
        raise MessageCodecError(f"invalid protobuf payload: {exc}") from exc
    if consumed != len(data):
        raise MessageCodecError(
            f"protobuf payload truncated: consumed={consumed}, total={len(data)}"
        )
    return cast(_TMessage, message)


def make_envelope(
    *,
    payload: Message,
    topic: str,
    message_id: str,
    published_at: str,
    protocol_version: int = PROTOCOL_VERSION,
) -> pb.MessageEnvelope:
    """构造统一消息信封；payload 类型必须在协议中注册。"""
    if not isinstance(topic, str) or not topic.strip():
        raise MessageCodecError("topic must be a non-empty string")
    if not isinstance(message_id, str) or not message_id.strip():
        raise MessageCodecError("message_id must be a non-empty string")
    if not isinstance(published_at, str) or not published_at.strip():
        raise MessageCodecError("published_at must be a non-empty string")
    if isinstance(protocol_version, bool) or not isinstance(protocol_version, int):
        raise TypeError("protocol_version must be int")
    if protocol_version != PROTOCOL_VERSION:
        raise MessageCodecError(
            f"unsupported protocol_version: {protocol_version} != {PROTOCOL_VERSION}"
        )
    field = _PAYLOAD_FIELDS.get(type(payload))
    if field is None:
        raise TypeError(f"unsupported payload type: {type(payload).__name__}")
    envelope = pb.MessageEnvelope(
        protocol_version=protocol_version,
        message_id=message_id,
        topic=topic,
        published_at=published_at,
    )
    getattr(envelope, field).CopyFrom(payload)
    return envelope


def payload_kind(envelope: Message) -> str | None:
    """返回信封当前承载的 payload 字段名；无 payload 时返回 None。"""
    if not isinstance(envelope, pb.MessageEnvelope):
        raise TypeError(f"expected MessageEnvelope, got {type(envelope).__name__}")
    return cast(str | None, envelope.WhichOneof("payload"))


def validate_envelope(envelope: Any) -> None:
    """校验信封必填字段与版本；不合法立即失败。"""
    if not isinstance(envelope, pb.MessageEnvelope):
        raise TypeError(f"expected MessageEnvelope, got {type(envelope).__name__}")
    if envelope.protocol_version != PROTOCOL_VERSION:
        raise MessageCodecError(
            f"unsupported protocol_version: {envelope.protocol_version} "
            f"!= {PROTOCOL_VERSION}"
        )
    for field_name in ("message_id", "topic", "published_at"):
        if not getattr(envelope, field_name):
            raise MessageCodecError(f"envelope missing required field: {field_name}")
    if payload_kind(envelope) is None:
        raise MessageCodecError("envelope missing payload")


def encode_envelope(envelope: pb.MessageEnvelope) -> bytes:
    validate_envelope(envelope)
    return encode_message(envelope)


def decode_envelope(data: bytes | bytearray) -> pb.MessageEnvelope:
    envelope = cast(pb.MessageEnvelope, decode_message(data, pb.MessageEnvelope))
    validate_envelope(envelope)
    return envelope


__all__ = [
    "MAX_MESSAGE_BYTES",
    "MessageCodecError",
    "PROTOCOL_VERSION",
    "decode_envelope",
    "decode_message",
    "encode_envelope",
    "encode_message",
    "make_envelope",
    "payload_kind",
    "validate_envelope",
]
