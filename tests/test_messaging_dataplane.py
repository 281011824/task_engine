"""O-P1-01：消息控制面统一接入 project 数据面（唯一键 / 代际 / 跨进程上报）。

这些用例专门锁住四个失败模式：

* 同一 topic 的多个实例被直接相加 → 指标翻倍（唯一键 + ``sources``）；
* 旧进程换租约后继续写指标 → 覆盖新实例数据（代际不匹配即 409）；
* 聚合输入重复喂入 → 静默覆盖（``duplicate_keys`` + ``complete=False``）；
* 控制面只有引擎自己的通道，却宣称聚合完整（``available=False``）。
"""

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
from task_engine.core.external import (
    ExternalLeaseStale,
    ExternalTaskError,
    ExternalTaskRegistry,
)
from task_engine.network.http.api_server import APIServer
from task_engine.network.messaging.dataplane import aggregate, parse_report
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
            return response.status, json.loads(body or "{}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        try:
            return exc.code, json.loads(body)
        except json.JSONDecodeError:
            return exc.code, body


# ---------------------------------------------------------------- 上报契约
def test_parse_report_rejects_unknown_negative_and_duplicate() -> None:
    with pytest.raises(ValueError, match="unknown messaging report fields"):
        parse_report({"channels": [], "extra": 1})
    with pytest.raises(ValueError, match="unknown fields"):
        parse_report({"channels": [{"topic": "t", "backend": "nng", "queue": 1}]})
    with pytest.raises(ValueError, match=">= 0"):
        parse_report({"channels": [{"topic": "t", "backend": "nng", "pending": -1}]})
    with pytest.raises(ValueError, match="must be an integer"):
        parse_report({"channels": [{"topic": "t", "backend": "nng", "pending": True}]})
    with pytest.raises(ValueError, match="duplicate topic"):
        parse_report(
            {
                "channels": [
                    {"topic": "t", "backend": "nng"},
                    {"topic": "t", "backend": "redis"},
                ]
            }
        )
    with pytest.raises(ValueError, match="too many channels"):
        parse_report(
            {"channels": [{"topic": f"t{i}", "backend": "nng"} for i in range(65)]}
        )


def test_parse_report_accepts_declared_contract_version() -> None:
    report = parse_report(
        {
            "contract_version": 1,
            "channels": [{"topic": "t", "backend": "nng", "pending": 1}],
        }
    )
    assert report["channels"][0]["pending"] == 1

    with pytest.raises(ValueError, match="unsupported messaging report version"):
        parse_report({"contract_version": 2, "channels": []})


def test_parse_report_keeps_only_reported_counters() -> None:
    report = parse_report(
        {"channels": [{"topic": "market.tick", "backend": "NNG", "retries": 2}]}
    )

    channel = report["channels"][0]
    assert channel["backend"] == "nng"
    assert channel["retries"] == 2
    # 未上报的计数不能补 0：0 会被误读成“确实没有积压”
    assert "pending" not in channel
    assert "dead_letters" not in channel


# ---------------------------------------------------------------- 聚合唯一键
def _task(
    task_id: str,
    *,
    name: str = "worker",
    generation: int = 1,
    channels: list[dict[str, Any]] | None = None,
    data_plane: Any = None,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "name": name,
        "generation": generation,
        "status": "running",
        "alive": True,
        "heartbeat_age_seconds": 0.5,
        "data_plane_reported_at": 1000.0,
        "data_plane": data_plane
        if data_plane is not None
        else {"channels": channels or []},
    }


def test_same_topic_from_two_instances_is_not_double_counted_as_one() -> None:
    view = aggregate(
        [
            _task(
                "a",
                name="screening-a",
                channels=[{"topic": "market.tick", "backend": "nng", "pending": 3}],
            ),
            _task(
                "b",
                name="screening-b",
                channels=[{"topic": "market.tick", "backend": "nng", "pending": 4}],
            ),
        ]
    )

    assert view["complete"] is True
    assert [row["metric_key"] for row in view["channels"]] == [
        "a#1|market.tick",
        "b#1|market.tick",
    ]
    # 两个独立实例各 3/4 条积压：合计 7，但来源数必须显式为 2
    assert view["totals"]["market.tick"] == {"sources": 2, "pending": 7}
    assert len(view["instances"]) == 2


def test_duplicate_metric_key_marks_view_incomplete() -> None:
    task = _task(
        "a", channels=[{"topic": "market.tick", "backend": "nng", "pending": 1}]
    )

    view = aggregate([task, dict(task)])

    assert view["duplicate_keys"] == ["a#1|market.tick"]
    assert view["complete"] is False
    # 只计入一次：不因为输入重复而把指标翻倍
    assert view["totals"]["market.tick"] == {"sources": 1, "pending": 1}


def test_invalid_report_is_reported_as_stale_not_dropped_silently() -> None:
    view = aggregate([_task("a", data_plane="not-a-report")])

    assert view["stale_instances"] == ["a"]
    assert view["complete"] is False


def test_engine_channels_join_the_same_unique_key_space() -> None:
    view = aggregate(
        [
            _task(
                "a", channels=[{"topic": "market.tick", "backend": "nng", "retries": 1}]
            )
        ],
        engine_channels=[{"topic": "market.tick", "backend": "redis", "retries": 2}],
    )

    assert view["totals"]["market.tick"] == {"sources": 2, "retries": 3}
    assert view["channels"][0]["metric_key"] == "a#1|market.tick"
    assert view["complete"] is True


# ---------------------------------------------------------------- 代际
def test_messaging_requires_generation() -> None:
    registry = ExternalTaskRegistry()
    registry.register("worker", task_id="a")

    with pytest.raises(ExternalTaskError, match="generation"):
        registry.heartbeat("a", messaging={"channels": []})
    assert registry.get("a")["data_plane"] is None


def test_stale_generation_is_rejected_and_counted() -> None:
    registry = ExternalTaskRegistry()
    current = registry.register("worker", task_id="a")["generation"]

    with pytest.raises(ExternalLeaseStale, match="已过期"):
        registry.heartbeat(
            "a",
            generation=current - 1,
            messaging={"channels": [{"topic": "t", "backend": "nng"}]},
        )

    assert registry.get("a")["data_plane"] is None
    assert registry.data_plane_stats()["stale_reports"] == 1
    assert registry.snapshot()["data_plane"]["stale_reports"] == 1


def test_generation_matches_and_report_is_stored() -> None:
    registry = ExternalTaskRegistry()
    generation = registry.register("worker", task_id="a")["generation"]

    record = registry.heartbeat(
        "a",
        generation=generation,
        messaging={"channels": [{"topic": "t", "backend": "nng", "pending": 2}]},
    )

    assert record["generation"] == generation
    assert record["data_plane"]["channels"][0]["pending"] == 2
    assert registry.data_plane_stats() == {
        "reported_instances": 1,
        "accepted_reports": 1,
        "stale_reports": 0,
    }


# ---------------------------------------------------------------- HTTP 集成
@pytest.fixture
def data_plane_api(
    tmp_path: Path,
) -> Iterator[tuple[str, ExternalTaskRegistry, MessagingExtension]]:
    config = tmp_path / "messaging.json"
    config.write_text(
        json.dumps(
            {
                "channels": [
                    {
                        "topic": "market.tick",
                        "guarantee": "realtime",
                        "scope": "in_process",
                        "backend": "local",
                    }
                ],
                "nng": {"pub_address": "tcp://127.0.0.1:5601"},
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
    registry = ExternalTaskRegistry(heartbeat_interval=30.0)
    extension.bind_data_planes(lambda: registry.snapshot()["tasks"])
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="secret",
        external_registry=registry,
        extension_routes=routes,
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", registry, extension
    finally:
        server.stop()
        extension.stop()


def test_project_reports_metrics_into_control_plane(data_plane_api) -> None:
    base, _registry, _extension = data_plane_api
    status, lease = _call(
        "POST",
        f"{base}/api/v1/external/tasks",
        {"name": "screening_a", "task_id": "proj-a"},
    )
    assert status == 201
    generation = lease["generation"]

    status, record = _call(
        "POST",
        f"{base}/api/v1/external/tasks/proj-a/heartbeat",
        {
            "generation": generation,
            "messaging": {
                "channels": [{"topic": "market.tick", "backend": "nng", "pending": 5}]
            },
        },
    )
    assert status == 200
    assert record["data_plane"]["channels"][0]["pending"] == 5

    status, snapshot = _call("GET", f"{base}/api/v1/messaging")
    assert status == 200
    planes = snapshot["data_planes"]
    assert planes["available"] is True
    assert planes["complete"] is True
    assert [item["instance_id"] for item in planes["instances"]] == ["proj-a"]
    assert planes["instances"][0]["generation"] == generation
    assert planes["totals"]["market.tick"]["pending"] == 5
    assert planes["totals"]["market.tick"]["sources"] == 2  # 本进程 + project

    status, instances = _call("GET", f"{base}/api/v1/messaging/instances")
    assert status == 200
    assert instances["available"] is True
    assert instances["instances"][0]["name"] == "screening_a"


def test_heartbeat_validation_and_stale_generation_over_http(data_plane_api) -> None:
    base, _registry, _extension = data_plane_api
    _call(
        "POST",
        f"{base}/api/v1/external/tasks",
        {"name": "screening_a", "task_id": "proj-a"},
    )

    status, body = _call(
        "POST",
        f"{base}/api/v1/external/tasks/proj-a/heartbeat",
        {"messaging": {"channels": []}},
    )
    assert status == 400
    assert "generation" in body["error"]

    status, body = _call(
        "POST",
        f"{base}/api/v1/external/tasks/proj-a/heartbeat",
        {"generation": 999, "messaging": {"channels": []}},
    )
    assert status == 409
    assert "已过期" in body["error"]

    status, body = _call(
        "POST",
        f"{base}/api/v1/external/tasks/proj-a/heartbeat",
        {"generation": 1, "messaging": {"channels": [{"topic": "t"}]}},
    )
    assert status == 400
    assert "backend" in body["error"]


def test_control_plane_reports_unavailable_without_lease_registry(
    tmp_path: Path,
) -> None:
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
                ]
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
    try:
        view = extension._data_planes()  # noqa: SLF001 - 直接校验控制面契约
    finally:
        extension.stop()

    assert view["available"] is False
    assert view["complete"] is False
    assert "未接入" in view["reason"]
