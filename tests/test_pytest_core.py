"""pytest 单元测试（最简 fixture 化版本）

和脚本化 test_task_manager.py / test_consumers_and_tasks.py **互补**：
  - 这里用 pytest fixture + 参数化，聚焦"核心契约是否成立"
  - 那里是独立可跑的完整演示（零 pytest 依赖）

运行:
  cd /opt/stock_pro && PYTHONPATH=. python -m pytest task_engine/tests/test_pytest_core.py -v
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

import pytest
from task_engine import ThreadService
from task_engine.core.job_queue import (
    JobQueueClosed,
    JobQueueStore,
    JobRunner,
    QueueFull,
)


# ================================================================== 1. TaskManager 状态机
# ==================================================================
class TestTaskManagerStateMachine:
    """6 状态迁移 + 终态不可逆 + metrics 一致性."""

    def test_full_path(self, empty_mgr):
        """完整路径 PENDING → RUNNING → PAUSED → RUNNING → DONE."""
        tid = empty_mgr.register_task("demo").task_id
        assert empty_mgr.get_task(tid)["status"] == "pending"

        assert empty_mgr.mark_running(tid) is True
        assert empty_mgr.get_task(tid)["status"] == "running"

        assert empty_mgr.mark_paused(tid) is True
        assert empty_mgr.get_task(tid)["status"] == "paused"

        assert empty_mgr.mark_resumed(tid) is True
        assert empty_mgr.get_task(tid)["status"] == "running"

        assert empty_mgr.mark_done(tid, result={"ok": True}) is True
        assert empty_mgr.get_task(tid)["status"] == "done"
        assert empty_mgr.get_task(tid)["has_result"] is True
        assert empty_mgr.get_task(tid)["finished_at"] is not None

    # 表驱动: 终态后哪些 mark_* 必须返回 False
    @pytest.mark.parametrize(
        "terminal,illegal",
        [
            # done→done 幂等 True 是有意设计 (no-op), 不放进 illegal 列表
            ("done", ["running", "paused", "error", "terminated"]),
            ("error", ["running", "paused", "done", "terminated"]),
            ("terminated", ["running", "paused", "done", "error"]),
        ],
    )
    def test_terminal_irreversible(self, empty_mgr, terminal, illegal):
        tid = empty_mgr.register_task("x").task_id
        empty_mgr.mark_running(tid)
        if terminal == "done":
            empty_mgr.mark_done(tid, result={})
        elif terminal == "error":
            empty_mgr.mark_error(tid, error="boom")
        else:
            empty_mgr.mark_terminated(tid)

        for illegal_state in illegal:
            fn = f"mark_{illegal_state}"
            assert getattr(empty_mgr, fn)(tid) is False, (
                f"{terminal}→{illegal_state} 必须 False"
            )

    def test_idempotent_same_state(self, empty_mgr):
        """同状态重复 mark 应该幂等返回 True（no-op）。"""
        tid = empty_mgr.register_task("x").task_id
        empty_mgr.mark_running(tid)
        # running→running 幂等
        assert empty_mgr.mark_running(tid) is True
        empty_mgr.mark_done(tid, result={})
        # done→done 幂等
        assert empty_mgr.mark_done(tid, result={}) is True

    def test_unknown_task(self, empty_mgr):
        bad = "00000000-0000-0000-0000-000000000000"
        assert empty_mgr.mark_running(bad) is False
        assert empty_mgr.mark_done(bad) is False
        assert empty_mgr.get_task(bad) is None
        assert empty_mgr.list_tasks() == []

    def test_metrics_consistency(self, empty_mgr):
        """所有状态计数加和 = tasks_total."""
        tids = [empty_mgr.register_task("svc").task_id for _ in range(5)]
        empty_mgr.mark_running(tids[0])
        empty_mgr.mark_running(tids[1])
        empty_mgr.mark_error(tids[2], error="boom")
        empty_mgr.mark_terminated(tids[3])
        empty_mgr.mark_terminated(tids[4])

        m = empty_mgr.metrics_snapshot()
        total = (
            m["tasks_pending"]
            + m["tasks_running"]
            + m["tasks_paused"]
            + m["tasks_done"]
            + m["tasks_error"]
            + m["tasks_terminated"]
        )
        assert total == m["tasks_total"]
        assert m["tasks_running"] == 2
        assert m["tasks_error"] == 1
        assert m["tasks_terminated"] == 2


# ================================================================== 2. 长期服务委托
# ==================================================================
class TestServiceDelegation:
    """pause_service / resume_service / terminate_service / query_service."""

    def test_pause_resume(self, mgr_with_services, fake_services):
        assert mgr_with_services.pause_service("alpha") is True
        assert fake_services[0].snapshot()["paused"] is True

        assert mgr_with_services.resume_service("alpha") is True
        assert fake_services[0].snapshot()["paused"] is False

    def test_terminate(self, mgr_with_services, fake_services):
        assert mgr_with_services.terminate_service("beta") is True
        assert fake_services[1].alive is False

    def test_not_found(self, mgr_with_services):
        assert mgr_with_services.pause_service("no_one") is False
        assert mgr_with_services.query_service("no_one") is None

    def test_pub_on_state_change(self, mgr_with_services, mock_nng_pub):
        """长期服务 pause → PUB service_state_change 广播."""
        mgr_with_services.pause_service("alpha")
        # mock_nng_pub.send 被调了至少 1 次（register_task 也会 fire）
        calls = [c.args[0] for c in mock_nng_pub.send.call_args_list]
        found = any(b"service_state_change" in c or b"state_change" in c for c in calls)
        assert found, f"PUB 广播缺失, 已发送 {len(calls)} 条"


# ================================================================== 3. Consumer mock (无真实网络)
# ==================================================================
class TestConsumersMock:
    """NngConsumerTask + RedisConsumerTask 核心逻辑 mock."""

    def test_nng_dispatch_flow(self):
        """NngConsumerTask: sock.recv → JSON → dispatch CounterTask → last_result 写."""
        import task_engine.tasks.nng_consumer as nng_mod
        from task_engine.tasks.nng_consumer import NngConsumerTask

        fake_sock = MagicMock()
        fake_sock.recv.return_value = json.dumps(
            {
                "class_path": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "nng-pytest"},
                "request_id": "req-pytest-001",
            }
        ).encode()

        with patch.object(nng_mod.nng, "Pull0", return_value=fake_sock):
            nc = NngConsumerTask(bind_url="tcp://*:16701")
            nc.run_once()

        assert nc.last_result["last_request_id"] == "req-pytest-001"
        assert nc.last_result["last_status"] == "done"
        assert nc.idle_seconds() == 0.0

    def test_redis_xreadgroup_flow(self):
        """RedisConsumerTask: XREADGROUP → batch → XADD result + XACK."""
        from task_engine.tasks.redis_consumer import RedisConsumerTask

        fake_redis = MagicMock()
        fake_redis.xreadgroup.return_value = [
            (
                "task_engine:run_requests",
                [
                    (
                        "msg-001",
                        {
                            "json": json.dumps(
                                {
                                    "class_path": "task_engine.tasks.counter_task.CounterTask",
                                    "kwargs": {"counter_name": "redis-pytest"},
                                    "request_id": "req-redis-pytest",
                                }
                            )
                        },
                    )
                ],
            )
        ]

        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            rc = RedisConsumerTask(redis_url="redis://localhost:6379/0")
            rc.run_once()

        fake_redis.xreadgroup.assert_called_once()
        fake_redis.xadd.assert_called()
        fake_redis.xack.assert_called()

    def test_redis_xreadgroup_empty_batch(self):
        """XREADGROUP 返回 [[[]]] 空 batch — 不应 crash (真实 bug 修复验证)."""
        from task_engine.tasks.redis_consumer import RedisConsumerTask

        fake_redis = MagicMock()
        fake_redis.xreadgroup.return_value = [
            ("task_engine:run_requests", [])
        ]  # 空 batch

        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            rc = RedisConsumerTask(redis_url="redis://localhost:6379/0")
            # 不应 IndexError
            rc.run_once()

    def test_redis_bad_payload_ack(self):
        """坏 payload → XACK 掉不 crash."""
        from task_engine.tasks.redis_consumer import RedisConsumerTask

        fake_redis = MagicMock()
        fake_redis.xreadgroup.return_value = [
            ("task_engine:run_requests", [("msg-bad", {"json": "not-json"})])
        ]

        with patch(
            "task_engine.tasks.redis_consumer.redis.Redis.from_url",
            return_value=fake_redis,
        ):
            rc = RedisConsumerTask(redis_url="redis://localhost:6379/0")
            rc.run_once()

        fake_redis.xack.assert_called_once()  # 坏消息被 ack
        fake_redis.xadd.assert_not_called()  # 没写 result


# ================================================================== 4. HealthServer / APIServer 观测端点 (临时端口)
# ==================================================================
class TestObservability:
    """/ready 4 项 + /metrics 4 组指标 + APIServer 11 端点."""

    def test_health_ready(self, health_server):
        import urllib.request

        url = f"http://127.0.0.1:{health_server._actual_port}/ready"
        try:
            resp = urllib.request.urlopen(url, timeout=3)
            body = json.loads(resp.read().decode())
            assert resp.status == 200
            assert body["ready"] is True
        except urllib.error.HTTPError as e:
            # fixture 没传 nng_ctrl/redis_client → /ready 返回 503 是合法行为
            # （demo.py V4 也把 503 视为可接受的退化状态）
            assert e.code == 503
            body = json.loads(e.read().decode())
            assert "ready" in body
            assert body["ready"] is False  # 服务还活着但未完全就绪

    def test_health_metrics_format(self, health_server):
        import urllib.request

        url = f"http://127.0.0.1:{health_server._actual_port}/metrics"
        resp = urllib.request.urlopen(url, timeout=3)
        body = resp.read().decode()
        # Prometheus exposition: 每个指标都有 # HELP + # TYPE
        assert "# HELP" in body
        assert "# TYPE" in body
        # 4 组核心指标
        assert "task_run_total" in body
        assert "task_paused_gauge" in body
        assert "task_errors_total" in body
        assert "nng_control_connected" in body
        # 与 /ready 同判据，供 Prometheus 直接告警
        assert "task_ready" in body


# ================================================================== 5. Transport RunRequest/RunResult schema
# ==================================================================
class TestTransportSchema:
    @pytest.mark.parametrize(
        "class_path",
        [
            "task_engine.tasks.counter_task.CounterTask",
            "nonexistent.pkg.Class",  # 不存在 → ClassNotFound
        ],
    )
    def test_dispatch(self, class_path):
        from task_engine.network.transport import RunRequest, RunResult, dispatch

        req = RunRequest(class_path=class_path, request_id="r-pytest")
        result = dispatch(req)
        assert isinstance(result, RunResult)
        assert result.request_id == "r-pytest"
        if "nonexistent" in class_path:
            assert result.status == "error"
            assert result.error_type == "ClassNotFound"
        else:
            assert result.status == "done"

    def test_run_request_from_dict(self):
        from task_engine.network.transport import RunRequest

        d = {"class_path": "x.y.Z", "kwargs": {"a": 1}, "request_id": "abc"}
        req = RunRequest.from_dict(d)
        assert req.class_path == "x.y.Z"
        assert req.kwargs == {"a": 1}
        assert req.request_id == "abc"


# ================================================================== 6. 优先级 / 死信恢复
# ==================================================================
class TestJobQueuePriorityAndRecovery:
    def test_priority_order_and_dead_letter_requeue(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            low = store.enqueue(class_path="x.Low", priority=1, max_attempts=1)
            high = store.enqueue(class_path="x.High", priority=10, max_attempts=1)

            first = store.claim("worker-a", 60)
            assert first is not None and first["id"] == high
            assert first["priority"] == 10
            assert store.succeed(high, first["lease_token"], {"ok": True}) is True

            second = store.claim("worker-a", 60)
            assert second is not None and second["id"] == low
            assert (
                store.fail(low, second["lease_token"], "RuntimeError", "boom") == "dead"
            )
            dead = store.get(low)
            assert dead["status"] == "error"  # dead 在 API 视图中映射为 error
            assert dead["error"]["type"] == "RuntimeError"
            assert dead["error"]["dead"] is True

            assert store.list(status="dead")[0]["task_id"] == low
            assert store.requeue(low) is True
            assert store.get(low)["status"] == "pending"
            assert store.reprioritize(low, 99) is True

            third = store.claim("worker-b", 60)
            assert third is not None and third["id"] == low
            assert third["priority"] == 99
        finally:
            store.close()

    def test_reprioritize_rejects_running_job(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            job_id = store.enqueue(class_path="x.Job")
            claimed = store.claim("worker-a", 60)
            assert claimed is not None
            assert store.reprioritize(job_id, 5) is False
        finally:
            store.close()

    def test_task_levels_are_ordered_and_mapped(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            ids = {
                level: store.enqueue(class_path=f"x.{level}", level=level)
                for level in ("low", "normal", "high", "emg")
            }
            assert len(ids) == 4
            claimed = []
            while True:
                job = store.claim("worker-a", 60)
                if job is None:
                    break
                claimed.append(job)
                store.succeed(job["id"], job["lease_token"], {"ok": True})

            assert [job["level"] for job in claimed] == [
                "emg",
                "high",
                "normal",
                "low",
            ]
            assert [job["priority"] for job in claimed] == [30, 20, 0, 10]

            pending = store.enqueue(class_path="x.pending", level="low")
            assert store.reprioritize(pending, level="high") is True
            updated = store.get(pending)
            assert updated["level"] == "high"
            assert updated["priority"] == 20
        finally:
            store.close()

    def test_oversized_result_truncates_as_valid_json(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            store.enqueue(class_path="x.Job", max_attempts=1)
            claimed = store.claim("worker-a", 60)
            assert claimed is not None
            huge = {"blob": "x" * 50_000}
            assert store.succeed(claimed["id"], claimed["lease_token"], huge) is True

            result = store.get(claimed["id"])["result"]
            # 超长结果必须是可解析的截断信封，而不是被误判成损坏数据
            assert result["_truncated"] is True
            assert result["_original_chars"] > 20_000
            assert result["_preview"].startswith('{"blob": "x')
        finally:
            store.close()


class TestJobQueueSubmit:
    """submit(fn) 只是 class_path 的薄封装：落盘格式与跨进程语义不变。"""

    def test_submit_persists_module_qualname_and_kwargs(self, tmp_path):
        from task_engine.tasks.hello_world import HelloWorldTask

        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            job_id = store.submit(HelloWorldTask, say_hello="yo", label="hello")
            claimed = store.claim("worker-a", 60)
            assert claimed is not None and claimed["id"] == job_id
            assert (
                claimed["class_path"] == "task_engine.tasks.hello_world.HelloWorldTask"
            )
            assert claimed["kwargs"] == {"say_hello": "yo"}
            assert claimed["label"] == "hello"
        finally:
            store.close()

    def test_submit_rejects_non_task_and_local_class(self, tmp_path):
        from task_engine.tasks.hello_world import HelloWorldTask

        class LocalTask(HelloWorldTask):
            pass

        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            with pytest.raises(TypeError):
                store.submit(lambda: None)
            with pytest.raises(TypeError):
                store.submit(object)
            # 函数内定义的类无法被 Worker 重新导入，必须入队前就拒绝
            with pytest.raises(ValueError):
                store.submit(LocalTask)
            # 拒绝后队列里不应残留任务
            assert store.pending_count() == 0
        finally:
            store.close()


# ================================================================== 7. 终态清理 / 租约回收
# ==================================================================
class TestJobQueueTerminalPruneAndRecovery:
    def test_terminal_prune_is_bounded_and_drops_oldest(self, tmp_path, monkeypatch):
        from task_engine.core import job_queue as job_queue_module

        monkeypatch.setattr(job_queue_module, "_MAX_TERMINAL_JOBS", 3)
        monkeypatch.setattr(job_queue_module, "_PRUNE_EVERY", 1)
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            ids = []
            for i in range(6):
                job_id = store.enqueue(class_path=f"x.Job{i}")
                claimed = store.claim("worker-a", 60)
                assert claimed is not None and claimed["id"] == job_id
                assert store.succeed(job_id, claimed["lease_token"], {"i": i})
                ids.append(job_id)

            done = store.list(status="succeeded", limit=100)
            # 上限 3 + 最近一次入队后新完成的那条（prune 是摊销的）
            assert len(done) <= 4
            kept = {row["task_id"] for row in done}
            assert ids[0] not in kept  # 最旧的先被删
            assert ids[-1] in kept
        finally:
            store.close()

    def test_failure_backoff_blocks_reclaim_then_dead_letters(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            job_id = store.enqueue(class_path="x.Job", max_attempts=2)
            claimed = store.claim("worker-a", 60)
            assert claimed is not None and claimed["id"] == job_id
            assert (
                store.fail(job_id, claimed["lease_token"], "ValueError", "boom")
                == "pending"
            )
            # 退避窗口内领不到（2**0 * 5s）
            assert store.claim("worker-a", 60) is None

            store._conn.execute(
                "UPDATE jobs SET available_at = 0 WHERE id = ?", (job_id,)
            )
            store._conn.commit()
            claimed = store.claim("worker-a", 60)
            assert claimed is not None and claimed["id"] == job_id
            assert (
                store.fail(job_id, claimed["lease_token"], "ValueError", "boom")
                == "dead"
            )
            assert store.get(job_id)["status"] == "error"

            assert store.requeue(job_id) is True  # 人工重放死信
            assert store.get(job_id)["status"] == "pending"
            assert store.get(job_id)["attempts"] == 0
        finally:
            store.close()

    def test_recover_expired_requeues_stale_lease(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            job_id = store.enqueue(class_path="x.Job", max_attempts=2)
            claimed = store.claim("worker-a", 0.01)
            assert claimed is not None and claimed["id"] == job_id
            time.sleep(0.05)
            assert store.recover_expired() == [job_id]
            row = store.get(job_id)
            assert row["status"] == "pending"
            error_type = store._conn.execute(
                "SELECT error_type FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()[0]
            assert error_type == "LeaseExpired"
        finally:
            store.close()

    def test_recover_on_start_can_be_disabled_for_shared_db(
        self, tmp_path, monkeypatch
    ):
        """协调模式同库多实例：B 启动不能回收 A 正在跑的任务。"""
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            job_id = store.enqueue(class_path="x.Job")
            claimed = store.claim("manager-a", 60)
            assert claimed is not None and claimed["id"] == job_id

            calls: list[int] = []
            monkeypatch.setattr(
                store, "expire_all_running", lambda: calls.append(1) or 0
            )
            runner = JobRunner(store, lambda job: None, recover_on_start=False)
            runner.start()
            try:
                time.sleep(0.2)
            finally:
                runner.stop()
            assert calls == []
            assert store.get(job_id)["status"] == "in_progress"
        finally:
            store.close()

    def test_recover_on_start_defaults_to_force_expire(self, tmp_path, monkeypatch):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            calls: list[int] = []
            monkeypatch.setattr(
                store, "expire_all_running", lambda: calls.append(1) or 0
            )
            runner = JobRunner(store, lambda job: None)
            runner.start()
            try:
                time.sleep(0.1)
            finally:
                runner.stop()
            assert calls == [1]
        finally:
            store.close()

    def test_idle_runner_does_not_recover_on_every_wake(self, tmp_path, monkeypatch):
        """无在跑任务时，回收写事务按 lease/3 节流，不再每次唤醒都起事务。"""
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            calls: list[int] = []
            original = store.recover_expired

            def counted():
                calls.append(1)
                return original()

            monkeypatch.setattr(store, "recover_expired", counted)
            runner = JobRunner(
                store, lambda job: None, poll_interval=0.02, lease_seconds=300.0
            )
            runner.start()
            try:
                for _ in range(5):
                    runner.wake()
                    time.sleep(0.05)
            finally:
                runner.stop()
            assert len(calls) == 1  # 只有启动时那一次
        finally:
            store.close()


# ================================================================== 7.5 生命周期租约与持久队列停机（BATCH-19）
class _StuckService(ThreadService):
    """run_once 长期阻塞，用来制造 stop() 超时后的"僵尸线程"。"""

    name = "stuck_lease_probe"

    def __init__(self, *, release: threading.Event, **kwargs) -> None:
        super().__init__(**kwargs)
        self._release = release
        self.entered = threading.Event()

    def run_once(self) -> None:
        self.entered.set()
        self._release.wait(30.0)

    def idle_seconds(self) -> float:
        return 0.05


def _wait_until(predicate, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_same_name_instance_cannot_start_while_old_thread_alive() -> None:
    """L-P1-01：旧实例 stop 超时后被移出注册表，同名新实例也不得启动（否则双跑）。"""
    release = threading.Event()
    old = _StuckService(release=release, stop_timeout=0.5)
    try:
        assert old.start() is True
        assert old.entered.wait(5.0)
        old.stop()  # run_once 阻塞 30s → 0.5s 内退不出去，进入 abandoned
        assert old.alive is True, "旧线程应仍存活（模拟 stop 超时）"

        new = _StuckService(release=release, stop_timeout=0.5)
        assert new.start() is False, "旧线程仍存活时不得启动同名新实例"
        assert new.alive is False
    finally:
        release.set()
        assert _wait_until(lambda: not old.alive, 5.0), "旧线程未能退出"
        old.stop()  # 线程已退出：join 立即返回并释放同名租约

    new = _StuckService(release=release, stop_timeout=5.0)
    assert new.start() is True, "旧线程退出后同名租约应可重新获取"
    new.stop()
    assert new.alive is False


class TestJobRunnerStopContract:
    """L-P1-02：停机必须 drain → 超时显式升级 → 关库后写回有名字的错误。"""

    def test_stop_drains_running_job_before_returning(self, tmp_path) -> None:
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:

            def execute(job) -> dict:
                time.sleep(0.2)
                return {"ok": True}

            runner = JobRunner(
                store,
                execute,
                poll_interval=0.02,
                drain_timeout=5.0,
                recover_on_start=False,
            )
            runner.start()
            job_id = store.enqueue(class_path="x.Job")
            runner.wake()
            assert _wait_until(lambda: runner.active_jobs() == (job_id,), 5.0)

            report = runner.stop()
            assert report.drained is True
            assert report.abandoned == ()
            assert store.get(job_id)["status"] == "done"
        finally:
            store.close()

    def test_stop_escalates_then_close_fails_explicitly(self, tmp_path) -> None:
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        release = threading.Event()
        started = threading.Event()

        def execute(job) -> dict:
            started.set()
            release.wait(10.0)
            return {"ok": True}

        runner = JobRunner(
            store,
            execute,
            poll_interval=0.02,
            drain_timeout=0.15,
            recover_on_start=False,
        )
        runner.start()
        try:
            job_id = store.enqueue(class_path="x.Job")
            runner.wake()
            assert started.wait(5.0)

            report = runner.stop()
            assert report.drained is False, "drain_timeout 内排不空必须显式报告"
            assert report.abandoned == (job_id,)

            # 排空失败后关闭队列：迟到的写回必须是 JobQueueClosed，
            # 而不是 sqlite3.ProgrammingError（旧实现的表现）。
            store.close()
            assert store.closed is True
            with pytest.raises(JobQueueClosed):
                store.get(job_id)
            store.close()  # 幂等：重复关闭不报错
        finally:
            release.set()
            assert _wait_until(lambda: not runner.active_jobs(), 5.0)

    def test_drain_timeout_must_be_positive(self, tmp_path) -> None:
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            with pytest.raises(ValueError):
                JobRunner(store, lambda job: None, drain_timeout=0)
        finally:
            store.close()


# ================================================================== 8. async run_once 兼容
# ==================================================================
class _AsyncOnceService(ThreadService):
    name = "async_once_test"

    async def run_once(self):
        await asyncio.sleep(0.01)
        return {"async": True}


def test_async_run_once_via_execute_once():
    svc = _AsyncOnceService()
    assert svc.execute_once() == {"async": True}
    assert svc.last_elapsed_ms >= 10


# ================================================================== 9. 新增指标与端口归属
# ==================================================================
class TestQueueMetricsAndPortOwnership:
    def test_counts_include_zero_statuses(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"))
        try:
            store.enqueue(class_path="x.Job")
            assert store.counts() == {
                "pending": 1,
                "running": 0,
                "succeeded": 0,
                "dead": 0,
            }
        finally:
            store.close()

    def test_ready_false_when_redis_ping_fails(self):
        """Redis 断连必须让 /ready 变 0（不能靠异常静默通过）。"""
        from task_engine.network.http.health import HealthServer

        class _Redis:
            def ping(self) -> bool:
                raise ConnectionError("redis down")

        server = HealthServer([], redis_client=_Redis())
        ready, checks = server._ready_checks()
        assert checks["redis"] is False
        assert ready is False

    def test_ready_false_when_nng_control_dead(self):
        """NNG 控制面断开必须让 /ready 变 0。"""
        from task_engine.network.http.health import HealthServer

        class _Nng:
            alive = False

        server = HealthServer([], nng_ctrl=_Nng())
        ready, checks = server._ready_checks()
        assert checks["nng"] is False
        assert ready is False

    def test_corrupted_job_db_fails_loud(self, tmp_path):
        """损坏的队列库必须在打开时大声失败，不能静默降级成空队列。"""
        import sqlite3

        from task_engine.core.job_queue import JobQueueStore

        bad = tmp_path / "jobs.db"
        bad.write_bytes(b"not a sqlite database" * 100)
        with pytest.raises(sqlite3.DatabaseError):
            JobQueueStore(bad)

    def test_ready_requires_all_services_alive(self):
        """部分服务死亡必须判为未就绪（any → all 的回归守护）。"""
        from task_engine.network.http.health import HealthServer

        class _Svc:
            def __init__(self, name: str, alive: bool) -> None:
                self.name = name
                self._alive = alive

            @property
            def alive(self) -> bool:
                return self._alive

            def snapshot(self) -> dict:
                return {"runs": 0, "errors": 0, "paused": False}

        server = HealthServer(
            [_Svc("trading_executor", False), _Svc("market_feed", True)]
        )
        ready, checks = server._ready_checks()
        assert checks["services"] is False
        assert ready is False
        metrics = server._metrics()
        assert 'task_service_alive{name="trading_executor"} 0' in metrics
        assert 'task_service_alive{name="market_feed"} 1' in metrics

    def test_health_metrics_provider_is_appended(self):
        from task_engine.network.http.health import HealthServer

        server = HealthServer(
            [], metrics_provider=lambda: 'task_queue_jobs{status="pending"} 3'
        )
        assert 'task_queue_jobs{status="pending"} 3' in server._metrics()

    def test_kill_port_never_kills_unrecorded_process(self, monkeypatch):
        import task_engine.run as run_mod

        killed: list[int] = []
        monkeypatch.setattr(run_mod, "_port_owner_pids", lambda port: [4242])
        monkeypatch.setattr(run_mod.os, "kill", lambda pid, sig: killed.append(pid))
        monkeypatch.setattr(run_mod.time, "sleep", lambda seconds: None)
        # 无 PID 文件 / PID 不一致 → 观察窗口后仍占用，拒绝误杀
        assert run_mod._kill_port(8765, "HealthServer", expected_pid=None) is False
        assert run_mod._kill_port(8765, "HealthServer", expected_pid=999999) is False
        assert killed == []

    def test_kill_port_returns_true_when_free(self, monkeypatch):
        import task_engine.run as run_mod

        monkeypatch.setattr(run_mod, "_port_owner_pids", lambda port: [])
        assert run_mod._kill_port(8765, "HealthServer", expected_pid=None) is True

    def test_split_only_accepts_comma_and_whitespace(self):
        import task_engine.run as run_mod

        assert run_mod.split_only("a,b  c\td") == {"a", "b", "c", "d"}
        assert run_mod.split_only("single") == {"single"}
        assert run_mod.split_only("") == set()
        assert run_mod.split_only(None) == set()

    def test_read_pid_file_handles_missing_and_garbage(self, tmp_path, monkeypatch):
        import task_engine.run as run_mod

        monkeypatch.setattr(run_mod.tempfile, "gettempdir", lambda: str(tmp_path))
        assert run_mod._read_pid_file(9999) is None  # 文件缺失
        (tmp_path / "task_engine_9999.pid").write_text("not-a-pid", encoding="utf-8")
        assert run_mod._read_pid_file(9999) is None  # 内容非法
        (tmp_path / "task_engine_9999.pid").write_text("4321", encoding="utf-8")
        assert run_mod._read_pid_file(9999) == 4321

    def test_kill_port_kills_recorded_owner(self, monkeypatch):
        import task_engine.run as run_mod

        killed: list[tuple[int, int]] = []
        owners = {"pids": [4242]}

        def _kill(pid: int, sig: int) -> None:
            killed.append((pid, sig))
            owners["pids"] = []  # 模拟进程退出后端口释放

        monkeypatch.setattr(run_mod, "_port_owner_pids", lambda port: owners["pids"])
        monkeypatch.setattr(run_mod.os, "kill", _kill)
        monkeypatch.setattr(run_mod.time, "sleep", lambda seconds: None)
        assert run_mod._kill_port(8765, "HealthServer", expected_pid=4242) is True
        assert killed and killed[0][0] == 4242

    def test_engine_metrics_empty_without_resources(self):
        import task_engine.run as run_mod

        # job_store / worker / external_registry 都未创建时不出任何指标
        assert run_mod._engine_metrics(run_mod._EngineState()) == ""

    def test_api_server_rejects_invalid_max_pending(self):
        from task_engine.network.http.api_server import APIServer

        with pytest.raises(ValueError):
            APIServer([], port=0, max_pending_runs=0)


class TestQueueBackpressure:
    def test_enqueue_rejects_when_capacity_reached(self, tmp_path):
        store = JobQueueStore(str(tmp_path / "jobs.db"), max_queue=2)
        try:
            store.enqueue(class_path="x.A")
            store.enqueue(class_path="x.B")
            store._last_capacity_check = 0.0  # 强制本次入队做容量检查
            with pytest.raises(QueueFull) as exc:
                store.enqueue(class_path="x.C")
            assert (exc.value.pending, exc.value.limit) == (2, 2)
            # 被拒的入队不能留下残行
            assert store.pending_count() == 2
        finally:
            store.close()

    def test_invalid_max_queue_rejected(self, tmp_path):
        with pytest.raises(ValueError):
            JobQueueStore(str(tmp_path / "jobs.db"), max_queue=0)


class TestSystemdNotify:
    def test_package_exposes_version_and_commit(self):
        import task_engine
        import task_engine.run as run_mod

        assert task_engine.__version__.count(".") >= 1
        # git 可用时是 describe 结果，不可用时是 unknown——都必须是字符串
        assert isinstance(run_mod._git_describe(), str)

    def test_noop_without_notify_socket(self, monkeypatch):
        import task_engine.run as run_mod

        monkeypatch.delenv("NOTIFY_SOCKET", raising=False)
        run_mod._notify_systemd("READY=1")  # 不在 systemd 下：静默空操作
        assert run_mod._start_sd_watchdog() is None

    @pytest.mark.skipif(
        not hasattr(__import__("socket"), "AF_UNIX"), reason="AF_UNIX 仅 Unix 支持"
    )
    def test_sends_datagram_to_notify_socket(self, monkeypatch, tmp_path):
        import socket

        import task_engine.run as run_mod

        path = tmp_path / "notify.sock"
        receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        receiver.bind(str(path))
        try:
            monkeypatch.setenv("NOTIFY_SOCKET", str(path))
            run_mod._notify_systemd("READY=1")
            receiver.settimeout(2.0)
            assert receiver.recv(64) == b"READY=1"
        finally:
            receiver.close()
