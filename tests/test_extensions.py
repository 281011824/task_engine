"""扩展机制测试：CLI 注册、路由挂载、鉴权与业务包加载。"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import urllib.error
import urllib.request

from task_engine.core.events import EventBus
from task_engine.core.extensions import (
    Extension,
    ExtensionContext,
    RouteRegistry,
    load_extensions,
)
from task_engine.network.http.api_server import APIServer


class DummyExtension(Extension):
    name = "dummy"

    def __init__(self) -> None:
        self.started = False
        self.stopped = False
        self.flag: str | None = None

    def register_cli(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--dummy-flag", default="default")

    def register_routes(self, ctx: ExtensionContext) -> None:
        ctx.routes.add("GET", "/api/v1/dummy", self._handle)

    def start(self, ctx: ExtensionContext) -> None:
        self.started = True
        self.flag = getattr(ctx.args, "dummy_flag", None)

    def stop(self) -> None:
        self.stopped = True

    def _handle(self, handler, path: str) -> None:
        handler._send_json(200, {"ok": True, "flag": self.flag, "path": path})


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(url: str, token: str = "") -> tuple[int, dict]:
    headers = {"X-API-Token": token} if token else {}
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_load_extension_by_module_path() -> None:
    extensions = load_extensions(["task_engine.business.trading"])
    assert len(extensions) == 1
    assert extensions[0].name == "trading"


def test_extension_cli_routes_and_lifecycle() -> None:
    extension = DummyExtension()
    parser = argparse.ArgumentParser()
    extension.register_cli(parser)
    args = parser.parse_args(["--dummy-flag", "custom"])

    ctx = ExtensionContext(
        args=args,
        event_bus=EventBus(),
        routes=RouteRegistry(),
        state_dir="/tmp",
        stop_event=threading.Event(),
    )
    extension.register_routes(ctx)
    extension.start(ctx)
    assert extension.started and extension.flag == "custom"

    port = _free_port()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        extension_routes=ctx.routes,
    )
    api.start()
    try:
        status, body = _get(f"http://127.0.0.1:{port}/api/v1/dummy")
        assert status == 200 and body["ok"] is True and body["flag"] == "custom"

        status, body = _get(f"http://127.0.0.1:{port}/api/v1/missing")
        assert status == 404 and body["error"] == "not found"
    finally:
        ctx.stop_event.set()
        api.stop()
        extension.stop()
    assert extension.stopped is True


def test_extension_routes_are_authenticated() -> None:
    extension = DummyExtension()
    ctx = ExtensionContext(
        args=argparse.Namespace(dummy_flag="x"),
        event_bus=EventBus(),
        routes=RouteRegistry(),
        state_dir="/tmp",
        stop_event=threading.Event(),
    )
    extension.register_routes(ctx)

    port = _free_port()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="secret",
        extension_routes=ctx.routes,
    )
    api.start()
    try:
        status, _ = _get(f"http://127.0.0.1:{port}/api/v1/dummy")
        assert status == 401
        status, body = _get(f"http://127.0.0.1:{port}/api/v1/dummy", token="secret")
        assert status == 200 and body["ok"] is True
    finally:
        ctx.stop_event.set()
        api.stop()
