"""BATCH-41 R12-P1-1：模块级 APIHandler/路由表契约与多实例隔离回归。"""

from __future__ import annotations

import json
import socket
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.network.http.api_handler import APIHandler  # noqa: E402
from task_engine.network.http.api_server import APIServer  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(
    method: str, url: str, payload: dict | None = None, headers: dict | None = None
) -> tuple[int, Any, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        request.add_header(k, v)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body), dict(response.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            parsed: Any = json.loads(body)
        except json.JSONDecodeError:
            parsed = body
        return exc.code, parsed, dict(exc.headers)


@pytest.fixture
def api_base() -> Iterator[str]:
    port = _free_port()
    server = APIServer(services=[], host="127.0.0.1", port=port, auth_token="")
    server.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


def _start_server(token: str) -> tuple[APIServer, str]:
    port = _free_port()
    server = APIServer(services=[], host="127.0.0.1", port=port, auth_token=token)
    server.start()
    return server, f"http://127.0.0.1:{port}"


def test_handler_is_module_level_and_no_nested_class() -> None:
    assert APIHandler.__qualname__ == "APIHandler"
    source = (
        Path(__file__).resolve().parent.parent / "network/http/api_server.py"
    ).read_text("utf-8")
    assert "class _Handler" not in source


def test_public_root_endpoints_and_unknown_404(api_base: str) -> None:
    for path in ("/api", "/api/v1", "/api/v1/"):
        status, body, _ = _call("GET", api_base + path)
        assert status == 200, (path, status, body)
        assert body["version"] == "v1"
        assert any(item["path"] == "/api/v1/services" for item in body["endpoints"])
    status, body, _ = _call("GET", api_base + "/api/v1/nope")
    assert status == 404
    assert body == {"error": "not found", "path": "/api/v1/nope"}
    status, body, _ = _call("POST", api_base + "/api/v1/nope", {})
    assert status == 404
    assert body == {"error": "not found", "path": "/api/v1/nope"}


def test_auth_required_and_token_accepted() -> None:
    server, base = _start_server("tok-a")
    try:
        status, body, headers = _call("GET", base + "/api/v1/services")
        assert status == 401
        assert body.get("error")
        assert "x-request-id" in {k.lower() for k in headers}
        status, body, _ = _call(
            "GET", base + "/api/v1/services", headers={"X-API-Token": "tok-a"}
        )
        assert status == 200
        assert isinstance(body, dict)
        # 只读发现入口保持公开
        status, _, _ = _call("GET", base + "/api/v1")
        assert status == 200
    finally:
        server.stop()


def test_route_dispatch_get_known_paths(api_base: str) -> None:
    status, body, headers = _call("GET", api_base + "/api/v1/services")
    assert status == 200
    assert "services" in body
    assert "x-request-id" in {k.lower() for k in headers}
    status, body, _ = _call("GET", api_base + "/api/v1/audit")
    assert status in (200, 501)
    assert isinstance(body, dict)
    # 路由表应保留既有 404 语义（任务管理器未注入时）
    status, body, _ = _call("GET", api_base + "/api/v1/tasks")
    assert status in (200, 404, 503)
    assert isinstance(body, dict)


def test_post_invalid_class_path_returns_400(api_base: str) -> None:
    status, body, _ = _call("POST", api_base + "/api/v1/run", {"class": 123})
    assert status == 400
    assert body["error"] == "invalid class_path"
    status, body, _ = _call("POST", api_base + "/api/v1/run", {"class": "   "})
    assert status == 400
    assert body["error"] == "invalid class_path"
    status, body, _ = _call("POST", api_base + "/api/v1/run", {})
    assert status == 400
    assert body["error"] == "need 'service' or 'class'"


def test_multiple_api_instances_isolated() -> None:
    server_a, base_a = _start_server("tok-a")
    server_b, base_b = _start_server("tok-b")
    try:
        status, _, _ = _call(
            "GET", base_a + "/api/v1/services", headers={"X-API-Token": "tok-a"}
        )
        assert status == 200
        status, _, _ = _call(
            "GET", base_a + "/api/v1/services", headers={"X-API-Token": "tok-b"}
        )
        assert status == 401
        status, _, _ = _call(
            "GET", base_b + "/api/v1/services", headers={"X-API-Token": "tok-b"}
        )
        assert status == 200
        status, _, _ = _call(
            "GET", base_b + "/api/v1/services", headers={"X-API-Token": "tok-a"}
        )
        assert status == 401
    finally:
        server_a.stop()
        server_b.stop()
