"""POST /api/v1/services 的行为契约：入参防御、创建、重名与删除。

这些用例在拆分 `_handle_create_service` 之前先固化行为，避免重构把
状态码/错误字段/校验顺序悄悄改掉。
"""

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

from task_engine.network.http.api_server import APIServer  # noqa: E402

HELLO = "task_engine.tasks.hello_world.HelloWorldTask"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(method: str, url: str, payload: dict | None = None) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


@pytest.fixture
def api_base() -> Iterator[str]:
    services: list = []
    port = _free_port()
    server = APIServer(
        services=services,
        host="127.0.0.1",
        port=port,
        auth_token="",
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.stop()


def test_create_service_rejects_bad_payload(api_base: str) -> None:
    url = f"{api_base}/api/v1/services"

    status, body = _call("POST", url, {})
    assert status == 400
    assert body == {"error": "missing required field: class"}

    status, body = _call("POST", url, {"class": HELLO, "name": 123})
    assert status == 400
    assert body == {"error": "name must be string"}

    status, body = _call("POST", url, {"class": HELLO, "kwargs": ["x"]})
    assert status == 400
    assert body == {"error": "kwargs must be object"}

    status, body = _call("POST", url, {"class": "not.a.real.Task"})
    assert status == 400
    assert body["error"] == "unknown task class"
    assert body["class"] == "not.a.real.Task"

    status, body = _call(
        "POST", url, {"class": HELLO, "name": "api_iso", "isolation": "yes"}
    )
    assert status == 400
    assert body == {"error": "isolation must be boolean"}


def test_create_service_rejects_bad_replicas_and_generation(api_base: str) -> None:
    url = f"{api_base}/api/v1/services"

    status, body = _call(
        "POST", url, {"class": HELLO, "name": "api_repl", "replicas": "many"}
    )
    assert status == 400
    assert body["error"] == "replicas must be integer"

    status, body = _call(
        "POST", url, {"class": HELLO, "name": "api_repl", "replicas": 0}
    )
    assert status == 400
    assert body["error"] == "replicas out of range [1, 1000]"

    status, body = _call(
        "POST", url, {"class": HELLO, "name": "api_repl", "generation": -1}
    )
    assert status == 400
    assert body["error"] == "generation must be >= 0"


def test_create_service_starts_then_rejects_duplicate(api_base: str) -> None:
    url = f"{api_base}/api/v1/services"
    payload = {"class": HELLO, "name": "api_hello", "kwargs": {"say_hello": "yo"}}

    status, body = _call("POST", url, payload)
    try:
        assert status == 201
        assert body["status"] == "started"
        assert body["name"] == "api_hello"
        assert body["source"] == "reflection"
        assert body["isolation"] is False
        assert body["services_count"] == 1

        status, body = _call("POST", url, payload)
        assert status == 409
        assert body["error"] == "service already exists"
        assert body["name"] == "api_hello"
    finally:
        status, _ = _call("DELETE", f"{url}/api_hello")
        assert status == 200
