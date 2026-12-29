from __future__ import annotations

import json

import pytest
from task_engine.messages import protocol_pb2 as pb
from task_engine.messages.codec import MessageCodecError, make_envelope
from task_engine.messages.compat import (
    PROTOCOL_JSON,
    PROTOCOL_PROTOBUF_V1,
    ProtocolCompatError,
    ProtocolNegotiationError,
    decode_transport,
    encode_transport,
    envelope_from_json,
    envelope_to_json,
    negotiate_protocol,
    select_topic_protocol,
)


def _market_envelope() -> pb.MessageEnvelope:
    payload = pb.MarketSnapshot(
        message_id="m-1",
        symbol="AAPL",
        price=123.5,
        ts_engine="2026-12-29T00:00:00Z",
        ts_exchange="2026-12-29T00:00:00Z",
        ts_exchange_ms=1798502400000,
        source="feed-1",
        bid=123.4,
        volume=0.0,
    )
    return make_envelope(
        payload=payload,
        topic="market.snapshot.AAPL",
        message_id="m-1",
        published_at="2026-12-29T00:00:00Z",
    )


def _trading_envelope() -> pb.MessageEnvelope:
    payload = pb.TradingCommand(
        message_id="t-1",
        command_id="cmd-1",
        intent_id="intent-1",
        rule_id="rule-1",
        client_order_id="co-1",
        account="acct-1",
        symbol="AAPL",
        side=pb.SIDE_BUY,
        qty=10.0,
        order_type=pb.ORDER_TYPE_LIMIT,
        trigger_price=120.0,
        reason="test",
        ts_engine="2026-12-29T00:00:00Z",
        ts_exchange="2026-12-29T00:00:00Z",
        dry_run=True,
        action=pb.COMMAND_ACTION_PLACE,
    )
    return make_envelope(
        payload=payload,
        topic="trading.command",
        message_id="t-1",
        published_at="2026-12-29T00:00:00Z",
    )


def _monitor_envelope() -> pb.MessageEnvelope:
    payload = pb.MonitorStatus(
        message_id="s-1",
        instance_id="inst-1",
        service_name="worker",
        status="running",
        healthy=True,
        ts_engine="2026-12-29T00:00:00Z",
        cpu_percent=12.5,
        memory_bytes=1024,
        queue_depth=3,
        error_count=0,
        labels={"env": "test"},
        level=pb.MONITOR_LEVEL_OK,
    )
    return make_envelope(
        payload=payload,
        topic="monitor.status",
        message_id="s-1",
        published_at="2026-12-29T00:00:00Z",
    )


@pytest.mark.parametrize(
    "factory", [_market_envelope, _trading_envelope, _monitor_envelope]
)
def test_json_protobuf_golden_semantic_equivalence(factory) -> None:  # type: ignore[no-untyped-def]
    original = factory()
    json_doc = envelope_to_json(original)
    roundtrip = envelope_from_json(json_doc)
    assert roundtrip.SerializeToString(
        deterministic=True
    ) == original.SerializeToString(deterministic=True)
    json_bytes = encode_transport(original, PROTOCOL_JSON)
    proto_bytes = encode_transport(original, PROTOCOL_PROTOBUF_V1)
    assert decode_transport(json_bytes, PROTOCOL_JSON).SerializeToString(
        deterministic=True
    ) == original.SerializeToString(deterministic=True)
    assert decode_transport(proto_bytes, PROTOCOL_PROTOBUF_V1).SerializeToString(
        deterministic=True
    ) == original.SerializeToString(deterministic=True)
    # 同输入 JSON 字节确定（golden 稳定性）
    assert encode_transport(original, PROTOCOL_JSON) == json_bytes


@pytest.mark.parametrize(
    "factory", [_market_envelope, _trading_envelope, _monitor_envelope]
)
def test_malformed_or_unknown_json_fails_loud(factory) -> None:  # type: ignore[no-untyped-def]
    original = factory()
    doc = envelope_to_json(original)
    kind = next(iter(doc["payload"]))
    # 未知 payload 字段
    bad = json.loads(json.dumps(doc))
    bad["payload"][kind]["unknown_field"] = 1
    with pytest.raises(ProtocolCompatError, match="unknown field"):
        envelope_from_json(bad)
    # 非 JSON
    with pytest.raises(ProtocolCompatError, match="invalid JSON"):
        envelope_from_json(b"{not-json")
    # 多 payload
    bad2 = json.loads(json.dumps(doc))
    other_kind = "market_snapshot" if kind != "market_snapshot" else "trading_command"
    bad2["payload"][other_kind] = doc["payload"][kind]
    with pytest.raises(ProtocolCompatError, match="exactly one"):
        envelope_from_json(bad2)


def test_enum_unknown_and_bad_types_fail_loud() -> None:
    doc = envelope_to_json(_trading_envelope())
    doc["payload"]["trading_command"]["side"] = "SIDE_UNKNOWN"
    with pytest.raises(ProtocolCompatError, match="unknown enum"):
        envelope_from_json(doc)
    doc = envelope_to_json(_trading_envelope())
    doc["payload"]["trading_command"]["qty"] = "10"
    with pytest.raises(ProtocolCompatError, match="must be number"):
        envelope_from_json(doc)
    doc = envelope_to_json(_market_envelope())
    doc["payload"]["market_snapshot"]["price"] = float("nan")
    with pytest.raises(ProtocolCompatError, match="finite"):
        envelope_from_json(doc)


def test_optional_zero_and_absent_are_preserved() -> None:
    env = _market_envelope()
    doc = envelope_to_json(env)
    assert doc["payload"]["market_snapshot"]["volume"] == 0.0
    assert "ask" not in doc["payload"]["market_snapshot"]
    restored = envelope_from_json(doc)
    assert restored.market_snapshot.HasField("volume")
    assert not restored.market_snapshot.HasField("ask")


def test_negotiate_protocol_explicit_and_no_silent_fallback() -> None:
    assert negotiate_protocol("json,protobuf.v1") == PROTOCOL_PROTOBUF_V1
    assert negotiate_protocol(["json"]) == PROTOCOL_JSON
    with pytest.raises(ProtocolNegotiationError, match="no protocol capability"):
        negotiate_protocol("")
    with pytest.raises(ProtocolNegotiationError, match="no mutually supported"):
        negotiate_protocol("protobuf.v2")
    with pytest.raises(ProtocolNegotiationError, match="no mutually supported"):
        negotiate_protocol("json", allow_legacy_json=False)
    with pytest.raises(ProtocolNegotiationError, match="unsupported protocol"):
        select_topic_protocol(
            "trading.command", "protobuf.v1", overrides={"trading.command": "json.v9"}
        )


def test_topic_override_gray_and_rollback() -> None:
    assert select_topic_protocol("trading.command", "json") == PROTOCOL_JSON
    assert (
        select_topic_protocol(
            "trading.command", "json", overrides={"trading.command": "protobuf.v1"}
        )
        == PROTOCOL_PROTOBUF_V1
    )
    assert (
        select_topic_protocol(
            "trading.command", "protobuf.v1", overrides={"trading.command": "json"}
        )
        == PROTOCOL_JSON
    )


def test_size_limit_and_invalid_protocol_transport() -> None:
    env = _market_envelope()
    with pytest.raises(ProtocolNegotiationError, match="unsupported protocol"):
        encode_transport(env, "protobuf.v9")
    with pytest.raises(ProtocolNegotiationError, match="unsupported protocol"):
        decode_transport(b"{}", "protobuf.v9")
    oversized = b'{"padding":"' + b"x" * (4 * 1024 * 1024) + b'"}'
    with pytest.raises(MessageCodecError, match="too large"):
        envelope_from_json(oversized)
