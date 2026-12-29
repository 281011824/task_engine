"""消息控制面 Extension：复用引擎鉴权、路由和生命周期，不另起 Web 服务。"""

from __future__ import annotations

import argparse
import json
import logging
import threading
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from task_engine.core.extensions import Extension, ExtensionContext
from task_engine.messages.codec import MAX_MESSAGE_BYTES, MessageCodecError
from task_engine.messages.compat import (
    PROTOCOL_JSON,
    PROTOCOL_PROTOBUF_V1,
    ProtocolCompatError,
    ProtocolNegotiationError,
    decode_transport,
    envelope_from_json,
    protobuf_envelope_to_legacy,
    select_topic_protocol,
)
from task_engine.network.messaging.api import Message
from task_engine.network.messaging.bus import MessageBus
from task_engine.network.messaging.config import (
    load_bus,
    persist_override,
    read_config,
    validate_backend_config,
)
from task_engine.network.messaging.dataplane import aggregate, summarize_snapshot
from task_engine.network.messaging.errors import MessagingError

log = logging.getLogger(__name__)


def _json(handler: Any, status: int, payload: Any) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.end_headers()
    handler.wfile.write(body)


def _error(handler: Any, status: int, message: str) -> None:
    _json(handler, status, {"error": message})


class MessagingExtension(Extension):
    """显式加载且必须启动成功；可靠依赖失败时由引擎拒绝启动。"""

    name = "messaging"
    required = True
    PANEL_FILE = Path(__file__).with_name("panel.html")
    CHANNELS_PATH = "/api/v1/messaging/channels"

    def __init__(self) -> None:
        self._bus: MessageBus | None = None
        self._config_path: Path | None = None
        self._override_lock = threading.Lock()
        self._data_plane_provider: Any = None

    def register_cli(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--messaging-config",
            default="",
            help="消息通道声明 JSON；显式加载 messaging 扩展时必填",
        )

    def register_routes(self, ctx: ExtensionContext) -> None:
        ctx.routes.add("GET", "/api/v1/messaging", self._get)
        ctx.routes.add("GET", self.CHANNELS_PATH, self._get_channel)
        ctx.routes.add("POST", self.CHANNELS_PATH, self._post_channel)
        ctx.routes.add("GET", "/messaging", self._panel)

    def start(self, ctx: ExtensionContext) -> None:
        raw_path = str(getattr(ctx.args, "messaging_config", "")).strip()
        if not raw_path:
            raise ValueError("messaging extension requires --messaging-config")
        self._config_path = Path(raw_path).expanduser().resolve()
        self._bus = load_bus(self._config_path)
        health = self._bus.health()
        if not health["ok"]:
            self._bus.close()
            self._bus = None
            raise RuntimeError(f"消息通路健康检查失败：{health}")
        log.info("messaging control plane ready: %s", self._config_path)

    def stop(self) -> None:
        if self._bus is not None:
            self._bus.close()
            self._bus = None

    def bind_data_planes(self, provider: Any) -> None:
        """接入外部任务租约表；未接入时控制面显式报告 ``available=False``。"""
        self._data_plane_provider = provider
        log.info("messaging control plane bound to external data planes")

    def status(self) -> dict[str, Any]:
        if self._bus is None:
            return {"name": self.name, "ready": False}
        snapshot = self._bus.snapshot()
        return {
            "name": self.name,
            "ready": True,
            "healthy": snapshot["healthy"],
            "channels": len(snapshot["channels"]),
        }

    def _require_bus(self) -> MessageBus:
        if self._bus is None:
            raise RuntimeError("messaging extension is not ready")
        return self._bus

    def _get(self, handler: Any, path: str) -> None:
        try:
            bus = self._require_bus()
            if path == "/api/v1/messaging/health":
                health = bus.health()
                _json(handler, 200 if health["ok"] else 503, health)
                return
            if path == "/api/v1/messaging/audit":
                snapshot = bus.snapshot()
                _json(
                    handler,
                    200,
                    {
                        "audit": snapshot["audit"],
                        "dropped": snapshot["audit_dropped"],
                    },
                )
                return
            if path == "/api/v1/messaging/instances":
                _json(handler, 200, self._data_planes())
                return
            if path in ("/api/v1/messaging", "/api/v1/messaging/"):
                snapshot = bus.snapshot()
                snapshot["data_planes"] = self._data_planes()
                _json(handler, 200, snapshot)
                return
            _error(handler, 404, "not found")
        except Exception as exc:
            _error(handler, 503, str(exc))

    def _data_planes(self) -> dict[str, Any]:
        """聚合所有已注册数据面 + 本进程通道；唯一键冲突显式暴露。"""
        bus = self._bus
        engine_channels: list[dict[str, Any]] = []
        if bus is not None:
            engine_channels = summarize_snapshot(bus.snapshot())["channels"]
        if self._data_plane_provider is None:
            return {
                "available": False,
                "reason": "外部任务租约表未接入（仅显示本进程通道）",
                "complete": False,
                "instances": [],
                "channels": [],
                "totals": {
                    channel["topic"]: {
                        **{
                            name: channel[name]
                            for name in ("pending", "retries", "dead_letters")
                            if name in channel
                        },
                        "sources": 1,
                    }
                    for channel in engine_channels
                },
                "duplicate_keys": [],
                "stale_instances": [],
            }
        tasks = self._data_plane_provider()
        view = aggregate(list(tasks or []), engine_channels=engine_channels)
        view["available"] = True
        return view

    def _topic_from_path(self, path: str, suffix: str) -> str:
        prefix = f"{self.CHANNELS_PATH}/"
        if not path.startswith(prefix) or not path.endswith(suffix):
            return ""
        encoded = path[len(prefix) : -len(suffix)]
        topic = unquote(encoded)
        if not topic or "/" in topic or any(char.isspace() for char in topic):
            return ""
        return topic

    def _get_channel(self, handler: Any, path: str) -> None:
        try:
            bus = self._require_bus()
            if path == self.CHANNELS_PATH:
                channels = bus.snapshot()["channels"]
                _json(handler, 200, {"count": len(channels), "channels": channels})
                return
            topic = self._topic_from_path(path, "/explain")
            if not topic:
                _error(handler, 404, "channel explain route not found")
                return
            _json(handler, 200, bus.explain(topic))
        except MessagingError as exc:
            _error(handler, 404, str(exc))
        except Exception as exc:
            _error(handler, 503, str(exc))

    def _post_channel(self, handler: Any, path: str) -> None:
        publish_topic = self._topic_from_path(path, "/publish")
        if publish_topic:
            self._post_publish(handler, publish_topic)
            return
        protocol_topic = self._topic_from_path(path, "/protocol")
        if protocol_topic:
            self._post_protocol_override(handler, protocol_topic)
            return
        topic = self._topic_from_path(path, "/override")
        if not topic:
            _error(handler, 404, "channel override route not found")
            return
        ok, payload = handler._read_json()
        if not ok:
            _error(handler, 400, str(payload.get("error", "invalid JSON")))
            return
        if not isinstance(payload, dict) or set(payload) != {"backend"}:
            _error(handler, 422, "body must contain only backend")
            return
        backend = payload["backend"]
        if not isinstance(backend, str) or not backend.strip():
            _error(handler, 422, "backend must be a non-empty string")
            return
        try:
            bus = self._require_bus()
            with self._override_lock:
                candidate = bus.validate_override(topic, backend)
                if self._config_path is None:
                    raise RuntimeError("messaging config path is unavailable")
                raw = read_config(self._config_path)
                validate_backend_config(raw, candidate["selected_backend"])
                persist_override(self._config_path, topic, backend)
                staged = bus.stage_override(topic, backend)
            _json(
                handler,
                202,
                {
                    "ok": True,
                    "applied": False,
                    "restart_required": staged["restart_required"],
                    "channel": staged,
                },
            )
        except ValueError as exc:
            _error(handler, 422, str(exc))
        except MessagingError as exc:
            _error(handler, 409, str(exc))
        except OSError as exc:
            _error(handler, 500, f"配置写入失败：{exc}")
        except Exception as exc:
            _error(handler, 503, str(exc))

    @staticmethod
    def _read_raw_body(handler: Any) -> bytes:
        raw_length = handler.headers.get("Content-Length")
        if raw_length is None or not str(raw_length).strip():
            raise ValueError("Content-Length is required")
        try:
            length = int(str(raw_length))
        except ValueError as exc:
            raise ValueError(f"invalid Content-Length: {raw_length!r}") from exc
        if length <= 0:
            raise ValueError("request body must not be empty")
        if length > MAX_MESSAGE_BYTES:
            raise ValueError(f"request body too large: {length} > {MAX_MESSAGE_BYTES}")
        body = handler.rfile.read(length)
        if not isinstance(body, (bytes, bytearray)) or len(body) != length:
            raise ValueError("incomplete request body")
        return bytes(body)

    @staticmethod
    def _parse_publish_message(
        topic: str, body: bytes, content_type: str, protocol_header: str
    ) -> tuple[Message, str]:
        media_type = content_type.split(";", 1)[0].strip().lower()
        offered = protocol_header.strip() or (
            PROTOCOL_PROTOBUF_V1
            if media_type in ("application/x-protobuf", "application/protobuf")
            else PROTOCOL_JSON
        )
        protocol = select_topic_protocol(topic, offered, allow_legacy_json=True)
        if media_type in ("application/x-protobuf", "application/protobuf"):
            if protocol != PROTOCOL_PROTOBUF_V1:
                raise ProtocolNegotiationError(
                    f"protobuf content-type conflicts with protocol {protocol!r}"
                )
            proto = decode_transport(body, protocol)
            legacy = protobuf_envelope_to_legacy(proto)
            return Message.from_envelope(topic, legacy), protocol
        if media_type != "application/json":
            raise ValueError(
                f"unsupported Content-Type: {media_type or '<empty>'}; "
                "expected application/json or application/x-protobuf"
            )
        try:
            doc = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ProtocolCompatError(f"invalid JSON body: {exc}") from exc
        if not isinstance(doc, dict):
            raise ProtocolCompatError("JSON body must be an object")
        if protocol == PROTOCOL_PROTOBUF_V1 or "protocol_version" in doc:
            proto = envelope_from_json(doc)
            legacy = protobuf_envelope_to_legacy(proto)
            return Message.from_envelope(topic, legacy), PROTOCOL_PROTOBUF_V1
        return Message.from_envelope(topic, doc), PROTOCOL_JSON

    def _post_publish(self, handler: Any, topic: str) -> None:
        try:
            bus = self._require_bus()
            headers = handler.headers
            content_type = str(headers.get("Content-Type", ""))
            protocol_header = str(headers.get("X-Protocol", ""))
            body = self._read_raw_body(handler)
            message, request_protocol = self._parse_publish_message(
                topic, body, content_type, protocol_header
            )
            bus.publish(
                topic,
                message.payload,
                message_id=message.message_id,
                published_at=message.published_at,
            )
            transport_protocol = bus.protocol_for(topic)
            _json(
                handler,
                202,
                {
                    "accepted": True,
                    "topic": topic,
                    "message_id": message.message_id,
                    "request_protocol": request_protocol,
                    "transport_protocol": transport_protocol,
                },
            )
        except (
            ValueError,
            ProtocolCompatError,
            ProtocolNegotiationError,
            MessageCodecError,
        ) as exc:
            _error(handler, 422, str(exc))
        except MessagingError as exc:
            _error(handler, 409, str(exc))
        except Exception as exc:
            _error(handler, 503, str(exc))

    def _post_protocol_override(self, handler: Any, topic: str) -> None:
        try:
            bus = self._require_bus()
            ok, payload = handler._read_json()
            if not ok:
                _error(handler, 400, str(payload.get("error", "invalid JSON")))
                return
            if not isinstance(payload, dict) or set(payload) != {"protocol"}:
                raise ValueError("body must contain only protocol")
            protocol = payload["protocol"]
            if protocol is not None and not isinstance(protocol, str):
                raise ValueError("protocol must be a string or null")
            effective = bus.set_protocol_override(topic, protocol)
            _json(
                handler,
                200,
                {
                    "topic": topic,
                    "protocol": effective,
                    "runtime_override": protocol is not None,
                },
            )
        except (ValueError, ProtocolCompatError, ProtocolNegotiationError) as exc:
            _error(handler, 422, str(exc))
        except MessagingError as exc:
            _error(handler, 409, str(exc))
        except Exception as exc:
            _error(handler, 503, str(exc))

    def _panel(self, handler: Any, path: str) -> None:
        if path not in ("/messaging", "/messaging/"):
            _error(handler, 404, "not found")
            return
        try:
            body = self.PANEL_FILE.read_bytes()
        except OSError as exc:
            _error(handler, 500, f"消息面板读取失败：{exc}")
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)


EXPORT = MessagingExtension()
