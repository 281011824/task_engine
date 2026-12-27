"""跨进程话题传输：NNG PUB/SUB + 本地 EventBus 适配。

为什么需要它
------------
``core.events.EventBus`` 是**进程内**发布订阅：module（process 载体）与
project（外部进程）各自有独立进程，事件总线互不可见。大型全量快照这类
payload（数千个实体 × 数十字段）也不能靠进程内字典传递，必须序列化后走
真正的跨进程链路。系统已依赖 ``pynng``，因此默认提供 NNG PUB/SUB 后端，
并保留 local 后端用于单测和单进程场景。

帧格式（一条 NNG 消息）::

    <topic ascii> SP <flag> <body>

* ``flag = 0``：body 是 UTF-8 JSON；
* ``flag = 1``：body 是 zlib 压缩后的 UTF-8 JSON（超过压缩阈值才启用）；
* 订阅端用 ``topic + SP`` 作为前缀过滤，避免不同主题串流。

大消息与实时性
--------------
* 超过 ``compress_threshold`` 自动压缩，超过 ``max_message_bytes`` 直接拒绝
  （抛 ``MessageTooLarge``，不静默截断）；
* PUB/SUB 不持久化：订阅端处理慢时 NNG 会丢消息。丢消息无法在 PUB 侧精确
  统计，因此 ``status()`` 暴露接收/解码/压缩统计，业务侧应以"最新快照"语义
  消费，而不是假设每条必达；需要可靠投递请走引擎的任务队列。
"""

from __future__ import annotations

import json
import logging
import threading
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

logger = logging.getLogger(__name__)

try:  # pynng >= 0.9；旧版包名 nng（与原版 nngpy 区分）
    import pynng as _nng
except ImportError:  # pragma: no cover - 环境缺依赖时给出明确错误
    try:
        import nng as _nng
    except ImportError:  # pragma: no cover
        _nng = None

DEFAULT_COMPRESS_THRESHOLD = 64 * 1024
DEFAULT_MAX_MESSAGE_BYTES = 64 * 1024 * 1024
SEP = b" "
FLAG_RAW = b"0"
FLAG_ZLIB = b"1"

BACKEND_LOCAL = "local"
BACKEND_NNG = "nng"
BACKENDS = (BACKEND_LOCAL, BACKEND_NNG)


class MessageTooLarge(ValueError):
    """单条消息超过上限；宁可报错也不截断成半条数据。"""


class TransportError(RuntimeError):
    """传输层不可用（缺依赖、地址非法、连接失败等）。"""


@dataclass
class TransportStats:
    published: int = 0
    received: int = 0
    bytes_out: int = 0
    bytes_in: int = 0
    compressed: int = 0
    decode_errors: int = 0
    dropped: int = 0
    last_error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "published": self.published,
            "received": self.received,
            "bytes_out": self.bytes_out,
            "bytes_in": self.bytes_in,
            "compressed": self.compressed,
            "decode_errors": self.decode_errors,
            "dropped": self.dropped,
            "last_error": self.last_error,
            **self.extra,
        }


@runtime_checkable
class Transport(Protocol):
    """节点级消息通道：一个节点一个发布地址 + 一个上游订阅地址。"""

    backend: str

    def publish(self, topic: str, payload: dict[str, Any]) -> None: ...

    def poll(self, timeout: float = 0.05) -> list[tuple[str, dict[str, Any]]]: ...

    def can_publish(self) -> bool: ...

    def can_subscribe(self) -> bool: ...

    def close(self) -> None: ...

    def status(self) -> dict[str, Any]: ...


def encode_frame(
    topic: str,
    payload: dict[str, Any],
    *,
    compress_threshold: int = DEFAULT_COMPRESS_THRESHOLD,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> bytes:
    """把 ``(topic, payload)`` 编码成一条可发送的字节帧。"""
    if not topic or any(char.isspace() for char in topic):
        raise ValueError(f"topic must be non-blank without whitespace, got {topic!r}")
    if not isinstance(payload, dict):
        raise TypeError(f"payload must be dict, got {type(payload).__name__}")
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    flag = FLAG_RAW
    if compress_threshold > 0 and len(body) >= compress_threshold:
        body = zlib.compress(body, level=3)
        flag = FLAG_ZLIB
    frame = topic.encode("utf-8") + SEP + flag + body
    if len(frame) > max_message_bytes:
        raise MessageTooLarge(
            f"message {len(frame)} bytes exceeds limit {max_message_bytes}"
            f"（topic={topic}）；请分片或改用任务队列"
        )
    return frame


def decode_frame(frame: bytes) -> tuple[str, dict[str, Any]]:
    """解析字节帧；坏帧抛 ``ValueError``，由调用方计入 decode_errors。"""
    head, sep, rest = frame.partition(SEP)
    if not sep or len(rest) < 1:
        raise ValueError("malformed frame: missing topic/flag separator")
    topic = head.decode("utf-8")
    flag, body = rest[:1], rest[1:]
    if flag == FLAG_ZLIB:
        body = zlib.decompress(body)
    elif flag != FLAG_RAW:
        raise ValueError(f"unknown flag byte: {flag!r}")
    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("payload must be a JSON object")
    return topic, payload


class LocalTransport:
    """进程内后端：包一层 EventBus，保持与 NNG 后端相同 API。"""

    backend = BACKEND_LOCAL

    def __init__(self, topics: tuple[str, ...] = (), *, event_bus: Any = None) -> None:
        from task_engine.core.events import get_event_bus

        self._bus = event_bus or get_event_bus()
        self._subscriptions: dict[str, Any] = {}
        self._stats = TransportStats()
        self._lock = threading.RLock()
        for topic in topics:
            self._subscribe(topic)

    def _subscribe(self, topic: str) -> None:
        with self._lock:
            if topic in self._subscriptions:
                return
            try:
                self._bus.register_topic(topic)
            except ValueError:
                pass  # 已注册则复用
            subscription = self._bus.subscribe(topic)
            if subscription is None:
                raise TransportError(f"订阅 {topic} 失败：已达订阅上限")
            self._subscriptions[topic] = subscription

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            raise TypeError(f"payload must be dict, got {type(payload).__name__}")
        with self._lock:
            try:
                self._bus.register_topic(topic)
            except ValueError:
                pass
            self._bus.publish(topic, payload)
            self._stats.published += 1
            self._stats.bytes_out += len(json.dumps(payload, ensure_ascii=False))

    def poll(self, timeout: float = 0.05) -> list[tuple[str, dict[str, Any]]]:
        if timeout < 0:
            raise ValueError(f"timeout must be >= 0, got {timeout}")
        out: list[tuple[str, dict[str, Any]]] = []
        with self._lock:
            items = list(self._subscriptions.items())
        for topic, subscription in items:
            batch = subscription.poll(timeout)
            if batch.gaps:
                self._stats.dropped += batch.gaps
            for event in batch.events:
                out.append((topic, dict(event.payload)))
                self._stats.received += 1
        return out

    def can_publish(self) -> bool:
        return True

    def can_subscribe(self) -> bool:
        return bool(self._subscriptions)

    def close(self) -> None:
        with self._lock:
            for subscription in self._subscriptions.values():
                subscription.close()
            self._subscriptions.clear()

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "topics": sorted(self._subscriptions),
            "stats": self._stats.to_dict(),
        }


class NngTransport:
    """NNG PUB/SUB 后端：同一节点只用一个发布地址 + 一个上游订阅地址。"""

    backend = BACKEND_NNG

    def __init__(
        self,
        *,
        pub_address: str = "",
        sub_address: str = "",
        topics: tuple[str, ...] = (),
        compress_threshold: int = DEFAULT_COMPRESS_THRESHOLD,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
    ) -> None:
        if _nng is None:  # pragma: no cover
            raise TransportError(
                "NNG 后端不可用：请安装 pynng（pip install pynng>=0.9）"
            )
        if not pub_address and not sub_address:
            raise TransportError("NNG 后端至少需要 pub_address 或 sub_address 之一")
        self._compress_threshold = compress_threshold
        self._max_message_bytes = max_message_bytes
        self._lock = threading.RLock()
        self._stats = TransportStats()
        self._topics = tuple(topics)
        self._pub_address = pub_address
        self._sub_address = sub_address
        self._pub = None
        self._sub = None
        if pub_address:
            self._pub = _nng.Pub0(listen=pub_address)
            logger.info("NNG 发布监听：%s", pub_address)
        if sub_address:
            self._sub = _nng.Sub0(dial=sub_address)
            if not topics:
                raise TransportError("NNG 订阅端必须声明至少一个 topic")
            for topic in topics:
                self._sub.subscribe(topic.encode("utf-8") + SEP)
            logger.info("NNG 订阅上游：%s topics=%s", sub_address, topics)

    def publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self._pub is None:
            raise TransportError("本节点未配置 pub_address，无法发布")
        frame = encode_frame(
            topic,
            payload,
            compress_threshold=self._compress_threshold,
            max_message_bytes=self._max_message_bytes,
        )
        with self._lock:
            self._pub.send(frame)
            self._stats.published += 1
            self._stats.bytes_out += len(frame)
            position = len(topic.encode("utf-8")) + 1
            if frame[position : position + 1] == FLAG_ZLIB:
                self._stats.compressed += 1

    def poll(self, timeout: float = 0.05) -> list[tuple[str, dict[str, Any]]]:
        if timeout < 0:
            raise ValueError(f"timeout must be >= 0, got {timeout}")
        if self._sub is None:
            return []
        deadline = time.monotonic() + timeout
        out: list[tuple[str, dict[str, Any]]] = []
        while True:
            try:
                frame = self._sub.recv(block=False)
            except _nng.TryAgain:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return out
                time.sleep(min(0.005, remaining))
                continue
            except Exception as exc:  # pragma: no cover - 套接字异常
                self._stats.last_error = str(exc)
                logger.warning("NNG 接收失败：%s", exc)
                return out
            try:
                topic, payload = decode_frame(frame)
            except Exception as exc:
                self._stats.decode_errors += 1
                self._stats.last_error = str(exc)
                logger.warning("丢弃坏消息：%s", exc)
                continue
            out.append((topic, payload))
            self._stats.received += 1
            self._stats.bytes_in += len(frame)

    def can_publish(self) -> bool:
        return self._pub is not None

    def can_subscribe(self) -> bool:
        return self._sub is not None

    def close(self) -> None:
        with self._lock:
            for socket in (self._sub, self._pub):
                if socket is not None:
                    try:
                        socket.close()
                    except Exception:  # pragma: no cover - 关闭幂等
                        pass
            self._sub = None
            self._pub = None

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "pub_address": self._pub_address,
            "sub_address": self._sub_address,
            "topics": list(self._topics),
            "stats": self._stats.to_dict(),
        }


def create_transport(
    *,
    backend: str = BACKEND_LOCAL,
    pub_address: str = "",
    sub_address: str = "",
    topics: tuple[str, ...] = (),
    event_bus: Any = None,
    compress_threshold: int = DEFAULT_COMPRESS_THRESHOLD,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> Transport:
    """按配置创建传输后端；未知后端直接报错，不静默降级。"""
    if backend == BACKEND_LOCAL:
        return LocalTransport(topics, event_bus=event_bus)
    if backend == BACKEND_NNG:
        return NngTransport(
            pub_address=pub_address,
            sub_address=sub_address,
            topics=topics,
            compress_threshold=compress_threshold,
            max_message_bytes=max_message_bytes,
        )
    raise ValueError(f"unknown transport backend: {backend!r}（可选 {BACKENDS}）")


__all__ = [
    "BACKENDS",
    "BACKEND_LOCAL",
    "BACKEND_NNG",
    "DEFAULT_COMPRESS_THRESHOLD",
    "DEFAULT_MAX_MESSAGE_BYTES",
    "LocalTransport",
    "MessageTooLarge",
    "NngTransport",
    "Transport",
    "TransportError",
    "TransportStats",
    "create_transport",
    "decode_frame",
    "encode_frame",
]
