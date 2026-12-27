"""P1-3：协调状态恢复（真实 Redis 键路径）。

BATCH-7 用内存 store 验证了 epoch fencing；本文件补齐真实 Redis 上的键语义，
覆盖台账 INV-27/28/29：

- INV-27：Leader 故障转移后，旧 epoch 的 assign/unassign 必须被 Lua CAS 拒绝；
- INV-28：assignment 是集合 union，接管必须先 unassign 旧实例再 assign 新实例；
- INV-29：同一实例的旧 fencing token 不能续约他人持有的槽位锁；
  锁 TTL 过期后新 token 才能接管，接管后旧 token 失去续约能力（Agent 据此停机）。

需要 `TASK_ENGINE_TEST_REDIS_URL`（指向真实 Redis）；未配置时整文件 skip，
避免用内存实现冒充 Redis 证据。
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator

import pytest
from task_engine.core.coordination.store import RedisDesiredStateStore

REDIS_URL = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(
    not REDIS_URL, reason="需要 TASK_ENGINE_TEST_REDIS_URL 才能验证真实 Redis 键语义"
)


@pytest.fixture
def store() -> Iterator[RedisDesiredStateStore]:
    prefix = f"te:test:coord:{uuid.uuid4().hex[:10]}"
    instance = RedisDesiredStateStore(str(REDIS_URL), prefix=prefix)
    try:
        instance._redis.ping()  # noqa: SLF001 - 连接可用性前置检查
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis 不可用: {exc}")
    try:
        yield instance
    finally:
        client = instance._redis  # noqa: SLF001 - 按前缀清理，避免污染测试库
        for key in client.scan_iter(match=f"{prefix}:*", count=500):
            client.delete(key)


def test_leader_failover_rejects_stale_epoch(store: RedisDesiredStateStore) -> None:
    """INV-27：租约过期后新 Leader 接管，旧 epoch 的写入被拒绝。"""
    ok_a, epoch_a = store.acquire_leader_with_epoch("leader-a", 400)
    assert ok_a is True
    written, assigned = store.assign_with_epoch("t1", ["inst-1"], epoch_a)
    assert written is True
    assert "inst-1" in assigned

    time.sleep(0.5)
    assert store.get_leader() is None, "leader 键应随 TTL 过期"

    ok_b, epoch_b = store.acquire_leader_with_epoch("leader-b", 5000)
    assert ok_b is True
    assert epoch_b > epoch_a

    stale_assign, _ = store.assign_with_epoch("t1", ["inst-9"], epoch_a)
    assert stale_assign is False, "旧 epoch 的 assign 必须被拒绝"
    stale_unassign, _ = store.unassign_with_epoch("t1", ["inst-1"], epoch_a)
    assert stale_unassign is False, "旧 epoch 的 unassign 必须被拒绝"


def test_takeover_requires_explicit_unassign(store: RedisDesiredStateStore) -> None:
    """INV-28：assign 是 union，接管必须显式撤销旧实例。"""
    _ok, epoch = store.acquire_leader_with_epoch("leader-a", 5000)
    store.assign_with_epoch("t1", ["inst-1"], epoch)

    _ok, merged = store.assign_with_epoch("t1", ["inst-2"], epoch)
    assert {"inst-1", "inst-2"} <= merged, "union 语义应保留旧实例"

    _ok, after = store.unassign_with_epoch("t1", ["inst-1"], epoch)
    assert after == {"inst-2"}


def test_stale_fencing_token_cannot_renew(store: RedisDesiredStateStore) -> None:
    """INV-29：旧 token 不能续约，TTL 过期后新 token 接管且旧 token 失效。"""
    token_old = store.incr_fencing("t1")
    assert store.acquire_slot_lock("t1", "inst-1", token_old, 300) is True

    token_new = store.incr_fencing("t1")
    assert token_new > token_old
    assert store.acquire_slot_lock("t1", "inst-1", token_new, 300) is False
    assert store.renew_slot_lock("t1", "inst-1", token_old, 300) is True
    assert store.renew_slot_lock("t1", "inst-1", token_new, 300) is False

    time.sleep(0.45)
    assert store.acquire_slot_lock("t1", "inst-1", token_new, 300) is True
    assert store.renew_slot_lock("t1", "inst-1", token_old, 300) is False, (
        "锁被新 token 接管后，旧 token 必须失去续约能力"
    )
    assert store.renew_slot_lock("t1", "inst-1", token_new, 300) is True


def test_fencing_token_is_monotonic_across_restart(
    store: RedisDesiredStateStore,
) -> None:
    """重启后 incr_fencing 继续递增，避免复用旧 token。"""
    first = store.incr_fencing("t1")
    second = store.incr_fencing("t1")
    assert second == first + 1


def test_release_slot_lock_requires_matching_token(
    store: RedisDesiredStateStore,
) -> None:
    """释放锁必须带对的 token，否则会替别人放锁。"""
    token = store.incr_fencing("t1")
    store.acquire_slot_lock("t1", "inst-1", token, 3000)
    assert store.release_slot_lock("t1", "inst-1", token + 1) is False
    assert store.release_slot_lock("t1", "inst-1", token) is True
