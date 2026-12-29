"""既有 JSON 协议与 messages/ ProtoBuf 的兼容适配层（M-P2-02 起步）。

目标：
- legacy JSON 与 ``protobuf.v1`` 双轨并存，字段映射显式且 fail-loud；
- 未知协议版本/能力/字段/枚举不得静默降级；
- JSON 输出确定性强，可做 golden 回归与灰度切换。

本模块仅负责协议编解码/协商，不修改现有 HTTP/Redis/NNG 业务语义；旧 JSON
入口在兼容窗口内保持可用，新入口可显式选择 ``protobuf.v1``。
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from typing import Any, Final, cast

from google.protobuf.message import Message

from task_engine.messages import protocol_pb2 as pb
from task_engine.messages.codec import (
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    MessageCodecError,
    decode_envelope,
    encode_envelope,
    validate_envelope,
)

PROTOCOL_JSON: Final = "json"
PROTOCOL_PROTOBUF_V1: Final = "protobuf.v1"
SUPPORTED_PROTOCOLS: Final = (PROTOCOL_PROTOBUF_V1, PROTOCOL_JSON)

_ENVELOPE_FIELDS: Final = frozenset(
    {"protocol_version", "message_id", "topic", "published_at", "payload"}
)
_MARKET_FIELDS: Final = frozenset(
    {
        "message_id",
        "symbol",
        "price",
        "ts_engine",
        "ts_exchange",
        "ts_exchange_ms",
        "source",
        "bid",
        "ask",
        "volume",
    }
)
_TRADING_FIELDS: Final = frozenset(
    {
        "message_id",
        "command_id",
        "intent_id",
        "rule_id",
        "client_order_id",
        "account",
        "symbol",
        "side",
        "qty",
        "order_type",
        "limit_price",
        "trigger_price",
        "reason",
        "ts_engine",
        "ts_exchange",
        "dry_run",
        "action",
    }
)
_MONITOR_FIELDS: Final = frozenset(
    {
        "message_id",
        "instance_id",
        "service_name",
        "status",
        "healthy",
        "ts_engine",
        "cpu_percent",
        "memory_bytes",
        "queue_depth",
        "error_count",
        "labels",
        "level",
    }
)
_JSON_PAYLOAD_TYPES: Final = {
    "market_snapshot": _MARKET_FIELDS,
    "trading_command": _TRADING_FIELDS,
    "monitor_status": _MONITOR_FIELDS,
}


class ProtocolNegotiationError(ValueError):
    """协议版本/能力协商失败（未知或不支持的协议，不静默降级）。"""


class ProtocolCompatError(ValueError):
    """JSON ↔ ProtoBuf 字段映射/校验失败。"""


def _parse_protocols(offered: str | Iterable[str] | None) -> set[str]:
    if offered is None:
        return set()
    if isinstance(offered, str):
        raw = [item.strip() for item in offered.split(",")]
    else:
        raw = [str(item).strip() for item in offered]
    return {item for item in raw if item}


def negotiate_protocol(
    offered: str | Iterable[str] | None,
    *,
    allow_legacy_json: bool = True,
) -> str:
    """协商协议：优先 protobuf.v1，其次显式 json；未知能力 fail-loud。"""
    tokens = _parse_protocols(offered)
    if not tokens:
        raise ProtocolNegotiationError(
            "no protocol capability offered; expected one of: "
            + ", ".join(SUPPORTED_PROTOCOLS)
        )
    unknown = tokens - set(SUPPORTED_PROTOCOLS)
    if PROTOCOL_PROTOBUF_V1 in tokens:
        return PROTOCOL_PROTOBUF_V1
    if PROTOCOL_JSON in tokens and allow_legacy_json:
        return PROTOCOL_JSON
    raise ProtocolNegotiationError(
        "no mutually supported protocol; offered="
        f"{sorted(tokens)}, supported={list(SUPPORTED_PROTOCOLS)}, "
        f"allow_legacy_json={allow_legacy_json}, unknown={sorted(unknown)}"
    )


def select_topic_protocol(
    topic: str,
    offered: str | Iterable[str] | None,
    *,
    overrides: Mapping[str, str] | None = None,
    allow_legacy_json: bool = True,
) -> str:
    """按 topic 灰度/回滚选择协议；override 必须是受支持协议。"""
    if not isinstance(topic, str) or not topic.strip():
        raise ProtocolCompatError("topic must be non-empty")
    if overrides is not None:
        override = overrides.get(topic)
        if override is not None:
            if override not in SUPPORTED_PROTOCOLS:
                raise ProtocolNegotiationError(
                    f"unsupported protocol override for topic {topic!r}: {override!r}"
                )
            return override
    return negotiate_protocol(offered, allow_legacy_json=allow_legacy_json)


def _require_mapping(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ProtocolCompatError(f"{field} must be a JSON object")
    return cast(Mapping[str, Any], value)


def _check_fields(data: Mapping[str, Any], allowed: frozenset[str], where: str) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise ProtocolCompatError(f"{where} has unknown field(s): {extra}")


def _req_str(data: Mapping[str, Any], key: str, where: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise ProtocolCompatError(f"{where}.{key} must be string")
    return value


def _req_bool(data: Mapping[str, Any], key: str, where: str) -> bool:
    value = data.get(key)
    if not isinstance(value, bool):
        raise ProtocolCompatError(f"{where}.{key} must be bool")
    return value


def _req_int(data: Mapping[str, Any], key: str, where: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ProtocolCompatError(f"{where}.{key} must be int")
    return value


def _opt_int(data: Mapping[str, Any], key: str, where: str) -> int | None:
    if key not in data:
        return None
    return _req_int(data, key, where)


def _req_float(data: Mapping[str, Any], key: str, where: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProtocolCompatError(f"{where}.{key} must be number")
    number = float(value)
    if not math.isfinite(number):
        raise ProtocolCompatError(f"{where}.{key} must be finite")
    return number


def _opt_float(data: Mapping[str, Any], key: str, where: str) -> float | None:
    if key not in data:
        return None
    return _req_float(data, key, where)


def _enum_value(enum_type: Any, value: Any, where: str) -> int:
    if not isinstance(value, str) or not value:
        raise ProtocolCompatError(f"{where} must be enum name string")
    try:
        return int(enum_type.Value(value))
    except ValueError as exc:
        raise ProtocolCompatError(f"{where}: unknown enum value {value!r}") from exc


def _enum_name(enum_type: Any, value: int, where: str) -> str:
    try:
        return str(enum_type.Name(value))
    except ValueError as exc:
        raise ProtocolCompatError(f"{where}: unknown enum number {value!r}") from exc


def _market_to_json(message: pb.MarketSnapshot) -> dict[str, Any]:
    out: dict[str, Any] = {
        "message_id": message.message_id,
        "symbol": message.symbol,
        "price": message.price,
        "ts_engine": message.ts_engine,
        "ts_exchange": message.ts_exchange,
        "ts_exchange_ms": message.ts_exchange_ms,
        "source": message.source,
    }
    for field in ("bid", "ask", "volume"):
        if message.HasField(field):
            out[field] = getattr(message, field)
    return out


def _market_from_json(data: Mapping[str, Any]) -> pb.MarketSnapshot:
    _check_fields(data, _MARKET_FIELDS, "market_snapshot")
    message = pb.MarketSnapshot(
        message_id=_req_str(data, "message_id", "market_snapshot"),
        symbol=_req_str(data, "symbol", "market_snapshot"),
        price=_req_float(data, "price", "market_snapshot"),
        ts_engine=_req_str(data, "ts_engine", "market_snapshot"),
        ts_exchange=_req_str(data, "ts_exchange", "market_snapshot"),
        ts_exchange_ms=_req_int(data, "ts_exchange_ms", "market_snapshot"),
        source=_req_str(data, "source", "market_snapshot"),
    )
    for field in ("bid", "ask", "volume"):
        value = _opt_float(data, field, "market_snapshot")
        if value is not None:
            setattr(message, field, value)
    return message


def _trading_to_json(message: pb.TradingCommand) -> dict[str, Any]:
    out: dict[str, Any] = {
        "message_id": message.message_id,
        "command_id": message.command_id,
        "intent_id": message.intent_id,
        "rule_id": message.rule_id,
        "client_order_id": message.client_order_id,
        "account": message.account,
        "symbol": message.symbol,
        "side": _enum_name(pb.Side, message.side, "trading_command.side"),
        "qty": message.qty,
        "order_type": _enum_name(
            pb.OrderType, message.order_type, "trading_command.order_type"
        ),
        "trigger_price": message.trigger_price,
        "reason": message.reason,
        "ts_engine": message.ts_engine,
        "ts_exchange": message.ts_exchange,
        "dry_run": message.dry_run,
        "action": _enum_name(
            pb.CommandAction, message.action, "trading_command.action"
        ),
    }
    if message.HasField("limit_price"):
        out["limit_price"] = message.limit_price
    return out


def _trading_from_json(data: Mapping[str, Any]) -> pb.TradingCommand:
    _check_fields(data, _TRADING_FIELDS, "trading_command")
    message = pb.TradingCommand(
        message_id=_req_str(data, "message_id", "trading_command"),
        command_id=_req_str(data, "command_id", "trading_command"),
        intent_id=_req_str(data, "intent_id", "trading_command"),
        rule_id=_req_str(data, "rule_id", "trading_command"),
        client_order_id=_req_str(data, "client_order_id", "trading_command"),
        account=_req_str(data, "account", "trading_command"),
        symbol=_req_str(data, "symbol", "trading_command"),
        side=_enum_value(pb.Side, data.get("side"), "trading_command.side"),
        qty=_req_float(data, "qty", "trading_command"),
        order_type=_enum_value(
            pb.OrderType, data.get("order_type"), "trading_command.order_type"
        ),
        trigger_price=_req_float(data, "trigger_price", "trading_command"),
        reason=_req_str(data, "reason", "trading_command"),
        ts_engine=_req_str(data, "ts_engine", "trading_command"),
        ts_exchange=_req_str(data, "ts_exchange", "trading_command"),
        dry_run=_req_bool(data, "dry_run", "trading_command"),
        action=_enum_value(
            pb.CommandAction, data.get("action"), "trading_command.action"
        ),
    )
    limit = _opt_float(data, "limit_price", "trading_command")
    if limit is not None:
        message.limit_price = limit
    return message


def _monitor_to_json(message: pb.MonitorStatus) -> dict[str, Any]:
    return {
        "message_id": message.message_id,
        "instance_id": message.instance_id,
        "service_name": message.service_name,
        "status": message.status,
        "healthy": message.healthy,
        "ts_engine": message.ts_engine,
        "cpu_percent": message.cpu_percent,
        "memory_bytes": message.memory_bytes,
        "queue_depth": message.queue_depth,
        "error_count": message.error_count,
        "labels": dict(message.labels),
        "level": _enum_name(pb.MonitorLevel, message.level, "monitor_status.level"),
    }


def _monitor_from_json(data: Mapping[str, Any]) -> pb.MonitorStatus:
    _check_fields(data, _MONITOR_FIELDS, "monitor_status")
    labels = _require_mapping(data.get("labels"), "monitor_status.labels")
    for key, value in labels.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise ProtocolCompatError("monitor_status.labels must be string map")
    message = pb.MonitorStatus(
        message_id=_req_str(data, "message_id", "monitor_status"),
        instance_id=_req_str(data, "instance_id", "monitor_status"),
        service_name=_req_str(data, "service_name", "monitor_status"),
        status=_req_str(data, "status", "monitor_status"),
        healthy=_req_bool(data, "healthy", "monitor_status"),
        ts_engine=_req_str(data, "ts_engine", "monitor_status"),
        cpu_percent=_req_float(data, "cpu_percent", "monitor_status"),
        memory_bytes=_req_int(data, "memory_bytes", "monitor_status"),
        queue_depth=_req_int(data, "queue_depth", "monitor_status"),
        error_count=_req_int(data, "error_count", "monitor_status"),
        labels={str(k): str(v) for k, v in labels.items()},
        level=_enum_value(pb.MonitorLevel, data.get("level"), "monitor_status.level"),
    )
    return message


def envelope_to_json(envelope: pb.MessageEnvelope) -> dict[str, Any]:
    """ProtoBuf Envelope → 规范 JSON 对象（保留 optional 有无语义）。"""
    validate_envelope(envelope)
    kind = envelope.WhichOneof("payload")
    if kind == "market_snapshot":
        payload = _market_to_json(envelope.market_snapshot)
    elif kind == "trading_command":
        payload = _trading_to_json(envelope.trading_command)
    elif kind == "monitor_status":
        payload = _monitor_to_json(envelope.monitor_status)
    else:  # pragma: no cover - validate_envelope 已拦截
        raise ProtocolCompatError(f"unsupported payload kind: {kind!r}")
    return {
        "protocol_version": envelope.protocol_version,
        "message_id": envelope.message_id,
        "topic": envelope.topic,
        "published_at": envelope.published_at,
        "payload": {kind: payload},
    }


def envelope_from_json(
    data: Mapping[str, Any] | bytes | bytearray | str,
) -> pb.MessageEnvelope:
    """规范 JSON → ProtoBuf Envelope；未知字段/枚举/版本立即失败。"""
    if isinstance(data, (bytes, bytearray, str)):
        if isinstance(data, (bytes, bytearray)) and len(data) > MAX_MESSAGE_BYTES:
            raise MessageCodecError(
                f"encoded message too large: {len(data)} > {MAX_MESSAGE_BYTES}"
            )
        try:
            parsed = json.loads(data)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolCompatError(f"invalid JSON envelope: {exc}") from exc
        data = parsed
    doc = _require_mapping(data, "envelope")
    _check_fields(doc, _ENVELOPE_FIELDS, "envelope")
    version = _req_int(doc, "protocol_version", "envelope")
    if version != PROTOCOL_VERSION:
        raise ProtocolCompatError(
            f"unsupported protocol_version: {version} != {PROTOCOL_VERSION}"
        )
    payload_doc = _require_mapping(doc.get("payload"), "envelope.payload")
    if len(payload_doc) != 1:
        raise ProtocolCompatError(
            "envelope.payload must contain exactly one payload type"
        )
    kind, payload_value = next(iter(payload_doc.items()))
    if kind not in _JSON_PAYLOAD_TYPES:
        raise ProtocolCompatError(f"unsupported payload type: {kind!r}")
    payload_data = _require_mapping(payload_value, f"envelope.payload.{kind}")
    if kind == "market_snapshot":
        payload: Message = _market_from_json(payload_data)
    elif kind == "trading_command":
        payload = _trading_from_json(payload_data)
    else:
        payload = _monitor_from_json(payload_data)
    envelope = pb.MessageEnvelope(
        protocol_version=version,
        message_id=_req_str(doc, "message_id", "envelope"),
        topic=_req_str(doc, "topic", "envelope"),
        published_at=_req_str(doc, "published_at", "envelope"),
    )
    getattr(envelope, kind).CopyFrom(payload)
    validate_envelope(envelope)
    return envelope


def normalize_protocol_options(
    protocol: str = PROTOCOL_JSON,
    overrides: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, str]]:
    """校验并归一化 adapter 的默认协议与按 topic 覆盖映射。"""
    if protocol not in SUPPORTED_PROTOCOLS:
        raise ProtocolNegotiationError(
            f"unsupported protocol: {protocol!r}; supported={list(SUPPORTED_PROTOCOLS)}"
        )
    normalized: dict[str, str] = {}
    if overrides is not None:
        if not isinstance(overrides, Mapping):
            raise ProtocolCompatError("protocol_overrides must be an object")
        for topic, value in overrides.items():
            if not isinstance(topic, str) or not topic.strip():
                raise ProtocolCompatError(
                    f"protocol_overrides topic must be non-empty string, got {topic!r}"
                )
            if not isinstance(value, str) or value not in SUPPORTED_PROTOCOLS:
                raise ProtocolNegotiationError(
                    f"unsupported protocol override for topic {topic!r}: {value!r}"
                )
            normalized[topic] = value
    return protocol, normalized


def legacy_envelope_to_protobuf(
    topic: str, envelope: Mapping[str, Any]
) -> pb.MessageEnvelope:
    """旧 ``Message.to_envelope()`` 字典 → ProtoBuf Envelope。

    仅接受 payload 为单键 ``{kind: fields}``（三类已注册消息之一）；其他旧 JSON
    payload 不属于 ProtoBuf v1 映射范围，必须显式失败，不能伪造或静默保留。
    """
    doc = _require_mapping(envelope, "legacy_envelope")
    if doc.get("version") != 1:
        raise ProtocolCompatError(
            f"unsupported legacy envelope version: {doc.get('version')!r}"
        )
    envelope_topic = _req_str(doc, "topic", "legacy_envelope")
    if envelope_topic != topic:
        raise ProtocolCompatError(
            f"legacy envelope topic mismatch: {envelope_topic!r} != {topic!r}"
        )
    payload = _require_mapping(doc.get("payload"), "legacy_envelope.payload")
    if len(payload) != 1:
        raise ProtocolCompatError(
            "protobuf.v1 requires payload as single-key {kind: fields}; "
            f"got keys={sorted(payload)}"
        )
    kind = next(iter(payload))
    if kind not in _JSON_PAYLOAD_TYPES:
        raise ProtocolCompatError(
            f"payload kind {kind!r} is not registered in protobuf.v1"
        )
    canonical: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "message_id": _req_str(doc, "message_id", "legacy_envelope"),
        "topic": envelope_topic,
        "published_at": _req_str(doc, "published_at", "legacy_envelope"),
        "payload": {kind: payload[kind]},
    }
    return envelope_from_json(canonical)


def protobuf_envelope_to_legacy(envelope: pb.MessageEnvelope) -> dict[str, Any]:
    """ProtoBuf Envelope → 旧 Message envelope 字典（双轨业务语义一致）。"""
    doc = envelope_to_json(envelope)
    return {
        "version": 1,
        "message_id": doc["message_id"],
        "topic": doc["topic"],
        "published_at": doc["published_at"],
        "payload": doc["payload"],
    }


def encode_transport(envelope: pb.MessageEnvelope, protocol: str) -> bytes:
    """按协商协议编码传输字节；未知协议 fail-loud。"""
    if protocol == PROTOCOL_PROTOBUF_V1:
        return encode_envelope(envelope)
    if protocol == PROTOCOL_JSON:
        raw = json.dumps(
            envelope_to_json(envelope),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        if len(raw) > MAX_MESSAGE_BYTES:
            raise MessageCodecError(
                f"encoded message too large: {len(raw)} > {MAX_MESSAGE_BYTES}"
            )
        return raw
    raise ProtocolNegotiationError(f"unsupported protocol: {protocol!r}")


def decode_transport(data: bytes | bytearray, protocol: str) -> pb.MessageEnvelope:
    """按协商协议解码传输字节；旧 JSON 与 ProtoBuf 双轨均可解析。"""
    if protocol == PROTOCOL_PROTOBUF_V1:
        return decode_envelope(data)
    if protocol == PROTOCOL_JSON:
        return envelope_from_json(data)
    raise ProtocolNegotiationError(f"unsupported protocol: {protocol!r}")


__all__ = [
    "PROTOCOL_JSON",
    "PROTOCOL_PROTOBUF_V1",
    "ProtocolCompatError",
    "ProtocolNegotiationError",
    "SUPPORTED_PROTOCOLS",
    "decode_transport",
    "encode_transport",
    "envelope_from_json",
    "envelope_to_json",
    "legacy_envelope_to_protobuf",
    "negotiate_protocol",
    "normalize_protocol_options",
    "protobuf_envelope_to_legacy",
    "select_topic_protocol",
]
