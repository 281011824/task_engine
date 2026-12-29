"""期望状态存储抽象 + 两种实现。

接口（:class:`DesiredStateStore`）覆盖设计文档的数据模型：

  * desired     — ``te:desired:{task}``   全局期望（CAS generation）
  * assignment  — ``te:assign:{task}``    任务 → 实例集合
  * instances   — ``te:instances:{id}``   心跳（TTL 过期即失联）
  * leader      — ``te:leader``           租约（SET NX PX）
  * slot lock   — ``te:lock:{task}:{inst}``  任务槽位锁 + fencing token
  * fencing     — ``te:fencing:{task}``   单调递增计数器（INCR）
  * observed    — ``te:observed:{inst}:{task}``  实例上报观测（TTL）
  * events      — ``te:events``           Pub/Sub 变更通知（丢失由轮询兜底）

两种实现：
  * :class:`RedisDesiredStateStore`  — 生产用，Lua 保证 CAS / 续约原子性
  * :class:`MemoryDesiredStateStore` — 单机回退 + 单元测试，TTL 用时间戳模拟

键前缀可配（默认 ``te``），便于多环境隔离。
"""

from __future__ import annotations

import builtins
import json
import logging
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any, cast

from .models import (
    CoordEvent,
    DesiredState,
    InstanceInfo,
    ObservedState,
)

logger = logging.getLogger(__name__)

EventCallback = Callable[[dict], None]


# ======================================================================
# 抽象接口
# ======================================================================
class DesiredStateStore(ABC):
    """期望状态存储接口。所有方法实现需保证自身线程安全。"""

    # ----------------------------------------------------------- desired
    @abstractmethod
    def get(self, task: str) -> DesiredState | None: ...

    @abstractmethod
    def list(self) -> builtins.list[DesiredState]: ...

    @abstractmethod
    def put_cas(
        self,
        desired: DesiredState,
        expected_generation: int,
    ) -> tuple[bool, int, DesiredState | None]:
        """CAS 写入。返回 (是否成功, 新 generation, 冲突时的当前记录)。"""

    @abstractmethod
    def delete(self, task: str) -> bool: ...

    # -------------------------------------------------------- assignment
    @abstractmethod
    def get_assignment(self, task: str) -> set[str]: ...

    @abstractmethod
    def assign(self, task: str, instance_ids: builtins.list[str]) -> set[str]: ...

    @abstractmethod
    def unassign(self, task: str, instance_ids: builtins.list[str]) -> set[str]: ...

    @abstractmethod
    def unassign_instance_all(self, instance_id: str) -> builtins.list[str]:
        """把某实例从所有任务分配中移除；返回受影响的 task 列表。"""

    # -------------------------------------------------- assignment (fenced)
    def assign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        """带 epoch 的 CAS 写入：仅当当前 Leader epoch 匹配时才写入。

        返回 (是否成功, 写入后的 assignment)。epoch 不匹配时返回 (False, 当前 assignment)。
        默认实现回退到无 fencing 的 assign；子类应覆盖以提供真正的 fencing。
        """
        return True, self.assign(task, instance_ids)

    def unassign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        """带 epoch 的 CAS 写入：仅当当前 Leader epoch 匹配时才写入。"""
        return True, self.unassign(task, instance_ids)

    # --------------------------------------------------------- instances
    @abstractmethod
    def heartbeat(self, info: InstanceInfo, ttl: float) -> None: ...

    @abstractmethod
    def list_instances(self) -> builtins.list[InstanceInfo]: ...

    @abstractmethod
    def get_instance(self, instance_id: str) -> InstanceInfo | None: ...

    # ------------------------------------------------------------ leader
    @abstractmethod
    def acquire_leader(self, instance_id: str, ttl_ms: int) -> bool: ...

    def acquire_leader_with_epoch(
        self, instance_id: str, ttl_ms: int
    ) -> tuple[bool, int]:
        """原子抢 Leader + 递增 epoch。默认实现回退到无 epoch 的 acquire。"""
        ok = self.acquire_leader(instance_id, ttl_ms)
        return ok, 0

    @abstractmethod
    def renew_leader(self, instance_id: str, ttl_ms: int) -> bool: ...

    @abstractmethod
    def get_leader(self) -> str | None: ...

    def get_leader_epoch(self) -> int:
        """返回当前 Leader epoch；无 Leader 时返回 0。"""
        return 0

    @abstractmethod
    def release_leader(self, instance_id: str) -> bool: ...

    # ------------------------------------------------------ slot / fence
    @abstractmethod
    def incr_fencing(self, task: str) -> int: ...

    @abstractmethod
    def acquire_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool: ...

    @abstractmethod
    def renew_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool: ...

    @abstractmethod
    def release_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
    ) -> bool: ...

    # ---------------------------------------------------------- observed
    @abstractmethod
    def report_observed(self, obs: ObservedState, ttl: float) -> None: ...

    @abstractmethod
    def get_observed(self, instance_id: str, task: str) -> ObservedState | None: ...

    @abstractmethod
    def list_observed(self, task: str) -> builtins.list[ObservedState]: ...

    # ------------------------------------------------------------ events
    @abstractmethod
    def publish(self, event: dict) -> None: ...

    @abstractmethod
    def subscribe(self, callback: EventCallback) -> None: ...

    def close(self) -> None:  # noqa: B027
        """释放资源（连接 / 订阅线程）。默认空实现。"""


# ======================================================================
# 内存实现（单机回退 + 测试）
# ======================================================================
class MemoryDesiredStateStore(DesiredStateStore):
    """进程内存储，TTL 用过期时间戳模拟。线程安全。"""

    def __init__(self, *, prefix: str = "te") -> None:
        self._prefix = prefix
        self._lock = threading.RLock()
        self._desired: dict[str, DesiredState] = {}
        self._assign: dict[str, set[str]] = {}
        self._instances: dict[
            str, tuple[InstanceInfo, float]
        ] = {}  # id → (info, expire_at)
        self._leader: tuple[str, float] | None = None  # (holder, expire_at)
        self._leader_epoch: int = 0  # 单调递增的 Leader epoch（fencing）
        self._locks: dict[str, tuple[int, float]] = {}  # key → (fencing, expire_at)
        self._fencing: dict[str, int] = {}
        self._observed: dict[
            str, tuple[ObservedState, float]
        ] = {}  # key → (obs, expire_at)
        self._subscribers: builtins.list[EventCallback] = []

    # ---- 内部 TTL 辅助 ------------------------------------------------
    def _expired(self, expire_at: float) -> bool:
        return expire_at <= time.time()

    def _k(self, *parts: str) -> str:
        return ":".join((self._prefix, *parts))

    # ----------------------------------------------------------- desired
    def get(self, task: str) -> DesiredState | None:
        with self._lock:
            return self._desired.get(task)

    def list(self) -> builtins.list[DesiredState]:
        with self._lock:
            # 全部返回，status 过滤由调用方做（stopped 记录保留用于审计/回滚）
            return list(self._desired.values())

    def put_cas(
        self,
        desired: DesiredState,
        expected_generation: int,
    ) -> tuple[bool, int, DesiredState | None]:
        desired.validate()
        with self._lock:
            cur = self._desired.get(desired.task)
            cur_gen = cur.generation if cur is not None else 0
            if cur_gen != expected_generation:
                return False, cur_gen, cur
            desired.generation = cur_gen + 1
            desired.updated_at = time.time()
            # 保留不可变字段语义：写一份副本
            import copy as _copy

            stored = _copy.deepcopy(desired)
            self._desired[desired.task] = stored
            self.publish(
                CoordEvent.make(
                    CoordEvent.DESIRED_CHANGED,
                    task=desired.task,
                    generation=stored.generation,
                )
            )
            return True, stored.generation, stored

    def delete(self, task: str) -> bool:
        with self._lock:
            existed = task in self._desired
            self._desired.pop(task, None)
            self._assign.pop(task, None)
            return existed

    # -------------------------------------------------------- assignment
    def get_assignment(self, task: str) -> set[str]:
        with self._lock:
            return set(self._assign.get(task, set()))

    def assign(self, task: str, instance_ids: builtins.list[str]) -> set[str]:
        with self._lock:
            s = self._assign.setdefault(task, set())
            s.update(instance_ids)
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
            return set(s)

    def unassign(self, task: str, instance_ids: builtins.list[str]) -> set[str]:
        with self._lock:
            s = self._assign.get(task)
            if s is None:
                return set()
            s.difference_update(instance_ids)
            if not s:
                self._assign.pop(task, None)
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
            return set(s)

    def unassign_instance_all(self, instance_id: str) -> builtins.list[str]:
        with self._lock:
            affected: builtins.list[str] = []
            for task in list(self._assign.keys()):
                if instance_id in self._assign[task]:
                    self._assign[task].discard(instance_id)
                    if not self._assign[task]:
                        self._assign.pop(task, None)
                    affected.append(task)
                    self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
            return affected

    # -------------------------------------------------- assignment (fenced)
    def assign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        with self._lock:
            if epoch != self._leader_epoch:
                return False, set(self._assign.get(task, set()))
            s = self._assign.setdefault(task, set())
            s.update(instance_ids)
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
            return True, set(s)

    def unassign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        with self._lock:
            if epoch != self._leader_epoch:
                return False, set(self._assign.get(task, set()))
            s = self._assign.get(task)
            if s is None:
                return True, set()
            s.difference_update(instance_ids)
            if not s:
                self._assign.pop(task, None)
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
            return True, set(s)

    # --------------------------------------------------------- instances
    def heartbeat(self, info: InstanceInfo, ttl: float) -> None:
        info.last_seen = time.time()
        with self._lock:
            self._instances[info.instance_id] = (info, time.time() + ttl)

    def list_instances(self) -> builtins.list[InstanceInfo]:
        with self._lock:
            now = time.time()
            alive = [info for info, exp in self._instances.values() if exp > now]
            # 清理过期
            for iid in [k for k, (_, exp) in self._instances.items() if exp <= now]:
                self._instances.pop(iid, None)
            return alive

    def get_instance(self, instance_id: str) -> InstanceInfo | None:
        with self._lock:
            entry = self._instances.get(instance_id)
            if entry is None or self._expired(entry[1]):
                self._instances.pop(instance_id, None)
                return None
            return entry[0]

    # ------------------------------------------------------------ leader
    def acquire_leader(self, instance_id: str, ttl_ms: int) -> bool:
        with self._lock:
            if self._leader is not None and not self._expired(self._leader[1]):
                return False
            self._leader = (instance_id, time.time() + ttl_ms / 1000.0)
            self._leader_epoch += 1  # 每次新 Leader 上任递增 epoch
            return True

    def acquire_leader_with_epoch(
        self, instance_id: str, ttl_ms: int
    ) -> tuple[bool, int]:
        """原子抢 Leader + 递增 epoch。返回 (是否成功, epoch)。"""
        with self._lock:
            if self._leader is not None and not self._expired(self._leader[1]):
                return False, self._leader_epoch
            self._leader = (instance_id, time.time() + ttl_ms / 1000.0)
            self._leader_epoch += 1
            return True, self._leader_epoch

    def renew_leader(self, instance_id: str, ttl_ms: int) -> bool:
        with self._lock:
            if self._leader is None or self._leader[0] != instance_id:
                return False
            if self._expired(self._leader[1]):
                self._leader = None
                return False
            self._leader = (instance_id, time.time() + ttl_ms / 1000.0)
            return True

    def get_leader(self) -> str | None:
        with self._lock:
            if self._leader is None or self._expired(self._leader[1]):
                self._leader = None
                return None
            return self._leader[0]

    def get_leader_epoch(self) -> int:
        """返回当前 Leader epoch；无 Leader 时返回 0。"""
        with self._lock:
            if self._leader is None or self._expired(self._leader[1]):
                return 0
            return self._leader_epoch

    def release_leader(self, instance_id: str) -> bool:
        with self._lock:
            if self._leader is not None and self._leader[0] == instance_id:
                self._leader = None
                return True
            return False

    # ------------------------------------------------------ slot / fence
    def incr_fencing(self, task: str) -> int:
        with self._lock:
            self._fencing[task] = self._fencing.get(task, 0) + 1
            return self._fencing[task]

    def acquire_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool:
        key = self._k("lock", task, instance_id)
        with self._lock:
            entry = self._locks.get(key)
            if entry is not None and not self._expired(entry[1]):
                return False
            self._locks[key] = (fencing_token, time.time() + ttl_ms / 1000.0)
            return True

    def renew_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool:
        key = self._k("lock", task, instance_id)
        with self._lock:
            entry = self._locks.get(key)
            if entry is None or entry[0] != fencing_token:
                return False
            if self._expired(entry[1]):
                self._locks.pop(key, None)
                return False
            self._locks[key] = (fencing_token, time.time() + ttl_ms / 1000.0)
            return True

    def release_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
    ) -> bool:
        key = self._k("lock", task, instance_id)
        with self._lock:
            entry = self._locks.get(key)
            if entry is not None and entry[0] == fencing_token:
                self._locks.pop(key, None)
                return True
            return False

    # ---------------------------------------------------------- observed
    def report_observed(self, obs: ObservedState, ttl: float) -> None:
        obs.heartbeat = time.time()
        key = self._k("observed", obs.instance_id, obs.task)
        with self._lock:
            self._observed[key] = (obs, time.time() + ttl)

    def get_observed(self, instance_id: str, task: str) -> ObservedState | None:
        key = self._k("observed", instance_id, task)
        with self._lock:
            entry = self._observed.get(key)
            if entry is None or self._expired(entry[1]):
                self._observed.pop(key, None)
                return None
            return entry[0]

    def list_observed(self, task: str) -> builtins.list[ObservedState]:
        suffix = ":" + task
        with self._lock:
            out: builtins.list[ObservedState] = []
            now = time.time()
            for key, (obs, exp) in list(self._observed.items()):
                if exp <= now:
                    self._observed.pop(key, None)
                    continue
                if key.endswith(suffix):
                    out.append(obs)
            return out

    # ------------------------------------------------------------ events
    def publish(self, event: dict) -> None:
        with self._lock:
            subs = list(self._subscribers)
        for cb in subs:
            try:
                cb(event)
            except Exception:
                logger.exception("memory store event callback failed")

    def subscribe(self, callback: EventCallback) -> None:
        with self._lock:
            self._subscribers.append(callback)

    def close(self) -> None:
        with self._lock:
            self._subscribers.clear()


# ======================================================================
# Redis 实现（生产）
# ======================================================================
# Lua: CAS 写 desired。KEYS[1]=desired key；ARGV[1]=expected gen；
# ARGV[2..] = 交替 field/value（不含 generation）。
_LUA_CAS_PUT = """
local expected = tonumber(ARGV[1])
local cur = tonumber(redis.call('HGET', KEYS[1], 'generation') or '0')
if cur == expected then
  redis.call('HSET', KEYS[1], unpack(ARGV, 2))
  redis.call('HSET', KEYS[1], 'generation', cur + 1)
  return {1, cur + 1}
else
  return {0, cur}
end
"""

# Lua: 持有者校验后续约。KEYS[1]=key；ARGV[1]=holder；ARGV[2]=ttl_ms
_LUA_RENEW = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
  return 1
else
  return 0
end
"""

# Lua: 持有者校验后删除。KEYS[1]=key；ARGV[1]=holder
_LUA_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  redis.call('DEL', KEYS[1])
  return 1
else
  return 0
end
"""

# Lua: 原子抢 Leader + 递增 epoch。KEYS[1]=leader key；KEYS[2]=epoch key；
# ARGV[1]=instance_id；ARGV[2]=ttl_ms
_LUA_ACQUIRE_LEADER_WITH_EPOCH = """
if redis.call('SET', KEYS[1], ARGV[1], 'NX', 'PX', ARGV[2]) then
  local epoch = redis.call('INCR', KEYS[2])
  return {1, epoch}
else
  return {0, 0}
end
"""

# Lua: 带 epoch 的 assignment 写入。KEYS[1]=assign key；KEYS[2]=epoch key；
# ARGV[1]=expected epoch；ARGV[2..]=instance_ids
_LUA_ASSIGN_WITH_EPOCH = """
local epoch = redis.call('GET', KEYS[2]) or '0'
if epoch ~= ARGV[1] then
  return {0, 'epoch mismatch'}
end
for i = 2, #ARGV do
  redis.call('SADD', KEYS[1], ARGV[i])
end
return {1, 'ok'}
"""

# Lua: 带 epoch 的 unassign 写入。同上但 SREM
_LUA_UNASSIGN_WITH_EPOCH = """
local epoch = redis.call('GET', KEYS[2]) or '0'
if epoch ~= ARGV[1] then
  return {0, 'epoch mismatch'}
end
for i = 2, #ARGV do
  redis.call('SREM', KEYS[1], ARGV[i])
end
return {1, 'ok'}
"""


class RedisDesiredStateStore(DesiredStateStore):
    """Redis 实现。Lua 保证 CAS / 续约 / 释放的原子性。

    所有方法在 Redis 不可用时会抛出 ``redis.RedisError``，由调用方
    （Agent/Leader 循环 / API handler）捕获后按"下次重试"处理——
    对账是幂等的，瞬时故障不会破坏一致性。
    """

    def __init__(
        self,
        redis_url: str = "redis://localhost:6379/0",
        *,
        prefix: str = "te",
        redis_client: Any = None,
    ) -> None:
        try:
            import redis  # 延迟导入：core 保持零硬依赖
        except ImportError as exc:
            raise RuntimeError(
                "coordination mode requires the redis client; "
                "install it with `pip install redis`"
            ) from exc
        self._redis = redis_client or redis.Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=5.0,
            socket_timeout=3.0,
        )
        self._prefix = prefix
        self._events_channel = f"{prefix}:events"

        self._cas_put = self._redis.register_script(_LUA_CAS_PUT)
        self._renew = self._redis.register_script(_LUA_RENEW)
        self._release = self._redis.register_script(_LUA_RELEASE)
        self._acquire_leader_with_epoch = self._redis.register_script(
            _LUA_ACQUIRE_LEADER_WITH_EPOCH
        )
        self._assign_with_epoch = self._redis.register_script(_LUA_ASSIGN_WITH_EPOCH)
        self._unassign_with_epoch = self._redis.register_script(
            _LUA_UNASSIGN_WITH_EPOCH
        )

        self._subscribers: builtins.list[EventCallback] = []
        self._sub_lock = threading.RLock()
        self._sub_thread: threading.Thread | None = None
        self._sub_stop = threading.Event()
        self._sub_ready = threading.Event()  # 订阅连接建立后置位（subscribe 同步等待）
        self._closed = False

    def _k(self, *parts: str) -> str:
        return ":".join((self._prefix, *parts))

    def _scan_keys(self, match: str) -> builtins.list[str]:
        return list(self._redis.scan_iter(match=match, count=100))

    # ----------------------------------------------------------- desired
    def get(self, task: str) -> DesiredState | None:
        raw = self._redis.hgetall(self._k("desired", task))
        if not raw:
            return None
        return DesiredState.from_dict(raw)

    def list(self) -> builtins.list[DesiredState]:
        out: builtins.list[DesiredState] = []
        for key in self._scan_keys(self._k("desired", "*")):
            raw = self._redis.hgetall(key)
            if raw:
                try:
                    out.append(DesiredState.from_dict(raw))
                except Exception:
                    logger.warning("coordination: skip malformed desired %s", key)
        return out

    def put_cas(
        self,
        desired: DesiredState,
        expected_generation: int,
    ) -> tuple[bool, int, DesiredState | None]:
        desired.validate()
        fields: builtins.list[str] = []
        for k, v in desired.to_dict().items():
            if k == "generation":
                continue
            fields.append(k)
            fields.append("" if v is None else str(v))
        key = self._k("desired", desired.task)
        res = self._cas_put(keys=[key], args=[str(expected_generation), *fields])
        ok = bool(int(res[0]))
        new_gen = int(res[1])
        if ok:
            stored = self.get(desired.task)
            self.publish(
                CoordEvent.make(
                    CoordEvent.DESIRED_CHANGED,
                    task=desired.task,
                    generation=new_gen,
                )
            )
            return True, new_gen, stored
        return False, new_gen, self.get(desired.task)

    def delete(self, task: str) -> bool:
        pipe = self._redis.pipeline()
        pipe.delete(self._k("desired", task))
        pipe.delete(self._k("assign", task))
        res = pipe.execute()
        return bool(res[0])

    # -------------------------------------------------------- assignment
    def get_assignment(self, task: str) -> set[str]:
        return cast(set[str], self._redis.smembers(self._k("assign", task)))

    def assign(self, task: str, instance_ids: builtins.list[str]) -> set[str]:
        if not instance_ids:
            return self.get_assignment(task)
        key = self._k("assign", task)
        self._redis.sadd(key, *instance_ids)
        self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
        return cast(set[str], self._redis.smembers(key))

    def unassign(self, task: str, instance_ids: builtins.list[str]) -> set[str]:
        if not instance_ids:
            return self.get_assignment(task)
        key = self._k("assign", task)
        self._redis.srem(key, *instance_ids)
        self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
        return cast(set[str], self._redis.smembers(key))

    def unassign_instance_all(self, instance_id: str) -> builtins.list[str]:
        affected: builtins.list[str] = []
        for key in self._scan_keys(self._k("assign", "*")):
            if self._redis.srem(key, instance_id):
                task = key[len(self._k("assign", "")) :]
                affected.append(task)
                self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
        return affected

    # -------------------------------------------------- assignment (fenced)
    def assign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        if not instance_ids:
            return True, self.get_assignment(task)
        res = self._assign_with_epoch(
            keys=[self._k("assign", task), self._k("leader_epoch")],
            args=[str(epoch), *instance_ids],
        )
        ok = bool(int(res[0]))
        if ok:
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
        return ok, self.get_assignment(task)

    def unassign_with_epoch(
        self, task: str, instance_ids: builtins.list[str], epoch: int
    ) -> tuple[bool, set[str]]:
        if not instance_ids:
            return True, self.get_assignment(task)
        res = self._unassign_with_epoch(
            keys=[self._k("assign", task), self._k("leader_epoch")],
            args=[str(epoch), *instance_ids],
        )
        ok = bool(int(res[0]))
        if ok:
            self.publish(CoordEvent.make(CoordEvent.ASSIGN_CHANGED, task=task))
        return ok, self.get_assignment(task)

    # --------------------------------------------------------- instances
    def heartbeat(self, info: InstanceInfo, ttl: float) -> None:
        info.last_seen = time.time()
        self._redis.set(
            self._k("instances", info.instance_id),
            json.dumps(info.to_dict(), ensure_ascii=False),
            px=int(ttl * 1000),
        )

    def list_instances(self) -> builtins.list[InstanceInfo]:
        out: builtins.list[InstanceInfo] = []
        for key in self._scan_keys(self._k("instances", "*")):
            raw = self._redis.get(key)
            if raw:
                try:
                    out.append(InstanceInfo.from_dict(json.loads(raw)))
                except Exception:
                    logger.warning("coordination: skip malformed instance %s", key)
        return out

    def get_instance(self, instance_id: str) -> InstanceInfo | None:
        raw = self._redis.get(self._k("instances", instance_id))
        if not raw:
            return None
        return InstanceInfo.from_dict(json.loads(raw))

    # ------------------------------------------------------------ leader
    def acquire_leader(self, instance_id: str, ttl_ms: int) -> bool:
        return bool(
            self._redis.set(
                self._k("leader"),
                instance_id,
                nx=True,
                px=ttl_ms,
            )
        )

    def acquire_leader_with_epoch(
        self, instance_id: str, ttl_ms: int
    ) -> tuple[bool, int]:
        """原子抢 Leader + 递增 epoch。返回 (是否成功, epoch)。"""
        res = self._acquire_leader_with_epoch(
            keys=[self._k("leader"), self._k("leader_epoch")],
            args=[instance_id, str(ttl_ms)],
        )
        return bool(int(res[0])), int(res[1])

    def renew_leader(self, instance_id: str, ttl_ms: int) -> bool:
        return bool(
            self._renew(
                keys=[self._k("leader")],
                args=[instance_id, str(ttl_ms)],
            )
        )

    def get_leader(self) -> str | None:
        return cast(str | None, self._redis.get(self._k("leader")))

    def get_leader_epoch(self) -> int:
        """返回当前 Leader epoch；无 Leader 时返回 0。"""
        raw = self._redis.get(self._k("leader_epoch"))
        return int(raw) if raw else 0

    def release_leader(self, instance_id: str) -> bool:
        return bool(self._release(keys=[self._k("leader")], args=[instance_id]))

    # ------------------------------------------------------ slot / fence
    def incr_fencing(self, task: str) -> int:
        return int(self._redis.incr(self._k("fencing", task)))

    def acquire_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool:
        return bool(
            self._redis.set(
                self._k("lock", task, instance_id),
                str(fencing_token),
                nx=True,
                px=ttl_ms,
            )
        )

    def renew_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
        ttl_ms: int,
    ) -> bool:
        return bool(
            self._renew(
                keys=[self._k("lock", task, instance_id)],
                args=[str(fencing_token), str(ttl_ms)],
            )
        )

    def release_slot_lock(
        self,
        task: str,
        instance_id: str,
        fencing_token: int,
    ) -> bool:
        return bool(
            self._release(
                keys=[self._k("lock", task, instance_id)],
                args=[str(fencing_token)],
            )
        )

    # ---------------------------------------------------------- observed
    def report_observed(self, obs: ObservedState, ttl: float) -> None:
        obs.heartbeat = time.time()
        key = self._k("observed", obs.instance_id, obs.task)
        fields = {k: ("" if v is None else str(v)) for k, v in obs.to_dict().items()}
        pipe = self._redis.pipeline()
        pipe.hset(key, mapping=fields)
        pipe.pexpire(key, int(ttl * 1000))
        pipe.execute()

    def get_observed(self, instance_id: str, task: str) -> ObservedState | None:
        raw = self._redis.hgetall(self._k("observed", instance_id, task))
        if not raw:
            return None
        return ObservedState.from_dict(raw)

    def list_observed(self, task: str) -> builtins.list[ObservedState]:
        out: builtins.list[ObservedState] = []
        for key in self._scan_keys(self._k("observed", "*", task)):
            raw = self._redis.hgetall(key)
            if raw:
                try:
                    out.append(ObservedState.from_dict(raw))
                except Exception:
                    logger.warning("coordination: skip malformed observed %s", key)
        return out

    # ------------------------------------------------------------ events
    def publish(self, event: dict) -> None:
        try:
            self._redis.publish(
                self._events_channel, json.dumps(event, ensure_ascii=False)
            )
        except Exception:
            logger.warning("coordination: publish event failed", exc_info=True)

    def subscribe(self, callback: EventCallback) -> None:
        with self._sub_lock:
            self._subscribers.append(callback)
            if self._sub_thread is None:
                self._start_subscriber()
        # 首次订阅：等连接建立，确保 subscribe 返回后的 publish 不丢（事件仍是 best-effort）
        if not self._sub_ready.is_set():
            self._sub_ready.wait(timeout=3.0)

    def _start_subscriber(self) -> None:
        self._sub_thread = threading.Thread(
            target=self._sub_loop,
            name="coord-sub",
            daemon=True,
        )
        self._sub_thread.start()

    def _sub_loop(self) -> None:
        import redis as _redis

        while not self._sub_stop.is_set():
            try:
                ps = self._redis.pubsub()
                ps.subscribe(self._events_channel)
                self._sub_ready.set()
                while not self._sub_stop.is_set():
                    msg = ps.get_message(
                        ignore_subscribe_messages=True,
                        timeout=1.0,
                    )
                    if msg and msg.get("type") == "message":
                        try:
                            event = json.loads(msg["data"])
                        except (TypeError, ValueError):
                            logger.debug(
                                "coord: invalid event payload ignored on %s",
                                self._events_channel,
                            )
                            continue
                        with self._sub_lock:
                            subs = list(self._subscribers)
                        for cb in subs:
                            try:
                                cb(event)
                            except Exception:
                                logger.exception("coord event callback failed")
            except _redis.RedisError:
                if self._sub_stop.is_set():
                    break
                time.sleep(1.0)  # 重连退避
            except Exception:
                # close() 关连接会让阻塞中的 get_message 抛 Bad file descriptor；
                # 停机期间属于预期，直接退出，别在日志里刷 traceback。
                if self._sub_stop.is_set():
                    break
                logger.exception("coord subscriber crashed")
                time.sleep(1.0)

    def close(self) -> None:
        self._closed = True
        self._sub_stop.set()
        # 先让订阅线程自行退出（get_message 有 1s 超时），再关连接，
        # 避免在阻塞读上强行关 socket。
        t = self._sub_thread
        if t is not None and t is not threading.current_thread():
            t.join(2.5)
        try:
            self._redis.close()
        except Exception:
            logger.warning("coordination: close redis client failed", exc_info=True)


# ======================================================================
# 工厂
# ======================================================================
def make_store(
    *,
    redis_url: str | None = None,
    prefix: str = "te",
    redis_client: object | None = None,
) -> DesiredStateStore:
    """根据是否提供 Redis 选择实现。"""
    if redis_url or redis_client is not None:
        return RedisDesiredStateStore(
            redis_url=redis_url or "redis://localhost:6379/0",
            prefix=prefix,
            redis_client=redis_client,
        )
    return MemoryDesiredStateStore(prefix=prefix)
