from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Any

import pytest
from task_engine.core.job_queue import (
    JobQueueStore,
    JobRunner,
    current_job_cancel_event,
)


def _wait_until(predicate: Any, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


@pytest.mark.parametrize("bad", [0, -1, True, "1"])
def test_job_timeout_rejects_invalid_config(tmp_path: Path, bad: Any) -> None:
    store = JobQueueStore(tmp_path / "jobs.db")
    try:
        with pytest.raises(ValueError, match="job_timeout_seconds"):
            JobRunner(store, lambda job: None, job_timeout_seconds=bad)
    finally:
        store.close()


def test_hard_timeout_marks_failure_and_ignores_late_result(tmp_path: Path) -> None:
    store = JobQueueStore(tmp_path / "jobs.db")
    started = threading.Event()
    release = threading.Event()
    cancel_seen: list[bool] = []

    def execute(job: dict[str, Any]) -> dict[str, Any]:
        event = current_job_cancel_event()
        assert event is not None
        started.set()
        release.wait(3.0)
        cancel_seen.append(event.is_set())
        return {"late": True}

    job_id = store.enqueue(
        class_path="test.TimeoutJob",
        kwargs={},
        max_attempts=1,
    )
    runner = JobRunner(
        store,
        execute,
        concurrency=1,
        lease_seconds=5.0,
        poll_interval=0.02,
        job_timeout_seconds=0.05,
    )
    try:
        runner.start()
        assert _wait_until(started.is_set, 3.0)
        assert _wait_until(
            lambda: (
                ((store.get(job_id) or {}).get("error") or {}).get("type")
                == "JobTimeoutError"
            ),
            3.0,
        )
        failed = store.get(job_id)
        assert failed is not None
        assert failed["status"] == "error"
        assert failed["error"]["type"] == "JobTimeoutError"
        assert failed["error"]["dead"] is True
        stats = runner.timeout_stats()
        assert stats["job_timeout_seconds"] == 0.05
        assert stats["timed_out_total"] == 1
        release.set()
        assert _wait_until(lambda: runner.pool_stats()["active"] == 0, 3.0)
        assert cancel_seen == [True]
        # 迟到的成功结果不得覆盖超时失败终态
        assert store.get(job_id)["status"] == "error"
        assert store.get(job_id)["result"] is None
    finally:
        release.set()
        runner.stop(drain_timeout=1.0)
        store.close()


def test_job_without_timeout_completes_normally(tmp_path: Path) -> None:
    store = JobQueueStore(tmp_path / "jobs_ok.db")
    done = threading.Event()

    def execute(job: dict[str, Any]) -> dict[str, Any]:
        assert current_job_cancel_event() is not None
        done.set()
        return {"ok": True}

    job_id = store.enqueue(
        class_path="test.OkJob",
        kwargs={},
        max_attempts=1,
    )
    runner = JobRunner(
        store,
        execute,
        concurrency=1,
        poll_interval=0.02,
        job_timeout_seconds=1.0,
    )
    try:
        runner.start()
        assert done.wait(3.0)
        assert _wait_until(
            lambda: (store.get(job_id) or {}).get("status") == "done", 3.0
        )
        finished = store.get(job_id)
        assert finished is not None
        assert finished["result"] == {"ok": True}
        assert runner.timeout_stats()["timed_out_total"] == 0
    finally:
        runner.stop(drain_timeout=1.0)
        store.close()
