"""TaskManager 6 状态机单元测试

覆盖范围:
  1. 注册 PENDING / mark_running / mark_paused / mark_resumed / mark_done / mark_error / mark_terminated
  2. 终态不可逆 (done/error/terminated 再 mark 应返回 False)
  3. 非法 task_id → 全部 mark_* 返回 False
  4. metrics 计数器跟随状态变迁 (旧 status -1, 新 status +1)
  5. get_task / list_tasks / cleanup_old_tasks 正确性
  6. MAX_TASK_ENTRIES 超限自动清理
  7. 长期服务委托 pause_service / resume_service / terminate_service / query_service
  8. NNG PUB 通知: _publish 发送 state_change + service_state_change
  9. 跨线程并发 register + mark_* 竞态安全 (per-task lock)

运行:
  cd /opt/stock_pro
  PYTHONPATH=. python task_engine/tests/test_task_manager.py
"""

from __future__ import annotations

import json
import sys
import threading
import time
import uuid
from pathlib import Path

_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

from task_engine import ThreadService
from task_engine.core.task_manager import (
    TaskManager,
)


# ================================================================== 辅助
# ==================================================================
class _FakeService(ThreadService):
    """最小 ThreadService 子类（无 run_once 行为，只用来测委托）。"""

    name = "fake"

    def run_once(self) -> None:
        pass

    def idle_seconds(self) -> float:
        return 60.0


def _make_mgr(*, services=None, nng_pub=None) -> TaskManager:
    return TaskManager(services=services or [], nng_pub_socket=nng_pub)


def _assert_ok(cond: bool, label: str) -> None:
    print(f"  {'✅' if cond else '❌'} {label}")
    assert cond, label


# ================================================================== 1. 完整状态机路径
# ==================================================================
def test_state_transitions() -> None:
    print("\n" + "=" * 60)
    print("  1. 状态机完整路径")
    print("=" * 60)

    mgr = _make_mgr()
    entry = mgr.register_task("demo")
    tid = entry.task_id
    e = mgr.get_task(tid)
    _assert_ok(e["status"] == "pending", "register → PENDING")
    _assert_ok(mgr._metrics["tasks_pending"] == 1, "metrics.tasks_pending = 1")

    _assert_ok(mgr.mark_running(tid) is True, "mark_running → True")
    _assert_ok(mgr.get_task(tid)["status"] == "running", "→ RUNNING")
    _assert_ok(
        mgr._metrics["tasks_pending"] == 0 and mgr._metrics["tasks_running"] == 1,
        "metrics: pending-1 running+1",
    )

    _assert_ok(mgr.mark_paused(tid) is True, "mark_paused → True")
    _assert_ok(mgr.get_task(tid)["status"] == "paused", "→ PAUSED")

    _assert_ok(mgr.mark_resumed(tid) is True, "mark_resumed → True")
    _assert_ok(mgr.get_task(tid)["status"] == "running", "resume → RUNNING")

    _assert_ok(mgr.mark_done(tid, result={"value": 42}) is True, "mark_done → True")
    _assert_ok(mgr.get_task(tid)["status"] == "done", "→ DONE")
    _assert_ok(mgr.get_task(tid)["has_result"] is True, "result 已落库")
    _assert_ok(mgr.get_task(tid)["finished_at"] is not None, "finished_at 已设")


# ================================================================== 2. 终态不可逆
# ==================================================================
def test_terminal_irreversible() -> None:
    print("\n" + "=" * 60)
    print("  2. 终态不可逆")
    print("=" * 60)

    mgr = _make_mgr()
    tid = mgr.register_task("x").task_id
    mgr.mark_running(tid)
    mgr.mark_done(tid, result={})  # 进入 DONE

    # 终态后任何 mark_* 都应 False
    _assert_ok(mgr.mark_running(tid) is False, "done→running 非法 → False")
    _assert_ok(mgr.mark_paused(tid) is False, "done→paused 非法 → False")
    _assert_ok(mgr.mark_resumed(tid) is False, "done→running 非法 → False")
    _assert_ok(mgr.mark_error(tid) is False, "done→error 非法 → False")
    _assert_ok(mgr.mark_terminated(tid) is False, "done→terminated 非法 → False")

    # ERROR / TERMINATED 同理
    tid2 = mgr.register_task("y").task_id
    mgr.mark_running(tid2)
    mgr.mark_error(tid2, error="boom")
    _assert_ok(mgr.mark_done(tid2) is False, "error→done 非法")
    _assert_ok(mgr.mark_terminated(tid2) is False, "error→terminated 非法")


# ================================================================== 3. 非法 task_id
# ==================================================================
def test_unknown_task_id() -> None:
    print("\n" + "=" * 60)
    print("  3. 非法 task_id 全部 mark_* 返回 False")
    print("=" * 60)

    mgr = _make_mgr()
    bad = str(uuid.uuid4())
    _assert_ok(mgr.mark_running(bad) is False, "unknown → mark_running False")
    _assert_ok(mgr.mark_paused(bad) is False, "unknown → mark_paused False")
    _assert_ok(mgr.mark_done(bad) is False, "unknown → mark_done False")
    _assert_ok(mgr.mark_error(bad) is False, "unknown → mark_error False")
    _assert_ok(mgr.get_task(bad) is None, "unknown → get_task None")
    _assert_ok(mgr.list_tasks() == [], "unknown → list_tasks 空")


# ================================================================== 4. metrics 一致性 (状态变迁后 counters 加和 = tasks_total)
# ==================================================================
def test_metrics_consistency() -> None:
    print("\n" + "=" * 60)
    print("  4. metrics 一致性 (各状态计数加和 = tasks_total)")
    print("=" * 60)

    mgr = _make_mgr()

    # 注册 5 个 → PENDING
    for _ in range(5):
        mgr.register_task("demo")

    # 迁移: 2→running, 1→error, 2→terminated
    tids = list(mgr._tasks.keys())
    mgr.mark_running(tids[0])
    mgr.mark_running(tids[1])
    mgr.mark_error(tids[2], error="x")
    mgr.mark_terminated(tids[3])
    mgr.mark_terminated(tids[4])

    m = mgr.metrics_snapshot()
    sum_states = (
        m["tasks_pending"]
        + m["tasks_running"]
        + m["tasks_paused"]
        + m["tasks_done"]
        + m["tasks_error"]
        + m["tasks_terminated"]
    )
    _assert_ok(
        sum_states == m["tasks_total"],
        f"sum_states({sum_states}) == tasks_total({m['tasks_total']})",
    )
    _assert_ok(
        m["tasks_running"] == 2
        and m["tasks_error"] == 1
        and m["tasks_terminated"] == 2,
        "状态分桶正确",
    )


# ================================================================== 5. get_task / list_tasks / cleanup_old_tasks
# ==================================================================
def test_query_and_cleanup() -> None:
    print("\n" + "=" * 60)
    print("  5. 查询 + 清理")
    print("=" * 60)

    mgr = _make_mgr()
    t1 = mgr.register_task("svc-a").task_id
    t2 = mgr.register_task("svc-b").task_id
    mgr.mark_running(t2)

    # list_tasks 默认不含终态
    _assert_ok(len(mgr.list_tasks()) == 2, "list_tasks 含 2 非终态")

    # 把 t1 变 DONE
    mgr.mark_done(t1, result={})
    _assert_ok(len(mgr.list_tasks()) == 1, "list_tasks 不含 done")
    _assert_ok(
        len(mgr.list_tasks(include_terminal=True)) == 2,
        "list_tasks(include_terminal) = 2",
    )

    # cleanup_old_tasks: 把 finished_at 改到 2h 前 → 应被清理
    with mgr._lock:
        mgr._tasks[t1].finished_at = time.time() - 7200

    removed = mgr.cleanup_old_tasks(max_age=3600)
    _assert_ok(removed == 1, f"cleanup 移除 {removed} 个")
    _assert_ok(mgr.get_task(t1) is None, "清理后 get_task None")


# ================================================================== 6. MAX_TASK_ENTRIES 超限自动清理
# ==================================================================
def test_max_entries_autocleanup() -> None:
    print("\n" + "=" * 60)
    print("  6. MAX_TASK_ENTRIES 超限自动清理")
    print("=" * 60)

    mgr = _make_mgr()
    # 临时把 MAX 调到 20 方便测
    import task_engine.core.task_manager as tm_mod

    old_max = tm_mod.MAX_TASK_ENTRIES
    tm_mod.MAX_TASK_ENTRIES = 20

    try:
        # 先塞 10 个 DONE 且 finished_at 已过 60s
        old_ids: list[str] = []
        for _ in range(10):
            tid = mgr.register_task("old").task_id
            mgr.mark_done(tid, result={})
            with mgr._lock:
                mgr._tasks[tid].finished_at = time.time() - 120
            old_ids.append(tid)

        # 再塞 12 个 pending → 触发超限清理
        for _ in range(12):
            mgr.register_task("new")

        _assert_ok(
            len(mgr._tasks) <= tm_mod.MAX_TASK_ENTRIES,
            f"entry_count={len(mgr._tasks)} ≤ MAX={tm_mod.MAX_TASK_ENTRIES}",
        )
        # old 应该被清掉, new 应该保留
        all_gone = all(mgr.get_task(t) is None for t in old_ids)
        _assert_ok(all_gone, "旧 DONE 任务已被自动清理")

    finally:
        tm_mod.MAX_TASK_ENTRIES = old_max


# ================================================================== 7. 长期服务委托 (pause/resume/terminate/query/list)
# ==================================================================
def test_service_delegation() -> None:
    print("\n" + "=" * 60)
    print("  7. 长期服务委托")
    print("=" * 60)

    svc_a = _FakeService(name="svc_a")
    svc_b = _FakeService(name="svc_b")
    mgr = _make_mgr(services=[svc_a, svc_b])

    # list_services
    lst = mgr.list_services()
    _assert_ok(
        len(lst) == 2 and lst[0]["name"] in ("svc_a", "svc_b"), "list_services 2 个"
    )

    # query_service
    q = mgr.query_service("svc_a")
    _assert_ok(
        q is not None and q["name"] == "svc_a" and "runs" in q,
        "query_service 含 snapshot",
    )

    # pause
    _assert_ok(mgr.pause_service("svc_a") is True, "pause_service ok")
    _assert_ok(svc_a.snapshot()["paused"] is True, "真的 paused 了")

    # resume
    _assert_ok(mgr.resume_service("svc_a") is True, "resume_service ok")
    _assert_ok(svc_a.snapshot()["paused"] is False, "恢复")

    # terminate
    _assert_ok(mgr.terminate_service("svc_a") is True, "terminate_service ok")
    _assert_ok(svc_a.alive is False, "真的 stop 了")

    # 不存在的服务
    _assert_ok(mgr.pause_service("no_one") is False, "pause 不存在 → False")
    _assert_ok(mgr.query_service("no_one") is None, "query 不存在 → None")


# ================================================================== 8. NNG PUB 通知发送
# ==================================================================
def test_pub_notifications() -> None:
    print("\n" + "=" * 60)
    print("  8. NNG PUB 通知 (state_change + service_state_change)")
    print("=" * 60)

    sent: list[bytes] = []

    class _FakePub:
        def send(self, data: bytes) -> None:
            sent.append(data)  # 不抛异常 = send ok

    mgr = _make_mgr(nng_pub=_FakePub())

    # state_change 通知
    tid = mgr.register_task("demo").task_id  # register 内部已 fire _notify_state_change
    mgr.mark_running(tid)
    mgr.mark_done(tid, result={})

    # service_state_change 通知
    svc = _FakeService(name="svc")
    mgr._services.append(svc)
    mgr.pause_service("svc")
    mgr.resume_service("svc")

    _assert_ok(
        len(sent) >= 5,
        f"至少 5 条 PUB (3 task 状态 + 2 service 状态), 实际 {len(sent)}",
    )

    # 验证 payload 字段结构
    for raw in sent:
        p = json.loads(raw.decode())
        assert "event" in p and "ts" in p, f"payload 缺 event/ts: {p}"
        if p["event"] == "state_change":
            assert "task_id" in p and "status" in p
        elif p["event"] == "service_state_change":
            assert "service" in p and "action" in p

    # 无 pub socket → metrics.state_notify_fail++
    mgr2 = _make_mgr(nng_pub=None)
    before = mgr2.metrics_snapshot()["state_notify_fail"]
    mgr2.register_task("x")
    after = mgr2.metrics_snapshot()["state_notify_fail"]
    _assert_ok(after > before, f"无 pub socket → state_notify_fail {before} → {after}")


# ================================================================== 9. 跨线程并发安全性
# ==================================================================
def test_concurrent_safety() -> None:
    print("\n" + "=" * 60)
    print("  9. 跨线程并发 (10 线程 register + mark_running)")
    print("=" * 60)

    mgr = _make_mgr()
    errors: list[str] = []
    done = threading.Event()

    def worker(idx: int) -> None:
        try:
            tid = mgr.register_task(f"w{idx}").task_id
            mgr.mark_running(tid)
            mgr.mark_done(tid, result={"worker": idx})
        except Exception as e:
            errors.append(f"w{idx}: {e}")
        finally:
            done.set()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
    t0 = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    elapsed = (time.time() - t0) * 1000

    _assert_ok(not errors, f"无线程安全异常 (errors={errors})")
    _assert_ok(len(mgr._tasks) == 10, "10 个 task 都注册了")
    # 所有任务都已 DONE (终态)
    all_done = all(e.status.is_terminal() for e in mgr._tasks.values())
    _assert_ok(all_done, "全部 mark_done 成功 → 终态")
    m = mgr.metrics_snapshot()
    _assert_ok(
        m["tasks_total"] == 10 and m["tasks_done"] == 10 and m["entry_count"] == 10,
        f"metrics: total={m['tasks_total']}, done={m['tasks_done']}, entry_count={m['entry_count']}",
    )
    print(f"  📈 10 线程 register+running+done 耗时 {elapsed:.0f}ms")


# ================================================================== main
# ==================================================================
if __name__ == "__main__":
    test_state_transitions()
    test_terminal_irreversible()
    test_unknown_task_id()
    test_metrics_consistency()
    test_query_and_cleanup()
    test_max_entries_autocleanup()
    test_service_delegation()
    test_pub_notifications()
    test_concurrent_safety()

    print("\n" + "=" * 60)
    print("  ✅ TaskManager 9 组状态机测试全 PASS")
    print("=" * 60)
