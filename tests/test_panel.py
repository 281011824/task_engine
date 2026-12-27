"""统一面板：静态页、状态聚合、配置写入与引擎/任务控制端点。"""

from __future__ import annotations

import json
import socket
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.config import ConfigStore  # noqa: E402
from task_engine.core.registry import ServiceDescriptor  # noqa: E402
from task_engine.network.http.api_server import APIServer  # noqa: E402
from task_engine.tasks.hello_world import HelloWorldTask  # noqa: E402


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(
    method: str, url: str, payload: dict | None = None, token: str = ""
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("X-API-Token", token)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            if response.headers.get_content_type() == "application/json":
                return response.status, json.loads(body)
            return response.status, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


class PanelService:
    """够用的服务替身：面板只读 alive + snapshot()。"""

    name = "panel_task"
    alive = True

    def snapshot(self) -> dict[str, Any]:
        return {
            "runs": 3,
            "errors": 0,
            "paused": False,
            "interval_seconds": 1.0,
            "last_result": {"ok": True},
        }


@pytest.fixture
def panel_api(tmp_path: Path) -> Iterator[tuple[str, ConfigStore, dict[str, Any]]]:
    store = ConfigStore(tmp_path)
    store.sync(
        [], descriptors=[ServiceDescriptor("panel_task", HelloWorldTask, "tests.panel")]
    )
    events: dict[str, Any] = {"stop": 0, "restart": 0, "restarted": []}

    def _stop() -> None:
        events["stop"] += 1

    def _restart() -> None:
        events["restart"] += 1

    def _restart_service(name: str) -> tuple[bool, str]:
        events["restarted"].append(name)
        return True, f"{name} 已重启"

    port = _free_port()
    server = APIServer(
        services=[PanelService()],
        host="127.0.0.1",
        port=port,
        auth_token="",
        config_store=store,
        panel_settings={
            "enabled": True,
            "refresh_interval": 0.5,
            "allow_engine_control": True,
        },
        engine_info={
            "pid": 4321,
            "host": "127.0.0.1",
            "health_port": 18765,
            "api_port": port,
            "started_at": time.time() - 12,
            "mode": "single",
            "config_root": str(store.root),
        },
        engine_control={"stop": _stop, "restart": _restart},
        service_control={"restart": _restart_service},
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", store, events
    finally:
        server.stop()


def test_panel_page_is_served(panel_api) -> None:
    base, _store, _events = panel_api

    status, body = _call("GET", f"{base}/panel")

    assert status == 200
    assert "控制与监控" in body
    assert "/api/v1/panel/state" in body


def test_config_endpoints_never_echo_secrets(panel_api) -> None:
    """SEC-P1-01：面板/配置读接口不得回显 token 与连接串密码。"""
    base, store, _events = panel_api
    (store.root / "engine.json").write_text(
        json.dumps(
            {
                "server": {"auth_token": "tok-panel-secret"},
                "coordination": {"redis_url": "redis://:s3cret@127.0.0.1:6379/0"},
            }
        ),
        encoding="utf-8",
    )

    for path in (
        "/api/v1/config",
        "/api/v1/panel/state",
        "/api/v1/config/tasks/panel_task",
    ):
        status, payload = _call("GET", f"{base}{path}")
        assert status == 200, path
        text = json.dumps(payload, ensure_ascii=False)
        assert "tok-panel-secret" not in text, path
        assert "s3cret" not in text, path


def test_panel_state_aggregates_engine_services_and_config(panel_api) -> None:
    base, store, _events = panel_api

    status, payload = _call("GET", f"{base}/api/v1/panel/state")

    assert status == 200
    assert payload["engine"]["pid"] == 4321
    assert payload["engine"]["mode"] == "single"
    assert payload["services"][0]["name"] == "panel_task"
    assert payload["services"][0]["alive"] is True
    assert payload["services"][0]["runs"] == 3
    assert payload["config"]["root"] == str(store.root)
    assert payload["config"]["registry"]["count"] >= 1


def test_task_config_can_be_read_and_written(panel_api) -> None:
    base, store, _events = panel_api

    status, saved = _call(
        "POST",
        f"{base}/api/v1/config/tasks/panel_task",
        {"params": {"interval": 2.0}, "note": "面板修改"},
    )
    assert status == 200
    assert saved["params"] == {"interval": 2.0}

    status, fetched = _call("GET", f"{base}/api/v1/config/tasks/panel_task")
    assert status == 200
    assert fetched["note"] == "面板修改"
    assert store.get_task("panel_task").params == {"interval": 2.0}


def test_unknown_config_key_is_rejected(panel_api) -> None:
    base, _store, _events = panel_api

    status, payload = _call(
        "POST", f"{base}/api/v1/config/tasks/panel_task", {"enable": False}
    )

    assert status == 400
    assert "未知配置项" in payload["error"]


def test_service_restart_calls_engine_callback(panel_api) -> None:
    base, _store, events = panel_api

    status, payload = _call("POST", f"{base}/api/v1/services/panel_task/restart")

    assert status == 200
    assert payload["ok"] is True
    assert events["restarted"] == ["panel_task"]


def test_engine_stop_and_restart_are_accepted(panel_api) -> None:
    base, _store, events = panel_api

    assert _call("POST", f"{base}/api/v1/engine/stop")[0] == 202
    assert _call("POST", f"{base}/api/v1/engine/restart")[0] == 202

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and (
        events["stop"] == 0 or events["restart"] == 0
    ):
        time.sleep(0.02)
    assert events["stop"] == 1
    assert events["restart"] == 1


def test_panel_can_be_disabled(tmp_path: Path) -> None:
    store = ConfigStore(tmp_path)
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        config_store=store,
        panel_settings={"enabled": False},
    )
    server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        assert _call("GET", f"{base}/panel")[0] == 404
        assert _call("GET", f"{base}/api/v1/panel/state")[0] == 404
    finally:
        server.stop()
