"""子进程任务隔离。

把任务放到独立子进程执行，父进程只负责监督：
- 子进程崩溃（异常 / os._exit / OOM）不会带走引擎
- 崩溃后按指数退避自动重启（可配置次数）
- 支持 pause / resume / stop，状态通过 Pipe 回传
- 对 HealthServer / APIServer / TaskManager 暴露与 ThreadService 相同的鸭子接口

注意：这是**故障隔离**，不是安全沙箱；子进程仍以同一 OS 用户运行。
"""

from __future__ import annotations

import contextlib
import importlib
import importlib.util
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from multiprocessing.connection import Connection
from multiprocessing.context import SpawnProcess
from pathlib import Path
from typing import Any

from .process_leases import (
    ProcessLease,
    ProcessLeaseError,
    acquire_process_lease,
    lease_path_for,
    resolve_lease_dir,
)
from .registry import ServiceDescriptor, build_service_kwargs

logger = logging.getLogger(__name__)

_CTX = mp.get_context("spawn")
_ERROR_BUDGET_EXIT_CODE = 78
_TERMINATE_JOIN_TIMEOUT = 2.0
_KILL_JOIN_TIMEOUT = 1.0
_SUPERVISOR_JOIN_MARGIN = 5.0


@dataclass(frozen=True)
class ErrorBudgetPolicy:
    """子进程任务连续异常的窗口/总预算配置。"""

    window_seconds: float = 60.0
    max_errors_per_window: int = 5
    total_budget: int = 20

    def __post_init__(self) -> None:
        if self.window_seconds <= 0:
            raise ValueError("error_window_seconds must be > 0")
        if self.max_errors_per_window < 1:
            raise ValueError("max_errors_per_window must be >= 1")
        if self.total_budget < 1:
            raise ValueError("max_total_errors must be >= 1")


class ErrorBudget:
    """滑动时间窗口 + 生命周期总预算的异常计数（可注入时钟便于测试）。"""

    def __init__(self, policy: ErrorBudgetPolicy) -> None:
        self._policy = policy
        self._timestamps: deque[float] = deque()
        self._total = 0

    @property
    def total(self) -> int:
        return self._total

    @property
    def window_count(self) -> int:
        return len(self._timestamps)

    def record_error(self, now: float | None = None) -> tuple[bool, str]:
        """登记一次任务异常；返回 ``(exhausted, reason)``。"""
        stamp = time.time() if now is None else float(now)
        cutoff = stamp - self._policy.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()
        self._timestamps.append(stamp)
        self._total += 1
        window_count = len(self._timestamps)
        if window_count > self._policy.max_errors_per_window:
            return (
                True,
                f"时间窗口 {self._policy.window_seconds:g}s 内任务异常 "
                f"{window_count} 次，超过上限 {self._policy.max_errors_per_window}",
            )
        if self._total > self._policy.total_budget:
            return (
                True,
                f"生命周期任务异常总数 {self._total} 超过总预算 "
                f"{self._policy.total_budget}",
            )
        return False, ""


# ======================================================================
# 子进程侧
# ======================================================================
def _load_task_class(spec: dict) -> type:
    file_path = spec.get("file_path")
    if file_path:
        path = Path(file_path)
        alias = f"_proc_{path.stem}_{abs(hash(str(path))) & 0xFFFFFFFF:x}"
        ispec = importlib.util.spec_from_file_location(alias, str(path))
        if ispec is None or ispec.loader is None:
            raise ImportError(f"cannot load {path}")
        module = importlib.util.module_from_spec(ispec)
        sys.modules[alias] = module
        ispec.loader.exec_module(module)
        return getattr(module, spec["class_name"])
    module_name, cls_name = spec["class_path"].rsplit(".", 1)
    return getattr(importlib.import_module(module_name), cls_name)


def _drain_commands(conn: Connection, state: dict[str, Any]) -> str | None:
    """非阻塞处理父进程命令；返回 'stop' 表示应退出。"""
    while True:
        try:
            if not conn.poll(0):
                return None
            msg = conn.recv()
        except (EOFError, OSError):
            return "stop"
        cmd = msg.get("cmd")
        if cmd == "stop":
            return "stop"
        if cmd == "pause":
            state["paused"] = True
            conn.send({"type": "state", "paused": True})
        elif cmd == "resume":
            state["paused"] = False
            conn.send({"type": "state", "paused": False})
        elif cmd == "ping":
            conn.send({"type": "pong", "ts": time.time()})


def _sleep_responsive(conn: Connection, state: dict[str, Any], seconds: float) -> bool:
    """可被命令打断的休眠；返回 True 表示收到 stop。"""
    deadline = time.time() + max(0.0, seconds)
    next_hb = time.time() + 5.0
    while time.time() < deadline:
        if _drain_commands(conn, state) == "stop":
            return True
        if time.time() >= next_hb:
            try:
                conn.send(
                    {"type": "heartbeat", "paused": state["paused"], "ts": time.time()}
                )
            except (BrokenPipeError, OSError):
                return True
            next_hb = time.time() + 5.0
        time.sleep(0.05)
    return False


def _watch_parent(expected_ppid: int) -> None:
    """父进程死亡后自退，避免遗留孤儿 worker。

    不能用 PR_SET_PDEATHSIG：它绑定的是创建子进程的线程，
    监督线程退出（正常 stop）时也会 SIGKILL 子进程，破坏优雅停机。
    """
    while True:
        if os.getppid() != expected_ppid:
            os._exit(1)
        time.sleep(0.5)


def _child_main(
    conn: Connection,
    spec: dict[str, Any],
    idle_default: float,
    log_level: int,
    error_policy: ErrorBudgetPolicy,
) -> None:
    threading.Thread(
        target=_watch_parent,
        args=(os.getppid(),),
        name="parent-watchdog",
        daemon=True,
    ).start()
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)-7s [pid:%(process)d] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    try:
        cls = _load_task_class(spec)
        svc = cls(**spec.get("kwargs", {}))
    except Exception as exc:
        with contextlib.suppress(Exception):
            conn.send({"type": "fatal", "error": f"{type(exc).__name__}: {exc}"})
        return

    state = {"paused": False}
    try:
        conn.send(
            {"type": "ready", "pid": os.getpid(), "name": getattr(svc, "name", "")}
        )
    except Exception:
        logger.debug("process_service child: parent pipe closed before ready, exiting")
        return

    consecutive_errors = 0
    error_budget = ErrorBudget(error_policy)
    while True:
        if _drain_commands(conn, state) == "stop":
            break
        if not state["paused"]:
            try:
                if svc._should_execute():
                    svc.execute_once()
                    consecutive_errors = 0
                    conn.send(
                        {
                            "type": "result",
                            "inc_runs": 1,
                            "result": getattr(svc, "last_result", None),
                            "ts": time.time(),
                        }
                    )
            except Exception as exc:
                consecutive_errors += 1
                exhausted, reason = error_budget.record_error()
                conn.send(
                    {
                        "type": "error",
                        "inc_errors": 1,
                        "error": f"{type(exc).__name__}: {exc}",
                        "ts": time.time(),
                    }
                )
                if exhausted:
                    message = f"task error budget exhausted: {reason}"
                    logger.error(message)
                    with contextlib.suppress(Exception):
                        conn.send({"type": "fatal_error", "error": message})
                    raise SystemExit(_ERROR_BUDGET_EXIT_CODE) from None
                backoff = min(30.0, 2 ** min(consecutive_errors, 5))
                if _sleep_responsive(conn, state, backoff):
                    break
                continue

        try:
            idle = float(svc.idle_seconds())
        except Exception:
            idle = idle_default
        idle = max(0.05, min(idle, 60.0))
        if _sleep_responsive(conn, state, idle):
            break

    with contextlib.suppress(Exception):
        conn.send({"type": "stopped", "pid": os.getpid()})


# ======================================================================
# 父进程侧
# ======================================================================
class ProcessService:
    """以子进程方式运行一个 ThreadService 子类。"""

    def __init__(
        self,
        *,
        name: str,
        class_path: str | None = None,
        file_path: str | None = None,
        class_name: str | None = None,
        kwargs: dict[str, Any] | None = None,
        idle_seconds: float = 1.0,
        stop_timeout: float = 10.0,
        max_restarts: int = 5,
        error_window_seconds: float = 60.0,
        max_errors_per_window: int = 5,
        max_total_errors: int = 20,
        start_timeout: float = 5.0,
        heartbeat_timeout: float | None = None,
        log_level: int = logging.INFO,
        lease_dir: str | Path | None = None,
    ) -> None:
        if not name:
            raise ValueError("ProcessService requires a non-empty name")
        if not class_path and not (file_path and class_name):
            raise ValueError("provide class_path, or file_path + class_name")
        self.name = name
        self._class_path = class_path
        self._file_path = file_path
        self._class_name = class_name
        self._kwargs = dict(kwargs or {})
        self._idle_default = max(0.05, float(idle_seconds))
        self._stop_timeout = float(stop_timeout)
        self._max_restarts = max(0, int(max_restarts))
        self._error_policy = ErrorBudgetPolicy(
            window_seconds=float(error_window_seconds),
            max_errors_per_window=int(max_errors_per_window),
            total_budget=int(max_total_errors),
        )
        self._start_timeout = float(start_timeout)
        self._heartbeat_timeout = float(
            heartbeat_timeout
            if heartbeat_timeout is not None
            else max(30.0, self._idle_default * 3)
        )
        self._log_level = int(log_level)
        self._lease_dir = resolve_lease_dir(lease_dir)
        self._lease: ProcessLease | None = None

        self._lock = threading.RLock()
        self._stop_evt = threading.Event()
        self._ready_evt = threading.Event()
        self._supervisor: threading.Thread | None = None
        self._proc: SpawnProcess | None = None
        self._conn: Connection | None = None
        self._paused = False

        self._runs = 0
        self._errors = 0
        self._restarts = 0
        self._halted = False
        self._halt_reason: str | None = None
        self._last_result: Any = None
        self._last_error: str | None = None
        self._last_heartbeat = 0.0
        self._started_at = 0.0
        self._exitcode: int | None = None

    # ------------------------------------------------------------ 构造快捷方式
    @classmethod
    def from_descriptor(
        cls,
        descriptor: ServiceDescriptor,
        *,
        extra_deps: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        name: str | None = None,
        **options: Any,
    ) -> ProcessService:
        kwargs = build_service_kwargs(
            descriptor.cls, extra_deps=extra_deps, params=params
        )
        class_path = f"{descriptor.module_path}.{descriptor.cls.__name__}"
        return cls(
            name=name or descriptor.name,
            class_path=class_path,
            kwargs=kwargs,
            **options,
        )

    @classmethod
    def from_record(cls, record: Any, **options: Any) -> ProcessService:
        """从 HotTaskRegistry 的版本记录创建（文件方式，支持热加载别名）。"""
        return cls(
            name=options.pop("name", None) or record.name,
            file_path=record.file,
            class_name=record.class_name,
            kwargs=options.pop("kwargs", {}),
            **options,
        )

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        with self._lock:
            supervisor_alive = bool(
                self._supervisor is not None and self._supervisor.is_alive()
            )
            orphan = self._proc
            orphan_alive = bool(orphan is not None and orphan.is_alive())
        # 监督线程存活即视为已在管理该服务（即使子进程正处于崩溃重启退避窗口），
        # 必须拒绝第二次 start，否则会创建两个 supervisor 与两个同名子进程。
        if supervisor_alive:
            logger.warning(
                "%s supervisor already active (child alive=%s); refusing duplicate start",
                self.name,
                orphan_alive,
            )
            return False
        if orphan_alive:
            logger.warning(
                "%s found orphan child (pid=%s) while supervisor is dead; stopping before restart",
                self.name,
                getattr(orphan, "pid", None),
            )
            self.stop()
        with self._lock:
            if self._supervisor is not None and self._supervisor.is_alive():
                logger.warning("%s already running", self.name)
                return False
            if self._lease is None:
                try:
                    self._lease = acquire_process_lease(self.name, self._lease_dir)
                except (ProcessLeaseError, OSError) as exc:
                    self._last_error = f"进程租约 (lease) 获取失败: {exc}"
                    logger.error("%s 无法启动：%s", self.name, self._last_error)
                    return False
            self._stop_evt.clear()
            self._ready_evt.clear()
            self._restarts = 0
            self._halted = False
            self._halt_reason = None
            self._last_error = None
            supervisor = threading.Thread(
                target=self._supervise,
                name=f"procsvc-{self.name}",
                daemon=True,
            )
            self._supervisor = supervisor
            try:
                supervisor.start()
            except Exception:
                self._supervisor = None
                self._release_lease()
                raise

        if not self._ready_evt.wait(self._start_timeout):
            logger.error(
                "%s child failed to become ready in %.1fs",
                self.name,
                self._start_timeout,
            )
            self.stop()
            return False
        logger.info("%s started (pid=%s, mode=process)", self.name, self.pid)
        return True

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            supervisor = self._supervisor
        if (
            supervisor is not None
            and supervisor is not threading.current_thread()
            and supervisor.is_alive()
        ):
            join_timeout = (
                self._stop_timeout
                + _TERMINATE_JOIN_TIMEOUT
                + _KILL_JOIN_TIMEOUT
                + _SUPERVISOR_JOIN_MARGIN
            )
            supervisor.join(join_timeout)
            if supervisor.is_alive():
                with self._lock:
                    proc = self._proc
                    child_pid = proc.pid if proc is not None else None
                logger.error(
                    "%s supervisor 在 %.1fs 内未退出（child pid=%s），"
                    "无法确认子进程已回收",
                    self.name,
                    join_timeout,
                    child_pid,
                )
                raise RuntimeError(
                    f"{self.name} supervisor did not exit within {join_timeout:.1f}s"
                )
        with self._lock:
            supervisor = self._supervisor
            orphan_proc = self._proc
            orphan_conn = self._conn
        if orphan_proc is not None:
            logger.warning(
                "%s found unreaped child (pid=%s) after supervisor exit; reclaiming",
                self.name,
                getattr(orphan_proc, "pid", None),
            )
            self._cleanup_child(orphan_proc, orphan_conn, graceful=True)
        elif orphan_conn is not None:
            try:
                orphan_conn.close()
            except OSError as exc:
                logger.warning("%s close orphan pipe failed: %s", self.name, exc)
            with self._lock:
                self._conn = None
        with self._lock:
            if self._supervisor is supervisor and (
                supervisor is None or not supervisor.is_alive()
            ):
                self._supervisor = None
        self._release_lease()
        logger.info(
            "%s stopped (runs=%d errors=%d restarts=%d)",
            self.name,
            self._runs,
            self._errors,
            self._restarts,
        )

    def _release_lease(self) -> None:
        with self._lock:
            lease = self._lease
            if lease is None:
                return
            self._lease = None
        lease.release()

    def pause(self) -> bool:
        return self._send({"cmd": "pause"}, paused=True)

    def resume(self) -> bool:
        return self._send({"cmd": "resume"}, paused=False)

    def _send(self, payload: dict, *, paused: bool | None = None) -> bool:
        with self._lock:
            conn = self._conn
        if conn is None:
            return False
        try:
            conn.send(payload)
            if paused is not None:
                self._paused = paused
            return True
        except Exception:
            return False

    # ------------------------------------------------------------ 状态
    @property
    def alive(self) -> bool:
        with self._lock:
            proc = self._proc
            return bool(proc is not None and proc.is_alive())

    @property
    def pid(self) -> int | None:
        with self._lock:
            proc = self._proc
            return proc.pid if proc is not None else None

    def snapshot(self) -> dict:
        with self._lock:
            lease = self._lease
        lease_path = (
            lease.lock_path
            if lease is not None
            else str(lease_path_for(self.name, self._lease_dir))
        )
        return {
            "name": self.name,
            "alive": self.alive,
            "paused": self._paused,
            "runs": self._runs,
            "errors": self._errors,
            "last_result": self._last_result,
            "last_error": self._last_error,
            "mode": "process",
            "pid": self.pid,
            "restarts": self._restarts,
            "halted": self._halted,
            "halt_reason": self._halt_reason,
            "exitcode": self._exitcode,
            "started_at": self._started_at,
            "last_heartbeat": self._last_heartbeat,
            "lease_path": lease_path,
            "lease_held": bool(lease is not None and lease.held),
        }

    # ------------------------------------------------------------ 监督循环
    def _spec(self) -> dict:
        return {
            "class_path": self._class_path,
            "file_path": self._file_path,
            "class_name": self._class_name,
            "kwargs": self._kwargs,
        }

    def _spawn_once(self) -> tuple[SpawnProcess, Connection]:
        parent_conn, child_conn = _CTX.Pipe(duplex=True)
        proc = _CTX.Process(
            target=_child_main,
            args=(
                child_conn,
                self._spec(),
                self._idle_default,
                self._log_level,
                self._error_policy,
            ),
            name=f"task-{self.name}",
            # F-05: 非 daemon 允许隔离任务内部再派生子进程；父死子退由
            # _watch_parent 看门狗保证，避免遗留孤儿。
            daemon=False,
        )
        proc.start()
        child_conn.close()
        return proc, parent_conn

    def _supervise(self) -> None:
        try:
            self._supervise_loop()
        finally:
            with self._lock:
                proc = self._proc
                child_pid = proc.pid if proc is not None else None
            if proc is not None:
                logger.error(
                    "%s supervisor 退出时子进程 pid=%s 仍未回收，保留进程租约",
                    self.name,
                    child_pid,
                )
            else:
                self._release_lease()

    def _supervise_loop(self) -> None:
        while not self._stop_evt.is_set():
            try:
                proc, conn = self._spawn_once()
            except Exception as exc:
                self._last_error = f"spawn failed: {type(exc).__name__}: {exc}"
                logger.exception("%s spawn failed", self.name)
                return

            with self._lock:
                self._proc = proc
                self._conn = conn
                self._ready_evt.clear()
                self._exitcode = None

            ready = False
            last_hb = time.time()
            try:
                while not self._stop_evt.is_set():
                    try:
                        if conn.poll(0.2):
                            msg = conn.recv()
                            last_hb = time.time()
                            if msg.get("type") == "ready":
                                ready = True
                                self._started_at = time.time()
                                self._ready_evt.set()
                            self._apply(msg)
                        elif not proc.is_alive():
                            break
                        elif time.time() - last_hb > self._heartbeat_timeout:
                            self._last_error = (
                                f"heartbeat timeout after "
                                f"{self._heartbeat_timeout:.0f}s"
                            )
                            break
                    except (EOFError, OSError):
                        break
            finally:
                exitcode = self._cleanup_child(
                    proc, conn, graceful=self._stop_evt.is_set()
                )

            if self._stop_evt.is_set():
                break
            if self._halted or exitcode == _ERROR_BUDGET_EXIT_CODE:
                self._halted = True
                if not self._halt_reason:
                    self._halt_reason = (
                        self._last_error or "task error budget exhausted"
                    )
                if not self._last_error:
                    self._last_error = f"task error budget exhausted (code={exitcode})"
                logger.error("%s halted: %s", self.name, self._last_error)
                return
            if not ready and self._last_error is None:
                self._last_error = f"child exited before ready (code={exitcode})"
            elif ready:
                self._last_error = f"child exited unexpectedly (code={exitcode})"

            if self._restarts >= self._max_restarts:
                self._last_error = f"restart limit reached: {self._last_error}"
                logger.error("%s %s", self.name, self._last_error)
                return

            self._restarts += 1
            delay = min(30.0, float(2**self._restarts))
            logger.warning(
                "%s child exited (code=%s), restart %d/%d in %.0fs",
                self.name,
                exitcode,
                self._restarts,
                self._max_restarts,
                delay,
            )
            self._stop_evt.wait(delay)

    def _cleanup_child(
        self,
        proc: SpawnProcess,
        conn: Connection | None,
        *,
        graceful: bool,
    ) -> int | None:
        """回收子进程句柄：terminate→join→kill→join，读取 exitcode 后 close。"""
        if graceful and conn is not None:
            try:
                conn.send({"cmd": "stop"})
            except (BrokenPipeError, EOFError, OSError) as exc:
                logger.debug("%s send stop during cleanup failed: %s", self.name, exc)
        exitcode = self._reap_process(proc, graceful=graceful)
        with self._lock:
            self._exitcode = exitcode
            self._proc = None
            self._conn = None
        if conn is not None:
            try:
                conn.close()
            except OSError as exc:
                logger.warning("%s close child pipe failed: %s", self.name, exc)
        proc.close()
        return exitcode

    def _reap_process(self, proc: SpawnProcess, *, graceful: bool) -> int | None:
        if graceful and proc.is_alive():
            proc.join(self._stop_timeout)
        if proc.is_alive():
            proc.terminate()
            proc.join(_TERMINATE_JOIN_TIMEOUT)
        if proc.is_alive():
            proc.kill()
            proc.join(_KILL_JOIN_TIMEOUT)
        if proc.is_alive():
            raise RuntimeError(
                f"{self.name} child pid={proc.pid} still alive after kill"
            )
        proc.join()
        return proc.exitcode

    def _apply(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "result":
            self._runs += int(msg.get("inc_runs", 1))
            self._last_result = msg.get("result")
            self._last_heartbeat = time.time()
        elif mtype == "error":
            self._errors += int(msg.get("inc_errors", 1))
            self._last_error = msg.get("error")
            self._last_heartbeat = time.time()
        elif mtype == "heartbeat":
            self._paused = bool(msg.get("paused", self._paused))
            self._last_heartbeat = time.time()
        elif mtype == "state":
            self._paused = bool(msg.get("paused", self._paused))
        elif mtype == "fatal":
            self._last_error = msg.get("error")
        elif mtype == "fatal_error":
            self._halted = True
            reason = str(msg.get("error") or "task error budget exhausted")
            self._halt_reason = reason
            self._last_error = reason
            logger.error("%s %s", self.name, reason)
        # ready 不清空 last_error：保留最近一次崩溃/异常原因，便于排障
