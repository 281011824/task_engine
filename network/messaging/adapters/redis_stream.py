"""Redis Stream 可靠适配：Consumer Group + PENDING + 有界重试 + 死信。

可靠语义的硬约束（BATCH-2A 冻结，见 docs/financial-production-guidance.md §8）：

- 发布绝不再使用 ``XADD MAXLEN`` 自动裁剪：那会删掉尚未 XACK 的正文；
- ``maxlen`` 是容量水位而非裁剪目标；达到水位时只尝试回收已确认区间
  （``XTRIM MINID``，需服务端 >= 6.2），否则显式背压拒绝，绝不静默丢旧消息；
- PENDING 接管依赖 ``XAUTOCLAIM``；探测不到该能力时可靠订阅 fail-closed，
  ``health()`` 不得显示为绿。当前承诺仍为 at-least-once，幂等由业务承担。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from functools import partial
from typing import Any

from task_engine.core.delivery.inbox_guard import InboxBusy, InboxGuard
from task_engine.core.redis_compat import (
    classify_redis_version,
    redis_version_note,
)
from task_engine.core.redis_stream_support import (
    dead_letter_stream,
    parse_pending_entry,
)
from task_engine.messages.codec import MessageCodecError
from task_engine.messages.compat import (
    PROTOCOL_JSON,
    PROTOCOL_PROTOBUF_V1,
    ProtocolCompatError,
    ProtocolNegotiationError,
    decode_transport,
    encode_transport,
    legacy_envelope_to_protobuf,
    normalize_protocol_options,
    protobuf_envelope_to_legacy,
    select_topic_protocol,
)
from task_engine.network.messaging.api import (
    Message,
    MessageHandler,
    PublishReceipt,
    utc_now,
)
from task_engine.network.messaging.errors import (
    AcknowledgementError,
    BackpressureError,
    PermanentMessageError,
    RouteUnavailable,
)
from task_engine.network.messaging.policy import REDIS_CAPABILITIES, ChannelPolicy

log = logging.getLogger(__name__)

_RECLAIM_PROBE_GROUP = "capability-probe"
_TRIM_MINID_VERSION = (6, 2)

try:
    import redis as _redis
except ImportError:  # pragma: no cover
    _redis = None  # type: ignore[assignment]


class RedisStreamSubscription:
    """单线程订阅；同一 Stream 内按 ID 顺序处理，跨通道不承诺全局顺序。"""

    def __init__(
        self,
        adapter: RedisStreamAdapter,
        policy: ChannelPolicy,
        *,
        consumer_name: str,
    ) -> None:
        self._adapter = adapter
        self._client = adapter.client
        self._topic = policy.topic
        self._stream = adapter.stream_name(self._topic)
        self._group = adapter.group
        self._consumer = (
            consumer_name or f"{adapter.consumer_name}-{uuid.uuid4().hex[:8]}"
        )
        self._max_delivery = adapter.max_delivery
        self._claim_min_idle_ms = adapter.claim_min_idle_ms
        self._claim_interval = adapter.claim_interval
        self._next_claim = 0.0
        self._retry_after = 0.0
        self._closed = False
        self._run_lock = threading.Lock()
        self._inbox: InboxGuard | None = None
        self._stats = {
            "received": 0,
            "handled": 0,
            "acked": 0,
            "retries": 0,
            "dead_letters": 0,
            "ack_failures": 0,
            "claimed": 0,
            "busy": 0,
        }
        self._last_error = ""
        try:
            self._client.xgroup_create(self._stream, self._group, mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise RouteUnavailable(
                    f"{self._topic}: 创建 Redis consumer group 失败：{exc}"
                ) from exc

    def bind_inbox(self, inbox: InboxGuard | None) -> None:
        """接入持久 inbox：重投只重放结果，不重复执行副作用。"""
        self._inbox = inbox

    def _read_batch(self, timeout: float, count: int) -> list[tuple[str, Any]]:
        result = self._client.xreadgroup(
            self._group,
            self._consumer,
            {self._stream: "0"},
            count=count,
        )
        batch = result[0][1] if result and result[0] else []
        if batch:
            return list(batch)
        block = max(1, int(timeout * 1000)) if timeout > 0 else None
        result = self._client.xreadgroup(
            self._group,
            self._consumer,
            {self._stream: ">"},
            count=count,
            block=block,
        )
        return list(result[0][1]) if result and result[0] else []

    def _claim_stale(self, count: int) -> None:
        now = time.monotonic()
        if now < self._next_claim:
            return
        self._next_claim = now + self._claim_interval
        result = self._client.xautoclaim(
            self._stream,
            self._group,
            self._consumer,
            min_idle_time=self._claim_min_idle_ms,
            count=count,
        )
        claimed = (
            result[1] if isinstance(result, (list, tuple)) and len(result) > 1 else []
        )
        self._stats["claimed"] += len(claimed)

    def _delivery_count(self, message_id: str) -> int:
        rows = self._client.xpending_range(
            self._stream,
            self._group,
            min=message_id,
            max=message_id,
            count=1,
        )
        if not rows:
            return 1
        return parse_pending_entry(rows[0]).delivery_count

    def _ack(self, message_id: str) -> None:
        try:
            acknowledged = self._client.xack(self._stream, self._group, message_id)
        except Exception as exc:
            self._stats["ack_failures"] += 1
            self._last_error = str(exc)
            raise AcknowledgementError(
                f"{self._topic}: XACK {message_id} 失败：{exc}"
            ) from exc
        if int(acknowledged) != 1:
            self._stats["ack_failures"] += 1
            self._last_error = f"XACK returned {acknowledged}"
            raise AcknowledgementError(
                f"{self._topic}: XACK {message_id} 返回 {acknowledged}，预期 1"
            )
        self._stats["acked"] += 1

    def _dead_letter(
        self,
        message_id: str,
        fields: Any,
        error: Exception,
        delivery_count: int,
    ) -> None:
        self._client.xadd(
            dead_letter_stream(self._stream),
            {
                "original_id": str(message_id),
                "envelope": json.dumps(fields, ensure_ascii=False, default=str),
                "error_type": type(error).__name__,
                "error": str(error)[:1000],
                "delivery_count": str(delivery_count),
                "consumer": self._consumer,
                "failed_at": utc_now(),
            },
            maxlen=self._adapter.dead_letter_maxlen,
            approximate=True,
        )
        self._stats["dead_letters"] += 1

    def run_once(
        self,
        handler: MessageHandler,
        *,
        timeout: float = 0.05,
        max_messages: int = 10,
    ) -> int:
        if self._closed:
            return 0
        if timeout < 0:
            raise ValueError("timeout must be >= 0")
        if max_messages < 1:
            raise ValueError("max_messages must be >= 1")
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("a subscription can only have one active reader")
        try:
            now = time.monotonic()
            if now < self._retry_after:
                time.sleep(min(timeout, self._retry_after - now))
                return 0
            self._claim_stale(max_messages)
            batch = self._read_batch(timeout, max_messages)
            handled = 0
            for message_id, fields in batch:
                self._stats["received"] += 1
                delivery_count = self._delivery_count(str(message_id))
                try:
                    envelope = self._adapter._decode(fields, self._topic)
                    try:
                        message = Message.from_envelope(
                            self._topic, envelope, delivery_count=delivery_count
                        )
                    except (TypeError, ValueError) as decode_error:
                        raise PermanentMessageError(str(decode_error)) from decode_error
                    if delivery_count > self._max_delivery:
                        raise PermanentMessageError("delivery limit exceeded")
                    if self._inbox is None:
                        handler(message)
                    else:
                        self._inbox.run(
                            message.message_id,
                            self._topic,
                            partial(handler, message),
                        )
                except InboxBusy:
                    # 另一消费者持租约：不执行也不 ACK，留在 PEL 等 claim 后重投
                    self._stats["busy"] += 1
                    self._last_error = "inbox busy"
                    continue
                except Exception as exc:
                    permanent = isinstance(exc, PermanentMessageError)
                    permanent = permanent or delivery_count >= self._max_delivery
                    if not permanent:
                        self._stats["retries"] += 1
                        self._last_error = str(exc)
                        delay = min(60.0, self._claim_min_idle_ms / 1000)
                        self._retry_after = time.monotonic() + delay
                        raise
                    self._dead_letter(str(message_id), fields, exc, delivery_count)
                    self._ack(str(message_id))
                    continue
                self._ack(str(message_id))
                self._retry_after = 0.0
                self._last_error = ""
                self._stats["handled"] += 1
                handled += 1
            return handled
        except Exception as exc:
            self._last_error = str(exc)
            raise
        finally:
            self._run_lock.release()

    def status(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "topic": self._topic,
            "stream": self._stream,
            "group": self._group,
            "consumer": self._consumer,
            "protocol": self._adapter.protocol_for(self._topic),
            "closed": self._closed,
            "ok": not self._closed,
            "last_error": self._last_error,
            "retry_after_seconds": round(
                max(0.0, self._retry_after - time.monotonic()), 3
            ),
            **self._stats,
        }
        try:
            pending = self._client.xpending(self._stream, self._group)
            result.update(
                depth=int(self._client.xlen(self._stream)),
                pending=int(pending.get("pending", 0)),
                dead_letter_depth=int(self._client.xlen(f"{self._stream}:dead")),
                max_delivery=self._max_delivery,
                claim_min_idle_ms=self._claim_min_idle_ms,
            )
        except Exception as exc:
            result["ok"] = False
            result["status_error"] = str(exc)
        return result

    def close(self) -> None:
        self._closed = True


class RedisStreamAdapter:
    """Redis Stream 后端适配器（RELIABLE 持久交付、消费组与死信）。"""

    backend = "redis"
    capabilities = REDIS_CAPABILITIES

    def __init__(
        self,
        *,
        url: str = "redis://localhost:6379/0",
        stream_prefix: str = "task_engine:messages:",
        group: str = "task-engine-messages",
        consumer_name: str = "engine",
        maxlen: int = 100_000,
        dead_letter_maxlen: int = 10_000,
        max_delivery: int = 5,
        claim_min_idle_ms: int = 60_000,
        claim_interval: float = 30.0,
        client: Any = None,
        protocol: str = PROTOCOL_JSON,
        protocol_overrides: Mapping[str, str] | None = None,
    ) -> None:
        self._protocol, self._protocol_overrides = normalize_protocol_options(
            protocol, protocol_overrides
        )
        self._protocol_counts: dict[str, int] = {
            PROTOCOL_JSON: 0,
            PROTOCOL_PROTOBUF_V1: 0,
        }
        if not stream_prefix:
            raise ValueError("stream_prefix must not be blank")
        if not group.strip() or not consumer_name.strip():
            raise ValueError("group and consumer_name must not be blank")
        if min(maxlen, dead_letter_maxlen, max_delivery, claim_min_idle_ms) < 1:
            raise ValueError("Redis limits and delivery counts must be >= 1")
        if claim_interval <= 0:
            raise ValueError("claim_interval must be > 0")
        if client is None:
            if _redis is None:
                raise RouteUnavailable("Redis 通路需要安装 redis 包")
            client = _redis.Redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=5.0,
                socket_timeout=3.0,
            )
        self.client = client
        self.stream_prefix = stream_prefix
        self.group = group
        self.consumer_name = consumer_name
        self.maxlen = maxlen
        self.dead_letter_maxlen = dead_letter_maxlen
        self.max_delivery = max_delivery
        self.claim_min_idle_ms = claim_min_idle_ms
        self.claim_interval = claim_interval
        self._subscriptions: list[RedisStreamSubscription] = []
        self._published = 0
        self._publish_errors = 0
        self._backpressure_rejections = 0
        self._last_trim_error = ""
        self._last_error = ""
        self._closed = False
        self._server_version = ""
        self._capability_detail = ""
        self._capabilities = {"xautoclaim": False, "trim_minid": False}
        try:
            self.client.ping()
        except Exception as exc:
            self._last_error = str(exc)
            close = getattr(self.client, "close", None)
            if close is not None:
                close()
            raise RouteUnavailable(f"Redis 不可用，拒绝启动可靠通路：{exc}") from exc
        self._detect_capabilities()

    # ------------------------------------------------------------ 能力预检
    def _detect_capabilities(self) -> None:
        """探测服务端真实能力；探不到即视为不可用，不默认成功。"""
        self._server_version = self._read_server_version()
        if classify_redis_version(self._server_version) == "legacy_fallback":
            log.warning(
                "RedisStreamAdapter: %s；可靠语义仅在能力探针通过时按回退路径运行",
                redis_version_note(self._server_version),
            )
        self._capabilities["trim_minid"] = self._version_at_least(*_TRIM_MINID_VERSION)
        probe_stream = f"{self.stream_prefix}__capability_probe__"
        try:
            # 先确保探测组存在，避免 NOGROUP 与"命令不支持"混淆；任何异常都 fail-closed
            try:
                self.client.xgroup_create(
                    probe_stream, _RECLAIM_PROBE_GROUP, id="0", mkstream=True
                )
            except Exception as exc:
                # 仅 BUSYGROUP（组已存在）可继续；连接/ACL/超时等错误必须显式
                # 标记能力不可用并保留原因，不能被静默吞掉后再模糊失败。
                if "BUSYGROUP" not in str(exc):
                    detail = str(exc).strip().splitlines()
                    self._capability_detail = (
                        detail[0] if detail else type(exc).__name__
                    )
                    log.warning(
                        "RedisStreamAdapter capability probe xgroup_create failed: %s",
                        self._capability_detail,
                    )
                    self._capabilities["xautoclaim"] = False
                    return
            self.client.xautoclaim(
                probe_stream,
                _RECLAIM_PROBE_GROUP,
                "capability-probe",
                min_idle_time=0,
                count=1,
            )
        except Exception as exc:
            detail = str(exc).strip().splitlines()
            reason = detail[0] if detail else type(exc).__name__
            self._capability_detail = reason
            self._capabilities["xautoclaim"] = False
        else:
            self._capabilities["xautoclaim"] = True

    def _read_server_version(self) -> str:
        try:
            info = self.client.info("server")
        except Exception as exc:
            self._capability_detail = f"读取服务端版本失败：{exc}"
            return ""
        value = info.get("redis_version", "") if isinstance(info, dict) else ""
        return str(value).strip()

    def _version_at_least(self, major: int, minor: int) -> bool:
        parts = self._server_version.split(".")
        if len(parts) < 2:
            return False
        try:
            return (int(parts[0]), int(parts[1])) >= (major, minor)
        except ValueError:
            return False

    def _require_reclaim(self, topic: str) -> None:
        if self._capabilities.get("xautoclaim"):
            return
        raise RouteUnavailable(
            f"{topic}: 服务端 {self._server_version or 'unknown'} 缺少 XAUTOCLAIM，"
            "PENDING 无法被接管，RELIABLE 语义不可保证；"
            "请使用 Redis >= 6.2，或改用其他通道。本通路不做降级；"
            f"{redis_version_note(self._server_version)}。"
        )

    # ------------------------------------------------------------ 容量与保留
    def _stream_depth(self, stream: str) -> int:
        return int(self.client.xlen(stream))

    @staticmethod
    def _stream_id_key(value: str) -> tuple[int, int] | None:
        parts = value.split("-", 1)
        if len(parts) != 2:
            return None
        try:
            return (int(parts[0]), int(parts[1]))
        except ValueError:
            log.debug("redis_stream: invalid stream id %r", value)
            return None

    def _safe_trim_boundary(self, stream: str) -> str:
        """返回可安全删除的上界（严格小于该 ID 的条目均可回收）。

        必须对所有消费组取最小安全边界：只看当前组会删掉其他 group 尚未
        确认/投递的消息，属于静默消息丢失。
        """
        try:
            groups = self.client.xinfo_groups(stream)
        except Exception as exc:
            self._last_trim_error = f"读取消费组进度失败：{exc}"
            return ""
        group_rows = [g for g in (groups or []) if isinstance(g, dict)]
        names = [str(g.get("name")) for g in group_rows if g.get("name")]
        if not names:
            names = [self.group]
        last_delivered = {
            str(g.get("name")): str(
                g.get("last-delivered-id") or g.get("last_delivered_id") or ""
            )
            for g in group_rows
            if g.get("name")
        }
        boundaries: list[str] = []
        for name in names:
            try:
                rows = self.client.xpending_range(
                    stream, name, min="-", max="+", count=1
                )
            except Exception as exc:
                self._last_trim_error = f"读取消费组 {name} PENDING 失败：{exc}"
                return ""
            if rows:
                row = rows[0] if isinstance(rows[0], dict) else {}
                candidate = str(row.get("message_id") or row.get("messageId") or "")
            else:
                candidate = last_delivered.get(name, "")
            if not candidate or self._stream_id_key(candidate) is None:
                self._last_trim_error = f"无法确定消费组 {name} 安全裁剪边界"
                return ""
            boundaries.append(candidate)
        if not boundaries:
            return ""
        return min(boundaries, key=lambda value: self._stream_id_key(value) or (0, 0))

    def _relieve_pressure(self, stream: str) -> None:
        """只回收已确认区间；无法证明安全时保持原样，由背压阻断发布。"""
        if not self._capabilities.get("trim_minid"):
            self._last_trim_error = (
                f"服务端 {self._server_version or 'unknown'} 不支持 XTRIM MINID，"
                "无法安全回收已确认消息"
            )
            return
        boundary = self._safe_trim_boundary(stream)
        if not boundary:
            self._last_trim_error = "无法确定安全裁剪边界（可能仍存在未投递消息）"
            return
        try:
            self.client.xtrim(stream, minid=boundary, approximate=False)
        except Exception as exc:
            self._last_trim_error = f"安全回收失败：{exc}"
            log.error("Redis XTRIM MINID failed stream=%s: %s", stream, exc)
            return
        self._last_trim_error = ""

    def _decode(self, fields: Any, topic: str) -> dict[str, Any]:  # noqa: ARG002
        if not isinstance(fields, dict):
            raise PermanentMessageError("Redis message fields must be a mapping")
        protocol_raw = fields.get("protocol", PROTOCOL_JSON)
        if isinstance(protocol_raw, (bytes, bytearray)):
            protocol = bytes(protocol_raw).decode("ascii", errors="replace")
        elif isinstance(protocol_raw, str):
            protocol = protocol_raw
        else:
            raise PermanentMessageError("Redis message protocol must be a string")
        raw = fields.get("envelope")
        if protocol == PROTOCOL_JSON:
            if not isinstance(raw, str):
                raise PermanentMessageError("Redis message requires an envelope field")
            try:
                envelope = json.loads(raw)
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise PermanentMessageError(f"invalid message envelope: {exc}") from exc
            if not isinstance(envelope, dict):
                raise PermanentMessageError("message envelope must be an object")
            return envelope
        if protocol == PROTOCOL_PROTOBUF_V1:
            if isinstance(raw, (bytes, bytearray)):
                encoded = bytes(raw).decode("ascii", errors="strict")
            elif isinstance(raw, str):
                encoded = raw
            else:
                raise PermanentMessageError(
                    "protobuf.v1 Redis message requires base64 envelope field"
                )
            try:
                decoded = base64.b64decode(encoded, validate=True)
                proto = decode_transport(decoded, PROTOCOL_PROTOBUF_V1)
                return protobuf_envelope_to_legacy(proto)
            except (
                ValueError,
                binascii.Error,
                MessageCodecError,
                ProtocolCompatError,
                ProtocolNegotiationError,
            ) as exc:
                raise PermanentMessageError(
                    f"invalid protobuf.v1 message envelope: {exc}"
                ) from exc
        raise PermanentMessageError(f"unsupported Redis message protocol: {protocol!r}")

    def stream_name(self, topic: str) -> str:
        return f"{self.stream_prefix}{topic}"

    def protocol_for(self, topic: str) -> str:
        return select_topic_protocol(
            topic, self._protocol, overrides=self._protocol_overrides
        )

    def set_protocol_override(self, topic: str, protocol: str | None) -> None:
        if not isinstance(topic, str) or not topic.strip():
            raise ProtocolCompatError("topic must be non-empty")
        if protocol is None:
            self._protocol_overrides.pop(topic, None)
            return
        if protocol not in (PROTOCOL_JSON, PROTOCOL_PROTOBUF_V1):
            raise ProtocolNegotiationError(
                f"unsupported protocol override: {protocol!r}"
            )
        self._protocol_overrides[topic] = protocol

    def publish(self, message: Message) -> PublishReceipt:
        if self._closed:
            raise RouteUnavailable("Redis 通路已关闭")
        stream = self.stream_name(message.topic)
        protocol = self.protocol_for(message.topic)
        if protocol == PROTOCOL_JSON:
            payload_fields: dict[str, Any] = {
                "envelope": json.dumps(
                    message.to_envelope(), ensure_ascii=False, separators=(",", ":")
                )
            }
        else:
            protobuf_envelope = legacy_envelope_to_protobuf(
                message.topic, message.to_envelope()
            )
            raw = encode_transport(protobuf_envelope, protocol)
            payload_fields = {
                "protocol": protocol,
                "envelope": base64.b64encode(raw).decode("ascii"),
            }
        try:
            depth = self._stream_depth(stream)
        except Exception as exc:
            self._publish_errors += 1
            self._last_error = str(exc)
            log.error("Redis XLEN failed topic=%s: %s", message.topic, exc)
            raise
        if depth >= self.maxlen:
            self._relieve_pressure(stream)
            depth = self._stream_depth(stream)
        if depth >= self.maxlen:
            self._backpressure_rejections += 1
            self._last_error = f"backpressure {depth}/{self.maxlen}"
            log.warning(
                "Redis XADD rejected by backpressure topic=%s depth=%d limit=%d",
                message.topic,
                depth,
                self.maxlen,
            )
            raise BackpressureError(
                f"{message.topic}: Stream {stream} 已达容量水位 "
                f"{depth}/{self.maxlen}，且无法安全回收已确认消息；"
                "本通路拒绝 XADD 以免删掉未确认正文。"
                "请扩容/加速消费者、提高 maxlen，或在确认后执行安全归档"
            )
        try:
            self.client.xadd(stream, payload_fields)
        except Exception as exc:
            self._publish_errors += 1
            self._last_error = str(exc)
            log.error("Redis XADD failed topic=%s: %s", message.topic, exc)
            raise
        self._published += 1
        self._protocol_counts[protocol] = self._protocol_counts.get(protocol, 0) + 1
        self._last_error = ""
        return PublishReceipt(message.message_id, message.topic, message.published_at)

    def subscribe(
        self,
        policy: ChannelPolicy,
        *,
        consumer_name: str = "",
        inbox: InboxGuard | None = None,
    ) -> RedisStreamSubscription:
        if self._closed:
            raise RouteUnavailable("Redis 通路已关闭")
        self._require_reclaim(policy.topic)
        subscription = RedisStreamSubscription(
            self, policy, consumer_name=consumer_name
        )
        subscription.bind_inbox(inbox)
        self._subscriptions.append(subscription)
        return subscription

    def can_publish(self) -> bool:
        return not self._closed

    def status(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "protocol": self._protocol,
            "protocol_overrides": dict(self._protocol_overrides),
            "protocol_counts": dict(self._protocol_counts),
            "published": self._published,
            "publish_errors": self._publish_errors,
            "last_error": self._last_error,
            "maxlen": self.maxlen,
            "retention": "never_trim_unacked",
            "capacity": {
                "policy": "backpressure",
                "backpressure_rejections": self._backpressure_rejections,
                "last_trim_error": self._last_trim_error,
            },
            "capabilities": dict(self._capabilities),
            "server_version": self._server_version,
            "capability_error": self._capability_detail,
            "dead_letter_maxlen": self.dead_letter_maxlen,
            "subscriptions": [item.status() for item in self._subscriptions],
        }

    def health(self) -> dict[str, Any]:
        try:
            self.client.ping()
            ping_ok = True
            error = ""
        except Exception as exc:
            ping_ok = False
            error = str(exc)
        status = self.status()
        subscriptions_ok = all(item["ok"] for item in status["subscriptions"])
        capability_ok = bool(self._capabilities.get("xautoclaim"))
        if not capability_ok and not error:
            error = (
                "XAUTOCLAIM 不可用，RELIABLE 的 PENDING 无法接管："
                f"{self._capability_detail or '服务端版本过低'}"
            )
        return {
            "backend": self.backend,
            "ok": ping_ok and subscriptions_ok and capability_ok and not self._closed,
            "error": error,
            "capabilities": dict(self._capabilities),
            "status": status,
        }

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for subscription in self._subscriptions:
            subscription.close()
        self._subscriptions.clear()
        close = getattr(self.client, "close", None)
        if close is not None:
            close()
