from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.events import EventBus
from task_engine.core.extensions import ExtensionContext, RouteRegistry
from task_engine.messages import protocol_pb2 as pb
from task_engine.messages.codec import make_envelope
from task_engine.messages.compat import (
    PROTOCOL_JSON,
    PROTOCOL_PROTOBUF_V1,
    encode_transport,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.messaging.adapters.nng import (
    LocalAdapter,
    NngAdapter,
    TransportSubscription,
)
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.api import Message
from task_engine.network.messaging.bus import MessageBus
from task_engine.network.messaging.extension import MessagingExtension
from task_engine.network.messaging.policy import ChannelPolicy


def _market_payload(symbol: str = "AAPL") -> dict[str, Any]:
    return {
        "market_snapshot": {
            "message_id": f"msg-{symbol}",
            "symbol": symbol,
            "price": 123.5,
            "ts_engine": "2026-12-29T00:00:00Z",
            "ts_exchange": "2026-12-29T00:00:00Z",
            "ts_exchange_ms": 1798502400000,
            "source": "feed",
            "bid": 123.4,
        }
    }


def _market_bytes(topic: str, message_id: str, symbol: str = "AAPL") -> bytes:
    payload = pb.MarketSnapshot(
        message_id=f"proto-{symbol}",
        symbol=symbol,
        price=123.5,
        ts_engine="2026-12-29T00:00:00Z",
        ts_exchange="2026-12-29T00:00:00Z",
        ts_exchange_ms=1798502400000,
        source="feed",
        bid=123.4,
    )
    envelope = make_envelope(
        payload=payload,
        topic=topic,
        message_id=message_id,
        published_at="2026-12-29T00:00:00Z",
    )
    return encode_transport(envelope, PROTOCOL_PROTOBUF_V1)


class _FakePubTransport:
    backend = "fake"

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        self.sent.append((topic, payload))

    def poll(self, timeout: float = 0.05) -> list[tuple[str, dict[str, Any]]]:
        return []

    def can_publish(self) -> bool:
        return True

    def can_subscribe(self) -> bool:
        return False

    def close(self) -> None:
        return None

    def status(self) -> dict[str, Any]:
        return {"backend": self.backend}


class _FakeSubTransport:
    backend = "fake"

    def __init__(self, items: list[tuple[str, dict[str, Any]]]) -> None:
        self.items = list(items)
        self.closed = False

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        return None

    def poll(self, timeout: float = 0.05) -> list[tuple[str, dict[str, Any]]]:
        items, self.items = self.items, []
        return items

    def can_publish(self) -> bool:
        return False

    def can_subscribe(self) -> bool:
        return True

    def close(self) -> None:
        self.closed = True

    def status(self) -> dict[str, Any]:
        return {"backend": self.backend, "closed": self.closed}


def test_nng_adapter_gray_protobuf_and_json_rollback() -> None:
    topic = "market.snapshot.aapl"
    transport = _FakePubTransport()
    gray = NngAdapter(
        transport=transport,  # type: ignore[arg-type]
        protocol=PROTOCOL_JSON,
        protocol_overrides={topic: PROTOCOL_PROTOBUF_V1},
    )
    gray_msg = Message(
        topic=topic,
        payload=_market_payload(),
        message_id="gray-1",
        published_at="2026-12-29T00:00:00Z",
    )
    receipt = gray.publish(gray_msg)
    assert receipt.message_id == "gray-1"
    assert len(transport.sent) == 1
    sent_topic, sent_payload = transport.sent[0]
    assert sent_topic == topic
    assert sent_payload["__protocol__"] == PROTOCOL_PROTOBUF_V1
    assert base64.b64decode(sent_payload["__envelope_b64__"])
    assert gray.status()["protocol_counts"][PROTOCOL_PROTOBUF_V1] == 1

    # 订阅端同时兼容 protobuf 与旧 JSON 帧（灰度期双轨并存）
    rollback = NngAdapter(
        transport=_FakePubTransport(),  # type: ignore[arg-type]
        protocol_overrides={topic: PROTOCOL_JSON},
    )
    legacy_msg = Message(
        topic=topic,
        payload=_market_payload("MSFT"),
        message_id="legacy-1",
        published_at="2026-12-29T00:00:00Z",
    )
    rollback.publish(legacy_msg)
    assert rollback.status()["protocol_counts"][PROTOCOL_JSON] == 1

    sub = TransportSubscription(
        topic,
        _FakeSubTransport(transport.sent + [(topic, legacy_msg.to_envelope())]),
        protocol=PROTOCOL_PROTOBUF_V1,
    )
    received: list[Message] = []
    assert sub.run_once(received.append, timeout=0.01) == 2
    assert [item.message_id for item in received] == ["gray-1", "legacy-1"]
    assert received[0].payload == gray_msg.payload
    assert received[1].payload == legacy_msg.payload
    assert sub.status()["decode_errors"] == 0


def test_local_adapter_protobuf_overrides_and_decode() -> None:
    topic = "demo.protocol"
    adapter = LocalAdapter(
        event_bus=EventBus(),
        protocol_overrides={topic: PROTOCOL_PROTOBUF_V1},
    )
    sub = adapter.subscribe(ChannelPolicy(topic=topic, scope="in_process"))  # type: ignore[arg-type]
    message = Message(
        topic=topic,
        payload=_market_payload(),
        message_id="local-1",
        published_at="2026-12-29T00:00:00Z",
    )
    adapter.publish(message)
    received: list[Message] = []
    assert sub.run_once(received.append, timeout=0.05) == 1
    assert received[0].payload == message.payload
    assert sub.status()["protocol"] == PROTOCOL_PROTOBUF_V1
    assert adapter.status()["protocol_counts"][PROTOCOL_PROTOBUF_V1] == 1
    adapter.close()


def _redis_url() -> str:
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL", "").strip()
    if not url:
        pytest.skip("TASK_ENGINE_TEST_REDIS_URL not set")
    return url


def test_redis_gray_rollout_with_real_redis() -> None:
    import redis

    client = redis.Redis.from_url(
        _redis_url(), decode_responses=True, socket_connect_timeout=3.0
    )
    prefix = f"task_engine:proto_gray:{uuid.uuid4().hex}:"
    topic = "market.snapshot.gray"
    json_pub = RedisStreamAdapter(
        client=client,
        stream_prefix=prefix,
        group="gray-group",
        consumer_name="gray-json-pub",
        protocol_overrides={topic: PROTOCOL_JSON},
    )
    proto_pub = RedisStreamAdapter(
        client=client,
        stream_prefix=prefix,
        group="gray-group",
        consumer_name="gray-proto-pub",
        protocol_overrides={topic: PROTOCOL_PROTOBUF_V1},
    )
    try:
        msg_json = Message(
            topic=topic,
            payload=_market_payload("AAPL"),
            message_id="redis-json",
            published_at="2026-12-29T00:00:00Z",
        )
        msg_proto = Message(
            topic=topic,
            payload=_market_payload("MSFT"),
            message_id="redis-proto",
            published_at="2026-12-29T00:00:00Z",
        )
        msg_rollback = Message(
            topic=topic,
            payload=_market_payload("GOOG"),
            message_id="redis-rollback",
            published_at="2026-12-29T00:00:00Z",
        )
        json_pub.publish(msg_json)
        proto_pub.publish(msg_proto)
        json_pub.publish(msg_rollback)
        assert proto_pub.status()["protocol_counts"][PROTOCOL_PROTOBUF_V1] == 1
        assert json_pub.status()["protocol_counts"][PROTOCOL_JSON] == 2
        raw_entries = client.xrange(f"{prefix}{topic}")
        protocols = [
            fields.get("protocol", PROTOCOL_JSON) for _id, fields in raw_entries
        ]
        assert protocols == [PROTOCOL_JSON, PROTOCOL_PROTOBUF_V1, PROTOCOL_JSON]
        # 同一消费端按每条消息 protocol 字段双轨解码，回滚无需重启消费者
        decoded = [proto_pub._decode(fields, topic) for _id, fields in raw_entries]
        assert [item["message_id"] for item in decoded] == [
            "redis-json",
            "redis-proto",
            "redis-rollback",
        ]
        assert [item["payload"] for item in decoded] == [
            msg_json.payload,
            msg_proto.payload,
            msg_rollback.payload,
        ]
        assert decoded[1]["payload"] == msg_proto.payload
    finally:
        json_pub.close()
        proto_pub.close()
        try:
            client.delete(f"{prefix}{topic}")
        finally:
            client.close()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _call_raw(
    method: str,
    url: str,
    body: bytes | None = None,
    *,
    headers: dict[str, str] | None = None,
    token: str = "secret",
) -> tuple[int, Any]:
    request = urllib.request.Request(url, data=body, method=method)
    if token:
        request.add_header("X-API-Token", token)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            raw = response.read().decode()
            if response.headers.get_content_type() == "application/json":
                return response.status, json.loads(raw)
            return response.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


def _start_http_extension(
    tmp_path: Path, overrides: dict[str, str]
) -> tuple[str, APIServer, MessagingExtension]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    config = tmp_path / "messaging.json"
    config.write_text(
        json.dumps(
            {
                "channels": [
                    {
                        "topic": "demo.input",
                        "guarantee": "realtime",
                        "scope": "in_process",
                        "backend": "local",
                    }
                ],
                "protocol_overrides": overrides,
            }
        ),
        encoding="utf-8",
    )
    routes = RouteRegistry()
    extension = MessagingExtension()
    context = ExtensionContext(
        args=argparse.Namespace(messaging_config=str(config)),
        event_bus=EventBus(),
        routes=routes,
        state_dir=str(tmp_path),
        stop_event=threading.Event(),
    )
    extension.register_routes(context)
    extension.start(context)
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="secret",
        extension_routes=routes,
    )
    server.start()
    return f"http://127.0.0.1:{port}", server, extension


def test_http_publish_dual_track_gray_and_rollback(tmp_path: Path) -> None:
    base, server, extension = _start_http_extension(tmp_path, {})
    publish_url = f"{base}/api/v1/messaging/channels/demo.input/publish"
    protocol_url = f"{base}/api/v1/messaging/channels/demo.input/protocol"
    try:
        legacy = {
            "version": 1,
            "message_id": "http-legacy-1",
            "topic": "demo.input",
            "published_at": "2026-12-29T00:00:00Z",
            "payload": _market_payload("AAPL"),
        }
        status, body = _call_raw(
            "POST",
            publish_url,
            json.dumps(legacy).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 202
        assert body["request_protocol"] == PROTOCOL_JSON
        assert body["transport_protocol"] == PROTOCOL_JSON
        assert body["message_id"] == "http-legacy-1"

        # 运行期灰度：旧 JSON 客户端不变，服务端传输切换为 protobuf.v1
        status, body = _call_raw(
            "POST",
            protocol_url,
            json.dumps({"protocol": PROTOCOL_PROTOBUF_V1}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert body["protocol"] == PROTOCOL_PROTOBUF_V1
        status, body = _call_raw(
            "POST",
            publish_url,
            json.dumps(
                {
                    **legacy,
                    "message_id": "http-legacy-2",
                    "payload": _market_payload("MSFT"),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 202
        assert body["request_protocol"] == PROTOCOL_JSON
        assert body["transport_protocol"] == PROTOCOL_PROTOBUF_V1

        proto_body = _market_bytes("demo.input", "http-proto-3", "GOOG")
        status, body = _call_raw(
            "POST",
            publish_url,
            proto_body,
            headers={
                "Content-Type": "application/x-protobuf",
                "X-Protocol": PROTOCOL_PROTOBUF_V1,
            },
        )
        assert status == 202
        assert body["request_protocol"] == PROTOCOL_PROTOBUF_V1
        assert body["transport_protocol"] == PROTOCOL_PROTOBUF_V1
        assert body["message_id"] == "http-proto-3"

        status, body = _call_raw(
            "POST",
            publish_url,
            b"not-protobuf",
            headers={
                "Content-Type": "application/x-protobuf",
                "X-Protocol": PROTOCOL_PROTOBUF_V1,
            },
        )
        assert status == 422
        assert "error" in body

        status, body = _call_raw(
            "POST",
            publish_url,
            json.dumps(legacy).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Protocol": "protobuf.v9",
            },
        )
        assert status == 422
        assert "error" in body

        # 运行期回滚到旧 JSON 传输
        status, body = _call_raw(
            "POST",
            protocol_url,
            json.dumps({"protocol": PROTOCOL_JSON}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 200
        assert body["protocol"] == PROTOCOL_JSON
        status, body = _call_raw(
            "POST",
            publish_url,
            json.dumps(
                {
                    **legacy,
                    "message_id": "http-rollback-4",
                    "payload": _market_payload("TSLA"),
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        assert status == 202
        assert body["transport_protocol"] == PROTOCOL_JSON
        assert body["message_id"] == "http-rollback-4"
    finally:
        server.stop()
        extension.stop()


def test_nng_real_socket_gray_and_rollback() -> None:
    address = f"tcp://127.0.0.1:{_free_port()}"
    adapter = NngAdapter(pub_address=address, sub_address=address)
    bus = MessageBus([ChannelPolicy("market.tick")], {"nng": adapter})
    subscription = bus.subscribe("market.tick")
    try:
        received: list[Message] = []
        deadline = time.monotonic() + 12
        while not received and time.monotonic() < deadline:
            bus.publish(
                "market.tick",
                _market_payload("AAPL"),
                message_id="nng-json-1",
            )
            subscription.run_once(received.append, timeout=0.1)
        assert received and received[0].message_id == "nng-json-1"

        assert (
            bus.set_protocol_override("market.tick", PROTOCOL_PROTOBUF_V1)
            == PROTOCOL_PROTOBUF_V1
        )
        received_proto: list[Message] = []
        deadline = time.monotonic() + 8
        while not received_proto and time.monotonic() < deadline:
            bus.publish(
                "market.tick",
                _market_payload("MSFT"),
                message_id="nng-proto-2",
            )
            subscription.run_once(received_proto.append, timeout=0.1)
        assert received_proto and received_proto[0].message_id == "nng-proto-2"
        assert received_proto[0].payload == _market_payload("MSFT")

        assert bus.set_protocol_override("market.tick", PROTOCOL_JSON) == PROTOCOL_JSON
        received_rollback: list[Message] = []
        deadline = time.monotonic() + 8
        while not received_rollback and time.monotonic() < deadline:
            bus.publish(
                "market.tick",
                _market_payload("GOOG"),
                message_id="nng-json-3",
            )
            subscription.run_once(received_rollback.append, timeout=0.1)
        assert received_rollback and received_rollback[0].message_id == "nng-json-3"
    finally:
        bus.close()
