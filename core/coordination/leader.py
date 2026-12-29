"""Leader 协调器 — 协调面的唯一写入者。

多个实例中只有持有 ``te:leader`` 租约的那个运行对账逻辑，职责：

  1. **租约选举** — ``SET NX PX`` 抢锁，周期续约；失约立即停止写入（防脑裂）
  2. **副本分配** — 对每个 active 任务，把 ``te:assign:{task}`` 收敛到 ``replicas``
  3. **负载均衡** — 优先分配给当前负载最低且有余量（capacity）的实例
  4. **失联接管** — 心跳 TTL 过期的实例从所有分配中剔除，任务由其它实例接管
  5. **滚动升级** — 检测到 observed.version ≠ desired.version 时，
     先 surge 一个新版本实例，ready 后再摘除旧版本（maxSurge，默认 1）

Leader **只写 assignment / desired，不直接操作远端进程**；实例的启停由各自 Agent 完成，
保证协调面与数据面解耦。所有写操作幂等，重复对账不产生副作用。
"""

from __future__ import annotations

import logging
import time
from typing import Any

from task_engine.core.coordination._lifecycle import BackgroundService
from task_engine.core.coordination.models import (
    OBS_RUNNING,
    TASK_STATUS_ACTIVE,
    CoordEvent,
    DesiredState,
)
from task_engine.core.coordination.store import DesiredStateStore

logger = logging.getLogger(__name__)


class LeaderReconciler(BackgroundService):
    """Leader 租约 + 分配对账。"""

    name = "coord_leader"

    def __init__(
        self,
        *,
        store: DesiredStateStore,
        instance_id: str,
        interval: float = 2.0,
        lease_ttl_ms: int = 10000,
        max_surge: int = 1,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            name=f"coord_leader:{instance_id}", interval=interval, **kwargs
        )
        self._store = store
        self._instance_id = instance_id
        self._lease_ttl_ms = lease_ttl_ms
        self._max_surge = max(1, int(max_surge))

        self._is_leader = False
        self._leader_since = 0.0
        self._leader_epoch = 0  # 当前 Leader epoch（fencing）
        self._reconcile_count = 0
        self._last_reconcile = 0.0

        try:
            self._store.subscribe(self._on_event)
        except Exception:
            logger.warning("leader: event subscribe unavailable, polling only")

    # ---------------------------------------------------------------- 属性
    @property
    def is_leader(self) -> bool:
        return self._is_leader

    def snapshot(self) -> dict:
        snap = super().snapshot()
        snap.update(
            {
                "is_leader": self._is_leader,
                "leader_since": self._leader_since,
                "reconcile_count": self._reconcile_count,
                "lease_ttl_ms": self._lease_ttl_ms,
            }
        )
        return snap

    # ---------------------------------------------------------------- 事件
    def _on_event(self, event: dict) -> None:
        if event.get("type") in (
            CoordEvent.DESIRED_CHANGED,
            CoordEvent.ASSIGN_CHANGED,
            CoordEvent.INSTANCE_CHANGED,
        ):
            self.wake()

    # ---------------------------------------------------------------- 主循环
    def run_once(self) -> None:
        try:
            if not self._maintain_lease():
                if self._is_leader:
                    logger.warning(
                        "leader %s lost lease, stepping down", self._instance_id
                    )
                self._is_leader = False
                return
            if not self._is_leader:
                self._is_leader = True
                self._leader_since = time.time()
                logger.info("leader %s acquired lease", self._instance_id)
            self._reap_dead_instances()
            self._reconcile_assignments()
            self._reconcile_count += 1
            self._last_reconcile = time.time()
        except Exception:
            logger.exception("leader %s reconcile error", self._instance_id)

    # -------------------------------------------------------------- 租约
    def _maintain_lease(self) -> bool:
        store = self._store
        if self._is_leader:
            try:
                if store.renew_leader(self._instance_id, self._lease_ttl_ms):
                    # 续约成功，epoch 不变
                    return True
            except Exception:
                logger.exception("leader: renew lease failed")
                return False
        # 未持约 → 尝试抢（带 epoch）
        try:
            if hasattr(store, "acquire_leader_with_epoch"):
                ok, epoch = store.acquire_leader_with_epoch(
                    self._instance_id, self._lease_ttl_ms
                )
                if ok:
                    self._leader_epoch = epoch
                return ok
            # 回退到无 epoch 的 acquire（兼容旧 store）
            return store.acquire_leader(self._instance_id, self._lease_ttl_ms)
        except Exception:
            logger.warning(
                "leader: acquire lease failed (store unavailable)",
                exc_info=True,
            )
            return False

    # -------------------------------------------------------- 失联实例回收
    def _reap_dead_instances(self) -> None:
        """从所有任务分配中剔除心跳过期的实例。"""
        store = self._store
        try:
            alive = {i.instance_id for i in store.list_instances()}
        except Exception:
            logger.exception("leader: list_instances failed")
            return
        try:
            desired_list = store.list()
        except Exception:
            logger.warning("leader: list desired failed", exc_info=True)
            return
        for d in desired_list:
            try:
                assigned = store.get_assignment(d.task)
            except Exception:
                logger.warning(
                    "leader: get_assignment %s failed in reaper",
                    d.task,
                    exc_info=True,
                )
                continue
            dead = assigned - alive
            if dead:
                logger.info(
                    "leader: reaping dead instances %s from %s",
                    dead,
                    d.task,
                )
                try:
                    ok, _ = store.unassign_with_epoch(
                        d.task, list(dead), self._leader_epoch
                    )
                    if not ok:
                        logger.warning(
                            "leader: reap dead %s rejected by epoch fencing", d.task
                        )
                        self._is_leader = False
                        return
                except Exception:
                    logger.exception("leader: unassign dead failed for %s", d.task)

    # ---------------------------------------------------------- 分配对账
    def _reconcile_assignments(self) -> None:
        store = self._store
        try:
            instances = store.list_instances()
            desired_list = store.list()
        except Exception:
            logger.exception("leader: fetch state failed")
            return

        if not instances:
            return

        alive_ids = [i.instance_id for i in instances]
        capacity = {i.instance_id: max(1, i.capacity) for i in instances}

        # 当前各实例的负载（分配数）
        load: dict[str, int] = dict.fromkeys(alive_ids, 0)
        active_desired = [d for d in desired_list if d.status == TASK_STATUS_ACTIVE]
        for d in active_desired:
            try:
                for iid in store.get_assignment(d.task):
                    load[iid] = load.get(iid, 0) + 1
            except Exception:
                logger.warning(
                    "leader: get_assignment %s failed during load count",
                    d.task,
                    exc_info=True,
                )

        for d in active_desired:
            self._reconcile_one(d, alive_ids, capacity, load)

    def _reconcile_one(
        self,
        desired: DesiredState,
        alive_ids: list[str],
        capacity: dict[str, int],
        load: dict[str, int],
    ) -> None:
        task = desired.task
        target = max(1, int(desired.replicas))
        assigned = self._assigned_alive(task, alive_ids)
        if assigned is None:
            return
        observed = self._observed_for(task)
        running_new, old, rolling = self._classify_versions(
            desired.version, assigned, observed, target
        )

        changed = False
        for result in (
            self._reconcile_assign(
                desired, assigned, alive_ids, capacity, load, target
            ),
            self._reconcile_surge(
                task,
                alive_ids,
                assigned,
                capacity,
                load,
                target,
                old,
                running_new,
                rolling,
            ),
            self._reconcile_drain_old(task, assigned, load, target, old, running_new),
            self._reconcile_scale_down(task, assigned, load, target, old, rolling),
        ):
            if result is None:
                return  # epoch fencing 拒绝：已清 _is_leader，停止本轮
            changed = changed or result
        if changed:
            self.wake()  # 立即再对一轮，加速收敛

    def _assigned_alive(self, task: str, alive_ids: list[str]) -> set[str] | None:
        try:
            assigned_all = self._store.get_assignment(task)
        except Exception:
            logger.warning(
                "leader: get_assignment %s failed in reconcile",
                task,
                exc_info=True,
            )
            return None
        return assigned_all & set(alive_ids)

    def _observed_for(self, task: str) -> list[Any]:
        try:
            return self._store.list_observed(task)
        except Exception:
            logger.warning(
                "leader: list_observed %s failed in reconcile",
                task,
                exc_info=True,
            )
            return []

    @staticmethod
    def _classify_versions(
        desired_version: Any,
        assigned: set[str],
        observed: list[Any],
        target: int,
    ) -> tuple[set[str], set[str], bool]:
        obs_by_inst = {o.instance_id: o for o in observed}
        running_new = {
            iid
            for iid in assigned
            if (o := obs_by_inst.get(iid)) is not None
            and o.version == desired_version
            and o.status == OBS_RUNNING
        }
        # 真正的"旧版本"：观测到在跑、但版本不同。
        # ⚠ 不能把"已分配但尚未上报"的实例算作旧版本——那只是启动中的 pending，
        #   否则会对新鲜分配触发 surge，再被超额缩容摘掉，形成 assign/unassign 抖动。
        old = {
            iid
            for iid in assigned
            if (o := obs_by_inst.get(iid)) is not None
            and o.status == OBS_RUNNING
            and o.version != desired_version
        }
        rolling = bool(old) and len(running_new) < target
        return running_new, old, rolling

    def _reconcile_assign(
        self,
        desired: DesiredState,
        assigned: set[str],
        alive_ids: list[str],
        capacity: dict[str, int],
        load: dict[str, int],
        target: int,
    ) -> bool | None:
        """副本不足时补分配；None 表示 epoch fencing 失败。"""
        if len(assigned) >= target:
            return False
        need = target - len(assigned)
        candidates = self._pick_candidates(alive_ids, assigned, capacity, load, need)
        if not candidates:
            return False
        logger.info(
            "leader: assign %s -> %s (need %d, have %d)",
            desired.task,
            candidates,
            need,
            len(assigned),
        )
        ok, _ = self._store.assign_with_epoch(
            desired.task, candidates, self._leader_epoch
        )
        if not ok:
            logger.warning(
                "leader: assign %s rejected by epoch fencing (epoch=%d)",
                desired.task,
                self._leader_epoch,
            )
            self._is_leader = False  # epoch 不匹配 → 不再是 Leader
            return None
        for candidate in candidates:
            load[candidate] = load.get(candidate, 0) + 1
        assigned.update(candidates)
        return True

    def _reconcile_surge(
        self,
        task: str,
        alive_ids: list[str],
        assigned: set[str],
        capacity: dict[str, int],
        load: dict[str, int],
        target: int,
        old: set[str],
        running_new: set[str],
        rolling: bool,
    ) -> bool | None:
        """滚动升级 surge：确有旧版本在跑且新版本就绪不足 → 临时加一个。"""
        if not rolling or len(assigned) >= target + self._max_surge:
            return False
        surge = self._pick_candidates(alive_ids, assigned, capacity, load, 1)
        if not surge:
            return False
        logger.info(
            "leader: rolling surge %s -> %s (old=%s, ready_new=%d/%d)",
            task,
            surge,
            old,
            len(running_new),
            target,
        )
        ok, _ = self._store.assign_with_epoch(task, surge, self._leader_epoch)
        if not ok:
            logger.warning("leader: surge assign %s rejected by epoch fencing", task)
            self._is_leader = False
            return None
        for candidate in surge:
            load[candidate] = load.get(candidate, 0) + 1
        assigned.update(surge)
        return True

    def _reconcile_drain_old(
        self,
        task: str,
        assigned: set[str],
        load: dict[str, int],
        target: int,
        old: set[str],
        running_new: set[str],
    ) -> bool | None:
        """新版本已达标时摘除所有旧版本实例。"""
        if not old or len(running_new) < target:
            return False
        logger.info(
            "leader: drain old versions %s from %s (ready_new=%d/%d)",
            old,
            task,
            len(running_new),
            target,
        )
        ok, _ = self._store.unassign_with_epoch(task, list(old), self._leader_epoch)
        if not ok:
            logger.warning("leader: unassign old %s rejected by epoch fencing", task)
            self._is_leader = False
            return None
        for iid in old:
            load[iid] = max(0, load.get(iid, 0) - 1)
        assigned -= old
        return True

    def _reconcile_scale_down(
        self,
        task: str,
        assigned: set[str],
        load: dict[str, int],
        target: int,
        old: set[str],
        rolling: bool,
    ) -> bool | None:
        """副本超额时缩容（优先摘旧版本，再摘负载最高的）；滚动窗口内不动。"""
        # 滚动窗口内不动：target+max_surge 是 surge 的预期状态，提前摘会把新分配踢掉又重来。
        if rolling or len(assigned) <= target:
            return False
        excess_n = len(assigned) - target
        pool = list(old) + sorted(
            [i for i in assigned if i not in old],
            key=lambda i: (-load.get(i, 0), i),
        )
        drain = pool[:excess_n]
        if not drain:
            return False
        logger.info(
            "leader: scale down %s, drain %s (have %d, target %d)",
            task,
            drain,
            len(assigned),
            target,
        )
        ok, _ = self._store.unassign_with_epoch(task, drain, self._leader_epoch)
        if not ok:
            logger.warning("leader: scale down %s rejected by epoch fencing", task)
            self._is_leader = False
            return None
        for iid in drain:
            load[iid] = max(0, load.get(iid, 0) - 1)
        return True

    @staticmethod
    def _pick_candidates(
        alive_ids: list[str],
        assigned: set[str],
        capacity: dict[str, int],
        load: dict[str, int],
        n: int,
    ) -> list[str]:
        """选负载最低、有余量的未分配实例。"""
        free = [
            iid
            for iid in alive_ids
            if iid not in assigned and load.get(iid, 0) < capacity.get(iid, 1)
        ]
        free.sort(key=lambda i: (load.get(i, 0), i))
        return free[:n]

    # ---------------------------------------------------------------- 停机
    def stop(self) -> None:
        was_leader = self._is_leader
        super().stop()
        if was_leader:
            try:
                self._store.release_leader(self._instance_id)
            except Exception:
                logger.warning(
                    "leader: release lease on shutdown failed",
                    exc_info=True,
                )
            logger.info("leader %s released lease on shutdown", self._instance_id)
        self._is_leader = False
