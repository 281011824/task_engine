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


@pytest.fixture
def api_with_jobs(tmp_path) -> Iterator[tuple[str, Any]]:
    """带持久队列的 APIServer：覆盖 /run → /jobs 这条持久化主链路。"""
    from task_engine.core.job_queue import JobQueueStore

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
    try:
        yield f"http://127.0.0.1:{port}", store
    finally:
        server.stop()
        store.close()


def test_job_retry_accepts_empty_body(
    api_with_jobs: tuple[str, Any],
) -> None:
    """动作类 POST 不带 body 不能被判成 400（30 分钟压测发现的缺陷）。"""
    url, _store = api_with_jobs
    status, body = _call("POST", f"{url}/api/v1/jobs/no-such-job/retry")
    # 不存在的任务：说明请求已通过 body 解析，走到 requeue 判定
    assert status == 409, body


def test_run_enqueues_durable_job_and_jobs_lists_it(
    api_with_jobs: tuple[str, Any],
) -> None:
    url, store = api_with_jobs
    status, body = _call("POST", f"{url}/api/v1/run", {"class": HELLO})
    assert status == 202, body
    task_id = body["task_id"]
    assert body["durable"] is True

    status, listing = _call("GET", f"{url}/api/v1/jobs")
    assert status == 200
    assert task_id in [job["task_id"] for job in listing["jobs"]]
    assert listing["count"] >= 1

    # 队列里确实有一行（pending/running/succeeded 任一终态可见）
    assert store.get(task_id) is not None


def test_run_maps_queue_full_to_429(
    api_with_jobs: tuple[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.core.job_queue import QueueFull

    url, store = api_with_jobs

    def _full(**kwargs: Any) -> str:
        raise QueueFull(pending=10, limit=10)

    monkeypatch.setattr(store, "enqueue", _full)
    status, body = _call("POST", f"{url}/api/v1/run", {"class": HELLO})

    assert status == 429, body
    assert body["error"] == "job queue is full"
    assert body["limit"] == 10


def test_services_list_is_empty_json_list(api_base: str) -> None:
    status, body = _call("GET", f"{api_base}/api/v1/services")
    assert status == 200
    assert body["count"] == 0
    assert body["services"] == []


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
