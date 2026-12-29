"""O-01 可观测性回归：request-id、结构化脱敏日志、协调层告警。"""

from __future__ import annotations

import io
import json
import logging
import socket
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from task_engine.common.logging_utils import (
    ContextTextFormatter,
    StructuredFormatter,
    current_request_id,
    current_trace_id,
    request_log_context,
)
from task_engine.core.coordination.agent import InstanceAgent
from task_engine.core.coordination.leader import LeaderReconciler
from task_engine.core.coordination.models import (
    OBS_RUNNING,
    DesiredState,
)
from task_engine.core.coordination.store import MemoryDesiredStateStore
from task_engine.core.job_queue import JobQueueStore
from task_engine.network.http.api_server import APIServer

HELLO = "task_engine.tasks.hello_world.HelloWorldTask"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_structured_formatter_binds_request_id_and_redacts_fields() -> None:
    stream = io.StringIO()
    logger = logging.getLogger("test.observability.structured")
    logger.handlers.clear()
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(StructuredFormatter())
    logger.addHandler(handler)
    try:
        with request_log_context("req-abc-123", trace_id="trace-xyz-9"):
            assert current_request_id() == "req-abc-123"
            assert current_trace_id() == "trace-xyz-9"
            logger.info(
                "order accepted",
                extra={
                    "job_id": "job-1",
                    "authorization": "Bearer supersecret",
                    "nested": {"api_token": "tok-123"},
                },
            )
        assert current_request_id() == ""
        payload = json.loads(stream.getvalue().strip())
        assert payload["request_id"] == "req-abc-123"
        assert payload["trace_id"] == "trace-xyz-9"
        assert payload["message"] == "order accepted"
        assert payload["job_id"] == "job-1"
        assert payload["nested"] == {"api_token": "***"}
        assert "supersecret" not in stream.getvalue()
        assert "tok-123" not in stream.getvalue()
    finally:
        logger.handlers.clear()


def test_text_formatter_includes_context_fields() -> None:
    formatter = ContextTextFormatter(
        "%(levelname)s %(name)s: %(message)s", datefmt="%H:%M:%S"
    )
    record = logging.LogRecord(
        "test.text", logging.INFO, __file__, 1, "hello", (), None
    )
    record.request_id = "rid-text"
    record.trace_id = "tid-text"
    record.job_id = "job-9"
    rendered = formatter.format(record)
    assert "hello" in rendered
    assert "request_id=rid-text" in rendered
    assert "trace_id=tid-text" in rendered
    assert "job_id" in rendered


def _start_api(tmp_path: Path) -> tuple[APIServer, str, JobQueueStore]:
    port = _free_port()
    store = JobQueueStore(tmp_path / "jobs.db", max_queue=10)
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        job_store=store,
    )
    server.start()
    return server, f"http://127.0.0.1:{port}", store


@pytest.fixture
def api(tmp_path: Path) -> Iterator[tuple[str, JobQueueStore]]:
    server, base, store = _start_api(tmp_path)
    try:
        yield base, store
    finally:
        server.stop()
        store.close()


def test_http_echoes_request_id_and_logs_structured_response(
    api: tuple[str, JobQueueStore],
    caplog: pytest.LogCaptureFixture,
) -> None:
    base, _store = api
    caplog.set_level(logging.INFO, logger="task_engine.network.http.api_server")
    request = urllib.request.Request(
        f"{base}/api/v1/services", headers={"X-Request-ID": "req-http-42"}
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 200
        assert response.headers["X-Request-ID"] == "req-http-42"
        assert response.headers["Content-Type"].startswith("application/json")
    matching = [
        record
        for record in caplog.records
        if getattr(record, "path", "") == "/api/v1/services"
    ]
    assert matching, "expected structured API access log"
    record = matching[-1]
    assert record.request_id == "req-http-42"
    assert record.method == "GET"
    assert record.status == 200
    assert record.trace_id == "req-http-42"

    # 未带请求头时必须生成安全的新 ID
    with urllib.request.urlopen(f"{base}/api/v1/services", timeout=5) as response:
        generated = response.headers["X-Request-ID"]
    assert len(generated) == 32
    assert generated != "req-http-42"


def test_run_propagates_request_id_to_durable_job(
    api: tuple[str, JobQueueStore], caplog: pytest.LogCaptureFixture
) -> None:
    base, store = api
    caplog.set_level(logging.INFO, logger="task_engine.network.http.api_server")
    data = json.dumps({"class": HELLO}).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/api/v1/run",
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Request-ID": "req-job-77",
        },
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        assert response.status == 202
        body = json.loads(response.read().decode("utf-8"))
        assert response.headers["X-Request-ID"] == "req-job-77"
    task_id = body["task_id"]
    job = store.get(task_id)
    assert job is not None
    assert job["request_id"] == "req-job-77"
    assert body["request_id"] == "req-job-77"


def test_alerts_example_contains_batch39_slo_rules() -> None:
    root = Path(__file__).resolve().parents[1]
    alerts = (root / "scripts/deploy/alerts.yml.example").read_text(encoding="utf-8")
    for name in (
        "TaskOrderStreamUnavailable",
        "TaskOrderStreamCritical",
        "TaskOrderStreamWarning",
        "TaskControlApiShedding",
        "TaskControlAuthThrottled",
    ):
        assert f"alert: {name}" in alerts
    checklist = (root / "docs/deployment_checklist.md").read_text(encoding="utf-8")
    assert "4.6 | request-id 透传" in checklist
    assert "4.8 | 关键 SLO 告警评审" in checklist
    assert "TaskOrderStreamCritical" in checklist


def test_coordination_failures_emit_warning_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = MemoryDesiredStateStore()
    agent = InstanceAgent(
        store=store,
        instance_id="inst-1",
        services=[],
        watchdog_enabled=False,
    )
    monkeypatch_error = RuntimeError("store down")

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise monkeypatch_error

    store.report_observed = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        agent._emit_observed("task-a", "v1", OBS_RUNNING)
    assert any(
        "report_observed task-a" in record.getMessage() for record in caplog.records
    )

    store.report_observed = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        agent._report_absent(
            "task-a", DesiredState(task="task-a", class_path=HELLO), "gone"
        )
    assert any(
        "report_absent task-a" in record.getMessage() for record in caplog.records
    )

    leader = LeaderReconciler(store=store, instance_id="inst-1")
    store.list = boom  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        leader._reap_dead_instances()
    assert any(
        "list desired failed" in record.getMessage() for record in caplog.records
    )
