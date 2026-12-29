"""P-05：终态 job 按时间保留/归档、与审计策略解耦与容量评估回归。

覆盖：
- 按时间保留：旧终态归档并从 jobs 删除，新终态保留，pending/running 绝不删；
- 容量上限第二道防线仍生效；自动摊销清理按时间+容量执行；
- 归档表保留完整原始 job payload（原 id/status/finished_at/result 等）；
- dry-run 不改数据；归档保留期清理；事务内归档失败回滚；
- 与 AuditLog/ApprovalStore/RunHistoryStore 保留策略互不影响；
- capacity_report/archive_stats 字段与确定性；CLI 脚本 dry-run/apply/统计/退出码；
- 策略参数非法 fail-loud；并发/关闭锁边界。
"""

from __future__ import annotations

import calendar
import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
SCRIPT = TESTS_DIR.parent / "scripts" / "job_retention_archive.py"
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.history import RunHistoryStore  # noqa: E402
from task_engine.core.job_queue import (  # noqa: E402
    JobQueueClosed,
    JobQueueStore,
)
from task_engine.core.security import (  # noqa: E402
    ApprovalStore,
    AuditArchive,
    AuditLog,
    month_start,
)


# ------------------------------------------------------------------ 工具
def _succeed(
    store: JobQueueStore,
    result: Any,
    *,
    class_path: str = "x.Job",
    kwargs: dict[str, Any] | None = None,
    label: str = "",
) -> str:
    job_id = store.enqueue(class_path=class_path, kwargs=kwargs or {}, label=label)
    claimed = store.claim("worker", 60)
    assert claimed is not None and claimed["id"] == job_id
    assert store.succeed(job_id, claimed["lease_token"], result) is True
    return job_id


def _dead(store: JobQueueStore, error: str = "boom") -> str:
    job_id = store.enqueue(class_path="x.Dead", max_attempts=1)
    claimed = store.claim("worker", 60)
    assert claimed is not None and claimed["id"] == job_id
    assert store.fail(job_id, claimed["lease_token"], "RuntimeError", error) == "dead"
    return job_id


def _set_terminal_time(store: JobQueueStore, job_id: str, finished_at: float) -> None:
    with store._lock:
        store._conn.execute(
            "UPDATE jobs SET finished_at = ?, created_at = ? WHERE id = ?",
            (finished_at, finished_at - 1.0, job_id),
        )
        store._conn.commit()


def _archived_ids(store: JobQueueStore) -> set[str]:
    with store._lock:
        rows = store._conn.execute("SELECT id FROM archived_jobs").fetchall()
    return {str(row[0]) for row in rows}


def _archived_count(store: JobQueueStore) -> int:
    with store._lock:
        row = store._conn.execute("SELECT COUNT(*) FROM archived_jobs").fetchone()
    return int(row[0])


def _months_ago(months: int, day: int = 15) -> float:
    broken = time.gmtime(time.time())
    year, month = broken.tm_year, broken.tm_mon - months
    while month <= 0:
        month += 12
        year -= 1
    return float(calendar.timegm((year, month, day, 12, 0, 0, 0, 0, 0)))


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(TESTS_DIR.parent.parent)
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=False,
    )


# ------------------------------------------------------------------ 按时间/容量保留
def test_time_based_retention_archives_old_and_keeps_new_and_active(
    tmp_path: Path,
) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=7 * 86_400.0,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        old_done = _succeed(store, {"task": "old"})
        old_dead = _dead(store, "old failure")
        young_done = _succeed(store, {"task": "young"})
        active_running = store.enqueue(class_path="x.ActiveRunning")
        claimed = store.claim("worker", 60)
        assert claimed is not None and claimed["id"] == active_running
        active_pending = store.enqueue(class_path="x.ActivePending")

        now = time.time()
        _set_terminal_time(store, old_done, now - 8 * 86_400.0)
        _set_terminal_time(store, old_dead, now - 9 * 86_400.0)
        _set_terminal_time(store, young_done, now - 60.0)
        # 非终态任务即使很旧也绝不能删除
        with store._lock:
            store._conn.execute(
                "UPDATE jobs SET created_at = ?, available_at = ?, started_at = ? "
                "WHERE id IN (?, ?)",
                (0.0, 0.0, 0.0, active_running, active_pending),
            )
            store._conn.commit()

        result = store.prune_terminal(now=now)
        assert result["dry_run"] is False
        assert result["applied"] is True
        assert result["candidates"] == 2
        assert result["by_time"] == 2
        assert result["by_capacity"] == 0
        assert result["archived"] == 2
        assert result["deleted"] == 2

        assert store.get(old_done) is None
        assert store.get(old_dead) is None
        assert store.get(young_done)["status"] == "done"
        assert store.get(active_running)["status"] == "in_progress"
        assert store.get(active_pending)["status"] == "pending"
        assert _archived_ids(store) == {old_done, old_dead}
        counts = store.counts()
        assert counts["running"] == 1
        assert counts["pending"] == 1
        assert counts["succeeded"] == 1
        assert counts["dead"] == 0
    finally:
        store.close()


def test_capacity_limit_second_defense_archives_oldest(tmp_path: Path) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=365 * 86_400.0,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        ids = []
        for index in range(5):
            job_id = _succeed(store, {"i": index})
            _set_terminal_time(store, job_id, 1_000.0 + index)
            ids.append(job_id)

        result = store.prune_terminal(
            now=10_000.0, retention_seconds=1_000_000_000.0, max_rows=3
        )
        assert result["by_time"] == 0
        assert result["by_capacity"] == 2
        assert result["archived"] == 2
        assert result["deleted"] == 2
        remaining = {
            row["task_id"] for row in store.list(status="succeeded", limit=100)
        }
        assert remaining == set(ids[2:])
        assert _archived_ids(store) == {ids[0], ids[1]}
    finally:
        store.close()


def test_archive_row_preserves_full_original_payload(tmp_path: Path) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        done_id = _succeed(
            store,
            {"frame": 9},
            class_path="x.Done",
            kwargs={"a": 1},
            label="done-label",
        )
        dead_id = _dead(store, "dead-boom")
        _set_terminal_time(store, done_id, 100.0)
        _set_terminal_time(store, dead_id, 200.0)

        result = store.prune_terminal(now=1_000.0)
        assert result["archived"] == 2
        with store._lock:
            rows = store._conn.execute(
                "SELECT id, status, finished_at, archived_at, job_json "
                "FROM archived_jobs"
            ).fetchall()
        by_id = {str(row["id"]): row for row in rows}
        done_row = by_id[done_id]
        assert done_row["status"] == "succeeded"
        assert float(done_row["finished_at"]) == 100.0
        assert float(done_row["archived_at"]) == 1_000.0
        payload = json.loads(str(done_row["job_json"]))
        assert payload["id"] == done_id
        assert payload["status"] == "succeeded"
        assert payload["finished_at"] == 100.0
        assert payload["label"] == "done-label"
        assert json.loads(payload["kwargs_json"]) == {"a": 1}
        assert json.loads(payload["result_json"]) == {"frame": 9}

        dead_row = by_id[dead_id]
        assert dead_row["status"] == "dead"
        assert float(dead_row["finished_at"]) == 200.0
        dead_payload = json.loads(str(dead_row["job_json"]))
        assert dead_payload["id"] == dead_id
        assert dead_payload["status"] == "dead"
        assert dead_payload["error_type"] == "RuntimeError"
        assert "dead-boom" in dead_payload["error_text"]
    finally:
        store.close()


def test_dry_run_does_not_modify_database(tmp_path: Path) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive_retention_seconds=None,
    )
    try:
        old_id = _succeed(store, {"x": 1})
        _set_terminal_time(store, old_id, 100.0)
        before_jobs = store._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

        dry = store.prune_terminal(now=1_000.0, dry_run=True)
        assert dry["dry_run"] is True
        assert dry["applied"] is False
        assert dry["candidates"] == 1
        assert dry["by_time"] == 1
        assert dry["would_archive"] == 1
        assert dry["would_delete"] == 1
        assert dry["archived"] == 0
        assert dry["deleted"] == 0
        assert dry["archive_expired_deleted"] == 0

        assert store.get(old_id) is not None
        assert _archived_count(store) == 0
        after_jobs = store._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert after_jobs == before_jobs
    finally:
        store.close()


def test_auto_prune_applies_time_policy_on_enqueue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.core import job_queue as job_queue_module

    monkeypatch.setattr(job_queue_module, "_PRUNE_EVERY", 1)
    monkeypatch.setattr(job_queue_module, "_MAX_TERMINAL_JOBS", 100)
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=1.0,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        old_id = _succeed(store, {"old": True})
        _set_terminal_time(store, old_id, time.time() - 100.0)
        new_id = store.enqueue(class_path="x.New")
        assert store.get(old_id) is None
        assert _archived_ids(store) == {old_id}
        assert store.get(new_id)["status"] == "pending"
    finally:
        store.close()


def test_auto_prune_applies_capacity_second_defense(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.core import job_queue as job_queue_module

    monkeypatch.setattr(job_queue_module, "_PRUNE_EVERY", 1)
    monkeypatch.setattr(job_queue_module, "_MAX_TERMINAL_JOBS", 100)
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10_000_000_000.0,
        max_terminal_jobs=2,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        ids = []
        for index in range(3):
            job_id = _succeed(store, {"i": index})
            _set_terminal_time(store, job_id, 1_000.0 + index)
            ids.append(job_id)
        trigger = store.enqueue(class_path="x.Trigger")
        assert store.get(ids[0]) is None
        assert _archived_ids(store) == {ids[0]}
        assert store.get(ids[1]) is not None
        assert store.get(ids[2]) is not None
        assert store.get(trigger)["status"] == "pending"
    finally:
        store.close()


def test_archive_retention_cleans_only_expired_archive(tmp_path: Path) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive=True,
        archive_retention_seconds=100.0,
    )
    try:
        old_id = _succeed(store, {"x": 1})
        _set_terminal_time(store, old_id, 100.0)
        first = store.prune_terminal(now=1_000.0)
        assert first["archived"] == 1
        assert first["archive_expired_deleted"] == 0
        within = store.prune_terminal(now=1_050.0)
        assert within["archive_expired_deleted"] == 0
        assert _archived_count(store) == 1
        expired = store.prune_terminal(now=1_101.0)
        assert expired["archive_expired_deleted"] == 1
        assert _archived_count(store) == 0
    finally:
        store.close()

    keep_store = JobQueueStore(
        tmp_path / "jobs_keep.db",
        terminal_retention_seconds=10.0,
        archive=True,
        archive_retention_seconds=None,
    )
    try:
        old_id = _succeed(keep_store, {"x": 1})
        _set_terminal_time(keep_store, old_id, 100.0)
        assert keep_store.prune_terminal(now=1_000.0)["archived"] == 1
        later = keep_store.prune_terminal(now=100_000_000.0)
        assert later["archive_expired_deleted"] == 0
        assert _archived_count(keep_store) == 1
    finally:
        keep_store.close()


def test_prune_rolls_back_when_archive_insert_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive_retention_seconds=None,
    )
    try:
        old_id = _succeed(store, {"x": 1})
        _set_terminal_time(store, old_id, 100.0)

        def broken_archive(*_args: Any, **_kwargs: Any) -> int:
            raise RuntimeError("archive insert failed")

        monkeypatch.setattr(store, "_archive_rows_locked", broken_archive)
        with pytest.raises(RuntimeError, match="archive insert failed"):
            store.prune_terminal(now=1_000.0)
        assert store.get(old_id) is not None
        assert _archived_count(store) == 0
    finally:
        store.close()


# ------------------------------------------------------------------ 与审计等策略解耦
def test_terminal_job_prune_does_not_touch_audit_approval_history(
    tmp_path: Path,
) -> None:
    audit = AuditLog(tmp_path / "audit.db")
    approvals = ApprovalStore(tmp_path / "approvals.db")
    history = RunHistoryStore(tmp_path / "run_history.db", keep_per_service=10)
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive_retention_seconds=None,
    )
    try:
        audit.record(
            actor="ops",
            roles=("admin",),
            action="trade.submit",
            target="acct-1",
            outcome="ok",
        )
        audit.record(
            actor="ops",
            roles=("admin",),
            action="trade.settle",
            target="acct-1",
            outcome="ok",
        )
        approval_id = approvals.request(
            action="engine:stop",
            target="/api/v1/engine/stop",
            requester="alice",
        )
        approvals.approve(approval_id, "bob")
        history.record(
            "svc",
            ok=True,
            started_at="2026-01-01T00:00:00Z",
            finished_at="2026-01-01T00:00:01Z",
            elapsed_ms=1.0,
            result={"ok": True},
        )

        old_id = _succeed(store, {"done": True})
        _set_terminal_time(store, old_id, 100.0)
        result = store.prune_terminal(now=1_000.0)
        assert result["archived"] == 1
        assert _archived_ids(store) == {old_id}

        # job 终态清理/归档不触碰审计、审批与运行历史
        assert audit.count() == 2
        assert audit.verify_chain() == (True, None)
        assert approvals.status(approval_id)["state"] == "approved"
        assert approvals.counts()["approved"] == 1
        recent = history.recent("svc")
        assert len(recent) == 1 and recent[0]["ok"] is True

        # 审计自身归档/裁撤与审批到期、历史自身保留策略各自独立执行
        archive = AuditArchive(tmp_path / "audit_archive", immutable=False)
        info = archive.archive(audit, until_ts=month_start())
        assert info["records"] >= 0
        if info["records"]:
            audit.prune_archived(info["last_seq"], info["last_hash"])
        assert audit.verify_chain() == (True, None)
        approvals.expire_stale(now=time.time() + 1_000_000.0)
        assert approvals.counts()["expired"] == 1
        # 审计/审批清理后 jobs 与归档表保持不变
        assert store.get(old_id) is None
        assert _archived_ids(store) == {old_id}

        trimmed = RunHistoryStore(tmp_path / "history_trim.db", keep_per_service=2)
        try:
            for index in range(4):
                trimmed.record(
                    "svc",
                    ok=True,
                    started_at=f"2026-01-01T00:00:0{index}Z",
                    finished_at=f"2026-01-01T00:00:0{index}Z",
                    elapsed_ms=1.0,
                )
            assert len(trimmed.recent("svc")) == 2
            # 运行历史自身保留不触碰 jobs/归档
            assert _archived_ids(store) == {old_id}
            assert store.get(old_id) is None
        finally:
            trimmed.close()
    finally:
        store.close()
        history.close()
        approvals.close()
        audit.close()


def test_audit_retention_prune_does_not_touch_jobs_or_archive(
    tmp_path: Path,
) -> None:
    audit = AuditLog(tmp_path / "audit.db")
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=10.0,
        archive_retention_seconds=None,
    )
    try:
        audit.record(
            actor="ops",
            roles=("admin",),
            action="old.event",
            target="x",
            outcome="ok",
            now=_months_ago(2),
        )
        audit.record(
            actor="ops",
            roles=("admin",),
            action="current.event",
            target="x",
            outcome="ok",
        )
        old_job = _succeed(store, {"k": 1})
        kept_job = _succeed(store, {"k": 2})
        _set_terminal_time(store, old_job, 100.0)
        _set_terminal_time(store, kept_job, 995.0)
        pruned = store.prune_terminal(now=1_000.0)
        assert pruned["archived"] == 1
        assert _archived_ids(store) == {old_job}
        assert store.get(kept_job) is not None

        archive = AuditArchive(tmp_path / "audit_archive", immutable=False)
        info = archive.archive(audit, until_ts=month_start())
        assert info["records"] == 1
        deleted = audit.prune_archived(info["last_seq"], info["last_hash"])
        assert deleted == 1
        assert audit.verify_chain() == (True, None)
        assert audit.count() == 1

        assert _archived_ids(store) == {old_job}
        assert store.get(kept_job) is not None
        assert store.get(old_job) is None
    finally:
        store.close()
        audit.close()


# ------------------------------------------------------------------ 容量统计与脚本
def test_capacity_report_fields_and_determinism(tmp_path: Path) -> None:
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=7 * 86_400.0,
        archive_retention_seconds=30 * 86_400.0,
    )
    try:
        now = 1_800_000_000.0
        done_ids = [_succeed(store, {"payload": "x" * 50, "i": i}) for i in range(3)]
        dead_id = _dead(store, "boom")
        pending_id = store.enqueue(class_path="x.Pending")
        for index, job_id in enumerate([*done_ids, dead_id]):
            _set_terminal_time(store, job_id, now - 3_600.0 - index * 60.0)
        with store._lock:
            store._conn.execute(
                "UPDATE jobs SET created_at = ?, available_at = ? WHERE id = ?",
                (now - 10.0, now - 10.0, pending_id),
            )
            store._conn.commit()

        first = store.capacity_report(now=now)
        second = store.capacity_report(now=now)
        assert first == second
        assert first["now"] == now
        assert first["jobs"] == {
            "pending": 1,
            "running": 0,
            "succeeded": 3,
            "dead": 1,
        }
        assert first["jobs_total"] == 5
        assert first["terminal_jobs"] == 4
        assert first["archived_jobs"] == 0
        assert first["avg_job_row_bytes"] > 0
        assert first["avg_archived_row_bytes"] == 0.0
        assert first["db_bytes"] > 0
        assert first["wal_bytes"] >= 0
        assert first["total_disk_bytes"] == (
            first["db_bytes"] + first["wal_bytes"] + first["shm_bytes"]
        )
        assert first["daily_rate_jobs"] == 4.0
        assert first["terminal_last_24h"] == 4
        projections = first["projections"]
        assert set(projections) == {"7d", "30d", "90d"}
        assert projections["7d"]["projected_jobs_rows"] == 28
        assert projections["90d"]["projected_archived_rows"] == 120
        assert (
            projections["7d"]["projected_storage_bytes"]
            <= projections["30d"]["projected_storage_bytes"]
            <= projections["90d"]["projected_storage_bytes"]
        )
        thresholds = first["recommended_thresholds"]
        assert thresholds["max_terminal_jobs"] >= 28
        assert thresholds["max_queue"] == 100_000
        assert thresholds["warn_db_bytes"] >= 64 * 1024 * 1024
        assert thresholds["critical_db_bytes"] >= thresholds["warn_db_bytes"]

        stats = store.archive_stats(now=now)
        assert stats["jobs_total"] == 5
        assert stats["terminal_jobs"] == 4
        assert stats["archived_jobs"] == 0
        assert stats["archive_enabled"] is True
        assert stats["archive_retention_seconds"] == 30 * 86_400.0
        policy = store.prune_policy()
        assert policy["terminal_retention_seconds"] == 7 * 86_400.0
        assert policy["max_terminal_jobs"] == 2000
        assert policy["archive_enabled"] is True
        assert policy["archive_retention_seconds"] == 30 * 86_400.0
        assert policy["auto_prune_every"] == 64
    finally:
        store.close()


def test_cli_script_stats_dry_run_apply_and_error_codes(tmp_path: Path) -> None:
    db = tmp_path / "jobs.db"
    store = JobQueueStore(
        db,
        terminal_retention_seconds=50.0,
        archive_retention_seconds=None,
    )
    try:
        old_id = _succeed(store, {"old": True})
        young_id = _succeed(store, {"young": True})
        _set_terminal_time(store, old_id, 100.0)
        _set_terminal_time(store, young_id, 999.0)
    finally:
        store.close()

    fixed_now = "1000.0"
    stats = _run_cli(
        "--job-db",
        str(db),
        "--now",
        fixed_now,
        "--retention-seconds",
        "50.0",
    )
    assert stats.returncode == 0, stats.stderr
    stats_report = json.loads(stats.stdout)
    assert stats_report["local_only"] is True
    assert stats_report["mode"] == "stats"
    assert stats_report["dry_run"] is True
    assert stats_report["applied"] is False
    assert stats_report["retention"] is None
    assert stats_report["capacity"]["jobs_total"] == 2
    assert stats_report["archive_stats"]["archived_jobs"] == 0
    assert stats_report["policy"]["terminal_retention_seconds"] == 50.0

    dry = _run_cli(
        "--job-db",
        str(db),
        "--dry-run",
        "--now",
        fixed_now,
        "--retention-seconds",
        "50.0",
    )
    assert dry.returncode == 0, dry.stderr
    dry_report = json.loads(dry.stdout)
    assert dry_report["mode"] == "dry_run"
    assert dry_report["dry_run"] is True
    assert dry_report["applied"] is False
    retention = dry_report["retention"]
    assert retention["dry_run"] is True
    assert retention["applied"] is False
    assert retention["would_archive"] == 1
    assert retention["would_delete"] == 1
    assert retention["archived"] == 0
    assert retention["deleted"] == 0

    conn = sqlite3.connect(str(db))
    try:
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM archived_jobs").fetchone()[0] == 0
    finally:
        conn.close()

    output = tmp_path / "out" / "capacity.json"
    applied = _run_cli(
        "--job-db",
        str(db),
        "--apply",
        "--now",
        fixed_now,
        "--retention-seconds",
        "50.0",
        "--output",
        str(output),
    )
    assert applied.returncode == 0, applied.stderr
    applied_report = json.loads(applied.stdout)
    assert applied_report["mode"] == "apply"
    assert applied_report["dry_run"] is False
    assert applied_report["applied"] is True
    assert applied_report["retention"]["applied"] is True
    assert applied_report["retention"]["archived"] == 1
    assert applied_report["retention"]["deleted"] == 1
    assert applied_report["archive_stats_after"]["archived_jobs"] == 1
    assert json.loads(output.read_text(encoding="utf-8")) == applied_report

    conn = sqlite3.connect(str(db))
    try:
        remaining = [row[0] for row in conn.execute("SELECT id FROM jobs").fetchall()]
        archived = [
            row[0] for row in conn.execute("SELECT id FROM archived_jobs").fetchall()
        ]
    finally:
        conn.close()
    assert remaining == [young_id]
    assert archived == [old_id]

    missing = _run_cli("--job-db", str(tmp_path / "missing.db"))
    assert missing.returncode == 2
    assert "不存在" in missing.stderr
    assert not (tmp_path / "missing.db").exists()

    bad_rows = _run_cli("--job-db", str(db), "--max-rows", "0")
    assert bad_rows.returncode == 2
    bad_now = _run_cli("--job-db", str(db), "--now", "nan")
    assert bad_now.returncode == 2
    both = _run_cli("--job-db", str(db), "--dry-run", "--apply")
    assert both.returncode == 2


# ------------------------------------------------------------------ 参数校验/边界
@pytest.mark.parametrize(
    "kwargs",
    [
        {"terminal_retention_seconds": 0},
        {"terminal_retention_seconds": -1},
        {"terminal_retention_seconds": math.nan},
        {"terminal_retention_seconds": math.inf},
        {"terminal_retention_seconds": True},
        {"terminal_retention_seconds": "7"},
        {"max_terminal_jobs": 0},
        {"max_terminal_jobs": -1},
        {"max_terminal_jobs": True},
        {"archive": "yes"},
        {"archive": 1},
        {"archive_retention_seconds": 0},
        {"archive_retention_seconds": -5},
        {"archive_retention_seconds": math.nan},
        {"archive_retention_seconds": math.inf},
        {"archive_retention_seconds": True},
    ],
)
def test_invalid_retention_policy_fails_loud(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        JobQueueStore(tmp_path / "jobs.db", **kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"now": math.nan},
        {"now": math.inf},
        {"now": True},
        {"now": "1000"},
        {"retention_seconds": 0},
        {"retention_seconds": -1},
        {"retention_seconds": math.inf},
        {"retention_seconds": True},
        {"max_rows": 0},
        {"max_rows": -1},
        {"max_rows": True},
        {"max_rows": 1.5},
        {"dry_run": 1},
    ],
)
def test_prune_terminal_rejects_invalid_params(
    tmp_path: Path, kwargs: dict[str, Any]
) -> None:
    store = JobQueueStore(tmp_path / "jobs.db")
    try:
        with pytest.raises(ValueError):
            store.prune_terminal(**kwargs)
    finally:
        store.close()


def test_capacity_stats_reject_invalid_now(tmp_path: Path) -> None:
    store = JobQueueStore(tmp_path / "jobs.db")
    try:
        for bad in (math.nan, math.inf, True, "now"):
            with pytest.raises(ValueError):
                store.capacity_report(now=bad)
            with pytest.raises(ValueError):
                store.archive_stats(now=bad)
    finally:
        store.close()


def test_operations_after_close_fail_loud(tmp_path: Path) -> None:
    store = JobQueueStore(tmp_path / "jobs.db")
    store.close()
    with pytest.raises(JobQueueClosed):
        store.prune_terminal(now=1_000.0)
    with pytest.raises(JobQueueClosed):
        store.capacity_report(now=1_000.0)


def test_concurrent_enqueue_and_prune_keeps_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from task_engine.core import job_queue as job_queue_module

    monkeypatch.setattr(job_queue_module, "_PRUNE_EVERY", 1)
    monkeypatch.setattr(job_queue_module, "_MAX_TERMINAL_JOBS", 5)
    store = JobQueueStore(
        tmp_path / "jobs.db",
        terminal_retention_seconds=365 * 86_400.0,
        archive=True,
        archive_retention_seconds=None,
    )
    errors: list[BaseException] = []
    stop = threading.Event()

    def producer(index: int) -> None:
        try:
            for offset in range(5):
                store.enqueue(class_path=f"x.Thread{index}", kwargs={"i": offset})
        except BaseException as exc:  # pragma: no cover - 失败时由断言暴露
            errors.append(exc)

    def consumer() -> None:
        try:
            while not stop.is_set():
                job = store.claim("worker", 60)
                if job is None:
                    time.sleep(0.001)
                    continue
                assert store.succeed(job["id"], job["lease_token"], {"ok": True})
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    producers = [
        threading.Thread(target=producer, args=(index,), daemon=True)
        for index in range(4)
    ]
    consumer_thread = threading.Thread(target=consumer, daemon=True)
    consumer_thread.start()
    try:
        for thread in producers:
            thread.start()
        for thread in producers:
            thread.join(10.0)
        assert not errors, errors
        deadline = time.time() + 10.0
        while time.time() < deadline:
            counts = store.counts()
            if counts["pending"] == 0 and counts["running"] == 0:
                break
            time.sleep(0.01)
        else:  # pragma: no cover
            pytest.fail("并发消费未在超时内完成")
        assert store.pending_count() == 0
        assert errors == []
        total_jobs = sum(store.counts().values())
        archived = store.archive_stats()["archived_jobs"]
        assert total_jobs + archived == 20
    finally:
        stop.set()
        consumer_thread.join(10.0)
        store.close()
