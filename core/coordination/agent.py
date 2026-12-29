"""实例 Agent — 数据面的本地对账者。

每个引擎实例运行一个 :class:`InstanceAgent`，职责：

  1. **心跳** — 周期性写入 ``te:instances:{id}``（TTL），Leader 据此判断存活
  2. **监听分配** — 只运行 Leader 分配给自己的任务（``instance_id ∈ te:assign:{task}``）
  3. **启动 / 停止** — 按期望状态拉起或回收 ProcessService
  4. **版本漂移重启** — 本地 version ≠ desired.version 时，先起新版本再停旧版本
  5. **上报观测** — 写 ``te:observed:{instance}:{task}``，供 Leader 漂移检测与滚动判断
  6. **fencing 续约** — 持有 ``te:lock:{task}:{instance}`` 槽位锁；续约失败立即停本地，
     防止网络分区下的脑裂双跑（窗口 ≤ 锁 TTL）

设计上 Agent 是**幂等**的：任意一轮对账失败都不改变正确性，下一轮自动收敛。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from task_engine.core.coordination._lifecycle import BackgroundService
from task_engine.core.coordination.models import (
    OBS_ABSENT,
    OBS_ERROR,
    OBS_PAUSED,
    OBS_RUNNING,
    TASK_STATUS_ACTIVE,
    CoordEvent,
    DesiredState,
    InstanceInfo,
    ObservedState,
)
from task_engine.core.coordination.store import DesiredStateStore

logger = logging.getLogger(__name__)

ServiceFactory = Callable[[DesiredState], Any]


@dataclass
class _Managed:
    svc: Any
    version: str
    fencing: int
    generation: int


def _default_service_factory(desired: DesiredState) -> Any:
    """默认工厂：按期望状态构造 ProcessService（子进程隔离）。"""
    from task_engine.core.process_service import ProcessService

    if desired.file_path and desired.class_name:
        return ProcessService(
            name=desired.task,
            file_path=desired.file_path,
            class_name=desired.class_name,
            kwargs=desired.kwargs,
        )
    return ProcessService(
        name=desired.task,
        class_path=desired.class_path,
        kwargs=desired.kwargs,
    )


class InstanceAgent(BackgroundService):
    """实例级对账 Agent。"""

    name = "coord_agent"

    def __init__(
        self,
        *,
        store: DesiredStateStore,
        instance_id: str,
        services: list,
        services_lock: threading.RLock | None = None,
        service_factory: ServiceFactory | None = None,
        interval: float = 1.0,
        heartbeat_ttl: float = 15.0,
        slot_lock_ttl_ms: int = 8000,
        observed_ttl: float = 20.0,
        zone: str = "default",
        capacity: int = 10,
        engine_version: str = "",
        registry: Any = None,
        watchdog_enabled: bool = True,
        max_renew_failures: int = 3,
        **kwargs: Any,
    ) -> None:
        super().__init__(name=f"coord_agent:{instance_id}", interval=interval, **kwargs)
        self._store = store
        self._instance_id = instance_id
        self._services = services
        self._services_lock = services_lock or threading.RLock()
        self._factory = service_factory or _default_service_factory
        self._heartbeat_ttl = heartbeat_ttl
        self._slot_ttl_ms = slot_lock_ttl_ms
        self._observed_ttl = observed_ttl
        self._zone = zone
        self._capacity = capacity
        self._engine_version = engine_version
        self._registry = registry
        self._watchdog_enabled = watchdog_enabled
        self._max_renew_failures = max_renew_failures

        self._managed: dict[str, _Managed] = {}
        self._managed_lock = threading.RLock()
        self._consecutive_renew_failures = 0
        self._watchdog_stop = threading.Event()
        self._watchdog_thread: threading.Thread | None = None
        self._coord_lost = False  # 一旦失联，阻止心跳重设（直到手动恢复）
        # 协调心跳：ProcessService 通过此 Event 检查 Agent 是否存活
        self.coord_heartbeat = threading.Event()
        self.coord_heartbeat.set()  # 初始为存活

        if watchdog_enabled:
            self._start_watchdog()
        else:
            logger.warning(
                "agent %s: watchdog disabled — split-brain protection off",
                instance_id,
            )

        # 事件订阅 → 提前唤醒对账（丢失由轮询兜底）
        try:
            self._store.subscribe(self._on_event)
        except Exception:
            logger.warning("agent: event subscribe unavailable, polling only")

    # ---------------------------------------------------------------- 看门狗
    def _start_watchdog(self) -> None:
        """启动看门狗线程：周期性检查协调心跳，失联时停止所有本地任务。"""
        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop,
            name=f"coord-watchdog:{self._instance_id}",
            daemon=True,
        )
        self._watchdog_thread.start()

    def _watchdog_loop(self) -> None:
        """看门狗主循环：检查协调心跳，连续失败即 fail-closed。"""
        check_interval = self._slot_ttl_ms / 3000.0  # TTL 的 1/3
        while not self._watchdog_stop.wait(check_interval):
            if self._coord_lost:
                # 已失联：不再检查，等待手动恢复或停止
                continue
            try:
                # 检查心跳是否在最近一次 reconcile 中更新
                with self._managed_lock:
                    has_tasks = bool(self._managed)
                    items = list(self._managed.items())

                if not has_tasks:
                    # 无本地任务：如果之前有失败计数，继续累加（任务可能已被 _renew_and_report 停止）
                    if self._consecutive_renew_failures > 0:
                        self._consecutive_renew_failures += 1
                        if self._consecutive_renew_failures >= self._max_renew_failures:
                            logger.error(
                                "agent %s watchdog: coordination lost (no tasks) — setting coord_lost",
                                self._instance_id,
                            )
                            self._coord_lost = True
                            self.coord_heartbeat.clear()
                    continue

                if not items:
                    continue

                # 检查所有任务的锁是否仍有效
                all_ok = True
                for task, m in items:
                    try:
                        if not self._store.renew_slot_lock(
                            task, self._instance_id, m.fencing, self._slot_ttl_ms
                        ):
                            all_ok = False
                            break
                    except Exception:
                        all_ok = False
                        break

                if all_ok and items:
                    # 有任务且全部续约成功 → 协调正常
                    self._consecutive_renew_failures = 0
                    self.coord_heartbeat.set()
                elif all_ok and not items:
                    # 无任务 → 不改变心跳状态（保持当前）
                    self._consecutive_renew_failures = 0
                else:
                    self._consecutive_renew_failures += 1
                    logger.warning(
                        "agent %s watchdog: renew failed (%d/%d)",
                        self._instance_id,
                        self._consecutive_renew_failures,
                        self._max_renew_failures,
                    )
                    if self._consecutive_renew_failures >= self._max_renew_failures:
                        logger.error(
                            "agent %s watchdog: coordination lost — stopping ALL local tasks",
                            self._instance_id,
                        )
                        self._coord_lost = True  # 阻止后续检查和心跳重设
                        self.coord_heartbeat.clear()  # 通知 ProcessService 停止
                        self._stop_all_tasks(reason="watchdog: coordination lost")
                        self._consecutive_renew_failures = 0
            except Exception:
                logger.exception("agent %s watchdog error", self._instance_id)

    def _stop_all_tasks(self, *, reason: str) -> None:
        """停止所有本地任务（fail-closed）。"""
        with self._managed_lock:
            items = list(self._managed.items())
            self._managed.clear()
        for task, m in items:
            try:
                m.svc.stop()
            except Exception:
                logger.exception("agent: watchdog stop %s failed", task)
            with self._managed_lock:
                self._remove_from_shared(m.svc)
            self._safe_release(task, m.fencing)
            self._emit_observed(task, m.version, OBS_ERROR, reason)
        logger.info(
            "agent %s: stopped all %d tasks (%s)", self._instance_id, len(items), reason
        )

    # ---------------------------------------------------------------- 事件
    def _on_event(self, event: dict) -> None:
        etype = event.get("type")
        if etype in (CoordEvent.DESIRED_CHANGED, CoordEvent.ASSIGN_CHANGED):
            self.wake()

    # ---------------------------------------------------------------- 主循环
    def run_once(self) -> None:
        try:
            self._reconcile()
        except Exception:
            # 单轮失败不致命：下一轮幂等收敛
            logger.exception("agent %s reconcile error", self._instance_id)

    def _reconcile(self) -> None:
        store = self._store

        # 协调心跳被清除（看门狗判定失联）→ 不启动新任务，只停止现有任务
        if self._watchdog_enabled and not self.coord_heartbeat.is_set():
            if not self._coord_lost:
                logger.warning(
                    "agent %s: coordination lost (heartbeat cleared), stopping all tasks",
                    self._instance_id,
                )
                self._coord_lost = True  # 阻止看门狗重设心跳
            self._stop_all_tasks(reason="coordination lost")
            return

        # 1) 心跳（带上本地任务清单，便于全局视图）
        with self._managed_lock:
            local_tasks = list(self._managed.keys())
        store.heartbeat(
            InstanceInfo(
                instance_id=self._instance_id,
                zone=self._zone,
                capacity=self._capacity,
                version=self._engine_version,
                tasks=local_tasks,
            ),
            ttl=self._heartbeat_ttl,
        )

        # 2) 拉取期望 + 分配
        try:
            desired_list = store.list()
        except Exception:
            logger.exception("agent: list desired failed")
            return
        active = {d.task: d for d in desired_list if d.status == TASK_STATUS_ACTIVE}

        assigned: set[str] = set()
        for task in active:
            try:
                if self._instance_id in store.get_assignment(task):
                    assigned.add(task)
            except Exception:
                logger.exception("agent: get_assignment %s failed", task)

        # 3) 确保被分配的任务在运行（含版本漂移重启）
        for task in assigned:
            self._ensure_running(task, active[task])

        # 4) 停止不再分配给本机的任务
        with self._managed_lock:
            local = list(self._managed.keys())
        for task in local:
            if task not in assigned:
                self._stop_managed(task, reason="unassigned")

        # 5) 续约槽位锁 + 上报所有本地任务的观测
        with self._managed_lock:
            items = list(self._managed.items())
        for task, m in items:
            self._renew_and_report(task, m, active.get(task))

    # ------------------------------------------------------------ 启动/升级
    def _ensure_running(self, task: str, desired: DesiredState) -> None:
        # 协调失联时不启动新任务（fail-closed）
        if self._watchdog_enabled and not self.coord_heartbeat.is_set():
            logger.debug("agent: coordination lost, not starting %s", task)
            return

        with self._managed_lock:
            m = self._managed.get(task)

        need_start = (
            m is None or m.version != desired.version or not self._svc_alive(m.svc)
        )
        if not need_start:
            return

        # 决定 fencing token：
        #  - 全新启动 → 抢占本实例槽位锁（防脑裂 / 上代残留）
        #  - 原地升级 → 已持有本实例槽位锁，复用 token 并续期，不重新抢占
        upgrading = m is not None
        if m is not None:
            token = m.fencing
            try:
                self._store.renew_slot_lock(
                    task,
                    self._instance_id,
                    token,
                    self._slot_ttl_ms,
                )
            except Exception:
                logger.debug("agent: renew lock during upgrade %s failed", task)
        else:
            try:
                token = self._store.incr_fencing(task)
                if not self._store.acquire_slot_lock(
                    task,
                    self._instance_id,
                    token,
                    self._slot_ttl_ms,
                ):
                    # 锁被本实例上代残留持有（崩溃未释放）；等 TTL 过期后下一轮重试
                    logger.debug("agent: slot lock busy for %s, retry later", task)
                    return
            except Exception:
                logger.exception("agent: acquire lock %s failed", task)
                return

        svc = None
        try:
            svc = self._factory(desired)
            if not svc.start():
                logger.error("agent: start %s failed", task)
                if not upgrading:
                    self._safe_release(task, token)  # 全新启动失败才释放锁
                self._report_absent(task, desired, "start failed")
                return
            with self._managed_lock:
                old = self._managed.pop(task, None)
                self._managed[task] = _Managed(
                    svc=svc,
                    version=desired.version,
                    fencing=token,
                    generation=desired.generation,
                )
                self._add_to_shared(svc)
                if old is not None:
                    self._remove_from_shared(old.svc)
            # 新版本就绪后再停旧版本（滚动）—— 复用同一把槽位锁，不释放
            if old is not None:
                try:
                    old.svc.stop()
                except Exception:
                    logger.exception("agent: stop old %s failed", task)
            logger.info(
                "agent: %s running version=%s (gen=%d)",
                task,
                desired.version,
                desired.generation,
            )
        except Exception:
            logger.exception("agent: ensure_running %s failed", task)
            if svc is not None:
                try:
                    svc.stop()
                except Exception:
                    logger.warning(
                        "agent: cleanup stop %s failed after ensure_running error",
                        task,
                        exc_info=True,
                    )
            if not upgrading:
                self._safe_release(task, token)

    # ------------------------------------------------------------ 停止
    def _stop_managed(self, task: str, *, reason: str) -> None:
        with self._managed_lock:
            m = self._managed.pop(task, None)
        if m is None:
            return
        try:
            m.svc.stop()
        except Exception:
            logger.exception("agent: stop %s failed", task)
        with self._managed_lock:
            self._remove_from_shared(m.svc)
        self._safe_release(task, m.fencing)
        # 立即上报 absent，避免 observed 停留在 running 直到 TTL 过期（拖慢收敛可见性）
        self._emit_observed(task, m.version, OBS_ABSENT, reason)
        logger.info("agent: stopped %s (%s)", task, reason)

    def _emit_observed(
        self,
        task: str,
        version: str,
        status: str,
        error: str | None = None,
    ) -> None:
        try:
            self._store.report_observed(
                ObservedState(
                    instance_id=self._instance_id,
                    task=task,
                    version=version,
                    status=status,
                    last_error=error,
                ),
                self._observed_ttl,
            )
        except Exception:
            logger.warning(
                "agent: report_observed %s status=%s failed",
                task,
                status,
                exc_info=True,
            )

    # ------------------------------------------------------------ 续约 + 上报
    def _renew_and_report(
        self,
        task: str,
        m: _Managed,
        desired: DesiredState | None,
    ) -> None:
        store = self._store
        try:
            if not store.renew_slot_lock(
                task,
                self._instance_id,
                m.fencing,
                self._slot_ttl_ms,
            ):
                logger.warning(
                    "agent: lost slot lock for %s — stopping local to avoid split-brain",
                    task,
                )
                self._stop_managed(task, reason="lost lock")
                return
        except Exception:
            logger.exception("agent: renew lock %s failed", task)
            # 续约失败按"可能失联"处理：停本地，下一轮重新抢锁
            self._stop_managed(task, reason="lock renew error")
            # 通知看门狗：协调可能失联（计数由看门狗统一管理）
            if self._watchdog_enabled and not self._coord_lost:
                self._consecutive_renew_failures += 1
            return

        snap: dict = {}
        try:
            snap = m.svc.snapshot() or {}
        except Exception:
            logger.warning(
                "agent: snapshot %s failed; falling back to alive probe",
                task,
                exc_info=True,
            )

        alive = bool(snap.get("alive", self._svc_alive(m.svc)))
        paused = bool(snap.get("paused", False))
        if not alive:
            status = OBS_ERROR
        elif paused:
            status = OBS_PAUSED
        else:
            status = OBS_RUNNING

        obs = ObservedState(
            instance_id=self._instance_id,
            task=task,
            version=m.version,
            pid=snap.get("pid"),
            status=status,
            restarts=int(snap.get("restarts", 0) or 0),
            last_error=snap.get("last_error"),
            generation=desired.generation if desired is not None else m.generation,
        )
        try:
            store.report_observed(obs, self._observed_ttl)
        except Exception:
            logger.warning(
                "agent: report_observed %s failed (status=%s)",
                task,
                status,
                exc_info=True,
            )

    def _report_absent(self, task: str, desired: DesiredState, error: str) -> None:
        try:
            self._store.report_observed(
                ObservedState(
                    instance_id=self._instance_id,
                    task=task,
                    version=desired.version,
                    status=OBS_ABSENT,
                    last_error=error,
                    generation=desired.generation,
                ),
                self._observed_ttl,
            )
        except Exception:
            logger.warning(
                "agent: report_absent %s failed",
                task,
                exc_info=True,
            )

    # ------------------------------------------------------------ shared list
    def _add_to_shared(self, svc: Any) -> None:
        with self._services_lock:
            if svc not in self._services:
                self._services.append(svc)

    def _remove_from_shared(self, svc: Any) -> None:
        with self._services_lock:
            if svc in self._services:
                self._services.remove(svc)

    # ------------------------------------------------------------ 工具
    @staticmethod
    def _svc_alive(svc: Any) -> bool:
        try:
            return bool(svc.alive)
        except Exception:
            logger.warning("agent: service alive probe failed", exc_info=True)
            return False

    def _safe_release(self, task: str, fencing: int) -> None:
        try:
            self._store.release_slot_lock(task, self._instance_id, fencing)
        except Exception:
            logger.warning(
                "agent: release_slot_lock %s failed",
                task,
                exc_info=True,
            )

    # ------------------------------------------------------------ 外部控制面
    def local_services(self) -> dict[str, dict]:
        """本机正在运行的任务快照（供 API /status 聚合）。"""
        out: dict[str, dict] = {}
        with self._managed_lock:
            for task, m in self._managed.items():
                try:
                    out[task] = m.svc.snapshot() or {}
                except Exception:
                    logger.warning(
                        "agent: snapshot %s failed for local_services",
                        task,
                        exc_info=True,
                    )
                    out[task] = {}
        return out

    def pause_task(self, task: str) -> bool:
        with self._managed_lock:
            m = self._managed.get(task)
        if m is None:
            return False
        try:
            m.svc.pause()
            return True
        except Exception:
            logger.warning("agent: pause_task %s failed", task, exc_info=True)
            return False

    def resume_task(self, task: str) -> bool:
        with self._managed_lock:
            m = self._managed.get(task)
        if m is None:
            return False
        try:
            m.svc.resume()
            return True
        except Exception:
            logger.warning("agent: resume_task %s failed", task, exc_info=True)
            return False

    def managed_task_names(self) -> list[str]:
        with self._managed_lock:
            return list(self._managed.keys())

    # ---------------------------------------------------------------- 停机
    def stop(self) -> None:
        # 先停看门狗，再停对账循环，最后停所有托管任务
        self._watchdog_stop.set()
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=5.0)
        self.coord_heartbeat.clear()  # 通知 ProcessService 停止
        super().stop()
        with self._managed_lock:
            items = list(self._managed.items())
            self._managed.clear()
        for task, m in items:
            try:
                m.svc.stop()
            except Exception:
                logger.exception("agent: shutdown stop %s failed", task)
            with self._managed_lock:
                self._remove_from_shared(m.svc)
            self._safe_release(task, m.fencing)
            # 优雅停机同样立即置 absent：否则残留的 running 观测会存活至 TTL 过期，
            # 让 Leader / API 在停机后的窗口里误判为"仍在运行"甚至副本超发。
            self._emit_observed(task, m.version, OBS_ABSENT, "agent shutdown")
        logger.info("agent %s shut down all managed tasks", self._instance_id)
