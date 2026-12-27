#!/usr/bin/env python3
"""协调状态恢复演练（P1-3，真实 Redis 键路径）。

BATCH-7 只在内存 store 上验证了 epoch fencing；本脚本把它补成**真实 Redis**：

1. Leader 故障转移：A 持有 leader 键，租约到期后 B 以**更高 epoch** 上任；
2. 陈旧写者：A 用旧 epoch 写 assignment 必须被 Lua CAS 拒绝（不双写）；
3. 接管语义：assignment 是集合 union，接管必须 `unassign(旧) → assign(新)`；
4. 槽位锁 fencing：同一实例用旧 token 续约必须失败（Agent 据此本地停机），
   锁 TTL 过期后新 token 才能拿到同一槽位；
5. 全流程结束后清理本次前缀下的所有键，不留脏数据。

用法：
    python scripts/drill/coordination_recovery.py \
        --redis-url "redis://:PASS@127.0.0.1:6379/2" \
        --output task_io_logs/drill/coordination.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.coordination.store import RedisDesiredStateStore  # noqa: E402


def _default_redis_url() -> str | None:
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
    if url:
        return url
    cred = Path.home() / ".rediscli"
    if cred.exists():
        for line in cred.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("-a "):
                return f"redis://:{line[3:].strip()}@127.0.0.1:6379/2"
    return None


def _cleanup(store: RedisDesiredStateStore, prefix: str) -> int:
    """删除本次演练前缀下的所有键（含 events channel 无关键）。"""
    client = store._redis  # noqa: SLF001 - 演练需要按前缀清理
    removed = 0
    for key in client.scan_iter(match=f"{prefix}:*", count=500):
        removed += int(client.delete(key))
    return removed


def drill_leader_failover(
    store: RedisDesiredStateStore, metrics: dict[str, Any]
) -> None:
    """INV-27：Leader 故障转移后，旧 epoch 的写入必须被拒绝。"""
    task = "recovery-task"
    ok_a, epoch_a = store.acquire_leader_with_epoch("leader-a", 400)
    assert ok_a, "leader-a 应能上任"
    assert epoch_a >= 1

    written, assigned = store.assign_with_epoch(task, ["inst-1"], epoch_a)
    assert written and "inst-1" in assigned, f"新 Leader 应能写入分配，实际 {assigned}"

    # 模拟 A 失联：租约自然过期（等待 TTL）
    time.sleep(0.5)
    assert store.get_leader() is None, "leader 键应已过期"

    ok_b, epoch_b = store.acquire_leader_with_epoch("leader-b", 5000)
    assert ok_b and epoch_b > epoch_a, f"B 应以更高 epoch 上任：{epoch_a} -> {epoch_b}"

    stale_ok, _ = store.assign_with_epoch(task, ["inst-9"], epoch_a)
    assert stale_ok is False, "旧 epoch 写入必须被拒绝"
    stale_unassign, _ = store.unassign_with_epoch(task, ["inst-1"], epoch_a)
    assert stale_unassign is False, "旧 epoch 撤销也必须被拒绝"

    metrics["leader_failover"] = {
        "old_epoch": epoch_a,
        "new_epoch": epoch_b,
        "stale_assign_rejected": True,
        "stale_unassign_rejected": True,
        "real_key": store._k("leader_epoch"),  # noqa: SLF001 - 证据里标明真实键名
    }


def drill_takeover(store: RedisDesiredStateStore, metrics: dict[str, Any]) -> None:
    """INV-28：接管必须先撤旧再添新，集合语义不会自动覆盖。"""
    task = "recovery-task"
    epoch = store.get_leader_epoch()
    assert epoch >= 1

    # 直接 assign 新实例：集合 union 会保留旧实例，因此必须显式 unassign
    ok, merged = store.assign_with_epoch(task, ["inst-2"], epoch)
    assert ok and {"inst-1", "inst-2"} <= merged, (
        f"union 语义应保留旧实例，实际 {merged}"
    )

    un_ok, after_unassign = store.unassign_with_epoch(task, ["inst-1"], epoch)
    assert un_ok and "inst-1" not in after_unassign
    _ok, final = store.assign_with_epoch(task, ["inst-2"], epoch)
    assert final == {"inst-2"}, f"接管后应只剩 inst-2，实际 {final}"

    metrics["takeover"] = {
        "union_requires_explicit_unassign": True,
        "final_assignment": sorted(final),
    }


def drill_slot_lock_fencing(
    store: RedisDesiredStateStore, metrics: dict[str, Any]
) -> None:
    """INV-29：旧 token 不能续约同一槽位；TTL 过期后新 token 才能接管。"""
    task = "recovery-task"
    token_old = store.incr_fencing(task)
    assert store.acquire_slot_lock(task, "inst-1", token_old, 300) is True

    # 同实例拿到新 token（例如重启后重新抢锁）：旧锁未过期时抢不到
    token_new = store.incr_fencing(task)
    assert token_new > token_old
    assert store.acquire_slot_lock(task, "inst-1", token_new, 300) is False, (
        "旧锁未过期时不得覆盖"
    )
    # 旧 token 续约仍然有效（锁还在自己手里）
    assert store.renew_slot_lock(task, "inst-1", token_old, 300) is True
    # 但旧 token 不能代表新锁：新 token 续约必须失败
    assert store.renew_slot_lock(task, "inst-1", token_new, 300) is False, (
        "未持有锁的 token 不得续约"
    )

    # 等锁 TTL 过期，新 token 才能接管
    time.sleep(0.45)
    assert store.acquire_slot_lock(task, "inst-1", token_new, 300) is True, (
        "锁过期后应允许新 token 接管"
    )
    # 接管后旧 token 续约必须失败（Agent 看门狗据此停本地）
    assert store.renew_slot_lock(task, "inst-1", token_old, 300) is False, (
        "旧 token 必须失去续约能力"
    )
    assert store.renew_slot_lock(task, "inst-1", token_new, 300) is True

    metrics["slot_lock_fencing"] = {
        "token_old": token_old,
        "token_new": token_new,
        "stale_renew_rejected": True,
        "stale_acquire_rejected": True,
        "ttl_takeover_allowed": True,
        "key": store._k("lock", task, "inst-1"),  # noqa: SLF001
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="协调状态恢复演练（真实 Redis）")
    parser.add_argument("--output", default="task_io_logs/drill/coordination.json")
    parser.add_argument("--redis-url", default=None)
    parser.add_argument(
        "--allow-missing-redis",
        action="store_true",
        help="Redis 不可用时写 skipped 而不是失败（仅离线开发）",
    )
    args = parser.parse_args()

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "evidence_level": "real-redis",
        "scenarios": {},
        "all_passed": True,
    }

    redis_url = args.redis_url or _default_redis_url()
    if not redis_url:
        output["all_passed"] = False
        output["scenarios"] = {
            "skipped": not args.allow_missing_redis,
            "reason": "未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
        }
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return 0 if args.allow_missing_redis else 1

    prefix = f"te:drill:coord:{int(time.time() * 1000)}"
    store = RedisDesiredStateStore(redis_url, prefix=prefix)
    removed = 0
    try:
        store._redis.ping()  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        output["all_passed"] = False
        output["scenarios"] = {"error": f"redis unavailable: {exc}"}
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"Redis 不可用: {exc}", file=sys.stderr)
        return 0 if args.allow_missing_redis else 1

    metrics: dict[str, Any] = {"prefix": prefix}
    try:
        print("=== Leader 故障转移（真实 Redis）===")
        drill_leader_failover(store, metrics)
        print(
            f"  epoch {metrics['leader_failover']['old_epoch']} → "
            f"{metrics['leader_failover']['new_epoch']}，旧 epoch 写入与撤销均被拒"
        )

        print("=== 接管语义（集合 union）===")
        drill_takeover(store, metrics)
        print(f"  显式 unassign 后最终分配: {metrics['takeover']['final_assignment']}")

        print("=== 槽位锁 fencing（同一实例）===")
        drill_slot_lock_fencing(store, metrics)
        print(
            f"  token {metrics['slot_lock_fencing']['token_old']} → "
            f"{metrics['slot_lock_fencing']['token_new']}，旧 token 续约被拒"
        )

        output["scenarios"] = metrics
    except Exception as exc:  # noqa: BLE001 - 演练失败必须留证据
        output["all_passed"] = False
        output["scenarios"] = metrics
        output["error"] = f"{type(exc).__name__}: {exc}"
        print(f"  FAIL: {type(exc).__name__}: {exc}")
    finally:
        try:
            removed = _cleanup(store, prefix)
        except Exception as exc:  # noqa: BLE001
            output.setdefault("warnings", []).append(f"cleanup failed: {exc}")

    output["cleanup"] = {"removed_keys": removed, "prefix": prefix}
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
