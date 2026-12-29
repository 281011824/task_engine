"""Phase 1：Manager + Worker 进程模型。

Manager 进程保留 HealthServer / APIServer / 热发现 / 调度器，
Worker 子进程承载实际任务线程；两者通过 ``multiprocessing.Pipe`` 通信。

当前阶段只支持 1 个 Worker、静态任务分配、故障自动重启；
自动扩缩与任务迁移留到 Phase 2。

启用方式::

    python cli.py run --worker-process --http-port 8765 --api-port 8766 --daemon
"""

from __future__ import annotations

import contextlib
import copy
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, TypedDict

from ..common.logging_utils import current_request_id, request_log_context
from .base import ThreadService
from .registry import build_service_kwargs

logger = logging.getLogger(__name__)


_READY_TIMEOUT = 15.0
_HEARTBEAT_INTERVAL = 1.0
_COMMAND_TIMEOUT = 10.0
_RUN_TIMEOUT = 300.0
_MAX_RESTARTS = 3


class _PendingEntry(TypedDict):
    event: threading.Event
    result: dict[str, Any] | None


class RemoteService:
    """Manager 侧的服务代理：数据来自 Worker 心跳，操作转发给 Worker。"""

    def __init__(self, name: str, worker: WorkerProcess) -> None:
        self.name = name
        self._worker = worker
        self._lock = threading.Lock()
        self._snapshot: dict[str, Any] = {
            "alive": False,
            "runs": 0,
            "errors": 0,
            "last_result": None,
            "paused": False,
        }

    @property
    def alive(self) -> bool:
        with self._lock:
            return bool(self._snapshot.get("alive", False))

    def update(self, snapshot: dict[str, Any]) -> None:
        with self._lock:
            self._snapshot = dict(snapshot)

    def rebind(self, worker: WorkerProcess) -> None:
        """迁移后把代理重新绑定到新的 Worker。"""
        self._worker = worker

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._snapshot)

    def start(self) -> bool:
        # Worker 创建服务时已启动；此处只反映当前状态
        return self.alive

    def stop(self) -> None:
        try:
            self._worker.command("stop_service", name=self.name)
        finally:
            self._worker.forget_service(self.name)
            with self._lock:
                self._snapshot["alive"] = False

    def pause(self) -> None:
        self._worker.command("pause_service", name=self.name)

    def resume(self) -> None:
        self._worker.command("resume_service", name=self.name)

    def run_once(self) -> Any:
        return self._worker.run_service_once(self.name)


class WorkerProcess:
    """Worker 子进程的启动、心跳、命令转发与故障重启。"""

    def __init__(
        self,
        specs: list[dict[str, Any]],
        *,
        heartbeat_timeout: float = 15.0,
        log_level: str = "INFO",
        package_root: str | None = None,
    ) -> None:
        if heartbeat_timeout <= 0:
            raise ValueError(f"heartbeat_timeout must be > 0, got {heartbeat_timeout}")
        self._ctx = mp.get_context("spawn")
        self._specs: dict[str, dict[str, Any]] = {
            str(spec["name"]): dict(spec) for spec in specs
        }
        self._heartbeat_timeout = heartbeat_timeout
        self._log_level = log_level
        self._package_root = package_root or str(
            __import__("pathlib").Path(__file__).resolve().parent.parent.parent
        )

        self._lock = threading.RLock()
        self._pending: dict[str, _PendingEntry] = {}
        self._proxies: dict[str, RemoteService] = {}
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._proc: Any = None
        self._conn: Any = None
        self._supervisor: threading.Thread | None = None
        self._last_heartbeat = 0.0
        self._fatal_error: str | None = None
        # 累计重启次数（只增不减，指标用；与退避逻辑里的局部计数含义不同）
        self._restarts = 0
        # 服务被删除时通知上层（WorkerPool 用来清理全局放置表）
        self.on_service_removed: Any = None

    @property
    def pid(self) -> int | None:
        proc = self._proc
        return proc.pid if proc is not None else None

    @property
    def restarts(self) -> int:
        """累计重启次数（进程崩溃后被监督循环重拉的次数）。"""
        return self._restarts

    def cpu_seconds(self) -> float | None:
        """读取 /proc/<pid>/stat 的累计 CPU 秒数，用于负载采样。"""
        pid = self.pid
        if pid is None:
            return None
        try:
            fields = Path(f"/proc/{pid}/stat").read_text().split()
            ticks = float(fields[13]) + float(fields[14])
            # sysconf 不一定存在（Windows / 部分容器）：不能依赖 /proc 先抛错来兜底
            sysconf = getattr(os, "sysconf", None)
            if sysconf is None:
                return None
            return ticks / sysconf("SC_CLK_TCK")
        except (OSError, IndexError, ValueError):
            logger.debug("worker: cannot sample cpu seconds for pid=%s", pid)
            return None

    def alive_names(self) -> list[str]:
        with self._lock:
            proxies = list(self._proxies.items())
        return [name for name, proxy in proxies if proxy.alive]

    # ------------------------------------------------------------ 生命周期
    def start(self) -> bool:
        """启动 Worker 子进程并等待 ready。"""
        self._supervisor = threading.Thread(
            target=self._supervise, name="worker-supervisor", daemon=True
        )
        self._supervisor.start()
        if not self._ready_event.wait(_READY_TIMEOUT):
            logger.error("worker did not become ready within %.0fs", _READY_TIMEOUT)
            self.stop()
            return False
        return True

    def stop(self) -> None:
        self._stop_event.set()
        self._fail_pending("worker stopping")
        conn = self._conn
        if conn is not None:
            with contextlib.suppress(OSError, EOFError):
                conn.send({"cmd": "shutdown"})
        proc = self._proc
        if proc is not None:
            proc.join(20.0)
            if proc.exitcode is None:
                logger.error("worker did not stop in 20s, terminate")
                proc.terminate()
                proc.join(2.0)
        if self._supervisor is not None:
            self._supervisor.join(2.0)

    # ------------------------------------------------------------ 代理与操作
    def proxy(self, name: str) -> RemoteService:
        with self._lock:
            svc = self._proxies.get(name)
            if svc is None:
                svc = RemoteService(name, self)
                self._proxies[name] = svc
            return svc

    def create_service(
        self,
        *,
        class_path: str | None = None,
        name: str,
        kwargs: dict[str, Any] | None = None,
        file: str | None = None,
        class_name: str | None = None,
    ) -> RemoteService:
        if not class_path and not (file and class_name):
            raise ValueError("create_service needs class_path or file+class_name")
        payload = {
            "cmd": "create_service",
            "class_path": class_path or "",
            "file": file or "",
            "class_name": class_name or "",
            "name": name,
            "kwargs": kwargs or {},
        }
        response = self._request(payload, timeout=_COMMAND_TIMEOUT)
        with self._lock:
            self._specs[name] = {
                "name": name,
                "class_path": class_path or "",
                "file": file or "",
                "class_name": class_name or "",
                "kwargs": dict(kwargs or {}),
            }
        proxy = self.proxy(name)
        if response.get("snapshot"):
            proxy.update(response["snapshot"])
        return proxy

    def forget_service(self, name: str, *, notify: bool = True) -> None:
        with self._lock:
            self._specs.pop(name, None)
        if notify and self.on_service_removed is not None:
            self.on_service_removed(name)

    def run_service_once(self, name: str) -> Any:
        response = self._request(
            {
                "cmd": "run_service_once",
                "name": name,
                "request_id": current_request_id(),
            },
            timeout=_RUN_TIMEOUT,
        )
        return response.get("result")

    def run_class_once(self, class_path: str, kwargs: dict[str, Any]) -> Any:
        response = self._request(
            {
                "cmd": "run_class_once",
                "class_path": class_path,
                "kwargs": kwargs,
                "request_id": current_request_id(),
            },
            timeout=_RUN_TIMEOUT,
        )
        return response.get("result")

    def command(self, cmd: str, **payload: Any) -> dict[str, Any]:
        return self._request({"cmd": cmd, **payload}, timeout=_COMMAND_TIMEOUT)

    def _request(self, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        req_id = uuid.uuid4().hex
        entry: _PendingEntry = {"event": threading.Event(), "result": None}
        with self._lock:
            self._pending[req_id] = entry
        try:
            self._send({**payload, "req_id": req_id})
            if not entry["event"].wait(timeout):
                raise TimeoutError(
                    f"worker command timed out after {timeout:.0f}s: {payload['cmd']}"
                )
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

        response = entry["result"]
        if not isinstance(response, dict):
            raise RuntimeError("worker returned no response")
        if not response.get("ok", False):
            error = str(response.get("error", "worker command failed"))
            if response.get("error_type") in (
                "TypeError",
                "ValueError",
                "ParamContractError",
            ):
                raise ValueError(error)
            raise RuntimeError(error)
        return response

    def _fail_pending(self, reason: str) -> None:
        """Worker 退出/停止时立即唤醒所有等待中的请求，避免调用方卡到超时。"""
        with self._lock:
            entries = list(self._pending.values())
        for entry in entries:
            entry["result"] = {
                "ok": False,
                "error": reason,
                "error_type": "RuntimeError",
            }
            entry["event"].set()

    def _send(self, message: dict[str, Any]) -> None:
        with self._lock:
            conn = self._conn
        if conn is None:
            raise RuntimeError("worker is not running")
        try:
            conn.send(message)
        except (OSError, EOFError) as exc:
            raise RuntimeError(f"worker pipe closed: {exc}") from exc

    # ------------------------------------------------------------ 监督循环
    def _supervise(self) -> None:
        restarts = 0
        while not self._stop_event.is_set():
            self._spawn()
            if not self._wait_ready():
                logger.error("worker failed to become ready")
                break
            restarts = 0
            self._read_until_dead()
            proc = self._proc
            if proc is not None:
                proc.join(1.0)  # 回收僵尸进程
            self._fail_pending("worker exited before responding")
            if self._stop_event.is_set():
                break
            restarts += 1
            self._restarts += 1
            if restarts > _MAX_RESTARTS:
                logger.critical("worker crashed %d times, giving up", _MAX_RESTARTS)
                break
            delay = min(2**restarts, 10)
            logger.error(
                "worker exited unexpectedly (restart %d/%d in %ds)",
                restarts,
                _MAX_RESTARTS,
                delay,
            )
            self._mark_all_dead()
            self._stop_event.wait(delay)

    def _spawn(self) -> None:
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        old_conn = self._conn
        if old_conn is not None:
            with contextlib.suppress(OSError):
                old_conn.close()
        specs = [dict(spec) for spec in self._specs.values()]
        proc = self._ctx.Process(
            target=_worker_main,
            args=(child_conn, specs, self._log_level, self._package_root),
            name="task-worker",
            # 不能设为 daemon：任务可能自己再 spawn 子进程（如 long_running）
            daemon=False,
        )
        proc.start()
        child_conn.close()
        with self._lock:
            self._proc = proc
            self._conn = parent_conn
        self._fatal_error = None
        self._ready_event.clear()

    def _wait_ready(self) -> bool:
        deadline = time.time() + _READY_TIMEOUT
        conn = self._conn
        while time.time() < deadline and not self._stop_event.is_set():
            try:
                if conn is not None and conn.poll(0.2):
                    self._handle_message(conn.recv())
            except (EOFError, OSError):
                return False
            if self._ready_event.is_set():
                if self._fatal_error:
                    logger.error("worker fatal error: %s", self._fatal_error)
                    return False
                return True
        return False

    def _read_until_dead(self) -> None:
        conn = self._conn
        proc = self._proc
        self._last_heartbeat = time.time()
        while not self._stop_event.is_set():
            try:
                if conn is None or not conn.poll(0.2):
                    if proc is not None and not proc.is_alive():
                        return
                    if time.time() - self._last_heartbeat > self._heartbeat_timeout:
                        logger.error("worker heartbeat timeout, terminating")
                        if proc is not None:
                            proc.terminate()
                        return
                    continue
                message = conn.recv()
            except (EOFError, OSError):
                logger.debug("worker: parent connection closed while reading")
                return
            self._handle_message(message)

    def _handle_message(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "ready":
            self._ready_event.set()
            self._last_heartbeat = time.time()
            self._apply_snapshots(message.get("services") or {})
        elif kind == "heartbeat":
            self._last_heartbeat = time.time()
            self._apply_snapshots(message.get("services") or {})
        elif kind == "fatal":
            self._fatal_error = str(message.get("error", "worker fatal error"))
            self._ready_event.set()
        elif kind == "response":
            req_id = str(message.get("req_id", ""))
            with self._lock:
                entry = self._pending.get(req_id)
            if entry is not None:
                entry["result"] = message
                entry["event"].set()

    def _apply_snapshots(self, services: dict[str, dict[str, Any]]) -> None:
        for name, snapshot in services.items():
            self.proxy(name).update(snapshot)

    def _mark_all_dead(self) -> None:
        with self._lock:
            proxies = list(self._proxies.values())
        for proxy in proxies:
            snapshot = proxy.snapshot()
            snapshot["alive"] = False
            proxy.update(snapshot)


# ======================================================================
# Worker 子进程
# ======================================================================


def _build_deps() -> dict[str, Any]:
    """Worker 内可重建的依赖；不可 pickle 的对象不要从 Manager 传过来。"""
    deps: dict[str, Any] = {}
    try:
        from task_engine.tasks.weather_task import _MockWeatherAPI

        deps["weather_api"] = _MockWeatherAPI()
    except ImportError:
        logger.debug("worker: optional weather mock unavailable, skip")
    return deps


def _load_class(class_path: str) -> type[ThreadService]:
    module_name, _, class_name = class_path.rpartition(".")
    if not module_name or not class_name:
        raise ValueError(f"invalid class path: {class_path}")
    module = __import__(module_name, fromlist=[class_name])
    cls = getattr(module, class_name, None)
    if (
        cls is None
        or not isinstance(cls, type)
        or not issubclass(cls, ThreadService)
        or cls is ThreadService
    ):
        raise ValueError(f"not a ThreadService subclass: {class_path}")
    return cls


def _load_class_from_file(file_path: str, class_name: str) -> type[ThreadService]:
    """按源码文件加载任务类，兼容热注册表的版本化模块别名。"""
    import hashlib
    import importlib.util
    from pathlib import Path

    path = Path(file_path).resolve()
    if not path.is_file():
        raise ValueError(f"task file not found: {path}")
    # 仅用于从文件路径派生私有模块别名（非安全边界）；统一 sha256 便于审计与扫描
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:12]
    module_name = f"_worker_task_{digest}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"cannot load task file: {path}")
    module = importlib.util.module_from_spec(spec)
    # dataclasses / typing 需要模块在 sys.modules 中才能解析 __module__
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    cls = getattr(module, class_name, None)
    if (
        cls is None
        or not isinstance(cls, type)
        or not issubclass(cls, ThreadService)
        or cls is ThreadService
    ):
        raise ValueError(f"not a ThreadService subclass: {class_name} in {path}")
    return cls


def _build_service(spec: dict[str, Any], deps: dict[str, Any]) -> ThreadService:
    if spec.get("file") and spec.get("class_name"):
        cls = _load_class_from_file(str(spec["file"]), str(spec["class_name"]))
    else:
        cls = _load_class(str(spec["class_path"]))
    name = str(spec["name"])
    kwargs = build_service_kwargs(cls, extra_deps=deps)
    kwargs.update(spec.get("kwargs") or {})
    return cls(**kwargs, name=name)


def _configure_worker_logging(log_level: str, package_root: str) -> logging.Logger:
    if package_root not in sys.path:
        sys.path.insert(0, package_root)
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        format=f"%(asctime)s [worker:{os.getpid()}] %(levelname)s %(name)s: %(message)s",
    )
    return logging.getLogger("task_engine.worker")


class _WorkerSession:
    """Worker 消息循环会话：持有服务表、管道发送与心跳时间。"""

    def __init__(self, conn: Any, log: logging.Logger) -> None:
        self._conn = conn
        self._log = log
        self._send_lock = threading.Lock()
        self._deps = _build_deps()
        self._services: dict[str, ThreadService] = {}
        self._last_heartbeat = 0.0

    def send(self, message: dict[str, Any]) -> None:
        with self._send_lock:
            with contextlib.suppress(OSError, EOFError):
                self._conn.send(message)

    def _send_error(
        self, req_id: Any, error: str, *, error_type: str | None = None
    ) -> None:
        payload: dict[str, Any] = {
            "type": "response",
            "req_id": req_id,
            "ok": False,
            "error": error,
        }
        if error_type is not None:
            payload["error_type"] = error_type
        self.send(payload)

    def snapshot_all(self) -> dict[str, dict[str, Any]]:
        result: dict[str, dict[str, Any]] = {}
        for name, svc in self._services.items():
            snap = svc.snapshot()
            snap["alive"] = svc.alive
            result[name] = snap
        return result

    def _start_service(self, name: str, svc: ThreadService) -> None:
        if not svc.start():
            raise RuntimeError(f"service failed to start: {name}")
        self._services[name] = svc

    def start_initial(self, specs: list[dict[str, Any]]) -> bool:
        try:
            for spec in specs:
                name = str(spec["name"])
                self._start_service(name, _build_service(spec, self._deps))
        except Exception as exc:
            self._log.exception("worker initial start failed")
            self.send({"type": "fatal", "error": f"{type(exc).__name__}: {exc}"})
            return False
        return True

    def run_loop(self) -> None:
        self.send({"type": "ready", "services": self.snapshot_all()})
        while True:
            try:
                has_message = self._conn.poll(0.2)
            except (EOFError, OSError):
                break
            if has_message:
                try:
                    message = self._conn.recv()
                except (EOFError, OSError):
                    break
                if not self._dispatch(message):
                    break
            now = time.time()
            if now - self._last_heartbeat >= _HEARTBEAT_INTERVAL:
                self.send({"type": "heartbeat", "services": self.snapshot_all()})
                self._last_heartbeat = now
        self._cleanup()

    def _dispatch(self, message: dict[str, Any]) -> bool:
        cmd = message.get("cmd")
        req_id = message.get("req_id")
        if cmd == "shutdown":
            return False
        if cmd == "snapshot":
            self.send(
                {
                    "type": "response",
                    "req_id": req_id,
                    "ok": True,
                    "services": self.snapshot_all(),
                }
            )
        elif cmd in ("pause_service", "resume_service", "stop_service"):
            self._handle_service_control(str(cmd), message, req_id)
        elif cmd == "create_service":
            self._handle_create_service(message, req_id)
        elif cmd == "run_service_once":
            self._handle_run_service_once(message, req_id)
        elif cmd == "run_class_once":
            self._handle_run_class_once(message, req_id)
        else:
            self._send_error(req_id, f"unknown command: {cmd}")
        return True

    def _handle_service_control(
        self, cmd: str, message: dict[str, Any], req_id: Any
    ) -> None:
        name = str(message.get("name", ""))
        svc = self._services.get(name)
        if svc is None:
            self._send_error(req_id, f"service not found: {name}")
            return
        if cmd == "pause_service":
            svc.pause()
        elif cmd == "resume_service":
            svc.resume()
        else:
            try:
                svc.stop()
            finally:
                self._services.pop(name, None)
        self.send(
            {
                "type": "response",
                "req_id": req_id,
                "ok": True,
                "snapshot": {**svc.snapshot(), "alive": svc.alive},
            }
        )

    def _handle_create_service(self, message: dict[str, Any], req_id: Any) -> None:
        name = str(message.get("name", ""))
        try:
            if name in self._services:
                raise ValueError(f"service already exists: {name}")
            spec = {
                "name": name,
                "class_path": message.get("class_path") or "",
                "file": message.get("file") or "",
                "class_name": message.get("class_name") or "",
                "kwargs": message.get("kwargs") or {},
            }
            svc = _build_service(spec, self._deps)
            self._start_service(name, svc)
        except Exception as exc:
            self._send_error(req_id, str(exc), error_type=type(exc).__name__)
        else:
            self.send(
                {
                    "type": "response",
                    "req_id": req_id,
                    "ok": True,
                    "snapshot": {**svc.snapshot(), "alive": svc.alive},
                }
            )

    def _handle_run_service_once(self, message: dict[str, Any], req_id: Any) -> None:
        name = str(message.get("name", ""))
        svc = self._services.get(name)
        if svc is None:
            self._send_error(req_id, f"service not found: {name}")
            return
        _run_async(
            self.send,
            req_id,
            svc.execute_once,
            str(message.get("request_id") or ""),
        )

    def _handle_run_class_once(self, message: dict[str, Any], req_id: Any) -> None:
        class_path = str(message.get("class_path", ""))
        kwargs = message.get("kwargs") or {}
        try:
            cls = _load_class(class_path)
            temp = cls(**kwargs)
        except Exception as exc:
            self._send_error(req_id, str(exc), error_type=type(exc).__name__)
            return
        _run_async(
            self.send,
            req_id,
            temp.execute_once,
            str(message.get("request_id") or ""),
        )

    def _cleanup(self) -> None:
        for name, svc in list(self._services.items()):
            try:
                svc.stop()
            except Exception:
                self._log.exception("worker stop %s failed", name)
        self.send({"type": "stopped"})
        with contextlib.suppress(OSError):
            self._conn.close()


def _worker_main(
    conn: Any,
    specs: list[dict[str, Any]],
    log_level: str,
    package_root: str,
) -> None:
    log = _configure_worker_logging(log_level, package_root)
    session = _WorkerSession(conn, log)
    if not session.start_initial(specs):
        return
    session.run_loop()


def _run_async(send: Any, req_id: str, func: Any, request_id: str = "") -> None:
    """一次性执行放到线程里，避免阻塞心跳与命令处理。"""

    def runner() -> None:
        try:
            with request_log_context(request_id=request_id or req_id, trace_id=req_id):
                result = func()
        except Exception as exc:
            send(
                {
                    "type": "response",
                    "req_id": req_id,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            return
        try:
            send({"type": "response", "req_id": req_id, "ok": True, "result": result})
        except Exception as exc:  # 结果不可 pickle 时显式报错，而不是断开连接
            send(
                {
                    "type": "response",
                    "req_id": req_id,
                    "ok": False,
                    "error": f"result not serializable: {type(exc).__name__}: {exc}",
                }
            )

    threading.Thread(target=runner, name="worker-run-once", daemon=True).start()
