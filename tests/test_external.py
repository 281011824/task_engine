"""外部任务租约：注册 / 心跳判活 / 指令队列 / HTTP 端点 / 监控聚合。"""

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

from task_engine.core.external import (  # noqa: E402
    LOST,
    PAUSED,
    RUNNING,
    ExternalTaskError,
    ExternalTaskExists,
    ExternalTaskNotFound,
    ExternalTaskRegistry,
)


class FakeClock:
    """可推进的单调时钟，避免测试 sleep。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(
    method: str, url: str, payload: dict | None = None
) -> tuple[int, dict[str, Any]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


# ------------------------------------------------------------------ 注册表单元测试
def test_register_and_snapshot() -> None:
    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=2.0, clock=clock)

    record = registry.register("video_worker", pid=4321, endpoint="host-a")

    assert record["name"] == "video_worker"
    assert record["status"] == RUNNING
    assert record["alive"] is True
    assert record["pid"] == 4321
    snapshot = registry.snapshot()
    assert snapshot["count"] == 1
    assert snapshot["alive"] == 1
    assert snapshot["lost"] == 0


def test_duplicate_task_id_is_rejected() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())
    registry.register("worker", task_id="fixed-id")

    with pytest.raises(ExternalTaskExists, match="已注册"):
        registry.register("worker", task_id="fixed-id")


def test_blank_name_is_rejected() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())

    with pytest.raises(ExternalTaskError, match="name"):
        registry.register("   ")


def test_heartbeat_updates_metrics_and_revives_lost() -> None:
    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=1.0, clock=clock)
    registry.register("worker", task_id="t1")

    clock.advance(5.0)
    assert registry.sweep() == ["worker"]
    assert registry.get("t1")["status"] == LOST

    record = registry.heartbeat(
        "t1", status=PAUSED, runs=7, errors=1, last_result={"x": 1}
    )

    assert record["status"] == PAUSED
    assert record["alive"] is True
    assert record["runs"] == 7
    assert record["errors"] == 1
    assert record["last_result"] == {"x": 1}


def test_heartbeat_rejects_self_reported_lost() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())
    registry.register("worker", task_id="t1")

    with pytest.raises(ExternalTaskError, match="status"):
        registry.heartbeat("t1", status=LOST)


def test_commands_are_queued_and_drained() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())
    registry.register("worker", task_id="t1")

    registry.enqueue_command("t1", "pause")
    registry.enqueue_command("t1", "resume")

    assert registry.pop_commands("t1") == ["pause", "resume"]
    assert registry.pop_commands("t1") == []  # 取走即清空


def test_invalid_command_is_rejected() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())
    registry.register("worker", task_id="t1")

    with pytest.raises(ExternalTaskError, match="command"):
        registry.enqueue_command("t1", "kill -9")


def test_unknown_task_raises_not_found() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())

    with pytest.raises(ExternalTaskNotFound):
        registry.heartbeat("missing")
    with pytest.raises(ExternalTaskNotFound):
        registry.pop_commands("missing")


def test_re_register_after_lost_replaces_stale_lease() -> None:
    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=1.0, clock=clock)
    registry.register("worker", task_id="old")

    clock.advance(5.0)  # old → lost
    registry.register("worker", task_id="new")

    snapshot = registry.snapshot()
    assert snapshot["count"] == 1  # 失联的旧租约被新进程取代
    assert snapshot["tasks"][0]["task_id"] == "new"


def test_unregister_removes_lease() -> None:
    registry = ExternalTaskRegistry(clock=FakeClock())
    registry.register("worker", task_id="t1")

    assert registry.unregister("t1") is True
    assert registry.get("t1") is None
    assert registry.unregister("t1") is False


# ------------------------------------------------------------------ HTTP 端点
@pytest.fixture
def external_api() -> Iterator[tuple[str, ExternalTaskRegistry, FakeClock]]:
    from task_engine.network.http.api_server import APIServer

    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=1.0, clock=clock)
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        external_registry=registry,
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", registry, clock
    finally:
        server.stop()


def test_http_register_heartbeat_commands_delete(
    external_api: tuple[str, ExternalTaskRegistry, FakeClock],
) -> None:
    base, _registry, _clock = external_api

    status, record = _call(
        "POST",
        f"{base}/api/v1/external/tasks",
        {"name": "video_worker", "task_id": "ext-1", "pid": 1234},
    )
    assert status == 201
    assert record["task_id"] == "ext-1"

    status, record = _call(
        "POST",
        f"{base}/api/v1/external/tasks/ext-1/heartbeat",
        {"runs": 3, "last_result": {"frame": 9}},
    )
    assert status == 200
    assert record["runs"] == 3
    assert record["last_result"] == {"frame": 9}

    status, record = _call("POST", f"{base}/api/v1/external/tasks/ext-1/pause")
    assert status == 202
    assert record["pending_commands"] == 1

    status, payload = _call("GET", f"{base}/api/v1/external/tasks/ext-1/commands")
    assert status == 200
    assert payload["commands"] == ["pause"]

    status, payload = _call("GET", f"{base}/api/v1/external/tasks")
    assert status == 200
    assert payload["count"] == 1
    assert payload["tasks"][0]["task_id"] == "ext-1"

    status, payload = _call("DELETE", f"{base}/api/v1/external/tasks/ext-1")
    assert status == 200
    assert payload["status"] == "unregistered"

    status, _payload = _call("POST", f"{base}/api/v1/external/tasks/ext-1/heartbeat")
    assert status == 404


def test_http_duplicate_register_is_409(
    external_api: tuple[str, ExternalTaskRegistry, FakeClock],
) -> None:
    base, _registry, _clock = external_api
    body = {"name": "worker", "task_id": "dup"}

    assert _call("POST", f"{base}/api/v1/external/tasks", body)[0] == 201
    status, payload = _call("POST", f"{base}/api/v1/external/tasks", body)

    assert status == 409
    assert "已注册" in payload["error"]


def test_http_register_requires_name(
    external_api: tuple[str, ExternalTaskRegistry, FakeClock],
) -> None:
    base, _registry, _clock = external_api

    status, payload = _call("POST", f"{base}/api/v1/external/tasks", {"pid": 1})

    assert status == 400
    assert "name" in payload["error"]


def test_http_lost_detection_and_tasks_aggregation(
    external_api: tuple[str, ExternalTaskRegistry, FakeClock],
) -> None:
    base, registry, clock = external_api
    registry.register("worker", task_id="ext-1")

    clock.advance(5.0)
    status, payload = _call("GET", f"{base}/api/v1/tasks")

    assert status == 200  # 没有 TaskManager，但外部任务已在监控视图里
    assert payload["external_count"] == 1
    assert payload["external"]["tasks"][0]["status"] == LOST
    assert payload["external"]["lost"] == 1


def test_health_status_includes_external_block() -> None:
    from task_engine.network.http.health import HealthServer

    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=1.0, clock=clock)
    registry.register("worker", task_id="ext-1")
    port = _free_port()
    server = HealthServer(
        services=[],
        host="127.0.0.1",
        port=port,
        external_registry=registry,
    )
    server.start()
    try:
        status, payload = _call("GET", f"http://127.0.0.1:{port}/status")
    finally:
        server.stop()

    assert status == 200
    assert payload["external"]["count"] == 1
    assert payload["external"]["tasks"][0]["name"] == "worker"
