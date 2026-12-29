"""BoundedDaemonThreadPool 与 JobRunner 固定线程池回归测试。"""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from task_engine.common.logging_utils import current_request_id
from task_engine.core.job_queue import JobQueueStore, JobRunner
from task_engine.core.thread_pool import (
    BoundedDaemonThreadPool,
    ThreadPoolClosed,
)


def _wait_until(predicate: Any, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


def test_bounded_pool_reuses_fixed_daemon_workers() -> None:
    pool = BoundedDaemonThreadPool(2, name_prefix="reuse-worker")
    with pytest.raises(RuntimeError):
        pool.submit(lambda: None)
    pool.start()
    pool.start()  # 幂等

    lock = threading.Lock()
    idents: set[int] = set()
    daemon_flags: list[bool] = []
    names: set[str] = set()
    count = 0
    done = threading.Event()

    def task() -> None:
        nonlocal count
        current = threading.current_thread()
        with lock:
            idents.add(current.ident or 0)
            daemon_flags.append(current.daemon)
            names.add(current.name)
            count += 1
            if count == 6:
                done.set()

    try:
        for index in range(6):
            pool.submit(task, name=f"item-{index}")
        assert done.wait(5.0)
        assert _wait_until(lambda: pool.stats()["active"] == 0, 2.0)
        stats = pool.stats()
        assert stats["max_workers"] == 2
        assert stats["workers"] == 2
        assert stats["completed"] == 6
        assert stats["failed"] == 0
        assert stats["queued"] == 0
        assert len(idents) <= 2
        assert all(daemon_flags)
        assert names <= {"reuse-worker-1", "reuse-worker-2"}
    finally:
        assert pool.shutdown(wait=True, timeout=2.0)
    assert pool.closed is True
    with pytest.raises(ThreadPoolClosed):
        pool.submit(lambda: None)


def test_bounded_pool_enforces_max_workers_and_queue() -> None:
    pool = BoundedDaemonThreadPool(2, name_prefix="bound-worker")
    pool.start()
    release = threading.Event()
    started = threading.Event()
    lock = threading.Lock()
    running = 0

    def blocker() -> None:
        nonlocal running
        with lock:
            running += 1
            if running == 2:
                started.set()
        release.wait(5.0)

    try:
        pool.submit(blocker, name="block-1")
        pool.submit(blocker, name="block-2")
        assert started.wait(2.0)
        assert _wait_until(lambda: pool.stats()["active"] == 2, 2.0)

        pool.submit(lambda: None, name="third")
        assert _wait_until(lambda: pool.stats()["queued"] == 1, 2.0)
        assert pool.stats()["active"] == 2

        release.set()
        assert _wait_until(lambda: pool.stats()["completed"] == 3, 2.0)
    finally:
        release.set()
        assert pool.shutdown(wait=True, timeout=2.0)


def test_bounded_pool_failure_is_visible_and_pool_stays_usable() -> None:
    pool = BoundedDaemonThreadPool(1, name_prefix="fail-worker")
    pool.start()
    attempted = threading.Event()

    def bad_task() -> None:
        attempted.set()
        raise ValueError("boom")

    try:
        pool.submit(bad_task, name="bad")
        assert attempted.wait(2.0)
        assert _wait_until(
            lambda: pool.stats()["failed"] == 1 and pool.stats()["active"] == 0,
            2.0,
        )
        stats = pool.stats()
        assert stats["last_error"] == "ValueError: boom"
        assert stats["completed"] == 0

        ok = threading.Event()
        pool.submit(ok.set, name="ok")
        assert ok.wait(2.0)
        assert _wait_until(lambda: pool.stats()["completed"] == 1, 2.0)
        assert pool.stats()["failed"] == 1
    finally:
        assert pool.shutdown(wait=True, timeout=2.0)


def test_job_runner_binds_request_id_from_job(tmp_path: Path) -> None:
    store = JobQueueStore(str(tmp_path / "jobs.db"))
    seen: list[tuple[str, str]] = []
    done = threading.Event()

    def execute(job: dict[str, Any]) -> dict[str, Any]:
        seen.append((str(job["id"]), current_request_id()))
        done.set()
        return {"ok": True}

    runner = JobRunner(
        store,
        execute,
        concurrency=1,
        poll_interval=0.02,
        lease_seconds=30.0,
        recover_on_start=False,
    )
    runner.start()
    try:
        job_id = store.enqueue(class_path="x.Job", request_id="req-job-ctx-1")
        runner.wake()
        assert done.wait(5.0)
        assert seen == [(job_id, "req-job-ctx-1")]
        assert store.get(job_id)["request_id"] == "req-job-ctx-1"
    finally:
        runner.stop()
        store.close()


def test_job_queue_migrates_legacy_jobs_table_with_request_id(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_jobs.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE jobs (
                id            TEXT PRIMARY KEY,
                label         TEXT NOT NULL,
                class_path    TEXT,
                service_name  TEXT,
                kwargs_json   TEXT NOT NULL,
                status        TEXT NOT NULL,
                attempts      INTEGER NOT NULL DEFAULT 0,
                max_attempts  INTEGER NOT NULL DEFAULT 3,
                available_at  REAL NOT NULL,
                lease_until   REAL,
                lease_token   TEXT,
                created_at    REAL NOT NULL,
                started_at    REAL,
                finished_at   REAL,
                result_json   TEXT,
                error_type    TEXT,
                error_text    TEXT
            );
            """
        )
        conn.execute(
            """
            INSERT INTO jobs
                (id, label, class_path, kwargs_json, status, available_at, created_at)
            VALUES ('legacy-1', 'old-job', 'x.Legacy', '{}', 'succeeded', 1, 1)
            """
        )
        conn.commit()
    finally:
        conn.close()

    store = JobQueueStore(str(db_path))
    try:
        with sqlite3.connect(db_path) as probe:
            columns = {
                row[1] for row in probe.execute("PRAGMA table_info(jobs)").fetchall()
            }
        assert "request_id" in columns
        legacy = store.get("legacy-1")
        assert legacy is not None
        assert legacy["request_id"] == ""
        with_rid = store.enqueue(class_path="x.Job", request_id="req-legacy-migrate")
        without_rid = store.enqueue(class_path="x.Job", request_id="")
        assert store.get(with_rid)["request_id"] == "req-legacy-migrate"
        assert store.get(without_rid)["request_id"] == ""
    finally:
        store.close()


def test_job_runner_uses_reusable_bounded_pool(tmp_path: Path) -> None:
    store = JobQueueStore(str(tmp_path / "jobs.db"))
    lock = threading.Lock()
    names: set[str] = set()
    finished = threading.Event()
    count = 0

    def execute(job: dict[str, Any]) -> dict[str, Any]:
        nonlocal count
        with lock:
            names.add(threading.current_thread().name)
            count += 1
            if count == 8:
                finished.set()
        time.sleep(0.005)
        return {"ok": job["id"]}

    runner = JobRunner(
        store,
        execute,
        concurrency=2,
        poll_interval=0.02,
        lease_seconds=30.0,
        recover_on_start=False,
    )
    runner.start()
    try:
        ids = [store.enqueue(class_path="x.Job") for _ in range(8)]
        runner.wake()
        assert finished.wait(5.0)
        assert _wait_until(
            lambda: all(store.get(job_id)["status"] == "done" for job_id in ids),
            5.0,
        )
        stats = runner.pool_stats()
        assert stats["max_workers"] == 2
        assert stats["workers"] == 2
        assert stats["completed"] >= 8
        assert stats["failed"] == 0
        assert stats["alive_workers"] == 2
        assert names <= {"job-worker-1", "job-worker-2"}
    finally:
        report = runner.stop()
        assert report.drained is True
        store.close()
    assert runner.pool_stats()["closed"] is True
    assert runner.pool_stats()["alive_workers"] == 0
