"""BATCH-47 M02-T1：21 个核心控制面端点契约矩阵与逐项回归。

矩阵真源见 ``docs/API_CONTRACT_MATRIX.md``；本文件按 E01–E21 逐项断言
方法/路径/鉴权/RBAC/审批/审计/限流/状态码/schema/request-id 契约。
"""

from __future__ import annotations

import contextlib
import json
import socket
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from task_engine.config import ConfigStore
from task_engine.core.coordination.models import DesiredState
from task_engine.core.coordination.store import MemoryDesiredStateStore
from task_engine.core.history import RunHistoryStore
from task_engine.core.job_queue import JobQueueStore
from task_engine.core.security import (
    ROLE_ADMIN,
    ROLE_APPROVER,
    ROLE_OPERATOR,
    ROLE_VIEWER,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
    action_for,
)
from task_engine.network.http.api_server import APIServer

HELLO = "task_engine.tasks.hello_world.HelloWorldTask"

MATRIX_KEYS = (
    "id",
    "method",
    "path",
    "auth",
    "rbac",
    "approval",
    "audit",
    "rate_limit",
    "success",
    "errors",
    "schema",
    "test",
)

ENDPOINT_MATRIX: tuple[dict[str, str], ...] = (
    {
        "id": "E01",
        "method": "GET",
        "path": "/api/v1",
        "auth": "public",
        "rbac": "-",
        "approval": "no",
        "audit": "no",
        "rate_limit": "auth_failure_lockout",
        "success": "200",
        "errors": "404",
        "schema": "version, endpoints[]",
        "test": "test_e01_root_discovery",
    },
    {
        "id": "E02",
        "method": "GET",
        "path": "/api/v1/services",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,429",
        "schema": "services[], count",
        "test": "test_e02_list_services",
    },
    {
        "id": "E03",
        "method": "GET",
        "path": "/api/v1/services/{name}",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "name, alive, snapshot, last_result",
        "test": "test_e03_service_detail",
    },
    {
        "id": "E04",
        "method": "POST",
        "path": "/api/v1/services",
        "auth": "token",
        "rbac": "task:create",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "201",
        "errors": "400,401,403,409,429,503",
        "schema": "status, name, class, isolation, source, services_count",
        "test": "test_e04_create_service",
    },
    {
        "id": "E05",
        "method": "POST",
        "path": "/api/v1/services/{name}/pause",
        "auth": "token",
        "rbac": "service:pause",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "status, name, snapshot",
        "test": "test_e05_pause_service",
    },
    {
        "id": "E06",
        "method": "POST",
        "path": "/api/v1/services/{name}/resume",
        "auth": "token",
        "rbac": "service:resume",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "status, name, snapshot",
        "test": "test_e06_resume_service",
    },
    {
        "id": "E07",
        "method": "POST",
        "path": "/api/v1/services/{name}/terminate",
        "auth": "token",
        "rbac": "service:terminate",
        "approval": "yes",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404,409",
        "schema": "status, name",
        "test": "test_e07_terminate_service",
    },
    {
        "id": "E08",
        "method": "POST",
        "path": "/api/v1/services/{name}/restart",
        "auth": "token",
        "rbac": "service:restart",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "400,401,403,500",
        "schema": "name, ok, message",
        "test": "test_e08_restart_service",
    },
    {
        "id": "E09",
        "method": "DELETE",
        "path": "/api/v1/services/{name}",
        "auth": "token",
        "rbac": "service:terminate",
        "approval": "yes",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404,409",
        "schema": "status, name, services_count",
        "test": "test_e09_delete_service",
    },
    {
        "id": "E10",
        "method": "POST",
        "path": "/api/v1/run",
        "auth": "token",
        "rbac": "task:run",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "202",
        "errors": "400,401,403,429,503",
        "schema": "task_id, status, label, hint",
        "test": "test_e10_run_once",
    },
    {
        "id": "E11",
        "method": "GET",
        "path": "/api/v1/run/{task_id}",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "task_id, status",
        "test": "test_e11_run_result",
    },
    {
        "id": "E12",
        "method": "GET",
        "path": "/api/v1/jobs",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "400,401,403,404",
        "schema": "jobs[], count, pending",
        "test": "test_e12_list_jobs",
    },
    {
        "id": "E13",
        "method": "POST",
        "path": "/api/v1/jobs/{id}/retry",
        "auth": "token",
        "rbac": "task:run",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "400,401,403,404,409",
        "schema": "task_id, status, requeued",
        "test": "test_e13_job_retry",
    },
    {
        "id": "E14",
        "method": "POST",
        "path": "/api/v1/jobs/{id}/priority",
        "auth": "token",
        "rbac": "task:run",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "400,401,403,404,409",
        "schema": "task_id, status, level, priority, updated",
        "test": "test_e14_job_priority",
    },
    {
        "id": "E15",
        "method": "GET",
        "path": "/api/v1/workers",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,429",
        "schema": "enabled, count, workers, hint?",
        "test": "test_e15_workers_view",
    },
    {
        "id": "E16",
        "method": "GET",
        "path": "/api/v1/history",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "400,401,403,503",
        "schema": "enabled, service, count, stats, runs",
        "test": "test_e16_history_query",
    },
    {
        "id": "E17",
        "method": "GET",
        "path": "/api/v1/task-types",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,429",
        "schema": "task_types, stats, source",
        "test": "test_e17_task_types",
    },
    {
        "id": "E18",
        "method": "GET",
        "path": "/api/v1/tasks",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "tasks[], count, external, external_count",
        "test": "test_e18_tasks_list",
    },
    {
        "id": "E19",
        "method": "GET",
        "path": "/api/v1/tasks/{id}",
        "auth": "token",
        "rbac": "task:read",
        "approval": "no",
        "audit": "allowed_read",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,404",
        "schema": "task object",
        "test": "test_e19_task_detail",
    },
    {
        "id": "E20",
        "method": "GET",
        "path": "/api/v1/audit",
        "auth": "token",
        "rbac": "audit:read",
        "approval": "no",
        "audit": "not_read_audited",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,429,501",
        "schema": "events[], stats.chain_intact",
        "test": "test_e20_audit_query",
    },
    {
        "id": "E21",
        "method": "POST",
        "path": "/api/v1/discover",
        "auth": "token",
        "rbac": "config:write",
        "approval": "no",
        "audit": "allowed_denied",
        "rate_limit": "429_lockout",
        "success": "200",
        "errors": "401,403,429,501",
        "schema": "status, diff, stats",
        "test": "test_e21_discover",
    },
)

_READ_METHODS = frozenset({"GET"})


class _StubTaskManager:
    def __init__(self) -> None:
        self._tasks = {
            "task-1": {"task_id": "task-1", "status": "running", "name": "demo"}
        }

    def list_tasks(self) -> list[dict[str, Any]]:
        return list(self._tasks.values())

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        return self._tasks.get(task_id)


class _StubWorker:
    def worker_view(self) -> dict[str, Any]:
        return {
            "count": 1,
            "workers": [{"pid": 4321, "alive": True, "tasks": []}],
            "restarts": 0,
        }


class _StubCoordAgent:
    def __init__(self) -> None:
        self.paused: list[str] = []
        self.resumed: list[str] = []

    def pause_task(self, name: str) -> bool:
        if name == "m_coord":
            self.paused.append(name)
            return True
        return False

    def resume_task(self, name: str) -> bool:
        if name == "m_coord":
            self.resumed.append(name)
            return True
        return False


class _StubRegistry:
    def __init__(self) -> None:
        self.refresh_calls = 0

    def resolve(self, key: str) -> None:
        del key
        return None

    def list(self, include_history: bool = True) -> list[dict[str, Any]]:
        del include_history
        return [{"class": HELLO, "name": "hello", "module": "task_engine.tasks"}]

    def stats(self) -> dict[str, Any]:
        return {"count": 1, "history": 0}

    def refresh(self) -> dict[str, Any]:
        self.refresh_calls += 1
        return {"added": [], "removed": [], "changed": []}


class _BrokenHistoryStore:
    def recent(self, service: str | None = None, limit: int = 20) -> Any:
        del service, limit
        raise RuntimeError("history backend down")

    def stats(self, service: str | None = None) -> Any:
        del service
        raise RuntimeError("history backend down")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _request(
    method: str,
    url: str,
    *,
    payload: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any, dict[str, str]]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")
            return response.status, _parse_body(body), dict(response.headers)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8")
        return exc.code, _parse_body(body), dict(exc.headers)


def _parse_body(body: str) -> Any:
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return body


def _header(headers: dict[str, str], name: str) -> str:
    return {key.lower(): value for key, value in headers.items()}.get(name.lower(), "")


def _auth(token: str, request_id: str = "") -> dict[str, str]:
    headers = {"X-API-Token": token}
    if request_id:
        headers["X-Request-ID"] = request_id
    return headers


def _approve(gate: SecurityGate, method: str, path: str) -> str:
    action = action_for(method, path)
    assert action is not None, (method, path)
    approval_id = gate._approvals.request(  # noqa: SLF001 - 测试内构造审批
        action=action, target=path, requester="admin-1"
    )
    gate._approvals.approve(approval_id, "appr-1")  # noqa: SLF001
    return approval_id


@pytest.fixture
def full_api(
    tmp_path: Path,
) -> Iterator[tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry]]:
    gate = SecurityGate(
        audit=AuditLog(tmp_path / "audit.db"),
        approvals=ApprovalStore(tmp_path / "approvals.db"),
        token_principals={
            "tok-viewer": Principal("viewer-1", frozenset({ROLE_VIEWER})),
            "tok-operator": Principal("op-1", frozenset({ROLE_OPERATOR})),
            "tok-approver": Principal("appr-1", frozenset({ROLE_APPROVER})),
            "tok-admin": Principal("admin-1", frozenset({ROLE_ADMIN})),
        },
        audit_reads=False,
    )
    config_store = ConfigStore(tmp_path / "cfg")
    config_store.ensure_dirs()
    job_store = JobQueueStore(tmp_path / "jobs.db", max_queue=10)
    registry = _StubRegistry()
    restarted: list[str] = []

    def _restart_service(name: str) -> tuple[bool, str]:
        restarted.append(name)
        return True, f"{name} restarted"

    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok-viewer",
        security=gate,
        config_store=config_store,
        panel_settings={"enabled": True, "refresh_interval": 1.0},
        task_manager=_StubTaskManager(),
        registry=registry,
        auth_failure_limit=100,
        engine_control={"stop": lambda: None, "restart": lambda: None},
        service_control={"restart": _restart_service},
    )
    server.start()
    base = f"http://127.0.0.1:{port}"
    try:
        yield server, base, gate, job_store, registry
    finally:
        for service in list(server._services):  # noqa: SLF001 - 清理测试服务
            with contextlib.suppress(Exception):
                service.stop()
        server.stop()
        job_store.close()
        gate.close()


def _create_service(base: str, name: str) -> None:
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/services",
        payload={"class": HELLO, "name": name},
        headers=_auth("tok-operator", f"create-{name}"),
    )
    assert status == 201, body
    assert _header(headers, "x-request-id") == f"create-{name}"


# --------------------------------------------------------------------------- 矩阵自检
def test_endpoint_matrix_is_complete_and_unique() -> None:
    assert len(ENDPOINT_MATRIX) == 21
    ids = [row["id"] for row in ENDPOINT_MATRIX]
    assert ids == [f"E{index:02d}" for index in range(1, 22)]
    keys = {(row["method"], row["path"]) for row in ENDPOINT_MATRIX}
    assert len(keys) == 21
    for row in ENDPOINT_MATRIX:
        assert set(row) == set(MATRIX_KEYS), row
        assert all(row[key] for key in MATRIX_KEYS), row
        test_fn = globals().get(row["test"])
        assert callable(test_fn), row["test"]


# --------------------------------------------------------------------------- 横切契约
def test_protected_endpoints_require_token(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    for row in ENDPOINT_MATRIX:
        if row["auth"] == "public":
            continue
        path = (
            row["path"]
            .replace("{name}", "svc-x")
            .replace("{task_id}", "task-x")
            .replace("{id}", "id-x")
        )
        rid = f"noauth-{row['id']}"
        status, body, headers = _request(
            row["method"], base + path, headers={"X-Request-ID": rid}
        )
        assert status == 401, (row["id"], status, body)
        assert body["error"] == "authentication required"
        assert _header(headers, "x-request-id") == rid


def test_viewer_write_denied_and_audited(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, gate, _jobs, _registry = full_api
    write_rows = [row for row in ENDPOINT_MATRIX if row["method"] not in _READ_METHODS]
    assert len(write_rows) == 10
    for row in write_rows:
        path = (
            row["path"]
            .replace("{name}", "svc-x")
            .replace("{task_id}", "task-x")
            .replace("{id}", "id-x")
        )
        status, body, headers = _request(
            row["method"],
            base + path,
            payload={},
            headers=_auth("tok-viewer", f"viewer-{row['id']}"),
        )
        assert status == 403, (row["id"], status, body)
        assert body["error"] == "forbidden"
        assert body["action"] == row["rbac"]
        assert _header(headers, "x-request-id") == f"viewer-{row['id']}"
    denied = [e for e in gate.audit_events(limit=100) if e["outcome"] == "denied"]
    assert len(denied) >= len(write_rows)
    assert {e["actor"] for e in denied} == {"viewer-1"}


def test_coordination_service_control_paths() -> None:
    store = MemoryDesiredStateStore()
    ok, _gen, _current = store.put_cas(
        DesiredState(task="m_coord", class_path=HELLO), 0
    )
    assert ok
    agent = _StubCoordAgent()
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        store=store,
        instance_id="inst-1",
        agent=agent,
        auth_failure_limit=100,
    )
    server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        status, body, _headers = _request(
            "POST", f"{base}/api/v1/services/m_coord/pause"
        )
        assert status == 200, body
        assert body == {
            "status": "paused",
            "name": "m_coord",
            "instance_id": "inst-1",
        }
        status, body, _headers = _request(
            "POST", f"{base}/api/v1/services/m_coord/resume"
        )
        assert status == 200, body
        assert body == {
            "status": "running",
            "name": "m_coord",
            "instance_id": "inst-1",
        }
        assert agent.paused == ["m_coord"]
        assert agent.resumed == ["m_coord"]

        status, body, _headers = _request("POST", f"{base}/api/v1/services/other/pause")
        assert status == 404, body
        assert body["error"] == "task not running on this instance"
        assert body["name"] == "other"
        assert "assigned to another instance" in body["hint"]

        server._agent = None  # noqa: SLF001 - 验证无本地 agent 的 501 路径
        status, body, _headers = _request(
            "POST", f"{base}/api/v1/services/m_coord/resume"
        )
        assert status == 501
        assert body == {"error": "agent not available on this instance"}

        status, body, _headers = _request(
            "POST", f"{base}/api/v1/services/m_coord/terminate"
        )
        assert status == 202, body
        assert body["status"] == "stopped"
        assert body["task"] == "m_coord"
        assert body["source"] == "coordination"
    finally:
        server.stop()


def test_auth_failure_lockout_429(
    tmp_path: Path,
) -> None:
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="ok-token",
        auth_failure_limit=2,
        auth_failure_window_seconds=60.0,
        auth_lockout_seconds=60.0,
    )
    server.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for index in range(2):
            status, _body, _headers = _request(
                "GET",
                f"{base}/api/v1/services",
                headers=_auth("bad-token", f"bad-{index}"),
            )
            assert status == 401
        status, body, headers = _request(
            "GET",
            f"{base}/api/v1/services",
            headers={"X-API-Token": "bad-token", "X-Request-ID": "throttled-1"},
        )
        assert status == 429
        assert body["error"] == "too many failed authentication attempts"
        assert int(_header(headers, "retry-after")) >= 1
        assert _header(headers, "x-request-id") == "throttled-1"
    finally:
        server.stop()


# --------------------------------------------------------------------------- E01–E21
def test_e01_root_discovery(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    for path in ("/api", "/api/v1", "/api/v1/"):
        status, body, headers = _request(
            "GET", base + path, headers={"X-Request-ID": "root-1"}
        )
        assert status == 200, (path, body)
        assert body["version"] == "v1"
        assert any(item["path"] == "/api/v1/services" for item in body["endpoints"])
        assert _header(headers, "x-request-id") == "root-1"


def test_e02_list_services(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/services",
        headers=_auth("tok-viewer", "list-1"),
    )
    assert status == 200
    assert body == {"services": [], "count": 0}
    assert _header(headers, "x-request-id") == "list-1"


def test_e03_service_detail(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    _create_service(base, "m_detail")
    status, body, _headers = _request(
        "GET",
        f"{base}/api/v1/services/m_detail",
        headers=_auth("tok-viewer"),
    )
    assert status == 200
    assert body["name"] == "m_detail"
    assert {"alive", "snapshot", "last_result"} <= set(body)
    status, body, _headers = _request(
        "GET",
        f"{base}/api/v1/services/missing",
        headers=_auth("tok-viewer"),
    )
    assert status == 404
    assert body == {"error": "service not found", "name": "missing"}


def test_e04_create_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, gate, _jobs, _registry = full_api
    payload = {"class": HELLO, "name": "m_create"}
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/services",
        payload=payload,
        headers=_auth("tok-operator", "create-1"),
    )
    assert status == 201, body
    assert body["status"] == "started"
    assert body["name"] == "m_create"
    assert body["class"] == HELLO
    assert body["isolation"] is False
    assert _header(headers, "x-request-id") == "create-1"

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/services",
        payload=payload,
        headers=_auth("tok-operator"),
    )
    assert status == 409
    assert body["error"] == "service already exists"
    assert body["name"] == "m_create"

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/services",
        payload={},
        headers=_auth("tok-operator"),
    )
    assert status == 400
    assert body == {"error": "missing required field: class"}

    allowed = [
        e
        for e in gate.audit_events(limit=20)
        if e["action"] == "task:create" and e["outcome"] == "allowed"
    ]
    assert allowed and allowed[-1]["actor"] == "op-1"


def test_e05_pause_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    _create_service(base, "m_pause")
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/services/m_pause/pause",
        headers=_auth("tok-operator", "pause-1"),
    )
    assert status == 200, body
    assert body["status"] == "paused"
    assert body["name"] == "m_pause"
    assert isinstance(body["snapshot"], dict)
    assert _header(headers, "x-request-id") == "pause-1"

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/services/unknown/pause",
        headers=_auth("tok-operator"),
    )
    assert status == 404
    assert body == {"error": "service not found", "name": "unknown"}


def test_e06_resume_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    _create_service(base, "m_resume")
    status, _body, _headers = _request(
        "POST",
        f"{base}/api/v1/services/m_resume/pause",
        headers=_auth("tok-operator"),
    )
    assert status == 200
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/services/m_resume/resume",
        headers=_auth("tok-operator", "resume-1"),
    )
    assert status == 200, body
    assert body["status"] == "running"
    assert body["name"] == "m_resume"
    assert isinstance(body["snapshot"], dict)
    assert _header(headers, "x-request-id") == "resume-1"


def test_e07_terminate_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, gate, _jobs, _registry = full_api
    _create_service(base, "m_term")
    path = "/api/v1/services/m_term/terminate"
    status, body, _headers = _request("POST", base + path, headers=_auth("tok-admin"))
    assert status == 403
    assert "approval" in body["reason"]

    approval_id = _approve(gate, "POST", path)
    status, body, headers = _request(
        "POST",
        base + path,
        headers={
            "X-API-Token": "tok-admin",
            "X-Approval-Id": approval_id,
            "X-Request-ID": "term-1",
        },
    )
    assert status == 200, body
    assert body == {"status": "terminated", "name": "m_term"}
    assert _header(headers, "x-request-id") == "term-1"
    assert any(
        e["action"] == "service:terminate" and e["outcome"] == "allowed"
        for e in gate.audit_events(limit=30)
    )
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/services/m_term", headers=_auth("tok-viewer")
    )
    assert status == 404
    assert body["error"] == "service not found"


def test_e08_restart_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/services/m_restart/restart",
        headers=_auth("tok-operator", "restart-1"),
    )
    assert status == 200, body
    assert body == {
        "name": "m_restart",
        "ok": True,
        "message": "m_restart restarted",
    }
    assert _header(headers, "x-request-id") == "restart-1"


def test_e09_delete_service(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, gate, _jobs, _registry = full_api
    _create_service(base, "m_delete")
    path = "/api/v1/services/m_delete"
    status, body, _headers = _request("DELETE", base + path, headers=_auth("tok-admin"))
    assert status == 403
    assert "approval" in body["reason"]

    approval_id = _approve(gate, "DELETE", path)
    status, body, headers = _request(
        "DELETE",
        base + path,
        headers={
            "X-API-Token": "tok-admin",
            "X-Approval-Id": approval_id,
            "X-Request-ID": "delete-1",
        },
    )
    assert status == 200, body
    assert body["status"] == "stopped_and_removed"
    assert body["name"] == "m_delete"
    assert body["services_count"] == 0
    assert _header(headers, "x-request-id") == "delete-1"


def test_e10_run_once(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/run",
        payload={},
        headers=_auth("tok-operator"),
    )
    assert status == 400
    assert body == {"error": "need 'service' or 'class'"}

    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/run",
        payload={"class": HELLO},
        headers=_auth("tok-operator", "run-1"),
    )
    assert status == 202, body
    assert body["status"] == "pending"
    assert body["task_id"]
    assert "hint" in body
    assert _header(headers, "x-request-id") == "run-1"


def test_e11_run_result(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    status, launched, _headers = _request(
        "POST",
        f"{base}/api/v1/run",
        payload={"class": HELLO},
        headers=_auth("tok-operator"),
    )
    assert status == 202
    task_id = launched["task_id"]
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/run/{task_id}",
        headers=_auth("tok-viewer", "run-result-1"),
    )
    assert status == 200, body
    assert body["task_id"] == task_id
    assert "status" in body
    assert _header(headers, "x-request-id") == "run-result-1"

    status, body, _headers = _request(
        "GET",
        f"{base}/api/v1/run/missing-id",
        headers=_auth("tok-viewer"),
    )
    assert status == 404
    assert body == {"error": "task not found", "task_id": "missing-id"}


def test_e12_list_jobs(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, job_store, _registry = full_api
    monkeypatch.setattr(server, "_job_store", job_store)
    job_id = job_store.enqueue(class_path=HELLO)
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/jobs",
        headers=_auth("tok-viewer", "jobs-1"),
    )
    assert status == 200, body
    assert body["count"] >= 1
    assert body["pending"] >= 1
    assert job_id in [job["task_id"] for job in body["jobs"]]
    assert _header(headers, "x-request-id") == "jobs-1"

    status, body, _headers = _request(
        "GET",
        f"{base}/api/v1/jobs?limit=bad",
        headers=_auth("tok-viewer"),
    )
    assert status == 400
    assert "error" in body

    monkeypatch.setattr(server, "_job_store", None)
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/jobs", headers=_auth("tok-viewer")
    )
    assert status == 404
    assert body == {"error": "job queue not enabled"}


def test_e13_job_retry(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, job_store, _registry = full_api
    monkeypatch.setattr(server, "_job_store", job_store)
    job_id = job_store.enqueue(class_path=HELLO, max_attempts=1)
    claimed = job_store.claim("test-worker", 30.0)
    assert claimed is not None and claimed["id"] == job_id
    assert (
        job_store.fail(job_id, str(claimed["lease_token"]), "Boom", "failed") == "dead"
    )

    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/jobs/{job_id}/retry",
        headers=_auth("tok-operator", "retry-1"),
    )
    assert status == 200, body
    assert body == {"task_id": job_id, "status": "pending", "requeued": True}
    assert _header(headers, "x-request-id") == "retry-1"

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/jobs/{job_id}/retry",
        headers=_auth("tok-operator"),
    )
    assert status == 409
    assert body == {"error": "job is not in dead state", "task_id": job_id}


def test_e14_job_priority(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, job_store, _registry = full_api
    monkeypatch.setattr(server, "_job_store", job_store)
    job_id = job_store.enqueue(class_path=HELLO)

    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/jobs/{job_id}/priority",
        payload={"level": "high"},
        headers=_auth("tok-operator", "priority-1"),
    )
    assert status == 200, body
    assert body["task_id"] == job_id
    assert body["status"] == "pending"
    assert body["level"] == "high"
    assert isinstance(body["priority"], int)
    assert body["updated"] is True
    assert _header(headers, "x-request-id") == "priority-1"

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/jobs/{job_id}/priority",
        payload={},
        headers=_auth("tok-operator"),
    )
    assert status == 400
    assert body == {"error": "need 'level' or 'priority'"}

    status, body, _headers = _request(
        "POST",
        f"{base}/api/v1/jobs/missing-id/priority",
        payload={"level": "low"},
        headers=_auth("tok-operator"),
    )
    assert status == 409
    assert body == {"error": "job is not pending", "task_id": "missing-id"}


def test_e15_workers_view(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, _jobs, _registry = full_api
    monkeypatch.setattr(server, "_worker", _StubWorker())
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/workers",
        headers=_auth("tok-viewer", "workers-1"),
    )
    assert status == 200, body
    assert body["enabled"] is True
    assert body["count"] == 1
    assert isinstance(body["workers"], list)
    assert _header(headers, "x-request-id") == "workers-1"


def test_e16_history_query(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    monkeypatch.delenv("TASK_ENGINE_HISTORY_DB", raising=False)
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/history", headers=_auth("tok-viewer")
    )
    assert status == 200
    assert body["enabled"] is False
    assert body["runs"] == []
    assert "hint" in body

    db_path = tmp_path / "history.db"
    with RunHistoryStore(db_path) as history:
        history.record(
            "m_hist",
            ok=True,
            started_at="2026-12-29T00:00:00Z",
            finished_at="2026-12-29T00:00:01Z",
            elapsed_ms=1000.0,
            result={"ok": True},
        )
    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", str(db_path))
    try:
        status, body, headers = _request(
            "GET",
            f"{base}/api/v1/history?service=m_hist&limit=5",
            headers=_auth("tok-viewer", "history-1"),
        )
        assert status == 200, body
        assert body["enabled"] is True
        assert body["service"] == "m_hist"
        assert body["count"] == 1
        assert body["runs"][0]["service"] == "m_hist"
        assert body["stats"]["runs"] == 1
        assert _header(headers, "x-request-id") == "history-1"

        status, body, _headers = _request(
            "GET",
            f"{base}/api/v1/history?limit=abc",
            headers=_auth("tok-viewer"),
        )
        assert status == 400
        assert body["error"] == "limit must be integer"

        status, body, _headers = _request(
            "GET",
            f"{base}/api/v1/history?limit=999",
            headers=_auth("tok-viewer"),
        )
        assert status == 400
        assert body["error"] == "limit out of range [1, 500]"
    finally:
        cached = RunHistoryStore.from_env()
        if cached is not None:
            cached.close(evict=True)

    monkeypatch.setattr(
        RunHistoryStore, "from_env", classmethod(lambda cls: _BrokenHistoryStore())
    )
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/history", headers=_auth("tok-viewer")
    )
    assert status == 503
    assert body["error"] == "history unavailable"
    assert body["detail"] == "RuntimeError"


def test_e17_task_types(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, _jobs, _registry = full_api
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/task-types",
        headers=_auth("tok-viewer", "types-1"),
    )
    assert status == 200, body
    assert body["source"] == "hot_registry"
    assert body["task_types"]
    assert body["stats"]["count"] == 1
    assert _header(headers, "x-request-id") == "types-1"

    monkeypatch.setattr(server, "_registry", None)
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/task-types", headers=_auth("tok-viewer")
    )
    assert status == 200
    assert body["source"] == "reflection"
    assert isinstance(body["task_types"], list)
    assert body["modules"] == ["task_engine.tasks"]


def test_e18_tasks_list(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, _jobs, _registry = full_api
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/tasks",
        headers=_auth("tok-viewer", "tasks-1"),
    )
    assert status == 200, body
    assert body["count"] == 1
    assert body["tasks"][0]["task_id"] == "task-1"
    assert "external" in body and "external_count" in body
    assert _header(headers, "x-request-id") == "tasks-1"

    monkeypatch.setattr(server, "_task_manager", None)
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/tasks", headers=_auth("tok-viewer")
    )
    assert status == 404
    assert body["error"] == "task_manager not configured"


def test_e19_task_detail(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
) -> None:
    _server, base, _gate, _jobs, _registry = full_api
    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/tasks/task-1",
        headers=_auth("tok-viewer", "task-1"),
    )
    assert status == 200, body
    assert body["task_id"] == "task-1"
    assert body["status"] == "running"
    assert _header(headers, "x-request-id") == "task-1"

    status, body, _headers = _request(
        "GET", f"{base}/api/v1/tasks/missing", headers=_auth("tok-viewer")
    )
    assert status == 404
    assert body == {"error": "task not found", "task_id": "missing"}


def test_e20_audit_query(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, gate, _jobs, _registry = full_api
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/audit", headers=_auth("tok-operator")
    )
    assert status == 403
    assert body["action"] == "audit:read"

    status, body, headers = _request(
        "GET",
        f"{base}/api/v1/audit?limit=10",
        headers=_auth("tok-approver", "audit-1"),
    )
    assert status == 200, body
    assert isinstance(body["events"], list)
    assert body["stats"]["chain_intact"] is True
    assert _header(headers, "x-request-id") == "audit-1"
    assert any(event["outcome"] == "denied" for event in gate.audit_events(limit=10))

    monkeypatch.setattr(server, "_security", None)
    status, body, _headers = _request(
        "GET", f"{base}/api/v1/audit", headers=_auth("tok-viewer")
    )
    assert status == 501
    assert body["error"] == "security gate not configured"


def test_e21_discover(
    full_api: tuple[APIServer, str, SecurityGate, JobQueueStore, _StubRegistry],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server, base, _gate, _jobs, registry = full_api
    status, body, headers = _request(
        "POST",
        f"{base}/api/v1/discover",
        headers=_auth("tok-operator", "discover-1"),
    )
    assert status == 200, body
    assert body["status"] == "ok"
    assert "diff" in body and "stats" in body
    assert registry.refresh_calls == 1
    assert _header(headers, "x-request-id") == "discover-1"

    monkeypatch.setattr(server, "_registry", None)
    status, body, _headers = _request(
        "POST", f"{base}/api/v1/discover", headers=_auth("tok-operator")
    )
    assert status == 501
    assert body == {"error": "hot registry not enabled"}
