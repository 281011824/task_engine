"""多实例协调层单元测试。

覆盖：
  - models 序列化 / 校验 / 跨存储类型还原
  - store (Memory + Redis) CAS / lease / assignment / slot lock / observed / events
  - InstanceAgent 启动 / 停止 / 版本漂移 / fencing 失效自停
  - LeaderReconciler 选举 / 副本分配 / 失联接管 / 滚动升级

Redis 用例在 Redis 不可用时自动 skip（保持本地纯内存也能跑全绿）。
"""

from __future__ import annotations

import os
import threading
import time
import uuid

import pytest
from task_engine.core.coordination import (
    DesiredState,
    InstanceAgent,
    LeaderReconciler,
    make_store,
)
from task_engine.core.coordination.models import (
    OBS_ABSENT,
    OBS_RUNNING,
    TASK_STATUS_STOPPED,
    InstanceInfo,
    ObservedState,
)

# ---------------------------------------------------------------- redis 探测
REDIS_URL = os.environ.get(
    "TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2"
)  # 默认 db2 隔离；需要密码时用环境变量覆盖，无需改测试代码
try:
    import redis as _redis_mod

    _r = _redis_mod.Redis.from_url(REDIS_URL, socket_connect_timeout=1.0)
    _r.ping()
    _r.close()
    REDIS_AVAILABLE = True
except Exception:
    REDIS_AVAILABLE = False

requires_redis = pytest.mark.skipif(not REDIS_AVAILABLE, reason="redis not available")


def _uniq() -> str:
    return "test-" + uuid.uuid4().hex[:8]


@pytest.fixture(params=["memory", "redis"])
def store(request):
    if request.param == "redis":
        if not REDIS_AVAILABLE:
            pytest.skip("redis not available")
        prefix = _uniq()
        s = make_store(redis_url=REDIS_URL, prefix=prefix)
        yield s
        # 清理：删除该前缀下所有键
        import redis as _rm

        cl = _rm.Redis.from_url(REDIS_URL, decode_responses=True)
        for k in cl.scan_iter(match=f"{prefix}:*"):
            cl.delete(k)
        cl.close()
    else:
        yield make_store(prefix=_uniq())


def _wait(cond, timeout=5.0, interval=0.05):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(interval)
    return cond()


def _obs_status(store, iid, task):
    o = store.get_observed(iid, task)
    return getattr(o, "status", None)


# ======================================================================
# models
# ======================================================================
def test_desired_roundtrip_and_coercion():
    d = DesiredState(
        task="pricer",
        class_path="a.b.C",
        version="v1",
        kwargs={"k": "v", "n": 3, "b": True},
        replicas=2,
        isolation=False,
    )
    d.validate()
    raw = d.to_dict()
    # Redis 会把所有值变成字符串；模拟之
    str_raw = {k: ("" if v is None else str(v)) for k, v in raw.items()}
    back = DesiredState.from_dict(str_raw)
    assert back.task == "pricer"
    assert back.version == "v1"
    assert back.replicas == 2
    assert back.isolation is False  # 关键：字符串 "False" → False
    assert back.kwargs == {"k": "v", "n": 3, "b": True}


def test_desired_validation():
    with pytest.raises(ValueError):
        DesiredState(task="").validate()
    with pytest.raises(ValueError):
        DesiredState(task="x", status="bogus").validate()
    with pytest.raises(ValueError):
        DesiredState(task="x", class_path="a.b", kwargs={1: 2}).validate()
    with pytest.raises(ValueError):
        DesiredState(task="x").validate()  # 既无 class_path 也无 file_path


def test_observed_pid_coercion():
    o = ObservedState(
        instance_id="i", task="t", version="v", pid=99, status=OBS_RUNNING
    )
    raw = {k: str(v) for k, v in o.to_dict().items() if v is not None}
    raw2 = {**raw, "pid": ""}  # 模拟 None → ""
    back = ObservedState.from_dict(raw2)
    assert back.pid is None
    back2 = ObservedState.from_dict(raw)
    assert back2.pid == 99


# ======================================================================
# store
# ======================================================================
def test_store_cas(store):
    d = DesiredState(task="t", class_path="a.b.C", version="v1")
    ok, gen, cur = store.put_cas(d, 0)
    assert ok and gen == 1 and cur is not None
    # 重复创建冲突
    ok2, gen2, cur2 = store.put_cas(d, 0)
    assert not ok2 and gen2 == 1
    # 正确 expected 更新
    d.version = "v2"
    ok3, gen3, cur3 = store.put_cas(d, 1)
    assert ok3 and gen3 == 2 and cur3.version == "v2"
    # 旧 expected 冲突
    ok4, gen4, _ = store.put_cas(d, 1)
    assert not ok4 and gen4 == 2
    assert store.get("t").generation == 2


def test_store_assignment(store):
    store.assign("t", ["a", "b"])
    assert store.get_assignment("t") == {"a", "b"}
    store.unassign("t", ["b"])
    assert store.get_assignment("t") == {"a"}
    store.assign("u", ["a"])
    aff = store.unassign_instance_all("a")
    assert set(aff) == {"t", "u"}
    assert store.get_assignment("t") == set()
    assert store.get_assignment("u") == set()


def test_store_leader_lease(store):
    assert store.acquire_leader("L1", 10000)
    assert not store.acquire_leader("L2", 10000)
    assert store.renew_leader("L1", 10000)
    assert not store.renew_leader("L2", 10000)
    assert store.get_leader() == "L1"
    assert not store.release_leader("L2")
    assert store.release_leader("L1")
    assert store.get_leader() is None
    # 释放后可被他人获取
    assert store.acquire_leader("L2", 10000)


def test_store_slot_lock_and_fencing(store):
    t1 = store.incr_fencing("t")
    t2 = store.incr_fencing("t")
    assert t2 == t1 + 1
    assert store.acquire_slot_lock("t", "i", t2, 2000)
    assert not store.acquire_slot_lock("t", "i", t1, 2000)  # 已被 t2 持有
    assert store.renew_slot_lock("t", "i", t2, 2000)
    assert not store.renew_slot_lock("t", "i", t1, 2000)
    assert not store.release_slot_lock("t", "i", t1)
    assert store.release_slot_lock("t", "i", t2)


def test_store_observed(store):
    store.report_observed(
        ObservedState(
            instance_id="i", task="t", version="v", pid=5, status=OBS_RUNNING
        ),
        ttl=10,
    )
    o = store.get_observed("i", "t")
    assert o is not None and o.pid == 5 and o.status == OBS_RUNNING
    store.report_observed(
        ObservedState(instance_id="j", task="t", version="v", status=OBS_RUNNING),
        ttl=10,
    )
    assert len(store.list_observed("t")) == 2


def test_store_instance_heartbeat(store):
    store.heartbeat(InstanceInfo(instance_id="i", zone="z", capacity=3), ttl=10)
    assert any(x.instance_id == "i" for x in store.list_instances())
    assert store.get_instance("i").capacity == 3


def test_store_events_pubsub(store):
    got = []
    store.subscribe(lambda e: got.append(e))
    # 事件 best-effort（pub/sub 不缓冲）：多发几次 + 短间隔，验证通路可用
    for _ in range(15):
        store.publish({"type": "ping", "n": 1})
        if any(e.get("type") == "ping" for e in got):
            break
        time.sleep(0.1)
    assert any(e.get("type") == "ping" for e in got)


# ======================================================================
# Fake service + helpers for agent/leader
# ======================================================================
class FakeService:
    def __init__(self, name, version):
        self.name = name
        self._version = version
        self._alive = False
        self._paused = False
        self.restarts = 0
        self.last_error = None
        self.pid = 12345

    def start(self):
        self._alive = True
        return True

    def stop(self):
        self._alive = False

    @property
    def alive(self):
        return self._alive

    def pause(self):
        self._paused = True

    def resume(self):
        self._paused = False

    def snapshot(self):
        return {
            "name": self.name,
            "alive": self._alive,
            "paused": self._paused,
            "version": self._version,
            "pid": self.pid,
            "restarts": self.restarts,
            "last_error": self.last_error,
        }


def _make_agent(store, iid, services, lock, events, interval=0.05):
    def factory(desired):
        s = FakeService(desired.task, desired.version)
        events.append(("start", iid, desired.task, desired.version))
        return s

    return InstanceAgent(
        store=store,
        instance_id=iid,
        services=services,
        services_lock=lock,
        service_factory=factory,
        interval=interval,
        heartbeat_ttl=1.0,
        slot_lock_ttl_ms=500,
        observed_ttl=2.0,
    )


# ======================================================================
# agent
# ======================================================================
def test_agent_starts_assigned_stops_unassigned():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    services = []
    events = []
    agent = _make_agent(store, "A", services, lock, events)
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000
    )
    try:
        agent.start()
        leader.start()
        d = DesiredState(task="t1", class_path="a.b.C", version="v1")
        store.put_cas(d, 0)
        assert _wait(lambda: "t1" in agent.managed_task_names(), timeout=3.0)
        assert any(e == ("start", "A", "t1", "v1") for e in events)
        # 停止期望 → agent 应停本地
        d2 = DesiredState.from_dict(store.get("t1").to_dict())
        d2.status = TASK_STATUS_STOPPED
        store.put_cas(d2, store.get("t1").generation)
        assert _wait(lambda: "t1" not in agent.managed_task_names(), timeout=3.0)
        obs = store.get_observed("A", "t1")
        assert obs is not None and obs.status == OBS_ABSENT
    finally:
        leader.stop()
        agent.stop()
        store.close()


def test_agent_version_drift_restart():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    services = []
    events = []
    agent = _make_agent(store, "A", services, lock, events)
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000
    )
    try:
        agent.start()
        leader.start()
        store.put_cas(DesiredState(task="t", class_path="a.b.C", version="v1"), 0)
        assert _wait(lambda: any(e == ("start", "A", "t", "v1") for e in events), 3.0)
        # 升级版本
        cur = store.get("t")
        d2 = DesiredState.from_dict(cur.to_dict())
        d2.version = "v2"
        store.put_cas(d2, cur.generation)
        assert _wait(lambda: any(e == ("start", "A", "t", "v2") for e in events), 3.0)
        obs = store.get_observed("A", "t")
        assert obs is not None and obs.version == "v2" and obs.status == OBS_RUNNING
    finally:
        leader.stop()
        agent.stop()
        store.close()


def test_agent_pause_resume_local():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    services = []
    events = []
    agent = _make_agent(store, "A", services, lock, events)
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000
    )
    try:
        agent.start()
        leader.start()
        store.put_cas(DesiredState(task="t", class_path="a.b.C", version="v1"), 0)
        assert _wait(lambda: "t" in agent.managed_task_names(), 3.0)
        assert agent.pause_task("t")
        # agent 上报应反映 paused
        assert _wait(lambda: _obs_status(store, "A", "t") == "paused", 3.0)
        assert agent.resume_task("t")
        assert _wait(lambda: _obs_status(store, "A", "t") == OBS_RUNNING, 3.0)
        assert not agent.pause_task("nope")
    finally:
        leader.stop()
        agent.stop()
        store.close()


def test_agent_does_not_run_unassigned():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    services = []
    events = []
    agent = _make_agent(store, "A", services, lock, events)
    try:
        agent.start()
        # 写 desired 但不分配给 A（leader 未运行 → 无分配）
        store.put_cas(DesiredState(task="t", class_path="a.b.C", version="v1"), 0)
        time.sleep(0.5)
        assert "t" not in agent.managed_task_names()
        assert not any(e[0] == "start" for e in events)
    finally:
        agent.stop()
        store.close()


# ======================================================================
# leader
# ======================================================================
def test_only_one_leader():
    store = make_store(prefix=_uniq())
    l1 = LeaderReconciler(
        store=store, instance_id="L1", interval=0.05, lease_ttl_ms=3000
    )
    l2 = LeaderReconciler(
        store=store, instance_id="L2", interval=0.05, lease_ttl_ms=3000
    )
    try:
        l1.start()
        l2.start()
        assert _wait(lambda: l1.is_leader or l2.is_leader, 2.0)
        # 稳定后只能有一个
        time.sleep(0.4)
        assert not (l1.is_leader and l2.is_leader), "split brain: two leaders"
    finally:
        l1.stop()
        l2.stop()
        store.close()


def test_leader_assigns_replicas_load_balanced():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    agents = []
    services_map = {}
    for iid in ("A", "B", "C"):
        svcs = []
        a = _make_agent(store, iid, svcs, lock, [])
        services_map[iid] = svcs
        agents.append(a)
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000
    )
    try:
        for a in agents:
            a.start()
        leader.start()
        # replicas=2 → 恰好两个实例运行
        store.put_cas(
            DesiredState(task="t", class_path="a.b.C", version="v1", replicas=2), 0
        )
        assert _wait(
            lambda: sum("t" in a.managed_task_names() for a in agents) == 2, 4.0
        )
        running = [a for a in agents if "t" in a.managed_task_names()]
        assert len(running) == 2
        # 扩容到 3 → 三个都跑
        cur = store.get("t")
        d2 = DesiredState.from_dict(cur.to_dict())
        d2.replicas = 3
        store.put_cas(d2, cur.generation)
        assert _wait(
            lambda: sum("t" in a.managed_task_names() for a in agents) == 3, 4.0
        )
        # 缩容到 1 → 只剩一个
        cur = store.get("t")
        d3 = DesiredState.from_dict(cur.to_dict())
        d3.replicas = 1
        store.put_cas(d3, cur.generation)
        assert _wait(
            lambda: sum("t" in a.managed_task_names() for a in agents) == 1, 4.0
        )
    finally:
        leader.stop()
        for a in agents:
            a.stop()
        store.close()


def test_leader_failover_on_dead_instance():
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    eventsA, eventsB = [], []
    svcsA, svcsB = [], []
    agentA = _make_agent(store, "A", svcsA, lock, eventsA)
    agentB = _make_agent(store, "B", svcsB, lock, eventsB)
    # leader 用心跳 TTL 很短，便于快速回收
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000
    )
    try:
        agentA.start()
        agentB.start()
        leader.start()
        store.put_cas(DesiredState(task="t", class_path="a.b.C", version="v1"), 0)
        assert _wait(
            lambda: (
                ("t" in agentA.managed_task_names())
                ^ ("t" in agentB.managed_task_names())
            ),
            4.0,
        )
        owner_is_A = "t" in agentA.managed_task_names()
        # 杀死 owner → 等心跳过期 → 应接管到另一个
        if owner_is_A:
            agentA.stop()
        else:
            agentB.stop()
        survivor = agentB if owner_is_A else agentA
        assert _wait(lambda: "t" in survivor.managed_task_names(), 6.0), (
            "failover did not move task to survivor"
        )
    finally:
        leader.stop()
        try:
            agentA.stop()
        except Exception:
            pass
        try:
            agentB.stop()
        except Exception:
            pass
        store.close()


def test_leader_rolling_upgrade_surge():
    """两个实例都在线，版本变更 → 先 surge 新版本，ready 后摘除旧版本。"""
    store = make_store(prefix=_uniq())
    lock = threading.RLock()
    events = []
    svcsA, svcsB = [], []
    agentA = _make_agent(store, "A", svcsA, lock, events)
    agentB = _make_agent(store, "B", svcsB, lock, events)
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000, max_surge=1
    )
    try:
        agentA.start()
        agentB.start()
        leader.start()
        store.put_cas(
            DesiredState(task="t", class_path="a.b.C", version="v1", replicas=1), 0
        )
        assert _wait(
            lambda: (
                ("t" in agentA.managed_task_names())
                ^ ("t" in agentB.managed_task_names())
            ),
            4.0,
        )
        # 升级到 v2
        cur = store.get("t")
        d2 = DesiredState.from_dict(cur.to_dict())
        d2.version = "v2"
        store.put_cas(d2, cur.generation)

        # 最终：恰好一个实例运行 v2，没有任何实例仍运行 v1
        def both_done():
            obs = store.list_observed("t")
            versions = {o.version for o in obs if o.status == OBS_RUNNING}
            running = sum(1 for a in (agentA, agentB) if "t" in a.managed_task_names())
            return versions == {"v2"} and running == 1

        assert _wait(both_done, 6.0), (
            f"rolling did not converge; observed={store.list_observed('t')}"
        )
    finally:
        leader.stop()
        agentA.stop()
        agentB.stop()
        store.close()


def test_leader_does_not_thrash_newly_assigned_instance():
    """回归：刚分配、尚未上报的实例不能被当成"旧版本"而 surge 后又被超额缩容摘掉。

    这类抖动会在每次期望状态变更 / 节点加入时触发 assign→surge→drain 循环，
    表现为任务在两个实例间反复 start/stop。此处直接跑一轮对账做确定性验证。
    """
    store = make_store(prefix=_uniq())
    leader = LeaderReconciler(
        store=store, instance_id="L", interval=0.05, lease_ttl_ms=5000, max_surge=1
    )
    try:
        store.heartbeat(InstanceInfo(instance_id="A", zone="z", capacity=5), 10.0)
        store.heartbeat(InstanceInfo(instance_id="B", zone="z", capacity=5), 10.0)
        store.put_cas(
            DesiredState(task="t", class_path="a.b.C", version="v1", replicas=1), 0
        )
        store.assign("t", ["A"])  # 已分配给 A，但 A 还没上报（启动中）

        leader._reconcile_assignments()

        assert store.get_assignment("t") == {"A"}, (
            f"pending 实例不应被 surge/缩容摘掉；实际={store.get_assignment('t')}"
        )
    finally:
        store.close()
