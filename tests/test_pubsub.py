"""传输层测试：帧编码、压缩、上限、local 与 NNG 回环。"""

from __future__ import annotations

import socket
import time

import pytest
from task_engine.network.pubsub import (
    LocalTransport,
    MessageTooLarge,
    NngTransport,
    TransportError,
    create_transport,
    decode_frame,
    encode_frame,
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_encode_decode_roundtrip_raw() -> None:
    frame = encode_frame("market.tick", {"seq": 1, "股票": "浦发银行"})
    topic, payload = decode_frame(frame)
    assert topic == "market.tick"
    assert payload["seq"] == 1
    assert payload["股票"] == "浦发银行"


def test_encode_rejects_bad_topic_and_payload() -> None:
    with pytest.raises(ValueError):
        encode_frame("", {"a": 1})
    with pytest.raises(ValueError):
        encode_frame("bad topic", {"a": 1})
    with pytest.raises(TypeError):
        encode_frame("ok", ["not", "dict"])  # type: ignore[arg-type]


def test_large_payload_is_compressed_and_roundtrips() -> None:
    rows = [
        {"symbol": f"{index:06d}", "price": 10.5, "volume": index}
        for index in range(3000)
    ]
    frame = encode_frame("market.tick", {"stocks": rows})
    topic, payload = decode_frame(frame)
    assert topic == "market.tick"
    assert len(payload["stocks"]) == 3000
    assert frame[len(b"market.tick") + 1 : len(b"market.tick") + 2] == b"1"
    assert len(frame) < len(str(rows))


def test_message_too_large_fails_loud() -> None:
    with pytest.raises(MessageTooLarge):
        encode_frame("market.tick", {"rows": ["x" * 1000]}, max_message_bytes=100)


def test_decode_rejects_malformed_frames() -> None:
    with pytest.raises(ValueError):
        decode_frame(b"no-separator")
    with pytest.raises(ValueError):
        decode_frame(b"topic 9{}")
    with pytest.raises(ValueError):
        decode_frame(b"topic 0[1,2]")


def test_local_transport_publish_and_poll() -> None:
    transport = LocalTransport(("demo.topic",))
    assert transport.can_publish()
    assert transport.can_subscribe()
    transport.publish("demo.topic", {"seq": 7})
    received: list[tuple[str, dict]] = []
    deadline = time.time() + 2
    while time.time() < deadline and not received:
        received.extend(transport.poll(0.05))
    assert received and received[0][1]["seq"] == 7
    assert transport.status()["stats"]["received"] >= 1
    transport.close()
    assert not transport.can_subscribe()


def test_create_transport_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError):
        create_transport(backend="kafka")


def test_nng_transport_requires_address_and_topic() -> None:
    with pytest.raises(TransportError):
        NngTransport()
    with pytest.raises(TransportError):
        NngTransport(sub_address=f"tcp://127.0.0.1:{_free_port()}")


def test_nng_loopback_receives_compressed_large_message() -> None:
    port = _free_port()
    address = f"tcp://127.0.0.1:{port}"
    publisher = NngTransport(pub_address=address, compress_threshold=1024)
    subscriber = NngTransport(sub_address=address, topics=("market.tick",))
    big = {"stocks": [{"symbol": f"{i:06d}", "price": 9.9} for i in range(2000)]}
    try:
        received: list[tuple[str, dict]] = []
        deadline = time.time() + 10
        while time.time() < deadline and not received:
            publisher.publish("market.tick", {"seq": 0})
            publisher.publish("market.tick", big)
            received.extend(subscriber.poll(0.2))
        assert received, "NNG 回环未收到消息"
        topic, payload = received[-1]
        assert topic == "market.tick"
        assert payload["stocks"][0]["symbol"] == "000000"
        stats = publisher.status()["stats"]
        assert stats["compressed"] >= 1
        assert subscriber.status()["stats"]["received"] >= 1
    finally:
        subscriber.close()
        publisher.close()
