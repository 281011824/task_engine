"""任务引擎启动入口。

两种运行方式都支持：
  cd task_engine/ && python run.py                   ← cwd=task_engine/ 脚本模式
  cd .. && python -m task_engine.run                ← 包模式
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

# 让 `python run.py` 也能找到 task_engine 包（cwd=task_engine/ 时父目录才是包根）
_PKG_ROOT = Path(__file__).resolve().parent.parent  # /opt/stock_pro
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from task_engine import HealthServer, construct_service, discover_packages  # noqa: E402
from task_engine.config import ConfigError, ConfigStore, ConfigSyncLoop  # noqa: E402
from task_engine.core.coordination import (  # noqa: E402
    InstanceAgent,
    LeaderReconciler,
    make_store,
)
from task_engine.core.execution import (  # noqa: E402
    PROCESS,
    ExecutionError,
    resolve_execution,
    wants_process,
)
from task_engine.core.execution import describe as describe_execution  # noqa: E402
from task_engine.core.external import ExternalTaskRegistry  # noqa: E402
from task_engine.core.hot_registry import HotTaskRegistry  # noqa: E402
from task_engine.core.process_service import ProcessService  # noqa: E402
from task_engine.core.registry import ServiceDescriptor, build_service_kwargs  # noqa: E402
from task_engine.network.http.api_server import APIServer  # noqa: E402
from task_engine.tasks.registry_task import TaskRegistryTask  # noqa: E402

# ------------------------------------------------------------------ 日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("run")

_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"


def _configure_file_logging(
    path: str | Path,
    max_bytes: int,
    backups: int,
    *,
    replace_handlers: bool,
) -> Path:
    """挂载按大小轮转的文件日志；daemon 模式用它替代 stderr 重定向。"""
    log_path = Path(path).expanduser().resolve()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if replace_handlers:
        for handler in list(root.handlers):
            root.removeHandler(handler)
    rotating = RotatingFileHandler(
        log_path,
        maxBytes=max(0, int(max_bytes)),
        backupCount=max(0, int(backups)),
        encoding="utf-8",
    )
    rotating.setFormatter(logging.Formatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S"))
    root.addHandler(rotating)
    try:
        log_path.chmod(0o640)
    except OSError:
        pass
    return log_path


def _install_excepthooks() -> None:
    """daemon 的 stdout/stderr 已指向 /dev/null，未捕获异常必须写入日志。"""

    def _hook(exc_type, exc, tb) -> None:
        logging.getLogger("task_engine").critical(
            "uncaught exception", exc_info=(exc_type, exc, tb)
        )

    def _thread_hook(args) -> None:
        logging.getLogger("task_engine").critical(
            "uncaught thread exception in %s",
            getattr(args.thread, "name", "unknown"),
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = _hook
    threading.excepthook = _thread_hook


# ------------------------------------------------------------------ 主逻辑
def normalize_packages(raw: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """把 ``--tasks-package`` 的任意写法归一成去重、保序的包名列表。

    支持三种写法：单值（兼容旧调用）、重复传参、逗号分隔。
    """
    if raw is None:
        return []
    items = [raw] if isinstance(raw, str) else list(raw)
    packages: list[str] = []
    for item in items:
        for part in str(item).split(","):
            name = part.strip()
            if name and name not in packages:
                packages.append(name)
    return packages


def run_engine(
    *,
    tasks_package: str | list[str] = "tasks",
    http_host: str = "127.0.0.1",
    http_port: int = 8765,
    only: str | None = None,
    once: bool = False,
    watch_dirs: list[str] | None = None,
    scan_interval: float = 2.0,
    enable_hot_registry: bool = True,
    auto_start_new: bool = False,
    api_port: int = 0,
    auth_token: str = "",
    isolation_all: bool = False,
    # 🆕 多实例协调
    coordination: bool = False,
    redis_url: str | None = None,
    instance_id: str | None = None,
    zone: str = "default",
    capacity: int = 10,
    key_prefix: str = "te",
    daemon: bool = False,
    log_file: str = "",
    log_max_bytes: int = 10 * 1024 * 1024,
    log_backups: int = 5,
    # 🆕 Phase 1/2：Manager + Worker 进程池
    worker_process: bool = False,
    worker_options: dict | None = None,
    # 🆕 Phase 3：一次性任务持久队列
    job_db: str = "task_io_logs/jobs.db",
    job_concurrency: int = 8,
    job_lease_seconds: float = 300.0,
    job_max_attempts: int = 3,
    # 🆕 业务扩展（核心不感知任何具体业务）
    extensions: list | None = None,
    extension_args: object | None = None,
    # 🆕 统一配置目录（None = task_engine/config/）
    config_store: ConfigStore | None = None,
    # 🆕 远程 Transport Consumer（与协调模式的 --redis-url 互相独立）
    redis_stream_url: str | None = None,
    redis_stream: str | None = None,
    redis_group: str | None = None,
    redis_result_stream: str | None = None,
    nng_bind_url: str | None = None,
    nng_result_pub_url: str | None = None,
    nng_socket_type: str = "pull",
) -> int:
    """启动任务引擎。

    :param tasks_package: 扫描哪个包下的任务（默认 'tasks'）
    :param http_host: 健康检查监听地址
    :param http_port: 健康检查端口（0 = OS 分配）
    :param only: 只启动指定服务（逗号分隔），None 表示全部
    :param once: True 表示各任务跑一轮后退出
    """

    coordination_mode = bool(coordination)

    # ⓞ 统一配置：engine.json 校验失败就拒绝启动（配置写错不能带病运行）
    config_store = config_store or ConfigStore()
    try:
        config_store.ensure_dirs()
        config_store.load_engine()
        panel_cfg = config_store.panel_settings()
        external_cfg = config_store.external_settings()
    except ConfigError as exc:
        log.error("配置校验失败，拒绝启动：%s", exc)
        return 2
    log.info(
        "配置目录：%s（任务配置 %d 个）",
        config_store.root,
        len(config_store.task_names()),
    )
    _engine_started_at = time.time()
    if coordination_mode:
        # 协调模式：期望状态是唯一真源，--only/--isolation/--auto-start-new 不作用于本地启动
        if only:
            log.warning(
                "coordination mode: --only ignored (desired state drives placement)"
            )
        if isolation_all:
            log.warning(
                "coordination mode: --isolation ignored (per-desired isolation flag)"
            )
        if auto_start_new:
            log.warning(
                "coordination mode: --auto-start-new ignored (Agent drives local tasks)"
            )
        auto_start_new = False

    # 🆕 Phase 1：Worker 子进程模式（与协调模式/每任务进程隔离互斥）
    if worker_process:
        if coordination_mode:
            log.error("--worker-process 与 --coordination 不能同时启用")
            return 1
        if isolation_all:
            log.warning("worker 模式忽略 --isolation（任务在 Worker 内以线程运行）")
            isolation_all = False

    # 🆕 启动前：检查并清理占用 http_port / api_port 的旧进程（daemon 模式自动执行，前台只报警告）
    import subprocess as _sp

    def _kill_port(port: int, desc: str) -> bool:
        """杀掉占用指定 TCP 端口的进程。返回 True=成功释放 / 已空闲。"""
        if port <= 0:
            return True
        pids: list[int] = []
        try:
            r = _sp.run(
                ["fuser", f"{port}/tcp"], capture_output=True, text=True, timeout=5
            )
            if r.returncode == 0:
                pids = [int(p) for p in r.stdout.strip().split() if p.isdigit()]
        except (_sp.TimeoutExpired, FileNotFoundError):
            pass
        if not pids:
            return True  # 已空闲
        log.warning("%s 端口 %d 被进程 %s 占用，正在终止 ...", desc, port, pids)
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        # 等待释放
        for _ in range(20):
            time.sleep(0.1)
            try:
                _sp.run(["fuser", f"{port}/tcp"], capture_output=True, timeout=2)
            except _sp.TimeoutExpired:
                return False  # fuser 超时可能意味着端口已释放
            # 重查
            r = _sp.run(
                ["fuser", f"{port}/tcp"], capture_output=True, text=True, timeout=2
            )
            if r.returncode != 0 or not r.stdout.strip():
                break
        else:
            # 超时未释放 → SIGKILL
            log.warning("端口 %d SIGTERM 未释放，发送 SIGKILL", port)
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            time.sleep(1)
        # 最终验证
        try:
            r = _sp.run(
                ["fuser", f"{port}/tcp"], capture_output=True, text=True, timeout=3
            )
            if r.returncode == 0 and r.stdout.strip():
                log.error("端口 %d 仍被占用：%s", port, r.stdout.strip())
                return False
        except _sp.TimeoutExpired:
            pass
        log.info("端口 %d 已释放", port)
        return True

    # daemon 模式强制清理 + 失败直接返回
    if daemon and not once:
        ok1 = _kill_port(http_port, "HealthServer")
        ok2 = _kill_port(api_port, "APIServer") if api_port else True
        if not ok1 or not ok2:
            log.error("端口清理失败，daemon 模式拒绝启动（避免形成僵尸进程）")
            return 1
        # 清理旧 PID 文件（与 cli.py 共用同一个临时目录）
        old_pid = Path(tempfile.gettempdir()) / f"task_engine_{http_port}.pid"
        if old_pid.exists():
            try:
                old_pid.unlink()
            except OSError:
                pass
    else:
        # 前台模式：只警告，让用户自己决定是否先停
        for p in (http_port, api_port):
            if p <= 0:
                continue
            try:
                r = _sp.run(
                    ["fuser", f"{p}/tcp"], capture_output=True, text=True, timeout=3
                )
                if r.returncode == 0 and r.stdout.strip():
                    log.warning(
                        "端口 %d 已被占用（进程 %s），bind 可能会失败",
                        p,
                        r.stdout.strip(),
                    )
            except (_sp.TimeoutExpired, FileNotFoundError):
                pass

    # 🆕 daemon 模式：fork + detach + 真正脱离终端
    if daemon and not once:
        if os.fork() != 0:
            # 父进程 → 立即退出（shell 收回提示符）
            sys.exit(0)
        os.setsid()  # 新会话，脱离终端控制
        os.umask(0o027)  # 日志/数据库文件默认 640，避免 world-writable
        if os.fork() != 0:
            sys.exit(0)  # 二次 fork → 真正的守护进程（不再是 session leader）

        # --- 关键：用 os.dup2 替换底层 FD 0/1/2 ---
        # sys.stdout = open(...) 只换了 Python 对象，底层 FD 还连着旧终端！
        log_path = log_file or str(
            Path("task_io_logs") / f"task_engine_{http_port}.log"
        )
        # 先挂文件日志：路径不可写时能在终端看到错误，而不是静默失败
        log_path = str(
            _configure_file_logging(
                log_path,
                log_max_bytes,
                log_backups,
                replace_handlers=True,
            )
        )
        _install_excepthooks()

        devnull_fd = os.open(os.devnull, os.O_RDWR)
        for fd in (sys.stdin.fileno(), sys.stdout.fileno(), sys.stderr.fileno()):
            os.dup2(devnull_fd, fd)
        os.close(devnull_fd)
        log.info("Daemon mode: PID=%d, log=%s", os.getpid(), log_path)

    elif log_file:
        # 前台运行也可选文件日志，同时保留控制台输出
        _configure_file_logging(
            log_file,
            log_max_bytes,
            log_backups,
            replace_handlers=False,
        )

    # ① 自动发现（支持多个任务包：内置任务 + 外部子项目同进程统一调控）
    packages = normalize_packages(tasks_package)
    if not packages:
        log.error("--tasks-package 不能为空")
        return 1
    descriptors, conflicts = discover_packages(packages)
    if conflicts:
        for item in conflicts:
            log.error("%s", item)
        log.error("启动中止：存在跨包服务重名，请给任务改名（%s）", ", ".join(packages))
        return 2
    if not descriptors and not coordination_mode:
        log.error("No services found under %s/.", ", ".join(packages))
        return 1

    log.info(
        "Discovered %d services: %s", len(descriptors), [d.name for d in descriptors]
    )

    # ② 过滤
    selected = descriptors
    if only:
        want = {s.strip() for s in only.split(",") if s.strip()}
        selected = [d for d in descriptors if d.name in want]
        log.info("Filtered to: %s", [d.name for d in selected])

    # ②.0 任务级配置：先把当前任务集落盘，再按 enabled 过滤
    if not coordination_mode:
        try:
            config_store.sync([], descriptors=descriptors, force=True)
            kept = []
            for d in selected:
                if not config_store.get_task(d.name).enabled:
                    log.info("配置 enabled=false，跳过任务：%s", d.name)
                    continue
                kept.append(d)
            selected = kept
        except ConfigError as exc:
            log.error("任务配置校验失败：%s", exc)
            return 2

    # ②.1 执行载体：任务只声明期望，最终由引擎解析并决定实际载体。
    #      auto 只在线程/异步之间决策；声明 process 必须显式，声明非法则拒绝启动。
    carriers: dict[str, str] = {}
    if worker_process:
        log.info(
            "worker 模式：全部任务在 Worker 子进程内以线程运行，"
            "逐任务的 execution 声明不在此模式生效"
        )
    elif not coordination_mode:
        try:
            for d in selected:
                carriers[d.name] = resolve_execution(d.cls)
                log.info("执行载体 %s → %s", d.name, describe_execution(d.cls))
        except ExecutionError as exc:
            log.error("执行载体声明有误，拒绝启动：%s", exc)
            return 2

    # ③ 准备依赖（实际项目里换成 DB / Redis / Config 等）
    # 支持两种调用方式：`python run.py` (cwd=task_engine/) 或 `python -m task_engine.run`
    deps = {}
    try:
        from task_engine.tasks.weather_task import _MockWeatherAPI
    except ImportError:
        from tasks.weather_task import _MockWeatherAPI
    deps["weather_api"] = _MockWeatherAPI()

    # ④ 构造实例（自动注入；支持子进程隔离）
    def _make_service(d):
        try:
            task_params = config_store.get_task(d.name).params
        except ConfigError as exc:
            raise ConfigError(f"{d.name}: {exc}") from exc
        if (
            carriers.get(d.name) == PROCESS
            or isolation_all
            or getattr(d.cls, "process_isolated", False)
        ):
            return ProcessService.from_descriptor(
                d, extra_deps=deps, params=task_params
            )
        return construct_service(d, extra_deps=deps, params=task_params)

    # ④ 构造实例（协调模式下不预构造本地任务 —— Agent 按期望状态驱动启停）
    worker = None
    if worker_process:
        from task_engine.core.worker_pool import WorkerPool

        worker_specs = [
            {"name": d.name, "class_path": f"{d.module_path}.{d.cls.__name__}"}
            for d in selected
            if d.name != "task_registry"
        ]
        worker = WorkerPool(
            worker_specs,
            log_level=logging.getLevelName(log.getEffectiveLevel()),
            package_root=str(_PKG_ROOT),
            **(worker_options or {}),
        )
        if not worker.start():
            log.error("Worker 启动失败，终止引擎")
            return 1
        services: list = [worker.proxy(spec["name"]) for spec in worker_specs]
        log.info("Worker mode ON: manager pid=%d, tasks=%d", os.getpid(), len(services))
    elif coordination_mode:
        services: list = []
    else:
        services = [_make_service(d) for d in selected]

    # ④.2 🆕 远程 Transport Consumer：节点级任务入口，与本地任务并列启动
    if redis_stream_url or nng_bind_url:
        if coordination_mode:
            log.warning(
                "remote transport consumers run locally; coordination does not manage them"
            )
        if redis_stream_url:
            if importlib.util.find_spec("redis") is None:
                log.error("--redis-stream-url requires 'pip install redis'")
                return 1
            from task_engine.tasks.redis_consumer import RedisConsumerTask

            consumer = RedisConsumerTask(
                redis_url=redis_stream_url,
                stream=redis_stream or None,
                group=redis_group or None,
                result_stream=redis_result_stream or None,
                name="redis_consumer",
            )
            if not consumer.ready:
                log.error(
                    "Redis transport consumer failed to connect: %s", redis_stream_url
                )
                return 1
            services.append(consumer)
            log.info(
                "Remote transport ON: Redis Stream %s (group=%s, result=%s)",
                redis_stream or RedisConsumerTask.DEFAULT_STREAM,
                redis_group or RedisConsumerTask.DEFAULT_GROUP,
                redis_result_stream or RedisConsumerTask.DEFAULT_RESULT_STREAM,
            )

        if nng_bind_url:
            if (
                importlib.util.find_spec("pynng") is None
                and importlib.util.find_spec("nng") is None
            ):
                log.error("--nng-bind requires 'pip install pynng'")
                return 1
            from task_engine.tasks.nng_consumer import NngConsumerTask

            nng_consumer = NngConsumerTask(
                bind_url=nng_bind_url,
                socket_type=nng_socket_type,
                result_pub_url=nng_result_pub_url or None,
                name="nng_consumer",
            )
            if not nng_consumer.ready:
                nng_consumer.stop()
                log.error("NNG transport consumer failed to listen on %s", nng_bind_url)
                return 1
            services.append(nng_consumer)
            log.info(
                "Remote transport ON: NNG %s bind=%s result_pub=%s",
                nng_socket_type,
                nng_bind_url,
                nng_result_pub_url or "off (结果不会回传)",
            )

    # ④.5 业务扩展：加载即启用，核心只提供契约与路由表
    from task_engine.core.events import get_event_bus
    from task_engine.core.extensions import ExtensionContext, RouteRegistry

    stop_event = threading.Event()
    # 面板控制：停止/重启都收敛到同一条优雅停机路径
    restart_requested = threading.Event()
    engine_control = None
    if panel_cfg["allow_engine_control"]:

        def _panel_stop() -> None:
            log.warning("面板请求停止引擎")
            stop_flag["v"] = True
            stop_event.set()

        def _panel_restart() -> None:
            log.warning("面板请求重启引擎")
            restart_requested.set()
            stop_flag["v"] = True
            stop_event.set()

        engine_control = {"stop": _panel_stop, "restart": _panel_restart}
    extension_routes = RouteRegistry()
    extension_ctx = ExtensionContext(
        args=extension_args if extension_args is not None else argparse.Namespace(),
        event_bus=get_event_bus(),
        routes=extension_routes,
        state_dir="task_io_logs",
        stop_event=stop_event,
    )
    active_extensions: list = []
    for extension in extensions or []:
        try:
            extension.register_routes(extension_ctx)
            extension.start(extension_ctx)
            active_extensions.append(extension)
            log.info("extension started: %s", extension.status())
        except Exception:
            log.exception(
                "extension %s failed to start", getattr(extension, "name", extension)
            )

    stop_flag = {"v": False}
    services_lock = threading.RLock()

    # ⑤ 热发现注册表（可选）：运行期扫描任务目录，新文件自动进入任务池
    registry = None
    if enable_hot_registry and len(packages) > 1:
        # 热注册表按「单包 + 版本化别名」建模，多包共用会互相污染，明确关掉而不是假装支持
        log.warning(
            "多任务包模式下热发现不可用，已自动禁用（packages=%s）；需要热更请单包启动",
            packages,
        )
        enable_hot_registry = False
    if enable_hot_registry:
        pkg = importlib.import_module(packages[0])
        pkg_root = Path(pkg.__file__).resolve().parent  # type: ignore[arg-type]
        roots = [pkg_root] + [Path(p).resolve() for p in (watch_dirs or [])]
        registry = HotTaskRegistry(roots, package=packages[0])
        initial = registry.refresh()
        log.info(
            "Hot registry ready: roots=%s active=%d (generation=%d)",
            registry.roots,
            len(registry.active_records()),
            initial["generation"],
        )

        def _on_hot_change(diff: dict) -> None:
            if not auto_start_new or stop_flag["v"]:
                return
            for item in diff.get("added", []):
                rec = registry.resolve(item["name"], item.get("version"))
                if rec is None:
                    continue
                if any(s.name == rec.name for s in services):
                    continue
                try:
                    if worker is not None:
                        svc = worker.create_service(
                            class_path=f"{rec.module}.{rec.class_name}",
                            name=rec.name,
                            kwargs={},
                            file=rec.file,
                            class_name=rec.class_name,
                        )
                    elif isolation_all or wants_process(rec.cls):
                        svc = ProcessService.from_record(
                            rec,
                            kwargs=build_service_kwargs(rec.cls, extra_deps=deps),
                        )
                    else:
                        svc = construct_service(
                            ServiceDescriptor(rec.name, rec.cls, rec.module),
                            extra_deps=deps,
                        )
                    if worker is None and not svc.start():
                        log.error(
                            "Hot registry: auto-start %s failed to become ready",
                            rec.name,
                        )
                        continue
                    with services_lock:
                        services.append(svc)
                    log.info(
                        "Hot registry: auto-started new task %s (v%s)",
                        rec.name,
                        rec.version,
                    )
                except Exception:
                    log.exception("Hot registry: auto-start %s failed", rec.name)

        registry.on_change = _on_hot_change
        if auto_start_new:
            # 初次扫描发生在注册回调之前：补启动外部 watch 目录中的任务。
            # 包内任务仍交给 --only/默认选择逻辑，避免绕过 --only。
            external_added = []
            for item in initial.get("added", []):
                rec = registry.resolve(item["name"], item.get("version"))
                if rec is None or not rec.file:
                    continue
                if not Path(rec.file).resolve().is_relative_to(pkg_root):
                    external_added.append(item)
            if external_added:
                _on_hot_change({"added": external_added})
        services.append(
            TaskRegistryTask(
                registry=registry,
                interval=scan_interval,
                name="task_registry",
            )
        )

    # ⑤b 🆕 多实例协调：store + agent + leader（期望状态驱动，替代本地预启动）
    coord_store = None
    coord_agent = None
    coord_leader = None
    if coordination_mode:
        inst_id = instance_id or f"{socket.gethostname()}-{os.getpid()}"
        coord_store = make_store(redis_url=redis_url, prefix=key_prefix)
        backend = "redis" if redis_url else "memory"
        log.info(
            "Coordination ON: instance_id=%s zone=%s capacity=%d backend=%s prefix=%s",
            inst_id,
            zone,
            capacity,
            backend,
            key_prefix,
        )
        if backend == "memory":
            log.warning(
                "coordination: memory store is single-process only; "
                "pass --redis-url for true multi-instance",
            )
        coord_agent = InstanceAgent(
            store=coord_store,
            instance_id=inst_id,
            services=services,
            services_lock=services_lock,
            registry=registry,
            zone=zone,
            capacity=capacity,
        )
        coord_leader = LeaderReconciler(store=coord_store, instance_id=inst_id)
        with services_lock:
            services.append(coord_leader)  # 先 leader（停机时先停协调面）
            services.append(coord_agent)

    # ⑥ 启动 HealthServer（监控端点）
    #    外部任务租约表与 APIServer 共用：/status 只读聚合，/api/v1/external/* 管理
    external_registry = ExternalTaskRegistry(
        heartbeat_interval=external_cfg["heartbeat_interval"],
        lost_factor=external_cfg["lost_factor"],
    )
    health = HealthServer(
        services, host=http_host, port=http_port, external_registry=external_registry
    )
    health.start()

    # ⑦ 可选控制 API（动态注册 / 任务类型 / 服务管理 / 一次性执行）
    api = None
    job_store = None
    if api_port:
        if job_db.strip().lower() in ("", "0", "off", "none", "false"):
            log.warning("Durable job queue disabled (--job-db off)")
        elif coordination_mode:
            log.warning("协调模式下禁用本地持久队列（跨实例任务请走调度层）")
        else:
            from task_engine.core.job_queue import JobQueueStore

            job_path = Path(job_db).expanduser().resolve()
            job_store = JobQueueStore(job_path)
            log.info("Durable job queue: %s", job_path)

        # 面板「参数调整」：按最新 config/tasks/<name>.json 重建任务实例
        def _restart_task(name: str) -> tuple[bool, str]:
            descriptor = next((d for d in descriptors if d.name == name), None)
            if descriptor is None:
                return False, (
                    "该任务不在发现列表中（可能是运行期动态注册）；"
                    "请先 DELETE 再用 POST /api/v1/services 重新创建"
                )
            with services_lock:
                old = next((s for s in services if s.name == name), None)
                if old is not None:
                    old.stop()
                    services.remove(old)
            try:
                service = _make_service(descriptor)
                if not service.start():
                    return False, "新实例启动失败（详见引擎日志）"
            except Exception as exc:
                log.exception("重启任务 %s 失败", name)
                return False, f"{type(exc).__name__}: {exc}"
            with services_lock:
                services.append(service)
            config_store.sync(list(services), descriptors=descriptors)
            log.info("任务已按最新配置重启：%s", name)
            return True, "已按最新配置重启"

        api_kwargs = {
            "services": services,
            "host": http_host,
            "port": api_port,
            "auth_token": auth_token,
            "registry": registry,
            "worker": worker,
            "job_store": job_store,
            "job_concurrency": job_concurrency,
            "job_lease_seconds": job_lease_seconds,
            "job_max_attempts": job_max_attempts,
            "extension_routes": extension_routes,
            "external_registry": external_registry,
            "config_store": config_store,
            "panel_settings": panel_cfg,
            "engine_info": {
                "pid": os.getpid(),
                "host": http_host,
                "health_port": http_port,
                "api_port": api_port,
                "started_at": _engine_started_at,
                "mode": (
                    "coordination"
                    if coordination_mode
                    else "worker"
                    if worker_process
                    else "single"
                ),
                "config_root": str(config_store.root),
            },
            "engine_control": engine_control,
            "service_control": {"restart": _restart_task},
        }
        if coordination_mode:
            api_kwargs.update(
                store=coord_store,
                instance_id=inst_id,
                agent=coord_agent,
            )
        api = APIServer(**api_kwargs)
        api.start()
        if api._httpd is None:
            log.error("APIServer failed to start on %s:%d", http_host, api_port)
            health.stop()
            return 1

    # ⑧ 启动所有服务
    for svc in services:
        svc.start()

    log.info(
        "All services running. Health: http://%s:%d/status",
        http_host,
        health._actual_port,
    )
    if api is not None:
        log.info("Control API: http://%s:%d/api/v1", http_host, api_port)
    log.info("Press Ctrl+C to stop gracefully.")

    # ⑧.1 配置同步：把运行中的任务持续写回 config/tasks 与 registry.json
    def _services_snapshot() -> list:
        with services_lock:
            return list(services)

    config_store.sync(_services_snapshot(), descriptors=descriptors, force=True)
    config_sync_interval = max(1.0, min(scan_interval, 5.0))
    config_sync = ConfigSyncLoop(
        config_store,
        _services_snapshot,
        descriptors_provider=lambda: descriptors,
        interval=config_sync_interval,
    )
    config_sync.start()
    log.info(
        "配置同步已启动：%s（每 %.1fs）", config_store.tasks_dir, config_sync_interval
    )

    # 🆕 写 PID 文件（与 cli.py 约定一致：同一个临时目录）
    _pid_file = Path(tempfile.gettempdir()) / f"task_engine_{http_port}.pid"
    _pid_file.write_text(str(os.getpid()))
    log.debug("PID file written: %s", _pid_file)

    # ⑨ 优雅退出处理

    def _on_signal(*_):
        if stop_flag["v"]:
            log.warning("Force exit!")
            sys.exit(1)
        stop_flag["v"] = True
        log.info("Signal received, stopping ...")

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    if once:
        # 跑一轮就等所有服务退出（daemon 线程不会阻塞，所以 sleep 一下让它执行）
        time.sleep(3)
    else:
        # 常驻：等待信号
        try:
            while not stop_flag["v"]:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass

    # ⑩ 优雅停
    # 🆕 先清理 PID 文件（避免孤儿文件）
    try:
        _pid_file.unlink(missing_ok=True)
    except Exception:
        pass

    log.info("Stopping services ...")
    # 业务扩展最先停（可能产生外部副作用），并唤醒其 SSE 循环
    stop_event.set()
    for extension in reversed(active_extensions):
        try:
            extension.stop()
        except Exception:
            log.exception(
                "stop extension %s failed", getattr(extension, "name", extension)
            )
    # 协调模式：先停 Leader（停止分配写入），再停 Agent（回收本地任务 + 释放锁）
    if coord_leader is not None:
        try:
            coord_leader.stop()
        except Exception:
            log.exception("stop leader failed")
    if coord_agent is not None:
        try:
            coord_agent.stop()
        except Exception:
            log.exception("stop agent failed")
    for svc in list(services):
        if svc in (coord_leader, coord_agent):
            continue  # 已显式停止
        try:
            svc.stop()
        except Exception:
            log.exception("stop %s failed", getattr(svc, "name", svc))
    if worker is not None:
        try:
            worker.stop()
        except Exception:
            log.exception("stop worker failed")
    health.stop()
    if api is not None:
        api.stop()
    config_sync.stop()
    if job_store is not None:
        try:
            job_store.close()
        except Exception:
            log.exception("close job store failed")
    if coord_store is not None:
        try:
            coord_store.close()
        except Exception:
            log.exception("close coord store failed")

    # ⑪ 打印最终状态
    final_status = health.status()
    log.info(
        "Final status:\n%s", json.dumps(final_status, indent=2, ensure_ascii=False)
    )

    # ⑫ 面板重启请求：端口已释放，用同一 argv 起一个脱离会话的新进程
    if restart_requested.is_set():
        time.sleep(0.5)
        _spawn_replacement()
    return 0


def _spawn_replacement() -> None:
    """重启引擎：用当前 argv 起一个脱离会话的新进程。

    只在旧进程完成优雅停机、端口释放之后调用；失败只记录，不再抛。
    """
    cmd = [sys.executable, *sys.argv]
    log_dir = Path("task_io_logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "engine_restart.log"
    try:
        with open(log_path, "ab") as handle:
            process = subprocess.Popen(
                cmd,
                stdout=handle,
                stderr=handle,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
                cwd=os.getcwd(),
            )
    except OSError:
        log.exception("重启失败：无法启动替代进程（cmd=%s）", cmd)
        return
    log.info("已启动替代进程 pid=%s（日志 %s）", process.pid, log_path)


def _prescan_config_dir(argv: list[str] | None) -> str:
    """在完整 parser 之前确定配置目录（--config-dir > 环境变量 > 包内默认）。"""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument(
        "--config-dir", default=os.environ.get("TASK_ENGINE_CONFIG_DIR", "")
    )
    known, _ = pre.parse_known_args(argv)
    return known.config_dir


def _flag_given(argv: list[str], flag: str) -> bool:
    return any(item == flag or item.startswith(f"{flag}=") for item in argv)


def _bootstrap_extension_specs(argv: list[str] | None) -> list[str]:
    """在完整 parser 构建前先取出 --extension，便于扩展注册自己的参数。"""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--extension", action="append", default=[])
    known, _ = pre.parse_known_args(argv)
    specs: list[str] = []
    for raw in known.extension:
        specs.extend(part.strip() for part in raw.split(",") if part.strip())
    return specs


def main(argv: list[str] | None = None) -> int:
    try:
        from task_engine.core.extensions import load_extensions

        extensions = load_extensions(_bootstrap_extension_specs(argv))
    except Exception as exc:
        print(f"extension load failed: {exc}", file=sys.stderr)
        return 2

    # 🆕 统一配置目录：先校验并转换成 argparse 默认值（命令行显式传参仍优先）
    config_store = ConfigStore(_prescan_config_dir(argv))
    try:
        config_defaults = config_store.parser_defaults()
    except ConfigError as exc:
        print(f"config load failed: {exc}", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(description="Task Engine")
    parser.add_argument(
        "--config-dir",
        default=str(config_store.root),
        help="统一配置目录（默认 task_engine/config 或 $TASK_ENGINE_CONFIG_DIR）",
    )
    parser.add_argument(
        "--tasks-package",
        action="append",
        default=None,
        help="扫描的任务包；可重复或用逗号分隔（默认 task_engine.tasks）",
    )
    parser.add_argument("--http-host", default="127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8765)
    parser.add_argument("--only", help="逗号分隔，只启动指定服务")
    parser.add_argument("--once", action="store_true", help="跑一轮后退出")
    parser.add_argument("--list-services", action="store_true", help="只打印发现的服务")
    parser.add_argument(
        "--watch-dir",
        action="append",
        default=[],
        help="额外热加载目录（可重复；放入 .py 即自动注册）",
    )
    parser.add_argument(
        "--scan-interval", type=float, default=2.0, help="热发现扫描周期（秒，默认 2）"
    )
    parser.add_argument(
        "--no-hot-registry", action="store_true", help="关闭运行期热发现"
    )
    parser.add_argument(
        "--auto-start-new",
        action="store_true",
        help="发现新任务后自动实例化并启动（默认仅注册）",
    )
    parser.add_argument(
        "--isolation",
        action="store_true",
        help="所有任务在独立子进程中运行（崩溃隔离）",
    )
    parser.add_argument(
        "--worker-process",
        action="store_true",
        help="Phase 1/2：Manager 进程 + Worker 子进程托管任务",
    )
    parser.add_argument(
        "--worker-max",
        type=int,
        default=4,
        help="Worker 上限（默认 4，且不超过 CPU 核数）",
    )
    parser.add_argument(
        "--worker-scale-up-cpu",
        type=float,
        default=75.0,
        help="扩容 CPU 阈值（百分比，默认 75）",
    )
    parser.add_argument(
        "--worker-scale-down-cpu",
        type=float,
        default=35.0,
        help="缩容 CPU 阈值（百分比，默认 35）",
    )
    parser.add_argument(
        "--worker-scale-up-windows",
        type=int,
        default=3,
        help="连续多少个采样窗口超阈值才扩容（默认 3）",
    )
    parser.add_argument(
        "--worker-scale-up-tasks",
        type=int,
        default=0,
        help="任务数达到该值且 CPU 超过缩容阈值时扩容；0=关闭",
    )
    parser.add_argument(
        "--worker-sample-interval",
        type=float,
        default=5.0,
        help="负载采样间隔秒（默认 5）",
    )
    parser.add_argument(
        "--worker-scale-cooldown",
        type=float,
        default=60.0,
        help="两次扩缩之间的冷却秒（默认 60）",
    )
    parser.add_argument(
        "--worker-scale-down-idle",
        type=float,
        default=600.0,
        help="低负载持续多少秒后缩容（默认 600）",
    )
    parser.add_argument(
        "--job-db",
        default="task_io_logs/jobs.db",
        help="一次性任务持久队列 SQLite 路径（默认 task_io_logs/jobs.db；传 off 关闭）",
    )
    parser.add_argument(
        "--job-concurrency",
        type=int,
        default=8,
        help="一次性任务并发执行数（默认 8，I/O 型可继续调高）",
    )
    parser.add_argument(
        "--job-lease", type=float, default=300.0, help="任务租约秒数（默认 300）"
    )
    parser.add_argument(
        "--job-max-attempts",
        type=int,
        default=3,
        help="任务最大尝试次数（默认 3，超过进入死信）",
    )
    # 🆕 业务扩展：可重复；spec 为 module[:Class]
    parser.add_argument(
        "--extension",
        action="append",
        default=[],
        help="加载业务扩展模块，如 --extension mypkg.business（可重复）",
    )
    parser.add_argument(
        "--api-port", type=int, default=0, help="控制 API 端口（0=关闭）"
    )
    parser.add_argument(
        "--auth-token", default="", help="控制 API 鉴权 token（非回环地址时必须设置）"
    )
    # 🆕 多实例协调
    parser.add_argument(
        "--coordination",
        action="store_true",
        help="启用多实例协调（期望状态驱动，需配合 --redis-url）",
    )
    parser.add_argument(
        "--redis-url",
        default=None,
        help="协调存储 Redis URL（缺省用内存存储，仅单进程可用）",
    )
    # 🆕 远程 Transport Consumer（任务入口；与上面的协调 --redis-url 独立）
    parser.add_argument(
        "--redis-stream-url",
        default=None,
        help="启用 Redis Stream 任务入口（独立于协调 --redis-url）",
    )
    parser.add_argument(
        "--redis-stream",
        default=None,
        help="任务 Stream 名（默认 task_engine:run_requests）",
    )
    parser.add_argument(
        "--redis-group", default=None, help="Consumer Group（默认 task-engine-grp）"
    )
    parser.add_argument(
        "--redis-result-stream",
        default=None,
        help="结果 Stream 名（默认 task_engine:results）",
    )
    parser.add_argument(
        "--nng-bind",
        default=None,
        help="启用 NNG 任务入口，如 tcp://*:16400（PULL/SUB bind）",
    )
    parser.add_argument(
        "--nng-result-pub",
        default=None,
        help="NNG 结果 PUB bind，如 tcp://*:16401；不填则不回传结果",
    )
    parser.add_argument(
        "--nng-socket-type",
        choices=("pull", "sub"),
        default="pull",
        help="NNG 入口 socket 类型（默认 pull）",
    )
    parser.add_argument(
        "--instance-id", default=None, help="实例 ID（缺省 主机名-pid）"
    )
    parser.add_argument("--zone", default="default", help="可用区标识（调度亲和用）")
    parser.add_argument("--capacity", type=int, default=10, help="本机任务容量上限")
    parser.add_argument(
        "--key-prefix", default="te", help="Redis 键前缀（多环境 / 多集群隔离）"
    )
    parser.add_argument(
        "--daemon",
        action="store_true",
        help="后台模式（fork + detach；日志默认 task_io_logs/task_engine_<port>.log）",
    )
    parser.add_argument(
        "--log-file",
        default="",
        help="日志文件路径（daemon 默认 task_io_logs/task_engine_<port>.log）",
    )
    parser.add_argument(
        "--log-max-bytes",
        type=int,
        default=10 * 1024 * 1024,
        help="单个日志文件大小上限，默认 10MB；0 表示不轮转",
    )
    parser.add_argument(
        "--log-backups", type=int, default=5, help="日志轮转保留份数，默认 5"
    )
    parser.add_argument(
        "--history-db",
        default="task_io_logs/run_history.db",
        help="运行历史 SQLite 路径（默认 task_io_logs/run_history.db；传 off 关闭）",
    )
    for extension in extensions:
        extension.register_cli(parser)
    # append 类参数不能走 set_defaults（会把配置值与命令行值叠加），单独处理
    parser.set_defaults(
        **{
            key: value
            for key, value in config_defaults.items()
            if key not in ("tasks_package", "watch_dir")
        }
    )
    args = parser.parse_args(argv)
    cli_argv = list(sys.argv[1:] if argv is None else argv)
    if "tasks_package" in config_defaults and not _flag_given(
        cli_argv, "--tasks-package"
    ):
        args.tasks_package = config_defaults["tasks_package"]
    if "watch_dir" in config_defaults and not _flag_given(cli_argv, "--watch-dir"):
        args.watch_dir = config_defaults["watch_dir"]

    # 🆕 运行历史：写入环境变量，供所有任务实例与子进程共享
    history_db = args.history_db.strip()
    if history_db.lower() in ("", "0", "off", "none", "false"):
        os.environ.pop("TASK_ENGINE_HISTORY_DB", None)
    else:
        os.environ["TASK_ENGINE_HISTORY_DB"] = str(
            Path(history_db).expanduser().resolve()
        )

    packages = normalize_packages(args.tasks_package) or ["task_engine.tasks"]

    if args.list_services:
        descriptors, conflicts = discover_packages(packages)
        for d in descriptors:
            print(
                json.dumps(
                    {"name": d.name, "module": d.module_path}, ensure_ascii=False
                )
            )
        for item in conflicts:
            print(json.dumps({"error": item}, ensure_ascii=False))
        return 2 if conflicts else 0

    return run_engine(
        tasks_package=packages,
        http_host=args.http_host,
        http_port=args.http_port,
        only=args.only,
        once=args.once,
        watch_dirs=args.watch_dir,
        scan_interval=args.scan_interval,
        enable_hot_registry=not args.no_hot_registry,
        auto_start_new=args.auto_start_new,
        api_port=args.api_port,
        auth_token=args.auth_token,
        isolation_all=args.isolation,
        coordination=args.coordination,
        redis_url=args.redis_url,
        instance_id=args.instance_id,
        zone=args.zone,
        capacity=args.capacity,
        key_prefix=args.key_prefix,
        daemon=args.daemon,
        log_file=args.log_file,
        log_max_bytes=args.log_max_bytes,
        log_backups=args.log_backups,
        worker_process=args.worker_process,
        worker_options={
            "max_workers": args.worker_max,
            "scale_up_cpu": args.worker_scale_up_cpu,
            "scale_down_cpu": args.worker_scale_down_cpu,
            "scale_up_windows": args.worker_scale_up_windows,
            "scale_up_tasks": args.worker_scale_up_tasks,
            "sample_interval": args.worker_sample_interval,
            "cooldown": args.worker_scale_cooldown,
            "scale_down_idle": args.worker_scale_down_idle,
        },
        job_db=args.job_db,
        job_concurrency=args.job_concurrency,
        job_lease_seconds=args.job_lease,
        job_max_attempts=args.job_max_attempts,
        extensions=extensions,
        extension_args=args,
        redis_stream_url=args.redis_stream_url,
        redis_stream=args.redis_stream,
        redis_group=args.redis_group,
        redis_result_stream=args.redis_result_stream,
        nng_bind_url=args.nng_bind,
        nng_result_pub_url=args.nng_result_pub,
        nng_socket_type=args.nng_socket_type,
        config_store=config_store,
    )


if __name__ == "__main__":
    sys.exit(main())
