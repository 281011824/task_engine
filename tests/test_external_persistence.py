"""F-04：外部任务注册表/指令 SQLite 持久化与重启补偿契约回归。

覆盖：
- 内存模式与旧 API 兼容；
- 跨实例重启恢复租约/指令/代际，旧代际仍被拒绝；
- 重启后超时任务标 lost 并持久化；
- 同 task_id + 原 generation 心跳恢复后可继续拉取/ACK 未过期指令；
- 未 ACK 指令按原 command_id 重投；ACK 幂等/冲突结果持久化；
- 新 task_id 注册同名任务清理 lost 旧任务且不继承旧指令；
- unregister/sweep 持久化；STOPPED/lost 在 snapshot 可见；
- 事务失败回滚不留半截状态；损坏库/锁冲突 fail-loud；StorageGuard 接入/释放；
- run.py 默认推导路径与 _start_http/_shutdown 接线。
"""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

from task_engine.core.external import (  # noqa: E402
    LOST,
    RUNNING,
    STOPPED,
    ExternalCommandConflict,
    ExternalLeaseStale,
    ExternalTaskNotFound,
    ExternalTaskRegistry,
)
from task_engine.core.external_store import (  # noqa: E402
    ExternalStoreClosed,
    ExternalStoreError,
    ExternalTaskStore,
)
from task_engine.core.storage_guard import (  # noqa: E402
    ALLOW_NETWORK_FS_ENV,
    acquire_storage_guard,
)
from task_engine.network.http.health import HealthServer  # noqa: E402

_OPEN_AND_CLOSE_CODE = (
    "import sys\n"
    "from task_engine.core.external import ExternalTaskRegistry\n"
    "registry = ExternalTaskRegistry(store_path=sys.argv[1])\n"
    "registry.close()\n"
)


class FakeClock:
    """可推进单调时钟；测试全部确定性、不 sleep。"""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _registry(
    path: str | Path,
    clock: FakeClock,
    **kwargs: Any,
) -> ExternalTaskRegistry:
    return ExternalTaskRegistry(
        heartbeat_interval=1.0,
        command_ttl_seconds=100.0,
        clock=clock,
        store_path=path,
        **kwargs,
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_python(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop(ALLOW_NETWORK_FS_ENV, None)
    env["PYTHONPATH"] = str(TESTS_DIR.parent.parent)
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
        check=False,
    )


# ------------------------------------------------------------------ 内存模式兼容
def test_memory_mode_compat_and_recovery_report() -> None:
    clock = FakeClock()
    registry = ExternalTaskRegistry(heartbeat_interval=1.0, clock=clock)

    assert registry.persistent is False
    assert registry.store_path is None
    record = registry.register("worker", task_id="mem-1", pid=7)
    assert record["generation"] == 1
    registry.enqueue_command("mem-1", "pause", command_id="cmd-mem")
    assert [item["command_id"] for item in registry.pull_commands("mem-1")] == [
        "cmd-mem"
    ]

    report = registry.recovery_report()
    assert report["persistent"] is False
    assert report["store_path"] is None
    assert report["restored_tasks"] == 0
    assert report["lost_on_recovery"] == 0
    assert report["tasks_total"] == 1
    assert report["pending_commands"] == 1

    snapshot = registry.snapshot()
    assert snapshot["persistence"]["enabled"] is False
    assert snapshot["persistence"]["path"] is None

    registry.close()  # 内存模式 close 为空操作且可重复
    registry.close()
    assert registry.get("mem-1")["status"] == RUNNING


# ------------------------------------------------------------------ 跨实例重启恢复
def test_restart_restores_tasks_commands_and_generation(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    lease = first.register(
        "worker", task_id="t1", pid=42, endpoint="host-a", meta={"region": "z1"}
    )
    generation = lease["generation"]
    first.enqueue_command("t1", "pause", command_id="cmd-ack")
    first.pull_commands("t1")
    first.ack_command("t1", "cmd-ack", outcome="succeeded", result={"status": "paused"})
    first.enqueue_command("t1", "resume", command_id="cmd-pending")
    first.heartbeat(
        "t1",
        runs=3,
        errors=1,
        last_result={"frame": 9},
        generation=generation,
        messaging={"channels": [{"topic": "t", "backend": "nng"}]},
    )
    first.close()

    clock.advance(0.1)
    second = _registry(db, clock)
    record = second.get("t1")
    assert record is not None
    assert record["task_id"] == "t1"
    assert record["name"] == "worker"
    assert record["pid"] == 42
    assert record["endpoint"] == "host-a"
    assert record["status"] == RUNNING
    assert record["generation"] == generation
    assert record["runs"] == 3
    assert record["errors"] == 1
    assert record["last_result"] == {"frame": 9}
    assert record["meta"] == {"region": "z1"}
    assert record["data_plane"] == {"channels": [{"topic": "t", "backend": "nng"}]}

    acked = second.get_command("t1", "cmd-ack")
    assert acked["outcome"] == "succeeded"
    assert acked["result"] == {"status": "paused"}
    assert acked["acknowledged_at"] is not None

    pending = second.get_command("t1", "cmd-pending")
    assert pending["status"] == "pending"
    assert pending["deliveries"] == 0

    report = second.recovery_report()
    assert report["persistent"] is True
    assert report["store_path"] == str(db.resolve())
    assert report["restored_tasks"] == 1
    assert report["restored_commands"] == 2
    assert report["pending_commands"] == 1
    assert report["acked_commands"] == 1
    assert report["generation_seq"] == generation

    with pytest.raises(ExternalLeaseStale, match="已过期"):
        second.heartbeat("t1", generation=generation - 1)

    newer = second.register("other", task_id="t2")
    assert newer["generation"] > generation
    second.close()

    third = _registry(db, clock)
    assert third.get("t1")["generation"] == generation
    # 代际单调不重用：重启后继续递增
    next_lease = third.register("third", task_id="t3")
    assert next_lease["generation"] > newer["generation"]
    third.close()


def test_restart_marks_timed_out_task_lost(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    first.register("worker", task_id="old")
    first.enqueue_command("old", "stop", command_id="cmd-lost")
    first.close()

    clock.advance(10.0)  # lost_after = 1.0 * 3.0 = 3.0
    second = _registry(db, clock)
    record = second.get("old")
    assert record is not None and record["status"] == LOST
    report = second.recovery_report()
    assert report["lost"] == 1
    assert report["lost_on_recovery"] == 1
    second.close()

    third = _registry(db, clock)
    assert third.get("old")["status"] == LOST
    # 已持久化 lost，不需要恢复时再判定一次
    assert third.recovery_report()["lost_on_recovery"] == 0
    third.close()


def test_same_task_id_and_generation_recovers_and_continues_commands(
    tmp_path: Path,
) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    lease = first.register("worker", task_id="t1")
    generation = lease["generation"]
    first.enqueue_command("t1", "pause", command_id="cmd-1")
    delivered = first.pull_commands("t1")
    assert delivered[0]["deliveries"] == 1
    first.close()

    # 超过 lost 阈值但未超过 command_ttl（100s），模拟外部进程重启
    clock.advance(5.0)
    second = _registry(db, clock)
    assert second.get("t1")["status"] == LOST

    revived = second.heartbeat("t1", generation=generation, status=RUNNING)
    assert revived["status"] == RUNNING
    assert revived["generation"] == generation

    redelivered = second.pull_commands("t1")
    assert [item["command_id"] for item in redelivered] == ["cmd-1"]
    assert redelivered[0]["deliveries"] == 2
    acked = second.ack_command("t1", "cmd-1", outcome="succeeded", result={"ok": True})
    assert acked["outcome"] == "succeeded"
    assert acked["ack_replayed"] is False
    second.close()

    third = _registry(db, clock)
    command = third.get_command("t1", "cmd-1")
    assert command["outcome"] == "succeeded"
    assert command["result"] == {"ok": True}
    assert command["deliveries"] == 2
    assert third.get("t1")["status"] == RUNNING

    replay = third.ack_command("t1", "cmd-1", outcome="succeeded", result={"ok": True})
    assert replay["ack_replayed"] is True
    with pytest.raises(ExternalCommandConflict):
        third.ack_command("t1", "cmd-1", outcome="succeeded", result={"ok": False})
    assert third.get_command("t1", "cmd-1")["result"] == {"ok": True}
    third.close()


def test_unacked_command_redelivers_same_id_after_restart(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    first.register("worker", task_id="t1")
    first.enqueue_command("t1", "stop", command_id="cmd-fixed")
    first.pull_commands("t1")
    first.close()

    clock.advance(0.5)  # 未到下次重投间隔
    second = _registry(db, clock)
    assert second.pull_commands("t1") == []
    assert second.get_command("t1", "cmd-fixed")["deliveries"] == 1

    clock.advance(1.0)  # 到重投时间
    replay = second.pull_commands("t1")
    assert [item["command_id"] for item in replay] == ["cmd-fixed"]
    assert replay[0]["deliveries"] == 2
    second.close()


def test_new_task_id_same_name_replaces_lost_and_drops_old_commands(
    tmp_path: Path,
) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    old_lease = first.register("worker", task_id="old")
    first.enqueue_command("old", "pause", command_id="old-cmd")
    first.pull_commands("old")
    first.close()

    clock.advance(10.0)
    second = _registry(db, clock)
    assert second.get("old")["status"] == LOST
    new_lease = second.register("worker", task_id="new")
    assert new_lease["generation"] > old_lease["generation"]

    snapshot = second.snapshot()
    assert snapshot["count"] == 1
    assert snapshot["tasks"][0]["task_id"] == "new"
    assert second.get("old") is None
    with pytest.raises(ExternalTaskNotFound):
        second.get_command("old", "old-cmd")
    # 旧租约未 ACK 指令不继承给新租约，避免跨租约误投
    assert second.pull_commands("new") == []
    second.close()

    third = _registry(db, clock)
    assert third.snapshot()["count"] == 1
    assert third.pull_commands("new") == []
    with pytest.raises(ExternalTaskNotFound):
        third.get_command("old", "old-cmd")
    third.close()


def test_unregister_and_sweep_are_persisted(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    first.register("a", task_id="a")
    first.register("b", task_id="b")
    assert first.unregister("a") is True
    first.close()

    clock.advance(10.0)
    second = _registry(db, clock)
    assert second.get("a") is None
    assert second.get("b")["status"] == LOST
    second.close()

    third = _registry(db, clock)
    snapshot = third.snapshot()
    assert snapshot["count"] == 1
    assert snapshot["tasks"][0]["task_id"] == "b"
    assert snapshot["tasks"][0]["status"] == LOST
    third.close()


def test_sweep_status_is_persisted(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    first.register("worker", task_id="t1")
    clock.advance(10.0)
    assert first.sweep() == ["worker"]
    first.close()

    # 同样时钟重开：若 sweep 未持久化，恢复时会把 running 判成 lost_on_recovery=1
    second = _registry(db, clock)
    assert second.get("t1")["status"] == LOST
    assert second.recovery_report()["lost_on_recovery"] == 0
    second.close()


def test_stopped_and_lost_status_visible_in_snapshot(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    first = _registry(db, clock)
    first.register("a", task_id="a")
    first.register("b", task_id="b")
    first.close()

    conn = sqlite3.connect(str(db))
    try:
        conn.execute("UPDATE external_tasks SET status = 'stopped' WHERE task_id='a'")
        conn.commit()
    finally:
        conn.close()

    clock.advance(10.0)
    second = _registry(db, clock)
    snapshot = second.snapshot()
    by_id = {task["task_id"]: task for task in snapshot["tasks"]}
    assert by_id["a"]["status"] == STOPPED
    assert by_id["a"]["alive"] is False
    assert by_id["b"]["status"] == LOST
    assert by_id["b"]["alive"] is False
    assert snapshot["alive"] == 0
    assert snapshot["persistence"]["enabled"] is True
    assert snapshot["persistence"]["restored_tasks"] == 2

    report = second.recovery_report()
    assert report["stopped"] == 1
    assert report["lost"] == 1
    second.close()

    third = _registry(db, clock)
    assert third.get("a")["status"] == STOPPED
    third.close()


# ------------------------------------------------------------------ 失败路径/锁
def test_failed_persistence_rolls_back_in_memory_and_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock(1000.0)
    registry = _registry(db, clock)
    registry.register("worker", task_id="t1")
    registry.enqueue_command("t1", "pause", command_id="cmd-1")
    registry.pull_commands("t1")

    with pytest.raises(ExternalStoreError, match="序列化"):
        registry.heartbeat("t1", runs=5, last_result={1, 2, 3})
    # 内存视图保持不变
    assert registry.get("t1")["runs"] == 0

    store = registry._store
    assert store is not None
    original_generation = registry.recovery_report()["generation_seq"]

    def broken_replace(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("replace failed")

    monkeypatch.setattr(store, "replace_task", broken_replace)
    with pytest.raises(RuntimeError, match="replace failed"):
        registry.register("other", task_id="t2")
    assert registry.get("t2") is None
    assert registry.recovery_report()["generation_seq"] == original_generation
    registry.close()

    reopened = _registry(db, clock)
    assert reopened.get("t1")["runs"] == 0
    assert reopened.get("t2") is None
    assert reopened.recovery_report()["generation_seq"] == original_generation
    reopened.close()


def test_corrupted_store_fails_loud_and_releases_lock(tmp_path: Path) -> None:
    bad = tmp_path / "bad_external.db"
    bad.write_bytes(b"not a sqlite database" * 100)
    with pytest.raises(sqlite3.DatabaseError):
        ExternalTaskRegistry(store_path=bad)
    # 构造失败后 StorageGuard 锁必须已释放，可立即重新获取
    guard = acquire_storage_guard(bad)
    guard.close()


def test_external_store_storage_guard_blocks_process_and_releases(
    tmp_path: Path,
) -> None:
    db = tmp_path / "external_tasks.db"
    clock = FakeClock()
    registry = _registry(db, clock)
    try:
        blocked = _run_python(_OPEN_AND_CLOSE_CODE, str(db))
        assert blocked.returncode != 0
        assert "单写者锁" in blocked.stderr or "StorageGuardError" in blocked.stderr
        assert registry.closed is False
    finally:
        registry.close()
    assert registry.closed is True

    reopened = _registry(db, clock)
    reopened.close()
    allowed = _run_python(_OPEN_AND_CLOSE_CODE, str(db))
    assert allowed.returncode == 0, allowed.stderr


def test_store_close_is_idempotent_and_reopen_preserves_data(tmp_path: Path) -> None:
    db = tmp_path / "external_tasks.db"
    store = ExternalTaskStore(db)
    try:
        assert store.durability == "sqlite-wal-synchronous=FULL"
    finally:
        store.close()
        store.close()
    assert store.closed is True
    with pytest.raises(ExternalStoreClosed):
        store.load_state()

    clock = FakeClock()
    registry = _registry(db, clock)
    registry.register("worker", task_id="t1")
    registry.close()
    registry.close()
    registry = _registry(db, clock)
    try:
        assert registry.get("t1") is not None
    finally:
        registry.close()


# ------------------------------------------------------------------ run.py 接线
def test_run_py_resolves_external_store_next_to_job_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import task_engine.run as run_mod

    monkeypatch.delenv("TASK_ENGINE_EXTERNAL_DB", raising=False)
    state = run_mod._EngineState(job_db=str(tmp_path / "jobs.db"))
    assert (
        run_mod._resolve_external_store_path(state)
        == (tmp_path / "external_tasks.db").resolve()
    )

    override = tmp_path / "override" / "ext.db"
    monkeypatch.setenv("TASK_ENGINE_EXTERNAL_DB", str(override))
    assert run_mod._resolve_external_store_path(state) == override.resolve()

    monkeypatch.setenv("TASK_ENGINE_EXTERNAL_DB", "off")
    assert run_mod._resolve_external_store_path(state) is None

    monkeypatch.delenv("TASK_ENGINE_EXTERNAL_DB")
    off_state = run_mod._EngineState(job_db="off")
    assert run_mod._resolve_external_store_path(off_state) is None


def test_start_http_enables_persistent_external_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import task_engine.run as run_mod

    monkeypatch.delenv("TASK_ENGINE_EXTERNAL_DB", raising=False)
    state = run_mod._EngineState(
        http_host="127.0.0.1",
        http_port=_free_port(),
        api_port=0,
        job_db=str(tmp_path / "jobs.db"),
    )
    state.external_cfg = {
        "heartbeat_interval": 5.0,
        "lost_factor": 3.0,
        "command_ttl_seconds": 300.0,
    }
    try:
        assert run_mod._start_http(state) == 0
        registry = state.external_registry
        assert registry is not None
        assert registry.persistent is True
        assert registry.store_path == str((tmp_path / "external_tasks.db").resolve())
        registry.register("worker", task_id="t1")
    finally:
        if state.health is not None:
            state.health.stop()
        if state.external_registry is not None:
            state.external_registry.close()

    reopened = ExternalTaskRegistry(
        heartbeat_interval=5.0,
        store_path=tmp_path / "external_tasks.db",
    )
    try:
        assert reopened.get("t1") is not None
    finally:
        reopened.close()


def test_shutdown_closes_external_registry_and_releases_lock(
    tmp_path: Path,
) -> None:
    import task_engine.run as run_mod

    db = tmp_path / "external_tasks.db"
    registry = ExternalTaskRegistry(heartbeat_interval=5.0, store_path=db)
    registry.register("worker", task_id="t1")
    state = run_mod._EngineState()
    state.external_registry = registry
    state.health = HealthServer([])
    try:
        assert run_mod._shutdown(state) == 0
        assert registry.closed is True
    finally:
        if not registry.closed:
            registry.close()

    reopened = ExternalTaskRegistry(heartbeat_interval=5.0, store_path=db)
    try:
        assert reopened.get("t1") is not None
    finally:
        reopened.close()
