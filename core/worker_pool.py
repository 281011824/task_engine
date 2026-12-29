"""Phase 2：Worker 池与负载驱动的自动扩缩。

- 默认 1 个 Worker；Manager 每 ``sample_interval`` 秒采样各 Worker 的 CPU 占用
- 连续 ``scale_up_windows`` 个窗口超过 ``scale_up_cpu`` → 扩到 2 个 Worker
- 扩缩时按任务最近耗时/间隔估算利用率，优先迁移最重的任务
- 缩容前先排空 Worker；迁移失败会回滚到原 Worker，避免任务丢失

只做「同机多进程」：不是分布式调度，也不做跨机迁移。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

from .worker import RemoteService, WorkerProcess

logger = logging.getLogger(__name__)


class WorkerPool:
    """对上层暴露与单个 Worker 相同的方法，内部管理 1–N 个 Worker。"""

    def __init__(
        self,
        specs: list[dict[str, Any]],
        *,
        max_workers: int = 4,
        scale_up_cpu: float = 75.0,
        scale_down_cpu: float = 35.0,
        scale_up_windows: int = 3,
        scale_up_tasks: int = 0,
        sample_interval: float = 5.0,
        cooldown: float = 60.0,
        scale_down_idle: float = 600.0,
        heartbeat_timeout: float = 15.0,
        log_level: str = "INFO",
        package_root: str | None = None,
    ) -> None:
        if max_workers < 1:
            raise ValueError(f"max_workers must be >= 1, got {max_workers}")
        if sample_interval <= 0:
            raise ValueError(f"sample_interval must be > 0, got {sample_interval}")
        if scale_up_windows < 1:
            raise ValueError(f"scale_up_windows must be >= 1, got {scale_up_windows}")
        self._max_workers = min(max_workers, max(os.cpu_count() or 1, 1))
        self._scale_up_cpu = scale_up_cpu
        self._scale_down_cpu = scale_down_cpu
        self._scale_up_windows = scale_up_windows
        self._scale_up_tasks = scale_up_tasks
        if scale_up_tasks < 0:
            raise ValueError(f"scale_up_tasks must be >= 0, got {scale_up_tasks}")
        self._sample_interval = sample_interval
        self._cooldown = cooldown
        self._scale_down_idle = scale_down_idle
        self._heartbeat_timeout = heartbeat_timeout
        self._log_level = log_level
        self._package_root = package_root

        self._lock = threading.RLock()
        self._specs: dict[str, dict[str, Any]] = {
            str(spec["name"]): dict(spec) for spec in specs
        }
        self._workers: list[WorkerProcess] = []
        self._owner: dict[str, WorkerProcess] = {}
        self._inflight: dict[int, int] = {}
        self._stop_event = threading.Event()
        self._autoscaler: threading.Thread | None = None

        self._scale_up_streak = 0
        self._idle_since: float | None = None
        self._last_scale_at = 0.0
        self._last_usage: dict[int, float] = {}

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        worker = self._new_worker(list(self._specs.values()))
        if not worker.start():
            logger.error("worker#1 failed to start")
            return False
        with self._lock:
            self._workers.append(worker)
            for name in self._specs:
                self._owner[name] = worker
        logger.info(
            "worker pool started: workers=1/%d tasks=%d",
            self._max_workers,
            len(self._specs),
        )
        if self._max_workers > 1:
            self._autoscaler = threading.Thread(
                target=self._autoscale_loop, name="worker-autoscaler", daemon=True
            )
            self._autoscaler.start()
        return True

    def stop(self) -> None:
        self._stop_event.set()
        if self._autoscaler is not None:
            self._autoscaler.join(2.0)
        with self._lock:
            workers = list(self._workers)
        for worker in reversed(workers):
            try:
                worker.stop()
            except Exception:
                logger.exception("stop worker %s failed", worker.pid)

    # ------------------------------------------------------------ 代理与路由
    def proxy(self, name: str) -> RemoteService:
        with self._lock:
            worker = self._owner.get(name)
        if worker is None:
            raise KeyError(f"service not found: {name}")
        return worker.proxy(name)

    def create_service(
        self,
        *,
        class_path: str | None = None,
        name: str,
        kwargs: dict[str, Any] | None = None,
        file: str | None = None,
        class_name: str | None = None,
    ) -> RemoteService:
        with self._lock:
            worker = self._least_loaded()
            proxy = worker.create_service(
                class_path=class_path,
                name=name,
                kwargs=kwargs,
                file=file,
                class_name=class_name,
            )
            self._specs[name] = {
                "name": name,
                "class_path": class_path or "",
                "file": file or "",
                "class_name": class_name or "",
                "kwargs": dict(kwargs or {}),
            }
            self._owner[name] = worker
            return proxy

    def run_service_once(self, name: str) -> Any:
        with self._lock:
            worker = self._owner.get(name)
        if worker is None:
            raise KeyError(f"service not found: {name}")
        return worker.run_service_once(name)

    def run_class_once(self, class_path: str, kwargs: dict[str, Any]) -> Any:
        with self._lock:
            worker = self._least_loaded()
            key = id(worker)
            self._inflight[key] = self._inflight.get(key, 0) + 1
        try:
            return worker.run_class_once(class_path, kwargs)
        finally:
            with self._lock:
                remaining = self._inflight.get(key, 0) - 1
                if remaining > 0:
                    self._inflight[key] = remaining
                else:
                    self._inflight.pop(key, None)

    def command(self, cmd: str, **payload: Any) -> dict[str, Any]:
        name = payload.get("name")
        with self._lock:
            worker = self._owner.get(name) if name else self._least_loaded()
        if worker is None:
            raise KeyError(f"service not found: {name}")
        return worker.command(cmd, **payload)

    def worker_view(self) -> dict[str, Any]:
        with self._lock:
            workers = list(self._workers)
        items = []
        for index, worker in enumerate(workers, start=1):
            items.append(
                {
                    "index": index,
                    "pid": worker.pid,
                    "restarts": worker.restarts,
                    "cpu_percent": round(self._last_usage.get(worker.pid or 0, 0.0), 1),
                    "services": sorted(worker.alive_names()),
                }
            )
        return {"count": len(workers), "max": self._max_workers, "workers": items}

    @property
    def restart_total(self) -> int:
        """所有 Worker 进程的累计重启次数（指标用）。"""
        with self._lock:
            workers = list(self._workers)
        return sum(worker.restarts for worker in workers)

    # ------------------------------------------------------------ 内部：选点与迁移
    def _new_worker(self, specs: list[dict[str, Any]]) -> WorkerProcess:
        worker = WorkerProcess(
            specs,
            heartbeat_timeout=self._heartbeat_timeout,
            log_level=self._log_level,
            package_root=self._package_root,
        )
        worker.on_service_removed = self._forget
        return worker

    def _least_loaded(self) -> WorkerProcess:
        if not self._workers:
            raise RuntimeError("worker pool is not running")
        return min(
            self._workers,
            key=lambda w: (
                self._inflight.get(id(w), 0),
                len(w.alive_names()),
                w.pid or 0,
            ),
        )

    def _forget(self, name: str) -> None:
        """API 删除服务时同步清理全局放置表。"""
        with self._lock:
            self._specs.pop(name, None)
            self._owner.pop(name, None)

    def _utilization(self, name: str) -> float:
        try:
            snapshot = self.proxy(name).snapshot()
        except KeyError:
            return 0.0
        if snapshot.get("paused"):
            return 0.0
        interval = float(snapshot.get("interval_seconds") or 0.0)
        elapsed = float(snapshot.get("last_elapsed_ms") or 0.0)
        if interval <= 0:
            return 0.0
        return min(elapsed / (interval * 1000.0), 1.0)

    def _move(self, name: str, source: WorkerProcess, target: WorkerProcess) -> None:
        """stop(source) → create(target)；失败则回滚到 source。"""
        spec = dict(self._specs[name])
        class_path = spec.get("class_path") or ""
        kwargs = dict(spec.get("kwargs") or {})
        file = spec.get("file") or ""
        class_name = spec.get("class_name") or ""
        source.command("stop_service", name=name)
        try:
            target.create_service(
                class_path=class_path,
                name=name,
                kwargs=kwargs,
                file=file,
                class_name=class_name,
            )
        except Exception:
            logger.exception(
                "migrate %s -> worker %s failed, rolling back", name, target.pid
            )
            try:
                source.create_service(
                    class_path=class_path,
                    name=name,
                    kwargs=kwargs,
                    file=file,
                    class_name=class_name,
                )
            except Exception:
                logger.critical("rollback %s to worker %s failed", name, source.pid)
            raise
        source.forget_service(name, notify=False)
        with self._lock:
            self._owner[name] = target
            old_proxy = source._proxies.pop(name, None)  # noqa: SLF001 - 同包内聚
            if old_proxy is not None:
                old_proxy.rebind(target)
                target._proxies[name] = old_proxy  # noqa: SLF001
        logger.info("migrated %s: worker %s -> %s", name, source.pid, target.pid)

    def _can_split(self) -> bool:
        with self._lock:
            if len(self._workers) >= self._max_workers:
                return False
            total = len(self._specs)
            return total >= 2

    # ------------------------------------------------------------ 自动扩缩
    def _autoscale_loop(self) -> None:
        previous_cpu: dict[WorkerProcess, float] = {}
        previous_time = time.monotonic()
        while not self._stop_event.wait(self._sample_interval):
            now = time.monotonic()
            delta = max(now - previous_time, 1e-6)
            previous_time = now

            with self._lock:
                workers = list(self._workers)
            usages: list[float] = []
            for worker in workers:
                current = worker.cpu_seconds()
                if current is None:
                    continue
                before = previous_cpu.get(worker)
                previous_cpu[worker] = current
                if before is None:
                    continue
                usage = max(0.0, (current - before) / delta * 100.0)
                self._last_usage[worker.pid or 0] = usage
                usages.append(usage)
            if not usages:
                continue
            self._evaluate(max(usages))

    def _evaluate(self, max_usage: float) -> None:
        now = time.monotonic()
        aggregate = sum(self._utilization(name) for name in list(self._specs))
        if len(self._workers) < self._max_workers:
            should_grow = max_usage >= self._scale_up_cpu or aggregate >= 0.8
            if (
                self._scale_up_tasks > 0
                and len(self._specs) >= self._scale_up_tasks
                and max_usage >= self._scale_down_cpu
            ):
                should_grow = True
            if should_grow:
                self._scale_up_streak += 1
            else:
                self._scale_up_streak = 0
            if (
                self._scale_up_streak >= self._scale_up_windows
                and now - self._last_scale_at >= self._cooldown
                and self._can_split()
            ):
                self._scale_up_streak = 0
                self._scale_up()
            return

        if len(self._workers) > 1:
            if max_usage <= self._scale_down_cpu and aggregate < 0.5:
                if self._idle_since is None:
                    self._idle_since = now
                elif now - self._idle_since >= self._scale_down_idle:
                    self._idle_since = None
                    self._scale_down()
            else:
                self._idle_since = None

    def _scale_up(self) -> None:
        logger.info(
            "scale up: cpu load high, starting worker#%d", len(self._workers) + 1
        )
        worker = self._new_worker([])
        if not worker.start():
            logger.error("scale up aborted: new worker failed to start")
            return
        with self._lock:
            self._workers.append(worker)
            names = sorted(
                self._specs,
                key=lambda name: self._utilization(name),
                reverse=True,
            )
        limit = max(1, len(names) // 2)
        moved = 0
        for name in names:
            if moved >= limit:
                break
            with self._lock:
                source = self._owner.get(name)
            if source is None or source is worker:
                continue
            try:
                self._move(name, source, worker)
            except Exception:
                logger.exception("scale up: migrate %s failed", name)
                continue
            moved += 1
        if moved == 0:
            logger.warning("scale up: no service moved, stopping spare worker")
            with self._lock:
                self._workers.remove(worker)
            worker.stop()
            self._last_scale_at = time.monotonic()
            return
        self._last_scale_at = time.monotonic()
        logger.info("scale up complete: workers=%d moved=%d", len(self._workers), moved)

    def _scale_down(self) -> None:
        with self._lock:
            if len(self._workers) <= 1:
                return
            victim = self._workers[-1]
            target = self._workers[0]
            names = [name for name, owner in self._owner.items() if owner is victim]
        logger.info("scale down: draining worker %s (%d tasks)", victim.pid, len(names))
        for name in names:
            try:
                self._move(name, victim, target)
            except Exception:
                logger.exception("scale down aborted: migrate %s failed", name)
                self._last_scale_at = time.monotonic()
                return
        with self._lock:
            self._workers.remove(victim)
            self._inflight.pop(id(victim), None)
        victim.stop()
        self._last_scale_at = time.monotonic()
        logger.info("scale down complete: workers=%d", len(self._workers))
