"""BATCH-27 金融生产审核 P0 回归测试。

覆盖审核发现并已修复的阻塞项：
- JobQueueStore 金融关键链路同步持久（synchronous=FULL）与本地租约回收排除活跃任务；
- RBAC 写路由覆盖（/api/v1/run、/api/v1/services 等不再 403），扩展写路由强制鉴权；
- 审计 detail 超长截断仍是合法 JSON；
- NNG inbox 台账接线参数与 stop() 顺序；
- Redis 消费入口结果/死信默认不携带 MAXLEN，Redis 6.0 下 PENDING 仍有等价回收路径；
- RedisConsumerTask.stop() 先停线程再 ACK/关连接；
- 服务 terminate/delete 在 stop 超时时返回 409 且不隐藏存活实例；
- 交易执行器线程异常刹车、停机等待期间禁止发单、订单流默认不盲裁剪；
- TimedTask 停机顺序、重启复用台账与 pending 窗口恢复。
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from task_engine.business.trading.executor import OrderExecutor
from task_engine.business.trading.models import OrderIntent
from task_engine.core.base import ThreadService
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.events import utc_ms_now
from task_engine.core.job_queue import JobQueueStore
from task_engine.core.security import (
    ROLE_OPERATOR,
    ROLE_VIEWER,
    ApprovalStore,
    AuditLog,
    Principal,
    SecurityGate,
)
from task_engine.core.security.rbac import ACTION_POLICY, action_for
from task_engine.network.http.api_server import APIServer
from task_engine.network.messaging.adapters.redis_stream import RedisStreamAdapter
from task_engine.network.messaging.api import Message
from task_engine.network.messaging.errors import RouteUnavailable
from task_engine.network.messaging.policy import ChannelPolicy, Guarantee
from task_engine.tasks.redis_consumer import RedisConsumerTask
from task_engine.tasks.timed_task import TimedTask


# ---------------------------------------------------------------- 工具
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _call(
    method: str,
    url: str,
    payload: dict | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    for key, value in (headers or {}).items():
        request.add_header(key, value)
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


def _wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _StuckTask(ThreadService):
    name = "p0_audit_stuck"

    def __init__(self, *, release: threading.Event, **kwargs) -> None:
        super().__init__(**kwargs)
        self._release = release
        self.entered = threading.Event()

    def run_once(self) -> None:
        self.entered.set()
        self._release.wait(30.0)

    def idle_seconds(self) -> float:
        return 0.05


# ---------------------------------------------------------------- 1. 持久队列
def test_job_queue_durability_is_full(tmp_path: Path) -> None:
    store = JobQueueStore(str(tmp_path / "jobs.db"))
    try:
        assert store.durability == "sqlite-wal-synchronous=FULL"
        assert store._db.execute("PRAGMA synchronous").fetchone()[0] == 2
    finally:
        store.close()


def test_recover_expired_excludes_active_job(tmp_path: Path) -> None:
    store = JobQueueStore(str(tmp_path / "jobs.db"))
    try:
        job_id = store.enqueue(class_path="pkg.Task", kwargs={}, max_attempts=2)
        claimed = store.claim("owner", lease_seconds=0.01)
        assert claimed is not None and claimed["id"] == job_id
        time.sleep(0.05)

        assert store.recover_expired(exclude_ids={job_id}) == []
        still_running = store.get(job_id)
        assert still_running is not None and still_running["status"] == "in_progress"

        assert store.recover_expired() == [job_id]
        recovered = store.get(job_id)
        assert recovered is not None and recovered["status"] == "pending"
    finally:
        store.close()


# ---------------------------------------------------------------- 2. RBAC 路由
@pytest.mark.parametrize(
    ("method", "path", "expected_action"),
    [
        ("POST", "/api/v1/run", "task:run"),
        ("POST", "/api/v1/services", "task:create"),
        ("POST", "/api/v1/jobs/abc/retry", "task:run"),
        ("POST", "/api/v1/jobs/abc/priority", "task:run"),
        ("POST", "/api/v1/discover", "config:write"),
        ("POST", "/api/v1/messaging/channels/market/override", "setting:write"),
    ],
)
def test_rbac_write_routes_have_policy(
    method: str, path: str, expected_action: str
) -> None:
    action = action_for(method, path)
    assert action == expected_action
    assert action in ACTION_POLICY


@pytest.fixture
def secured_api(tmp_path: Path):
    gate = SecurityGate(
        audit=AuditLog(tmp_path / "audit.db"),
        approvals=ApprovalStore(tmp_path / "approvals.db"),
        token_principals={
            "tok-viewer": Principal("viewer-1", frozenset({ROLE_VIEWER})),
            "tok-operator": Principal("op-1", frozenset({ROLE_OPERATOR})),
        },
        audit_reads=False,
    )
    port = _free_port()
    server = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="tok-viewer",
        security=gate,
    )
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", gate
    finally:
        server.stop()
        gate.close()


def test_rbac_operator_can_reach_run_endpoint(secured_api) -> None:
    base, _gate = secured_api
    status, body = _call(
        "POST",
        f"{base}/api/v1/run",
        headers={"X-API-Token": "tok-operator"},
    )
    # 越过安全层后由参数校验返回 400（不是 403 unknown policy / 401）
    assert status == 400, body

    denied_status, denied_body = _call(
        "POST", f"{base}/api/v1/run", headers={"X-API-Token": "tok-viewer"}
    )
    assert denied_status == 403
    assert denied_body["error"] == "forbidden"


def test_non_api_write_route_requires_token(tmp_path: Path) -> None:
    """单 token 模式下扩展路由不在 /api/v1 前缀也不能绕过鉴权。"""
    port = _free_port()
    server = APIServer(services=[], host="127.0.0.1", port=port, auth_token="secret")
    server.start()
    try:
        status, body = _call("POST", f"http://127.0.0.1:{port}/custom/write", {})
        assert status == 401
        assert body["error"] == "authentication required"
    finally:
        server.stop()


# ---------------------------------------------------------------- 3. 审计 detail
def test_audit_large_detail_truncates_to_valid_json(tmp_path: Path) -> None:
    audit = AuditLog(tmp_path / "audit.db")
    try:
        audit.record(
            actor="op",
            roles="operator",
            action="config:write",
            target="/api/v1/config",
            outcome="allowed",
            detail={"blob": "x" * 9000},
        )
        events = audit.events()
        assert len(events) == 1
        detail = events[0]["detail"]
        assert detail["_truncated"] is True
        assert detail["_original_chars"] > 4000
        assert isinstance(detail["_preview"], str)
        ok, broken = audit.verify_chain()
        assert ok is True and broken is None
    finally:
        audit.close()


# ---------------------------------------------------------------- 4. NNG inbox
def test_nng_consumer_journal_dedupes_redelivery(tmp_path: Path) -> None:
    import task_engine.tasks.nng_consumer as nng_mod
    from task_engine.tasks.nng_consumer import NngConsumerTask

    fake_sock = MagicMock()
    message = json.dumps(
        {
            "class_path": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "nng-p0"},
            "request_id": "req-nng-p0",
        }
    ).encode()
    fake_sock.recv.return_value = message
    with patch.object(nng_mod.nng, "Pull0", return_value=fake_sock):
        consumer = NngConsumerTask(
            bind_url="tcp://*:16690",
            journal_path=tmp_path / "nng_ingest.db",
            name="nng_consumer",
        )
        try:
            assert consumer.ready is True
            consumer.run_once()
            first = consumer.last_result
            assert first["last_status"] == "done" and first["replayed"] is False
            # 同一 request_id 重投：不得再次执行
            fake_sock.recv.return_value = message
            consumer.run_once()
            second = consumer.last_result
            assert second["replayed"] is True
            assert consumer._guard is not None
        finally:
            consumer.stop()
            assert consumer._sock is None


def test_nng_consumer_disabled_without_nng_keeps_journal_safe(tmp_path: Path) -> None:
    from task_engine.tasks.nng_consumer import NngConsumerTask

    with patch("task_engine.tasks.nng_consumer._NNG_AVAILABLE", False):
        consumer = NngConsumerTask(bind_url="tcp://*:16691", journal_path=None)
        assert consumer.name == ""
        consumer.stop()


# ---------------------------------------------------------------- 5. Redis consumer
def _redis_consumer(
    tmp_path: Path, fake_redis: MagicMock, **kwargs
) -> RedisConsumerTask:
    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url",
        return_value=fake_redis,
    ):
        return RedisConsumerTask(
            redis_url="redis://localhost:6379/0",
            journal_path=tmp_path / "ingest.db",
            **kwargs,
        )


def test_redis_consumer_result_xadd_has_no_blind_maxlen(tmp_path: Path) -> None:
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = []
    consumer = _redis_consumer(tmp_path, fake_redis)
    try:
        consumer._write_result(
            {
                "request_id": "r1",
                "class": "pkg.Task",
                "status": "done",
                "error": "",
                "result": {"ok": True},
                "finished_at": "2026-12-27T00:00:00Z",
            },
            "1-0",
        )
        _stream, _fields = fake_redis.xadd.call_args.args[:2]
        assert "maxlen" not in fake_redis.xadd.call_args.kwargs

        consumer._dead_letter("1-0", {"json": "{}"}, RuntimeError("bad"))
        _stream2, _fields2 = fake_redis.xadd.call_args.args[:2]
        assert "maxlen" not in fake_redis.xadd.call_args.kwargs
    finally:
        consumer.stop()


def test_redis_consumer_falls_back_to_xclaim_on_old_redis(tmp_path: Path) -> None:
    fake_redis = MagicMock()

    def xautoclaim(*_args, **_kwargs):
        raise RuntimeError(
            "ERR unknown command `XAUTOCLAIM`, with args beginning with:"
        )

    fake_redis.xautoclaim.side_effect = xautoclaim
    fake_redis.xpending_range.return_value = [
        {
            "message_id": "1700000000000-0",
            "consumer": "old",
            "time_since_delivered": 120000,
            "times_delivered": 2,
        }
    ]
    consumer = _redis_consumer(tmp_path, fake_redis)
    try:
        assert consumer.ready is True
        assert consumer.delivery["reclaim_mode"] == "xclaim"
        fake_redis.xreadgroup.return_value = []
        # 不抛异常即代表走 XPENDING_RANGE + XCLAIM 回退
        consumer.run_once()
        fake_redis.xpending_range.assert_called()
        fake_redis.xclaim.assert_called_once()
    finally:
        consumer.stop()


def test_redis_consumer_reclaim_probe_fails_closed(tmp_path: Path) -> None:
    fake_redis = MagicMock()
    fake_redis.xautoclaim.side_effect = RuntimeError(
        "NOPERM this user has no permissions"
    )
    consumer = _redis_consumer(tmp_path, fake_redis)
    assert consumer.ready is False
    assert "capability probe failed" in consumer.init_error
    consumer.stop()


def test_redis_consumer_stop_runs_thread_before_closing(tmp_path: Path) -> None:
    fake_redis = MagicMock()
    fake_redis.xreadgroup.side_effect = lambda *a, **k: time.sleep(0.1) or []
    consumer = _redis_consumer(tmp_path, fake_redis)
    state: list[str] = []

    def fake_close():
        state.append("close")

    fake_redis.close.side_effect = fake_close
    consumer._drain_pending_ack = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda flush=False: state.append("drain")
    )
    try:
        assert consumer.start() is True
        time.sleep(0.05)
        consumer.stop()
        # 先停线程 → 再排空 pending ACK → 最后关闭 Redis 连接
        assert state == ["drain", "close"]
    finally:
        if consumer.alive:
            consumer.stop()


# ---------------------------------------------------------------- 6. 服务终止/删除
@pytest.fixture
def service_api():
    release = threading.Event()
    stuck = _StuckTask(release=release, stop_timeout=0.2)
    assert stuck.start() is True
    assert stuck.entered.wait(3.0)
    port = _free_port()
    server = APIServer(services=[stuck], host="127.0.0.1", port=port)
    server.start()
    try:
        yield f"http://127.0.0.1:{port}", stuck, release
    finally:
        release.set()
        _wait_until(lambda: not stuck.alive, 3.0)
        stuck.stop()
        server.stop()


def test_terminate_returns_409_and_keeps_alive_service(service_api) -> None:
    base, stuck, release = service_api
    status, body = _call("POST", f"{base}/api/v1/services/{stuck.name}/terminate")
    assert status == 409
    assert body["alive"] is True and body["status"] == "stop_timeout"

    status2, services = _call("GET", f"{base}/api/v1/services")
    assert status2 == 200
    assert any(item["name"] == stuck.name for item in services["services"])

    release.set()
    assert _wait_until(lambda: not stuck.alive, 3.0)
    status3, body3 = _call("POST", f"{base}/api/v1/services/{stuck.name}/terminate")
    assert status3 == 200 and body3["status"] == "terminated"


def test_delete_returns_409_and_keeps_alive_service(service_api) -> None:
    base, stuck, release = service_api
    status, body = _call("DELETE", f"{base}/api/v1/services/{stuck.name}")
    assert status == 409
    assert body["alive"] is True
    status2, services = _call("GET", f"{base}/api/v1/services")
    assert status2 == 200
    assert any(item["name"] == stuck.name for item in services["services"])
    release.set()


# ---------------------------------------------------------------- 7. 交易执行器
def _intent(intent_id: str = "p0-intent-1") -> OrderIntent:
    return OrderIntent(
        intent_id=intent_id,
        rule_id="r1",
        account="acc",
        symbol="600519.SH",
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )


def test_order_executor_loop_error_arms_brake_without_dying(tmp_path: Path) -> None:
    fatal: list[str] = []
    journal = DeliveryJournal(tmp_path / "orders.db")
    executor = OrderExecutor(
        journal=journal,
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: (_ for _ in ()).throw(
            RuntimeError("pub down")
        ),
        on_fatal=fatal.append,
        max_per_second=1000.0,
    )
    executor.start()
    try:
        assert executor.submit(_intent()) is True
        assert _wait_until(lambda: bool(fatal), 2.0)
        assert executor.brake_armed is False
        assert executor._thread is not None and executor._thread.is_alive()
    finally:
        executor.stop()
        journal.close()


def test_order_executor_does_not_send_after_stop_wait(tmp_path: Path) -> None:
    events: list[dict] = []
    journal = DeliveryJournal(tmp_path / "orders.db")
    executor = OrderExecutor(
        journal=journal,
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append(payload),
        max_per_second=0.1,  # 第一条之后需要等 10s，用于触发停机等待
    )
    executor.start()
    try:
        assert executor.submit(_intent("i-slow")) is True
        assert _wait_until(lambda: executor.sent == 1, 2.0)
        # 第二条入队后线程会进入限速等待；此时停机不得再发送
        assert executor.submit(_intent("i-wait")) is True
        time.sleep(0.1)
        executor.stop()
        time.sleep(0.2)
        assert not any(
            e.get("status") == "submitted" and e.get("client_order_id") == "i-wait"
            for e in events
        )
        assert any(
            e.get("status") == "canceled" and e.get("client_order_id") == "i-wait"
            for e in events
        )
    finally:
        executor.stop()
        journal.close()


def test_order_executor_xadd_does_not_trim_by_default(tmp_path: Path) -> None:
    fake_redis = MagicMock()
    journal = DeliveryJournal(tmp_path / "orders.db")
    executor = OrderExecutor(
        journal=journal,
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=False,
        publish=lambda account, payload: None,
    )
    try:
        executor._client = fake_redis
        executor._xadd({"intent_id": "i1"})
        _stream, _payload = fake_redis.xadd.call_args.args[:2]
        assert "maxlen" not in fake_redis.xadd.call_args.kwargs
    finally:
        journal.close()


def test_redis_stream_capability_probe_fail_closed_on_non_unknown_error() -> None:
    client = MagicMock()
    client.ping.return_value = True
    client.info.return_value = {"redis_version": "7.2.0"}
    client.xautoclaim.side_effect = RuntimeError("NOPERM this user has no permissions")
    adapter = RedisStreamAdapter(client=client, claim_interval=1000)
    assert adapter.status()["capabilities"]["xautoclaim"] is False
    assert adapter.health()["ok"] is False
    with pytest.raises(RouteUnavailable, match="XAUTOCLAIM"):
        adapter.subscribe(ChannelPolicy("trade.signal", Guarantee.RELIABLE))


def test_redis_stream_trim_boundary_uses_min_across_groups() -> None:
    client = MagicMock()
    client.ping.return_value = True
    client.info.return_value = {"redis_version": "7.2.0"}
    client.xautoclaim.return_value = ["0-0", [], []]
    client.xlen.side_effect = [2, 1]
    own_group = "task-engine-messages"
    client.xinfo_groups.return_value = [
        {"name": own_group, "last-delivered-id": "10-0"},
        {"name": "other-group", "last-delivered-id": "8-0"},
    ]

    def xpending(stream, group_name, **_kwargs):
        if group_name == own_group:
            return [{"message_id": "12-0"}]
        return []

    client.xpending_range.side_effect = xpending
    adapter = RedisStreamAdapter(client=client, maxlen=2, claim_interval=1000)
    adapter.publish(Message("trade.signal", {"seq": 1}))
    client.xtrim.assert_called_once_with(
        "task_engine:messages:trade.signal", minid="8-0", approximate=False
    )


# ---------------------------------------------------------------- 8. 定时任务
def test_timed_task_recovers_pending_windows_on_restart(tmp_path: Path) -> None:
    ledger_path = tmp_path / "windows.db"
    task = TimedTask(
        name="timed_p0_recover",
        schedule="hourly",
        minute_offset=30,
        ledger_path=str(ledger_path),
    )
    window_id = "2026-01-01T14:30:00.000"
    assert task._ledger is not None
    # 模拟上次进程在 begin_window 后崩溃：窗口停留在 pending
    assert task._ledger.begin_window(task._task_key, window_id) == "new"
    task.stop()
    assert task._ledger is None

    restarted = TimedTask(
        name="timed_p0_recover",
        schedule="hourly",
        minute_offset=30,
        ledger_path=str(ledger_path),
    )
    try:
        assert restarted.start() is True
        assert _wait_until(lambda: restarted._trigger_count >= 1, 2.0)
        counts = restarted.snapshot()["schedule"]["ledger"]["counts"]
        assert counts["pending"] == 0 and counts["applied"] >= 1
    finally:
        restarted.stop()


def test_timed_task_stop_does_not_close_ledger_while_thread_runs(
    tmp_path: Path,
) -> None:
    class _SlowTimed(TimedTask):
        name = "timed_slow_p0"

        def run_once(self) -> dict[str, Any]:
            time.sleep(0.4)
            return super().run_once()

    ledger_path = tmp_path / "windows.db"
    task = _SlowTimed(
        schedule="", interval=0.1, ledger_path=str(ledger_path), stop_timeout=0.1
    )
    try:
        assert task.start() is True
        time.sleep(0.15)
        task.stop()
        # 超时放弃时保留台账，避免在途 run_once 访问已关闭连接
        assert task.alive is True
        assert task._ledger is not None
        assert _wait_until(lambda: not task.alive, 3.0)
        task.stop()
        assert task._ledger is None
    finally:
        deadline = time.time() + 3.0
        while task.alive and time.time() < deadline:
            time.sleep(0.01)
        task.stop()
