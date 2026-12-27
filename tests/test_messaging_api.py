"""消息控制面 HTTP/HTML 集成测试；复用真实 APIServer 与 Extension 路由。"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.events import EventBus
from task_engine.core.extensions import ExtensionContext, RouteRegistry
from task_engine.network.http.api_server import APIServer
from task_engine.network.messaging.extension import MessagingExtension


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _call(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str = "secret",
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("X-API-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode()
            if response.headers.get_content_type() == "application/json":
                return response.status, json.loads(body)
            return response.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


@pytest.fixture
def messaging_api(tmp_path: Path) -> Iterator[tuple[str, Path, MessagingExtension]]:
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
                "nng": {"pub_address": "tcp://127.0.0.1:5599"},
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
    try:
        yield f"http://127.0.0.1:{port}", config, extension
    finally:
        server.stop()
        extension.stop()


def test_messaging_snapshot_health_and_auth(messaging_api) -> None:
    base, _config, _extension = messaging_api
    assert _call("GET", f"{base}/api/v1/messaging", token="")[0] == 401
    status, snapshot = _call("GET", f"{base}/api/v1/messaging")
    assert status == 200
    assert snapshot["healthy"] is True
    assert snapshot["channels"][0]["selected_backend"] == "local"
    assert _call("GET", f"{base}/api/v1/messaging/health")[0] == 200


def test_channel_explain_and_staged_override_are_persistent(messaging_api) -> None:
    base, config, _extension = messaging_api
    status, explanation = _call(
        "GET", f"{base}/api/v1/messaging/channels/demo.input/explain"
    )
    assert status == 200
    assert explanation["selected_backend"] == "local"

    status, staged = _call(
        "POST",
        f"{base}/api/v1/messaging/channels/demo.input/override",
        {"backend": "auto"},
    )
    assert status == 202
    assert staged["applied"] is False
    assert staged["restart_required"] is True
    assert staged["channel"]["selected_backend"] == "local"
    assert staged["channel"]["pending_selected_backend"] == "nng"
    assert json.loads(config.read_text())["channels"][0]["backend"] == "auto"

    _status, snapshot = _call("GET", f"{base}/api/v1/messaging")
    assert snapshot["channels"][0]["restart_required"] is True
    assert any(item["action"] == "override_staged" for item in snapshot["audit"])


def test_override_validates_body_and_semantics(messaging_api) -> None:
    base, config, _extension = messaging_api
    original = config.read_text()
    status, _body = _call(
        "POST",
        f"{base}/api/v1/messaging/channels/demo.input/override",
        {"backend": "auto", "unexpected": True},
    )
    assert status == 422
    status, _body = _call(
        "POST",
        f"{base}/api/v1/messaging/channels/demo.input/override",
        {"backend": "unknown"},
    )
    assert status == 422
    assert config.read_text() == original


def test_messaging_panel_is_served_and_contains_safe_accessible_controls(
    messaging_api,
) -> None:
    base, _config, _extension = messaging_api
    status, body = _call("GET", f"{base}/messaging", token="")
    assert status == 200
    assert "消息控制与观测" in body
    assert 'aria-label="消息链路摘要"' in body
    assert "/api/v1/messaging" in body
    assert "重启后生效" in body


def test_required_messaging_extension_needs_config() -> None:
    extension = MessagingExtension()
    context = ExtensionContext(
        args=argparse.Namespace(messaging_config=""),
        event_bus=EventBus(),
        routes=RouteRegistry(),
        state_dir=".",
        stop_event=threading.Event(),
    )
    with pytest.raises(ValueError, match="messaging-config"):
        extension.start(context)


def test_engine_startup_fails_for_required_extension() -> None:
    from task_engine.run import _EngineState, _setup_extensions

    state = _EngineState(
        extensions=[MessagingExtension()],
        extension_args=argparse.Namespace(messaging_config=""),
    )
    state.panel_cfg = {"allow_engine_control": False}
    assert _setup_extensions(state) == 1
    assert state.active_extensions == []
