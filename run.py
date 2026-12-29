"""任务引擎启动入口。

两种运行方式都支持：
  cd task_engine/ && python run.py                   ← cwd=task_engine/ 脚本模式
  cd .. && python -m task_engine.run                ← 包模式
"""

from __future__ import annotations

import argparse
import contextlib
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
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from task_engine.core.coordination.agent import InstanceAgent
    from task_engine.core.coordination.leader import LeaderReconciler
    from task_engine.core.coordination.store import DesiredStateStore
    from task_engine.core.extensions import ExtensionContext, RouteRegistry
    from task_engine.core.job_queue import JobQueueStore
    from task_engine.core.security.gate import SecurityGate
    from task_engine.core.worker_pool import WorkerPool

# 让 `python run.py` 也能找到 task_engine 包（cwd=task_engine/ 时父目录才是包根）
_PKG_ROOT = Path(__file__).resolve().parent.parent  # /opt/stock_pro
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from task_engine import (  # noqa: E402
    HealthServer,
    __version__,
    construct_service,
    discover_packages,
)
from task_engine.common.logging_utils import (  # noqa: E402
    ContextTextFormatter,
    StructuredFormatter,
    install_log_context_factory,
)
from task_engine.config import ConfigError, ConfigStore, ConfigSyncLoop  # noqa: E402
from task_engine.core.coordination import (  # noqa: E402
    InstanceAgent,
    LeaderReconciler,
    make_store,
)
from task_engine.core.environment_checks import (  # noqa: E402
    StartupEnvironmentError,
    validate_startup_environment,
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
_LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"


def _console_formatter() -> logging.Formatter:
    if os.environ.get("TASK_ENGINE_LOG_FORMAT", "text").strip().lower() == "json":
        return StructuredFormatter()
    return ContextTextFormatter(_LOG_FORMAT, datefmt="%H:%M:%S")


def _file_formatter() -> logging.Formatter:
    if os.environ.get("TASK_ENGINE_LOG_FORMAT", "json").strip().lower() == "text":
        return ContextTextFormatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    return StructuredFormatter()


logging.basicConfig(level=logging.INFO, datefmt="%H:%M:%S")
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(_console_formatter())
install_log_context_factory()
log = logging.getLogger("run")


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
    rotating.setFormatter(_file_formatter())
    root.addHandler(rotating)
    with contextlib.suppress(OSError):
        log_path.chmod(0o640)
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


def _read_pid_file(port: int) -> int | None:
    """读取 /tmp/task_engine_<port>.pid；文件缺失或内容非法返回 None。"""
    path = Path(tempfile.gettempdir()) / f"task_engine_{port}.pid"
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        log.debug("pid file not readable for port %s: %s", port, path)
        return None
    return int(raw) if raw.isdigit() else None


def _port_owner_pids(port: int) -> list[int] | None:
    """端口占用者 PID；空列表 = 空闲；None = fuser 不可用，无法判定。"""
    try:
        result = subprocess.run(
            ["fuser", f"{port}/tcp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError):
        log.debug("fuser unavailable/timeout while probing port %s", port)
        return None
    if result.returncode != 0:
        return []
    return [int(pid) for pid in result.stdout.split() if pid.isdigit()]


def split_only(raw: str | None) -> set[str]:
    """解析 ``--only``：逗号或空白（空格/制表符）混写都支持，去空去重。"""
    if not raw:
        return set()
    return {part for part in raw.replace(",", " ").split() if part}


def _kill_port(port: int, desc: str, *, expected_pid: int | None) -> bool:
    """只终止 PID 文件记录的旧引擎进程，绝不误杀占用同一端口的无关进程。

    expected_pid 取自 /tmp/task_engine_<http_port>.pid；与实际占用者不一致时说明
    占用者不是本引擎，直接返回 False 由调用方拒绝启动（fail loud，不静默降级）。
    """
    if port <= 0:
        return True
    pids = _port_owner_pids(port)
    if pids is None:
        log.error("%s 端口 %d 占用者无法判定（fuser 不可用），拒绝清理", desc, port)
        return False
    if not pids:
        return True  # 已空闲
    if expected_pid is None or expected_pid not in pids:
        # 优雅停机时 PID 文件先删、端口稍后才释放，给一个 3s 观察窗口再判定归属
        for _ in range(15):
            time.sleep(0.2)
            current = _port_owner_pids(port)
            if current == []:
                log.info("端口 %d 已空闲（旧进程仍在优雅退出）", port)
                return True
            if current is None:
                break
        log.error(
            "%s 端口 %d 被进程 %s 占用，与记录 PID %s 不一致，拒绝误杀",
            desc,
            port,
            pids,
            expected_pid,
        )
        return False
    log.warning(
        "%s 端口 %d 被旧引擎进程 %d 占用，正在终止 ...", desc, port, expected_pid
    )
    with contextlib.suppress(OSError):
        os.kill(expected_pid, signal.SIGTERM)
    for _ in range(25):
        time.sleep(0.1)
        remaining = _port_owner_pids(port)
        if remaining is None:
            log.error("%s 端口 %d 占用者无法判定（fuser 不可用）", desc, port)
            return False
        if not remaining:
            log.info("端口 %d 已释放", port)
            return True
    log.warning("端口 %d SIGTERM 未释放，发送 SIGKILL", port)
    with contextlib.suppress(OSError):
        os.kill(expected_pid, signal.SIGKILL)
    time.sleep(1)
    remaining = _port_owner_pids(port)
    if remaining is None or remaining:
        log.error("端口 %d 仍被占用：%s", port, remaining)
        return False
    log.info("端口 %d 已释放", port)
    return True


def _prepare_ports(http_port: int, api_port: int, *, daemon: bool, once: bool) -> int:
    """启动前检查并清理占用 http_port / api_port 的旧引擎进程。

    daemon 模式强制清理、失败拒绝启动（避免僵尸进程）；前台只报警告。
    返回 0 = 可继续；1 = 端口清理失败。
    """
    if daemon and not once:
        recorded = _read_pid_file(http_port)
        ok1 = _kill_port(http_port, "HealthServer", expected_pid=recorded)
        ok2 = (
            _kill_port(api_port, "APIServer", expected_pid=recorded)
            if api_port
            else True
        )
        if not ok1 or not ok2:
            log.error("端口清理失败，daemon 模式拒绝启动（避免形成僵尸进程）")
            return 1
        # 清理旧 PID 文件（与 cli.py 共用同一个临时目录）
        old_pid = Path(tempfile.gettempdir()) / f"task_engine_{http_port}.pid"
        if old_pid.exists():
            with contextlib.suppress(OSError):
                old_pid.unlink()
        return 0
    # 前台模式：只警告，让用户自己决定是否先停
    for p in (http_port, api_port):
        if p <= 0:
            continue
        try:
            r = subprocess.run(
                ["fuser", f"{p}/tcp"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if r.returncode == 0 and r.stdout.strip():
                log.warning(
                    "端口 %d 已被占用（进程 %s），bind 可能会失败",
                    p,
                    r.stdout.strip(),
                )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            log.debug("fuser unavailable/timeout while checking port %s", p)
    return 0


class _EngineState:
    """run_engine 各阶段共享的可变状态（仅编排内部使用，不是公共 API）。

    启动参数与 run_engine 同名参数一一对应；运行期资源由各阶段函数填充。
    早退语义与原单函数实现保持一致：返回非 0 即按原路径退出，不做额外清理。
    """

    def __init__(self, **options: Any) -> None:
        # ---- 启动参数（与 run_engine 同名参数一一对应；默认值与 CLI 一致）
        self.tasks_package: str | list[str] = "tasks"
        self.http_host: str = "127.0.0.1"
        self.http_port: int = 8765
        self.only: str | None = None
        self.once: bool = False
        self.watch_dirs: list[str] | None = None
        self.scan_interval: float = 2.0
        self.enable_hot_registry: bool = True
        self.auto_start_new: bool = False
        self.api_port: int = 0
        self.auth_token: str = ""
        self.rbac_config: str | None = None
        self.require_rbac: bool = False
        self.audit_log: str = "task_io_logs/audit.db"
        self.approvals_db: str = "task_io_logs/approvals.db"
        self.isolation_all: bool = False
        self.coordination: bool = False
        self.redis_url: str | None = None
        self.instance_id: str | None = None
        self.zone: str = "default"
        self.capacity: int = 10
        self.key_prefix: str = "te"
        self.daemon: bool = False
        self.log_file: str = ""
        self.log_max_bytes: int = 10 * 1024 * 1024
        self.log_backups: int = 5
        self.worker_process: bool = False
        self.worker_options: dict[str, Any] | None = None
        self.job_db: str = "task_io_logs/jobs.db"
        self.job_concurrency: int = 8
        self.job_lease_seconds: float = 300.0
        self.job_max_attempts: int = 3
        self.job_max_pending: int = 32
        self.job_max_queue: int = 100_000
        self.extensions: list[Any] | None = None
        self.extension_args: argparse.Namespace | None = None
        self.config_store: ConfigStore | None = None
        self.redis_stream_url: str | None = None
        self.redis_stream: str | None = None
        self.redis_group: str | None = None
        self.redis_result_stream: str | None = None
        self.redis_ingest_journal: str | None = None
        self.nng_ingest_journal: str | None = "task_io_logs/nng_ingest.db"
        self.nng_bind_url: str | None = None
        self.nng_result_pub_url: str | None = None
        self.nng_socket_type: str = "pull"
        self.__dict__.update(options)
        # ---- 运行期资源（各阶段填充）
        self.coordination_mode: bool = False
        self.panel_cfg: dict[str, Any] = {}
        self.external_cfg: dict[str, Any] = {}
        self.started_at: float = 0.0
        self.packages: list[str] = []
        self.descriptors: list[Any] = []
        self.carriers: dict[str, str] = {}
        self.deps: dict[str, Any] = {}
        self.services: list[Any] = []
        self.worker: WorkerPool | None = None
        self.registry: HotTaskRegistry | None = None
        self.stop_flag: dict[str, bool] = {"v": False}
        self.stop_event = threading.Event()
        self.restart_requested = threading.Event()
        self.services_lock = threading.RLock()
        self.extension_routes: RouteRegistry | None = None
        self.extension_ctx: ExtensionContext | None = None
        self.active_extensions: list[Any] = []
        self.coord_store: DesiredStateStore | None = None
        self.coord_agent: InstanceAgent | None = None
        self.coord_leader: LeaderReconciler | None = None
        self.external_registry: ExternalTaskRegistry | None = None
        self.health: HealthServer | None = None
        self.api: APIServer | None = None
        self.security_gate: SecurityGate | None = None
        self.job_store: JobQueueStore | None = None
        self.config_sync: ConfigSyncLoop | None = None
        self.pid_file: Path | None = None
        self.engine_control: dict[str, Any] | None = None
        self.sd_watchdog_stop: threading.Event | None = None


def _require_config_store(state: _EngineState) -> ConfigStore:
    """显式不变量：缺少配置存储时 fail-loud（不依赖可被 -O 移除的 assert）。"""
    config_store = state.config_store
    if config_store is None:
        raise RuntimeError(
            "engine config_store missing; configuration was not initialized"
        )
    return config_store


def _require_health(state: _EngineState) -> HealthServer:
    """显式不变量：健康服务未启动时 fail-loud，不返回 None 伪成功。"""
    health = state.health
    if health is None:
        raise RuntimeError("health server missing; HTTP layer was not started")
    return health


def _is_loopback_bind(host: str) -> bool:
    h = (host or "").strip().lower()
    return h in ("localhost", "::1", "127.0.0.1") or h.startswith("127.")


def _prepare_config_and_modes(state: _EngineState) -> int:
    """ⓞ 统一配置加载校验 + 协调/Worker 模式互斥调整。"""
    state.coordination_mode = bool(state.coordination)

    # 统一配置：engine.json 校验失败就拒绝启动（配置写错不能带病运行）
    config_store = state.config_store or ConfigStore()
    state.config_store = config_store
    # E-02/E-03：POSIX、cwd 与关键持久化路径校验（生产禁止相对路径）
    try:
        environment = validate_startup_environment(
            http_host=state.http_host,
            paths={
                "config_dir": str(config_store.root),
                "jobs.db": state.job_db,
                "audit.db": state.audit_log,
                "approvals.db": state.approvals_db,
                "log_file": state.log_file,
                "nng_ingest_journal": state.nng_ingest_journal or "",
                "history_db": os.environ.get("TASK_ENGINE_HISTORY_DB", ""),
            },
        )
    except StartupEnvironmentError as exc:
        log.error("启动环境校验失败，拒绝启动：%s", exc)
        return 2
    log.info(
        "启动环境校验通过：cwd=%s，路径=%s",
        environment["cwd"],
        environment["paths"],
    )
    try:
        config_store.ensure_dirs()
        # 加载会解析 env:/file: 等 secret 引用；缺失/权限过宽/不支持的 scheme 直接失败
        loaded_engine = config_store.load_engine()
        state.panel_cfg = config_store.panel_settings()
        state.external_cfg = config_store.external_settings()
    except ConfigError as exc:
        reason = type(exc.__cause__).__name__ if exc.__cause__ else type(exc).__name__
        _record_secret_rotation_audit(
            state,
            target="/security/engine_config",
            outcome="denied",
            detail={
                "scope": "engine_config",
                "result": "failure",
                "reason": reason,
            },
        )
        log.error("配置校验失败，拒绝启动：%s", exc)
        return 2
    log.info(
        "配置目录：%s（任务配置 %d 个）",
        config_store.root,
        len(config_store.task_names()),
    )

    # 🔒 Q-P1-04：生产安全基线 fail-closed（非回环 / --require-rbac 必须有 RBAC；
    # 非回环必须有 token）。token 可为 secret 引用解析后的值或其多 token ring。
    needs_rbac = state.require_rbac or not _is_loopback_bind(state.http_host)
    if needs_rbac and not state.rbac_config:
        log.error(
            "安全配置拒绝启动：监听 %r 或 --require-rbac 要求配置 --rbac-config"
            "（主体映射与角色策略）；回环开发模式可显式不配置。",
            state.http_host,
        )
        return 2
    if state.rbac_config:
        try:
            _load_rbac_principals(Path(state.rbac_config))
        except RuntimeError as exc:
            _record_secret_rotation_audit(
                state,
                target="/security/rbac_tokens",
                outcome="denied",
                detail={
                    "scope": "rbac_tokens",
                    "result": "failure",
                    "reason": type(exc).__name__,
                },
            )
            log.error("安全配置拒绝启动：%s", exc)
            return 2
    configured_token = str(loaded_engine.get("server", {}).get("auth_token", ""))
    effective_token = (state.auth_token or configured_token).strip()
    if not _is_loopback_bind(state.http_host) and not effective_token:
        log.error(
            "安全配置拒绝启动：非回环监听 %r 必须设置 auth_token"
            "（支持 env:/file: secret 引用）。",
            state.http_host,
        )
        return 2

    state.started_at = time.time()
    if state.coordination_mode:
        # 协调模式：期望状态是唯一真源，--only/--isolation/--auto-start-new 不作用于本地启动
        if state.only:
            log.warning(
                "coordination mode: --only ignored (desired state drives placement)"
            )
        if state.isolation_all:
            log.warning(
                "coordination mode: --isolation ignored (per-desired isolation flag)"
            )
        if state.auto_start_new:
            log.warning(
                "coordination mode: --auto-start-new ignored (Agent drives local tasks)"
            )
        state.auto_start_new = False

    # Phase 1：Worker 子进程模式（与协调模式/每任务进程隔离互斥）
    if state.worker_process:
        if state.coordination_mode:
            log.error("--worker-process 与 --coordination 不能同时启用")
            return 1
        if state.isolation_all:
            log.warning("worker 模式忽略 --isolation（任务在 Worker 内以线程运行）")
            state.isolation_all = False
    return 0


def _detach_if_daemon(state: _EngineState) -> int:
    """daemon 模式：fork + detach + 真正脱离终端；前台可选文件日志。

    fork 是 daemon 化的前提：平台不支持时直接报错返回 1，不做"看起来已后台"的降级。
    """
    if state.daemon and not state.once:
        if not hasattr(os, "fork"):
            log.error(
                "--daemon 需要 POSIX fork，当前平台不支持；请用前台模式或系统服务管理器"
            )
            return 1
        if os.fork() != 0:
            # 父进程 → 立即退出（shell 收回提示符）
            sys.exit(0)
        os.setsid()  # 新会话，脱离终端控制
        os.umask(0o027)  # 日志/数据库文件默认 640，避免 world-writable
        if os.fork() != 0:
            sys.exit(0)  # 二次 fork → 真正的守护进程（不再是 session leader）

        # --- 关键：用 os.dup2 替换底层 FD 0/1/2 ---
        # sys.stdout = open(...) 只换了 Python 对象，底层 FD 还连着旧终端！
        log_path = state.log_file or str(
            Path("task_io_logs") / f"task_engine_{state.http_port}.log"
        )
        # 先挂文件日志：路径不可写时能在终端看到错误，而不是静默失败
        log_path = str(
            _configure_file_logging(
                log_path,
                state.log_max_bytes,
                state.log_backups,
                replace_handlers=True,
            )
        )
        _install_excepthooks()

        devnull_fd = os.open(os.devnull, os.O_RDWR)
        for fd in (sys.stdin.fileno(), sys.stdout.fileno(), sys.stderr.fileno()):
            os.dup2(devnull_fd, fd)
        os.close(devnull_fd)
        log.info("Daemon mode: PID=%d, log=%s", os.getpid(), log_path)
    elif state.log_file:
        # 前台运行也可选文件日志，同时保留控制台输出
        _configure_file_logging(
            state.log_file,
            state.log_max_bytes,
            state.log_backups,
            replace_handlers=False,
        )
    return 0


def _make_service(state: _EngineState, d):
    """按描述符构造服务实例（自动注入；支持子进程隔离）。"""
    config_store = _require_config_store(state)
    try:
        task_params = config_store.get_task(d.name).params
    except ConfigError as exc:
        raise ConfigError(f"{d.name}: {exc}") from exc
    if (
        state.carriers.get(d.name) == PROCESS
        or state.isolation_all
        or getattr(d.cls, "process_isolated", False)
    ):
        return ProcessService.from_descriptor(
            d, extra_deps=state.deps, params=task_params
        )
    return construct_service(d, extra_deps=state.deps, params=task_params)


def _discover_task_descriptors(
    state: _EngineState,
) -> tuple[list[ServiceDescriptor] | None, int]:
    # ① 自动发现（支持多个任务包：内置任务 + 外部子项目同进程统一调控）
    state.packages = normalize_packages(state.tasks_package)
    packages = state.packages
    if not packages:
        log.error("--tasks-package 不能为空")
        return None, 1
    descriptors, conflicts = discover_packages(packages)
    if conflicts:
        for item in conflicts:
            log.error("%s", item)
        log.error("启动中止：存在跨包服务重名，请给任务改名（%s）", ", ".join(packages))
        return None, 2
    if not descriptors and not state.coordination_mode:
        log.error("No services found under %s/.", ", ".join(packages))
        return None, 1
    state.descriptors = descriptors
    log.info(
        "Discovered %d services: %s", len(descriptors), [d.name for d in descriptors]
    )
    return descriptors, 0


def _filter_selected_descriptors(
    state: _EngineState, descriptors: list[ServiceDescriptor]
) -> tuple[list[ServiceDescriptor] | None, int]:
    # ①.5 已从注册表删除（delete）的任务：不参与启动与配置同步
    config_store = _require_config_store(state)
    excluded = config_store.excluded_tasks()
    want_only = split_only(state.only)
    if want_only & excluded:
        log.error(
            "--only 指定的任务已从注册表删除（runtime.excluded_tasks）：%s；"
            "如需恢复，从 config/engine.json 的该列表移除名字后重启",
            ", ".join(sorted(want_only & excluded)),
        )
        return None, 2
    if excluded:
        descriptors = [d for d in descriptors if d.name not in excluded]

    # ② 过滤：--only 只启动指定任务（未知名直接拒绝，避免"以为启动了其实没启"）
    selected = descriptors
    if state.only:
        want = want_only
        known = {d.name for d in descriptors}
        if not want:
            log.error(
                '--only 内容为空；用法：--only task_a,task_b 或 --only "task_a task_b"'
            )
            return None, 2
        unknown = sorted(want - known)
        if unknown:
            log.error(
                "--only 指定的任务不存在：%s；当前可用任务（%d）：%s",
                ", ".join(unknown),
                len(known),
                ", ".join(sorted(known)),
            )
            return None, 2
        selected = [d for d in descriptors if d.name in want]
        log.info("--only 生效，本次只启动：%s", [d.name for d in selected])

    # ②.0 任务级配置：先把当前任务集落盘，再按 enabled 过滤
    if not state.coordination_mode:
        try:
            config_store.sync([], descriptors=descriptors, force=True)
            kept = []
            for d in selected:
                if not config_store.get_task(d.name).enabled:
                    log.warning(
                        "任务 %s 处于停用状态（enabled=false），跳过；"
                        "如需启动先执行：python3 cli.py %s enable",
                        d.name,
                        d.name,
                    )
                    continue
                kept.append(d)
            selected = kept
        except ConfigError as exc:
            log.error("任务配置校验失败：%s", exc)
            return None, 2
    return selected, 0


def _resolve_selected_carriers(
    state: _EngineState, selected: list[ServiceDescriptor]
) -> int:
    # ②.1 执行载体：任务只声明期望，最终由引擎解析并决定实际载体。
    #      auto 只在线程/异步之间决策；声明 process 必须显式，声明非法则拒绝启动。
    if state.worker_process:
        log.info(
            "worker 模式：全部任务在 Worker 子进程内以线程运行，"
            "逐任务的 execution 声明不在此模式生效"
        )
    elif not state.coordination_mode:
        try:
            for d in selected:
                state.carriers[d.name] = resolve_execution(d.cls)
                log.info("执行载体 %s → %s", d.name, describe_execution(d.cls))
        except ExecutionError as exc:
            log.error("执行载体声明有误，拒绝启动：%s", exc)
            return 2
    return 0


def _load_engine_deps(state: _EngineState) -> None:
    # ③ 准备依赖（实际项目里换成 DB / Redis / Config 等）
    # 支持两种调用方式：`python run.py` (cwd=task_engine/) 或 `python -m task_engine.run`
    try:
        weather_module = importlib.import_module("task_engine.tasks.weather_task")
    except ImportError:
        weather_module = importlib.import_module("tasks.weather_task")
    state.deps["weather_api"] = weather_module._MockWeatherAPI()


def _build_service_instances(
    state: _EngineState, selected: list[ServiceDescriptor]
) -> int:
    # ④ 构造实例（协调模式下不预构造本地任务 —— Agent 按期望状态驱动启停）
    if state.worker_process:
        from task_engine.core.worker_pool import WorkerPool

        worker_specs = [
            {"name": d.name, "class_path": f"{d.module_path}.{d.cls.__name__}"}
            for d in selected
            if d.name != "task_registry"
        ]
        worker_pool = WorkerPool(
            worker_specs,
            log_level=logging.getLevelName(log.getEffectiveLevel()),
            package_root=str(_PKG_ROOT),
            **(state.worker_options or {}),
        )
        state.worker = worker_pool
        if not worker_pool.start():
            log.error("Worker 启动失败，终止引擎")
            return 1
        state.services = [worker_pool.proxy(spec["name"]) for spec in worker_specs]
        log.info(
            "Worker mode ON: manager pid=%d, tasks=%d",
            os.getpid(),
            len(state.services),
        )
    elif state.coordination_mode:
        state.services = []
    else:
        state.services = [_make_service(state, d) for d in selected]
    return 0


def _discover_and_build(state: _EngineState) -> int:
    """①~④ 任务发现、过滤、执行载体解析与实例构造。"""
    descriptors, rc = _discover_task_descriptors(state)
    if descriptors is None:
        return rc
    selected, rc = _filter_selected_descriptors(state, descriptors)
    if selected is None:
        return rc
    rc = _resolve_selected_carriers(state, selected)
    if rc:
        return rc
    _load_engine_deps(state)
    return _build_service_instances(state, selected)


def _attach_remote_consumers(state: _EngineState) -> int:
    """④.2 远程 Transport Consumer：节点级任务入口，与本地任务并列启动。"""
    if not (state.redis_stream_url or state.nng_bind_url):
        return 0
    if state.coordination_mode:
        log.warning(
            "remote transport consumers run locally; coordination does not manage them"
        )
    if state.redis_stream_url:
        if importlib.util.find_spec("redis") is None:
            log.error("--redis-stream-url requires 'pip install redis'")
            return 1
        from task_engine.tasks.redis_consumer import RedisConsumerTask

        journal_path = None
        if state.redis_ingest_journal and state.redis_ingest_journal != "off":
            journal_path = state.redis_ingest_journal
        try:
            consumer = RedisConsumerTask(
                redis_url=state.redis_stream_url,
                stream=state.redis_stream or None,
                group=state.redis_group or None,
                result_stream=state.redis_result_stream or None,
                journal_path=journal_path,
                name="redis_consumer",
            )
        except RuntimeError as exc:
            log.error("Redis transport consumer inbox unavailable: %s", exc)
            return 1
        if not consumer.ready:
            log.error(
                "Redis transport consumer failed to connect/preflight: %s (%s)",
                state.redis_stream_url,
                getattr(consumer, "init_error", "") or "unknown error",
            )
            return 1
        if journal_path is None:
            log.warning(
                "Redis transport ON without inbox ledger — redelivery can repeat side effects"
            )
        state.services.append(consumer)
        log.info(
            "Remote transport ON: Redis Stream %s (group=%s, result=%s, inbox=%s)",
            state.redis_stream or RedisConsumerTask.DEFAULT_STREAM,
            state.redis_group or RedisConsumerTask.DEFAULT_GROUP,
            state.redis_result_stream or RedisConsumerTask.DEFAULT_RESULT_STREAM,
            journal_path or "off",
        )

    if state.nng_bind_url:
        if (
            importlib.util.find_spec("pynng") is None
            and importlib.util.find_spec("nng") is None
        ):
            log.error("--nng-bind requires 'pip install pynng'")
            return 1
        from task_engine.tasks.nng_consumer import NngConsumerTask

        nng_journal_path = None
        if state.nng_ingest_journal and state.nng_ingest_journal != "off":
            nng_journal_path = state.nng_ingest_journal
        nng_consumer = NngConsumerTask(
            bind_url=state.nng_bind_url,
            socket_type=state.nng_socket_type,
            result_pub_url=state.nng_result_pub_url or None,
            journal_path=nng_journal_path,
            name="nng_consumer",
        )
        if not nng_consumer.ready:
            nng_consumer.stop()
            log.error(
                "NNG transport consumer failed to start on %s (check inbox ledger: %s)",
                state.nng_bind_url,
                nng_journal_path or "off",
            )
            return 1
        if nng_journal_path is None:
            log.warning(
                "NNG transport ON without inbox ledger — redelivery can repeat side effects"
            )
        state.services.append(nng_consumer)
        log.info(
            "Remote transport ON: NNG %s bind=%s result_pub=%s inbox=%s",
            state.nng_socket_type,
            state.nng_bind_url,
            state.nng_result_pub_url or "off (结果不会回传)",
            nng_journal_path or "off",
        )
    return 0


def _setup_extensions(state: _EngineState) -> int:
    """④.5 业务扩展：加载即启用，核心只提供契约与路由表。"""
    from task_engine.core.events import get_event_bus
    from task_engine.core.extensions import ExtensionContext, RouteRegistry

    # 面板控制：停止/重启都收敛到同一条优雅停机路径
    if state.panel_cfg["allow_engine_control"]:

        def _panel_stop() -> None:
            log.warning("面板请求停止引擎")
            state.stop_flag["v"] = True
            state.stop_event.set()

        def _panel_restart() -> None:
            log.warning("面板请求重启引擎")
            state.restart_requested.set()
            state.stop_flag["v"] = True
            state.stop_event.set()

        state.engine_control = {"stop": _panel_stop, "restart": _panel_restart}
    extension_routes = RouteRegistry()
    state.extension_routes = extension_routes
    extension_ctx = ExtensionContext(
        args=state.extension_args
        if state.extension_args is not None
        else argparse.Namespace(),
        event_bus=get_event_bus(),
        routes=extension_routes,
        state_dir="task_io_logs",
        stop_event=state.stop_event,
    )
    state.extension_ctx = extension_ctx
    for extension in state.extensions or []:
        try:
            extension.register_routes(extension_ctx)
            extension.start(extension_ctx)
            state.active_extensions.append(extension)
            log.info("extension started: %s", extension.status())
        except Exception:
            log.exception(
                "extension %s failed to start", getattr(extension, "name", extension)
            )
            if getattr(extension, "required", False):
                for active in reversed(state.active_extensions):
                    try:
                        active.stop()
                    except Exception:
                        log.exception("stop active extension after startup failure")
                state.active_extensions.clear()
                return 1
    return 0


def _setup_hot_registry(state: _EngineState) -> None:
    """⑤ 热发现注册表（可选）：运行期扫描任务目录，新文件自动进入任务池。"""
    if state.enable_hot_registry and len(state.packages) > 1:
        # 热注册表按「单包 + 版本化别名」建模，多包共用会互相污染，明确关掉而不是假装支持
        log.warning(
            "多任务包模式下热发现不可用，已自动禁用（packages=%s）；需要热更请单包启动",
            state.packages,
        )
        state.enable_hot_registry = False
    if not state.enable_hot_registry:
        return
    pkg = importlib.import_module(state.packages[0])
    pkg_root = Path(pkg.__file__).resolve().parent  # type: ignore[arg-type]
    roots: list[str | Path] = [pkg_root]
    roots.extend(Path(p).resolve() for p in (state.watch_dirs or []))
    registry = HotTaskRegistry(roots, package=state.packages[0])
    state.registry = registry
    initial = registry.refresh()
    log.info(
        "Hot registry ready: roots=%s active=%d (generation=%d)",
        registry.roots,
        len(registry.active_records()),
        initial["generation"],
    )

    def _on_hot_change(diff: dict) -> None:
        if not state.auto_start_new or state.stop_flag["v"]:
            return
        for item in diff.get("added", []):
            rec = registry.resolve(item["name"], item.get("version"))
            if rec is None:
                continue
            if any(s.name == rec.name for s in state.services):
                continue
            try:
                svc: Any
                if state.worker is not None:
                    svc = state.worker.create_service(
                        class_path=f"{rec.module}.{rec.class_name}",
                        name=rec.name,
                        kwargs={},
                        file=rec.file,
                        class_name=rec.class_name,
                    )
                elif state.isolation_all or wants_process(rec.cls):
                    svc = ProcessService.from_record(
                        rec,
                        kwargs=build_service_kwargs(rec.cls, extra_deps=state.deps),
                    )
                else:
                    svc = construct_service(
                        ServiceDescriptor(rec.name, rec.cls, rec.module),
                        extra_deps=state.deps,
                    )
                if state.worker is None and not svc.start():
                    log.error(
                        "Hot registry: auto-start %s failed to become ready",
                        rec.name,
                    )
                    continue
                with state.services_lock:
                    state.services.append(svc)
                log.info(
                    "Hot registry: auto-started new task %s (v%s)",
                    rec.name,
                    rec.version,
                )
            except Exception:
                log.exception("Hot registry: auto-start %s failed", rec.name)

    registry.on_change = _on_hot_change
    if state.auto_start_new:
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
    state.services.append(
        TaskRegistryTask(
            registry=registry,
            interval=state.scan_interval,
            name="task_registry",
        )
    )


def _setup_coordination(state: _EngineState) -> None:
    """⑤b 多实例协调：store + agent + leader（期望状态驱动，替代本地预启动）。"""
    if not state.coordination_mode:
        return
    inst_id = state.instance_id or f"{socket.gethostname()}-{os.getpid()}"
    state.instance_id = inst_id
    coord_store = make_store(redis_url=state.redis_url, prefix=state.key_prefix)
    state.coord_store = coord_store
    backend = "redis" if state.redis_url else "memory"
    log.info(
        "Coordination ON: instance_id=%s zone=%s capacity=%d backend=%s prefix=%s",
        inst_id,
        state.zone,
        state.capacity,
        backend,
        state.key_prefix,
    )
    if backend == "memory":
        log.warning(
            "coordination: memory store is single-process only; "
            "pass --redis-url for true multi-instance",
        )
    coord_agent = InstanceAgent(
        store=coord_store,
        instance_id=inst_id,
        services=state.services,
        services_lock=state.services_lock,
        registry=state.registry,
        zone=state.zone,
        capacity=state.capacity,
    )
    state.coord_agent = coord_agent
    coord_leader = LeaderReconciler(store=coord_store, instance_id=inst_id)
    state.coord_leader = coord_leader
    with state.services_lock:
        state.services.append(coord_leader)  # 先 leader（停机时先停协调面）
        state.services.append(coord_agent)


def _restart_task(state: _EngineState, name: str) -> tuple[bool, str]:
    """面板「参数调整」：按最新 config/tasks/<name>.json 重建任务实例。"""
    descriptor = next((d for d in state.descriptors if d.name == name), None)
    if descriptor is None:
        return False, (
            "该任务不在发现列表中（可能是运行期动态注册）；"
            "请先 DELETE 再用 POST /api/v1/services 重新创建"
        )
    with state.services_lock:
        old = next((s for s in state.services if s.name == name), None)
    if old is not None:
        old.stop()
        # L-P1-01：旧实例没能在 stop_timeout 内退出时，不能把它从注册表摘掉再建新的，
        # 否则旧线程会带着未被跟踪的副作用与新实例并发（双跑）。
        if getattr(old, "alive", False):
            return False, (
                "旧实例未在 stop_timeout 内退出，拒绝重建以避免新旧双跑；"
                "请排查 run_once 是否阻塞，或重启引擎"
            )
        with state.services_lock:
            state.services.remove(old)
    try:
        service = _make_service(state, descriptor)
        if not service.start():
            return False, "新实例启动失败（详见引擎日志）"
    except Exception as exc:
        log.exception("重启任务 %s 失败", name)
        return False, f"{type(exc).__name__}: {exc}"
    with state.services_lock:
        state.services.append(service)
    _require_config_store(state).sync(
        list(state.services), descriptors=state.descriptors
    )
    log.info("任务已按最新配置重启：%s", name)
    return True, "已按最新配置重启"


def _git_describe() -> str:
    """当前检出对应的 git 描述；非 git 目录或 git 不可用时返回 "unknown"。

    线上排障第一问是"跑的是哪个提交"，版本号手工维护不可信，这里取事实。
    """
    try:
        result = subprocess.run(
            ["git", "describe", "--always", "--dirty"],
            cwd=Path(__file__).resolve().parent,
            capture_output=True,
            text=True,
            check=False,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def _notify_systemd(status: str) -> None:
    """向 systemd 的 $NOTIFY_SOCKET 发送状态行；不在 systemd 下运行时是空操作。"""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(address)
            sock.sendall(status.encode("utf-8"))
    except OSError as exc:
        log.debug("sd_notify(%s) failed: %s", status, exc)


def _start_sd_watchdog() -> threading.Event | None:
    """按 WATCHDOG_USEC 周期喂狗；未启用 systemd 看门狗时返回 None。

    看门狗的价值在"进程还在但卡死"：崩溃由 Restart=always 兜底，主循环
    或解释器卡住则靠这里停止喂狗，让 systemd 重启。
    """
    usec = os.environ.get("WATCHDOG_USEC", "")
    if not usec.isdigit() or int(usec) <= 0:
        return None
    interval = max(1.0, int(usec) / 1e6 / 3)
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval):
            _notify_systemd("WATCHDOG=1")

    threading.Thread(target=_loop, name="sd-watchdog", daemon=True).start()
    log.info("systemd watchdog enabled (ping every %.1fs)", interval)
    return stop


def _engine_metrics(state: _EngineState) -> str:
    """队列 / Worker / 外部任务的指标片段（Prometheus exposition）。

    资源在启动流程后段才创建，这里按调用时读取，避免时序耦合。
    """
    lines: list[str] = []
    if state.job_store is not None:
        counts = state.job_store.counts()
        lines.append("# HELP task_queue_jobs Durable job queue count by status")
        lines.append("# TYPE task_queue_jobs gauge")
        for status in ("pending", "running", "succeeded", "dead"):
            lines.append(
                f'task_queue_jobs{{status="{status}"}} {counts.get(status, 0)}'
            )
    if state.worker is not None:
        lines.append("# HELP task_worker_count Worker processes in the pool")
        lines.append("# TYPE task_worker_count gauge")
        lines.append(f"task_worker_count {state.worker.worker_view()['count']}")
        lines.append("# HELP task_worker_restarts_total Worker process restarts")
        lines.append("# TYPE task_worker_restarts_total counter")
        lines.append(f"task_worker_restarts_total {state.worker.restart_total}")
    if state.external_registry is not None:
        snap = state.external_registry.snapshot()
        lines.append("# HELP task_external_tasks Registered external task leases")
        lines.append("# TYPE task_external_tasks gauge")
        lines.append(f"task_external_tasks {snap['count']}")
        lines.append("# HELP task_external_lost Lost external task leases")
        lines.append("# TYPE task_external_lost gauge")
        lines.append(f"task_external_lost {snap['lost']}")
    if state.api is not None:
        http_stats = state.api.budget_stats()
        lines.append(
            "# HELP task_http_requests_accepted_total Accepted control API requests"
        )
        lines.append("# TYPE task_http_requests_accepted_total counter")
        lines.append(
            f"task_http_requests_accepted_total {http_stats['accepted_requests']}"
        )
        lines.append(
            "# HELP task_http_requests_rejected_total Control API requests rejected by concurrency budget (503)"
        )
        lines.append("# TYPE task_http_requests_rejected_total counter")
        lines.append(
            f"task_http_requests_rejected_total {http_stats['rejected_requests']}"
        )
        lines.append(
            "# HELP task_http_requests_inflight Control API requests currently being served"
        )
        lines.append("# TYPE task_http_requests_inflight gauge")
        lines.append(f"task_http_requests_inflight {http_stats['active_requests']}")
        lines.append(
            "# HELP task_http_requests_max_inflight Peak concurrent control API requests"
        )
        lines.append("# TYPE task_http_requests_max_inflight gauge")
        lines.append(
            f"task_http_requests_max_inflight {http_stats['max_active_requests']}"
        )
        lines.append(
            "# HELP task_http_auth_throttled_total Authentication failures rejected with 429"
        )
        lines.append("# TYPE task_http_auth_throttled_total counter")
        lines.append(
            f"task_http_auth_throttled_total {http_stats['auth_throttled_requests']}"
        )
    if state.health is not None:
        health_stats = state.health.budget_stats()
        lines.append(
            "# HELP task_health_requests_rejected_total Health endpoint requests rejected by concurrency budget (503)"
        )
        lines.append("# TYPE task_health_requests_rejected_total counter")
        lines.append(
            f"task_health_requests_rejected_total {health_stats['rejected_requests']}"
        )
        lines.append(
            "# HELP task_health_requests_inflight Health endpoint requests currently being served"
        )
        lines.append("# TYPE task_health_requests_inflight gauge")
        lines.append(f"task_health_requests_inflight {health_stats['active_requests']}")
    for extension in list(state.active_extensions):
        metrics_fn = getattr(extension, "metrics", None)
        if not callable(metrics_fn):
            continue
        try:
            extra = metrics_fn()
        except Exception as exc:
            log.warning(
                "metrics: extension %s failed: %s",
                getattr(extension, "name", type(extension).__name__),
                exc,
            )
            continue
        if isinstance(extra, str) and extra.strip():
            lines.append(extra.strip())
    if state.health is not None or state.api is not None:
        from task_engine.core.security.secrets import rotation_metrics_prometheus

        lines.append(rotation_metrics_prometheus())
    return "\n".join(lines)


def _record_secret_rotation_audit(
    state: _EngineState,
    *,
    target: str,
    outcome: str,
    detail: dict[str, Any],
) -> None:
    """写 secret 轮换审计事件（仅当安全审计启用/配置了 RBAC 时；detail 不含 secret）。"""
    if state.security_gate is not None:
        state.security_gate.record_system_event(
            actor="system",
            action="secret:rotation",
            target=target,
            outcome=outcome,
            detail=detail,
        )
        return
    if not state.rbac_config:
        return
    audit_path = (state.audit_log or "").strip()
    if not audit_path:
        return
    from task_engine.core.security import AuditLog

    audit = AuditLog(audit_path)
    try:
        audit.record(
            actor="system",
            roles=(),
            action="secret:rotation",
            target=target,
            outcome=outcome,
            detail=detail,
        )
    finally:
        audit.close()


def _load_rbac_principals(path: Path) -> dict[Any, Any]:
    """解析 RBAC token 引用并记录轮换指标；失败原样抛出。"""
    from task_engine.core.security.secrets import (
        record_rotation_attempt,
        record_rotation_failure,
        record_rotation_success,
    )

    record_rotation_attempt()
    try:
        principals = _load_rbac_principals_impl(path)
    except RuntimeError:
        record_rotation_failure()
        raise
    record_rotation_success()
    return principals


def _load_rbac_principals_impl(path: Path) -> dict[Any, Any]:
    """读取 RBAC 配置并解析 token 引用（env:/file:），返回 token→Principal。

    token 键可写 secret 引用以避免明文落盘；同一主体多个 token 可用于轮换灰度。
    解析后重复 token 或空 token 一律拒绝，错误信息不回显 token/secret 值。
    """
    from task_engine.core.security import Principal, SecretError, SecretResolver

    path = path.expanduser()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot load rbac config {path}: {exc}") from exc
    tokens = raw.get("tokens") if isinstance(raw, dict) else None
    if not isinstance(tokens, dict) or not tokens:
        raise RuntimeError(
            f"rbac config {path} must contain non-empty 'tokens' mapping"
        )
    resolver = SecretResolver()
    principals: dict[Any, Any] = {}
    for token_ref, spec in tokens.items():
        if not isinstance(spec, dict):
            raise RuntimeError(
                f"rbac token entry must be an object, got {type(spec).__name__}"
            )
        try:
            token = resolver.resolve(str(token_ref), base_dir=path.parent)
        except SecretError as exc:
            raise RuntimeError(
                f"rbac token reference resolution failed for {token_ref!r}: {exc}"
            ) from exc
        if not token.strip():
            raise RuntimeError(
                f"rbac token reference {token_ref!r} resolved to an empty token"
            )
        if token in principals:
            raise RuntimeError(
                f"rbac config resolves duplicate token from entry {token_ref!r}"
            )
        try:
            principals[token] = Principal(
                str(spec.get("subject") or ""), frozenset(spec.get("roles") or ())
            )
        except ValueError as exc:
            raise RuntimeError(
                f"invalid principal for token {token_ref!r}: {exc}"
            ) from exc
    return principals


def _build_security_gate(state: _EngineState) -> Any:
    """按 --rbac-config 构建安全网关；未配置时显式告警（不静默降级）。

    rbac-config JSON 形如::

        {"tokens": {"<token>": {"subject": "alice", "roles": ["operator"]}}}

    token 键可写 ``env:NAME`` / ``file:PATH`` 引用；同一主体配置多个 token
    或文件 secret 多行 token 可用于灰度轮换。非回环/``--require-rbac`` 的
    fail-closed 校验在 ``_prepare_config_and_modes`` 启动早期已完成。
    """
    if not state.rbac_config:
        if state.require_rbac:
            raise RuntimeError("--require-rbac requires --rbac-config")
        log.warning(
            "RBAC disabled: API 仅做单 token 鉴权，写操作没有角色校验、双人审批与审计。"
            "生产请用 --rbac-config 指定主体映射。"
        )
        return None
    from task_engine.core.security import (
        ApprovalStore,
        AuditLog,
        SecurityGate,
    )

    path = Path(state.rbac_config).expanduser()
    try:
        principals = _load_rbac_principals(path)
    except RuntimeError as exc:
        _record_secret_rotation_audit(
            state,
            target="/security/rbac_tokens",
            outcome="denied",
            detail={
                "scope": "rbac_tokens",
                "result": "failure",
                "reason": type(exc).__name__,
            },
        )
        raise

    gate = SecurityGate(
        audit=AuditLog(state.audit_log),
        approvals=ApprovalStore(state.approvals_db),
        token_principals=principals,
    )
    gate.record_system_event(
        actor="system",
        action="secret:rotation",
        target="/security/rbac_tokens",
        outcome="allowed",
        detail={
            "scope": "rbac_tokens",
            "result": "success",
            "ring_size": len(principals),
            "principal_count": len({p.subject for p in principals.values()}),
        },
    )
    log.info(
        "RBAC enabled: %d principal(s), audit=%s, approvals=%s (high-risk needs 2-person approval)",
        len(principals),
        gate.audit_stats()["path"],
        state.approvals_db,
    )
    return gate


def _resolve_external_store_path(state: _EngineState) -> Path | None:
    """解析外部任务持久化路径（F-04）。

    优先级：``TASK_ENGINE_EXTERNAL_DB`` 非空且非显式禁用 → 使用该路径；
    否则基于 ``state.job_db`` 同目录推导 ``external_tasks.db``，保证默认启用
    持久化且与 job_db 共享目录（StorageGuard 按文件独立持锁）。
    显式禁用（job_db=off 且未设 env，或 env 显式 off）时退回内存模式并告警。
    """
    off_values = ("", "0", "off", "none", "false")
    raw_env = os.environ.get("TASK_ENGINE_EXTERNAL_DB", "").strip()
    if raw_env:
        if raw_env.lower() in off_values:
            log.warning(
                "External task persistence explicitly disabled "
                "(TASK_ENGINE_EXTERNAL_DB=%r)",
                raw_env,
            )
            return None
        return Path(raw_env).expanduser().resolve()
    raw_job = state.job_db.strip()
    if raw_job.lower() in off_values:
        log.warning(
            "External task persistence disabled: job_db is off and "
            "TASK_ENGINE_EXTERNAL_DB is not set"
        )
        return None
    return Path(raw_job).expanduser().resolve().with_name("external_tasks.db")


def _create_external_registry(state: _EngineState) -> None:
    external_store_path = _resolve_external_store_path(state)
    state.external_registry = ExternalTaskRegistry(
        heartbeat_interval=state.external_cfg["heartbeat_interval"],
        lost_factor=state.external_cfg["lost_factor"],
        command_ttl_seconds=state.external_cfg["command_ttl_seconds"],
        store_path=external_store_path,
    )
    if external_store_path is not None:
        log.info("External task registry persistence: %s", external_store_path)
    # 消息控制面统一接入 project 数据面：绑定后 /api/v1/messaging 才聚合跨进程指标
    for extension in state.active_extensions:
        bind = getattr(extension, "bind_data_planes", None)
        if bind is None:
            continue
        registry = state.external_registry
        bind(lambda registry=registry: registry.snapshot()["tasks"])


def _build_redis_probe(state: _EngineState) -> Any:
    redis_probe_url = state.redis_stream_url or (
        getattr(state, "redis_url", None) if state.coordination_mode else None
    )
    redis_probe: Any = None
    if redis_probe_url:
        try:
            import redis as _redis

            redis_probe = _redis.Redis.from_url(
                redis_probe_url,
                decode_responses=True,
                socket_connect_timeout=2.0,
                socket_timeout=2.0,
            )
        except Exception as exc:
            log.error(
                "health: Redis probe unavailable for %s: %s", redis_probe_url, exc
            )

            class _DeadRedisProbe:
                def __init__(self, reason: str) -> None:
                    self._reason = reason

                def ping(self) -> bool:
                    raise RuntimeError(self._reason)

            redis_probe = _DeadRedisProbe(str(exc))
    return redis_probe


def _make_extra_ready_checks(state: _EngineState) -> Callable[[], dict[str, bool]]:
    def _extra_ready_checks() -> dict[str, bool]:
        checks: dict[str, bool] = {}
        for extension in list(state.active_extensions):
            name = getattr(extension, "name", type(extension).__name__)
            status_fn = getattr(extension, "status", None)
            if not callable(status_fn):
                continue
            try:
                status = status_fn()
            except Exception as exc:
                log.warning("health: extension %s status failed: %s", name, exc)
                checks[f"extension:{name}"] = False
                continue
            if isinstance(status, dict):
                if "healthy" in status:
                    checks[f"extension:{name}"] = bool(status["healthy"])
                elif "ready" in status:
                    checks[f"extension:{name}"] = bool(status["ready"])
        api = state.api
        job_runner = getattr(api, "_job_runner", None) if api is not None else None
        if job_runner is not None:
            checks["job_runner"] = bool(getattr(job_runner, "alive", False))
        return checks

    return _extra_ready_checks


def _read_positive_env_float(name: str) -> tuple[bool, float | None]:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return True, None
    try:
        value = float(raw)
        if value <= 0:
            raise ValueError
    except ValueError:
        log.error("%s 必须为正数，当前值=%r", name, raw)
        return False, None
    return True, value


def _configure_job_store(state: _EngineState) -> None:
    if state.job_db.strip().lower() in ("", "0", "off", "none", "false"):
        log.warning("Durable job queue disabled (--job-db off)")
    elif state.coordination_mode:
        log.warning("协调模式下禁用本地持久队列（跨实例任务请走调度层）")
    else:
        from task_engine.core.job_queue import JobQueueStore

        job_path = Path(state.job_db).expanduser().resolve()
        state.job_store = JobQueueStore(job_path, max_queue=state.job_max_queue)
        log.info("Durable job queue: %s (max_queue=%d)", job_path, state.job_max_queue)


def _start_api_server(
    state: _EngineState,
    *,
    job_timeout_seconds: float | None,
    http_rate_limit: float | None,
    http_total_timeout: float | None,
) -> int:
    # 🔒 BATCH-4：RBAC + 双人审批 + 防篡改审计（未配置主体时显式告警，不静默降级）
    state.security_gate = _build_security_gate(state)

    config_store = _require_config_store(state)
    api_kwargs = {
        "services": state.services,
        "host": state.http_host,
        "port": state.api_port,
        "auth_token": state.auth_token,
        "security": state.security_gate,
        "registry": state.registry,
        "worker": state.worker,
        "job_store": state.job_store,
        "job_concurrency": state.job_concurrency,
        "job_lease_seconds": state.job_lease_seconds,
        "job_timeout_seconds": job_timeout_seconds,
        "job_max_attempts": state.job_max_attempts,
        "max_pending_runs": state.job_max_pending,
        "extension_routes": state.extension_routes,
        "external_registry": state.external_registry,
        "config_store": config_store,
        "panel_settings": state.panel_cfg,
        "engine_info": {
            "pid": os.getpid(),
            "version": __version__,
            "commit": _git_describe(),
            "host": state.http_host,
            "health_port": state.http_port,
            "api_port": state.api_port,
            "started_at": state.started_at,
            "mode": (
                "coordination"
                if state.coordination_mode
                else "worker"
                if state.worker_process
                else "single"
            ),
            "config_root": str(config_store.root),
        },
        "engine_control": state.engine_control,
        "service_control": {"restart": lambda name: _restart_task(state, name)},
        "max_connections_per_second": http_rate_limit,
        "total_request_timeout_seconds": http_total_timeout,
    }
    if state.coordination_mode:
        api_kwargs.update(
            store=state.coord_store,
            instance_id=state.instance_id,
            agent=state.coord_agent,
        )
    api = APIServer(**api_kwargs)
    state.api = api
    api.start()
    return 0 if api._httpd is not None else 1


def _start_http(state: _EngineState) -> int:
    """⑥⑦ 启动 HealthServer 与可选控制 API；APIServer 失败返回 1。"""
    # ⑥ 启动 HealthServer（监控端点）
    #    外部任务租约表与 APIServer 共用：/status 只读聚合，/api/v1/external/* 管理
    _create_external_registry(state)
    redis_probe = _build_redis_probe(state)
    extra_ready_checks = _make_extra_ready_checks(state)

    ok, http_rate_limit = _read_positive_env_float(
        "TASK_ENGINE_HTTP_RATE_LIMIT_PER_SECOND"
    )
    if not ok:
        return 2
    ok, http_total_timeout = _read_positive_env_float(
        "TASK_ENGINE_HTTP_TOTAL_REQUEST_TIMEOUT_SECONDS"
    )
    if not ok:
        return 2
    ok, job_timeout_seconds = _read_positive_env_float(
        "TASK_ENGINE_JOB_TIMEOUT_SECONDS"
    )
    if not ok:
        return 2

    health = HealthServer(
        state.services,
        host=state.http_host,
        port=state.http_port,
        external_registry=state.external_registry,
        metrics_provider=lambda: _engine_metrics(state),
        redis_client=redis_probe,
        extra_checks=extra_ready_checks,
        max_connections_per_second=http_rate_limit,
        total_request_timeout_seconds=http_total_timeout,
    )
    state.health = health
    health.start()

    # ⑦ 可选控制 API（动态注册 / 任务类型 / 服务管理 / 一次性执行）
    if not state.api_port:
        return 0
    _configure_job_store(state)
    if _start_api_server(
        state,
        job_timeout_seconds=job_timeout_seconds,
        http_rate_limit=http_rate_limit,
        http_total_timeout=http_total_timeout,
    ):
        log.error("APIServer failed to start on %s:%d", state.http_host, state.api_port)
        health.stop()
        if state.external_registry is not None:
            try:
                state.external_registry.close()
            except Exception:
                log.exception("close external task registry failed")
        return 1
    return 0


def _start_services(state: _EngineState) -> None:
    """⑧ 启动所有服务 + ⑧.1 配置同步 + PID 文件。"""
    for svc in state.services:
        svc.start()

    health = _require_health(state)
    log.info(
        "All services running. Health: http://%s:%d/status",
        state.http_host,
        health._actual_port,
    )
    if state.api is not None:
        log.info("Control API: http://%s:%d/api/v1", state.http_host, state.api_port)
    log.info("Press Ctrl+C to stop gracefully.")

    # systemd：告诉父进程已就绪，并开始按 WATCHDOG_USEC 喂狗（挂死时由 systemd 重启）
    _notify_systemd("READY=1")
    state.sd_watchdog_stop = _start_sd_watchdog()

    # ⑧.1 配置同步：把运行中的任务持续写回 config/tasks 与 registry.json
    def _services_snapshot() -> list:
        with state.services_lock:
            return list(state.services)

    config_store = _require_config_store(state)
    config_store.sync(_services_snapshot(), descriptors=state.descriptors, force=True)
    config_sync_interval = max(1.0, min(state.scan_interval, 5.0))
    config_sync = ConfigSyncLoop(
        config_store,
        _services_snapshot,
        descriptors_provider=lambda: state.descriptors,
        interval=config_sync_interval,
    )
    state.config_sync = config_sync
    config_sync.start()
    log.info(
        "配置同步已启动：%s（每 %.1fs）",
        config_store.tasks_dir,
        config_sync_interval,
    )

    # 写 PID 文件（与 cli.py 约定一致：同一个临时目录）
    pid_file = Path(tempfile.gettempdir()) / f"task_engine_{state.http_port}.pid"
    pid_file.write_text(str(os.getpid()))
    state.pid_file = pid_file
    log.debug("PID file written: %s", pid_file)


def _wait_for_stop(state: _EngineState) -> None:
    """⑨ 优雅退出处理：信号 + 主循环（once 模式跑一轮即返回）。"""

    def _on_signal(*_):
        if state.stop_flag["v"]:
            log.warning("Force exit!")
            sys.exit(1)
        state.stop_flag["v"] = True
        log.info("Signal received, stopping ...")

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    if state.once:
        # 跑一轮就等所有服务退出（daemon 线程不会阻塞，所以 sleep 一下让它执行）
        time.sleep(3)
    else:
        # 常驻：等待信号
        try:
            while not state.stop_flag["v"]:
                time.sleep(0.5)
        except KeyboardInterrupt:
            log.debug("KeyboardInterrupt received while waiting for stop flag")


def _shutdown(state: _EngineState) -> int:
    """⑩⑪⑫ 优雅停机 → 最终状态 → 面板重启请求。返回进程退出码。"""
    # 先清理 PID 文件（避免孤儿文件）
    try:
        if state.pid_file is not None:
            state.pid_file.unlink(missing_ok=True)
    except Exception:
        log.warning("failed to remove pid file %s", state.pid_file, exc_info=True)

    log.info("Stopping services ...")
    _notify_systemd("STOPPING=1")
    if state.sd_watchdog_stop is not None:
        state.sd_watchdog_stop.set()
    # 唤醒扩展 SSE 循环（此时扩展仍存活，供在途服务/任务收尾使用）
    state.stop_event.set()
    # 协调模式：先停 Leader（停止分配写入），再停 Agent（回收本地任务 + 释放锁）
    if state.coord_leader is not None:
        try:
            state.coord_leader.stop()
        except Exception:
            log.exception("stop leader failed")
    if state.coord_agent is not None:
        try:
            state.coord_agent.stop()
        except Exception:
            log.exception("stop agent failed")
    # 先停服务与任务执行器，再关控制面，最后停业务扩展：
    # 原顺序先停扩展会让在途任务/请求访问已停止的消息总线或交易 runtime。
    for svc in list(state.services):
        if svc in (state.coord_leader, state.coord_agent):
            continue  # 已显式停止
        try:
            svc.stop()
        except Exception:
            log.exception("stop %s failed", getattr(svc, "name", svc))
    if state.worker is not None:
        try:
            state.worker.stop()
        except Exception:
            log.exception("stop worker failed")
    health = _require_health(state)
    health.stop()
    if state.api is not None:
        state.api.stop()
    for extension in reversed(state.active_extensions):
        try:
            extension.stop()
        except Exception:
            log.exception(
                "stop extension %s failed", getattr(extension, "name", extension)
            )
    if state.security_gate is not None:
        try:
            state.security_gate.close()
        except Exception:
            log.exception("close security gate failed")
    if state.config_sync is not None:
        state.config_sync.stop()
    if state.job_store is not None:
        # L-P1-02：必须在上面的 api.stop() 之后关闭——那里已完成 job runner 的
        # drain 与超时升级。关闭后仍在收尾的执行线程写回会拿到 JobQueueClosed
        # （租约保留、重启按 at-least-once 恢复），不会写进已关闭的连接。
        try:
            state.job_store.close()
        except Exception:
            log.exception("close job store failed")
    if state.external_registry is not None:
        try:
            state.external_registry.close()
        except Exception:
            log.exception("close external task registry failed")
    if state.coord_store is not None:
        try:
            state.coord_store.close()
        except Exception:
            log.exception("close coord store failed")

    # ⑪ 打印最终状态
    final_status = health.status()
    log.info(
        "Final status:\n%s", json.dumps(final_status, indent=2, ensure_ascii=False)
    )

    # ⑫ 面板重启请求：端口已释放，用同一 argv 起一个脱离会话的新进程
    if state.restart_requested.is_set():
        time.sleep(0.5)
        _spawn_replacement()
    return 0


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
    # 🔒 BATCH-4：RBAC / 双人审批 / 防篡改审计
    rbac_config: str | None = None,
    require_rbac: bool = False,
    audit_log: str = "task_io_logs/audit.db",
    approvals_db: str = "task_io_logs/approvals.db",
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
    # 🆕 一次性执行待处理上限（有界队列，防提交风暴）
    job_max_pending: int = 32,
    # 🆕 持久队列容量上限（入队背压，防磁盘被无界写入吃满）
    job_max_queue: int = 100_000,
    # 🆕 业务扩展（核心不感知任何具体业务）
    extensions: list | None = None,
    extension_args: argparse.Namespace | None = None,
    # 🆕 统一配置目录（None = task_engine/config/）
    config_store: ConfigStore | None = None,
    # 🆕 远程 Transport Consumer（与协调模式的 --redis-url 互相独立）
    redis_stream_url: str | None = None,
    redis_stream: str | None = None,
    redis_group: str | None = None,
    redis_result_stream: str | None = None,
    redis_ingest_journal: str | None = None,
    nng_ingest_journal: str | None = "task_io_logs/nng_ingest.db",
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

    state = _EngineState(
        tasks_package=tasks_package,
        http_host=http_host,
        http_port=http_port,
        only=only,
        once=once,
        watch_dirs=watch_dirs,
        scan_interval=scan_interval,
        enable_hot_registry=enable_hot_registry,
        auto_start_new=auto_start_new,
        api_port=api_port,
        auth_token=auth_token,
        rbac_config=rbac_config,
        require_rbac=require_rbac,
        audit_log=audit_log,
        approvals_db=approvals_db,
        isolation_all=isolation_all,
        coordination=coordination,
        redis_url=redis_url,
        instance_id=instance_id,
        zone=zone,
        capacity=capacity,
        key_prefix=key_prefix,
        daemon=daemon,
        log_file=log_file,
        log_max_bytes=log_max_bytes,
        log_backups=log_backups,
        worker_process=worker_process,
        worker_options=worker_options,
        job_db=job_db,
        job_concurrency=job_concurrency,
        job_lease_seconds=job_lease_seconds,
        job_max_attempts=job_max_attempts,
        job_max_pending=job_max_pending,
        job_max_queue=job_max_queue,
        extensions=extensions,
        extension_args=extension_args,
        config_store=config_store,
        redis_stream_url=redis_stream_url,
        redis_stream=redis_stream,
        redis_group=redis_group,
        redis_result_stream=redis_result_stream,
        redis_ingest_journal=redis_ingest_journal,
        nng_ingest_journal=nng_ingest_journal,
        nng_bind_url=nng_bind_url,
        nng_result_pub_url=nng_result_pub_url,
        nng_socket_type=nng_socket_type,
    )
    # 启动编排：配置/模式 → 端口清理 → daemon detach → 任务发现与构造 → 远程 consumer
    rc = _prepare_config_and_modes(state)
    if rc:
        return rc
    if _prepare_ports(
        state.http_port, state.api_port, daemon=state.daemon, once=state.once
    ):
        return 1
    if _detach_if_daemon(state):
        return 1
    for step in (_discover_and_build, _attach_remote_consumers):
        rc = step(state)
        if rc:
            return rc
    # 控制面装配：业务扩展 → 热注册表 → 多实例协调 → Health/API
    if _setup_extensions(state):
        return 1
    _setup_hot_registry(state)
    _setup_coordination(state)
    if _start_http(state):
        return 1
    # 启动服务 → 主循环（信号等待）→ 优雅停机
    _start_services(state)
    _wait_for_stop(state)
    return _shutdown(state)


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


def _add_core_cli_args(
    parser: argparse.ArgumentParser, config_store: ConfigStore
) -> None:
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
    parser.add_argument(
        "--only",
        help="只启动指定任务（逗号或空格分隔，如 --only counter,hello_world）；"
        "未知名会直接报错退出，避免误以为已启动",
    )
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


def _add_worker_cli_args(parser: argparse.ArgumentParser) -> None:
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


def _add_job_cli_args(parser: argparse.ArgumentParser) -> None:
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
    parser.add_argument(
        "--max-pending-runs",
        type=int,
        default=32,
        help="一次性执行/待处理上限（默认 32，超出直接拒绝，防提交风暴）",
    )
    parser.add_argument(
        "--max-queue",
        type=int,
        default=100_000,
        help="持久队列容量上限（默认 100000，超出入队报 QueueFull，防磁盘写满）",
    )


def _add_security_cli_args(parser: argparse.ArgumentParser) -> None:
    # 🆕 业务扩展：可重复；spec 为 module[:Class]
    parser.add_argument(
        "--extension",
        action="append",
        default=[],
        help="加载业务扩展模块，如 --extension mypkg.business（可重复）",
    )
    parser.add_argument(
        "--require-rbac",
        action="store_true",
        help="强制要求配置 --rbac-config；缺失则启动失败（非回环监听默认已强制）",
    )
    parser.add_argument(
        "--api-port", type=int, default=0, help="控制 API 端口（0=关闭）"
    )
    parser.add_argument(
        "--auth-token", default="", help="控制 API 鉴权 token（非回环地址时必须设置）"
    )
    parser.add_argument(
        "--rbac-config",
        default=None,
        help=(
            'RBAC 主体映射 JSON（{"tokens": {"<token>": {"subject": "alice", '
            '"roles": ["operator"]}}}）；不传则只做单 token 鉴权且无审计'
        ),
    )
    parser.add_argument(
        "--audit-log",
        default="task_io_logs/audit.db",
        help="防篡改审计台账路径（哈希链，synchronous=FULL）",
    )
    parser.add_argument(
        "--approvals-db",
        default="task_io_logs/approvals.db",
        help="双人审批台账路径（高风险动作一次性核销）",
    )


def _add_coordination_cli_args(parser: argparse.ArgumentParser) -> None:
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
        "--redis-ingest-journal",
        default="task_io_logs/ingest.db",
        help=(
            "Redis 任务入口的持久 inbox 台账路径"
            "（默认 task_io_logs/ingest.db；传 off 关闭去重，将无法抑制重投副作用）"
        ),
    )
    parser.add_argument(
        "--nng-ingest-journal",
        default="task_io_logs/nng_ingest.db",
        help=(
            "NNG 任务入口的持久 inbox 台账路径"
            "（默认 task_io_logs/nng_ingest.db；传 off 关闭去重，将重复执行副作用）"
        ),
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


def _add_logging_history_cli_args(parser: argparse.ArgumentParser) -> None:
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


def _build_argument_parser(
    config_store: ConfigStore,
    config_defaults: dict[str, Any],
    extensions: list[Any],
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Task Engine")
    _add_core_cli_args(parser, config_store)
    _add_worker_cli_args(parser)
    _add_job_cli_args(parser)
    _add_security_cli_args(parser)
    _add_coordination_cli_args(parser)
    _add_logging_history_cli_args(parser)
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
    return parser


def _parse_run_args(
    argv: list[str] | None,
    config_store: ConfigStore,
    config_defaults: dict[str, Any],
    extensions: list[Any],
) -> argparse.Namespace:
    parser = _build_argument_parser(config_store, config_defaults, extensions)
    args = parser.parse_args(argv)
    cli_argv = list(sys.argv[1:] if argv is None else argv)
    if "tasks_package" in config_defaults and not _flag_given(
        cli_argv, "--tasks-package"
    ):
        args.tasks_package = config_defaults["tasks_package"]
    if "watch_dir" in config_defaults and not _flag_given(cli_argv, "--watch-dir"):
        args.watch_dir = config_defaults["watch_dir"]
    return args


def _apply_history_db(args: argparse.Namespace) -> None:
    """运行历史：写入环境变量，供所有任务实例与子进程共享。"""
    history_db = args.history_db.strip()
    if history_db.lower() in ("", "0", "off", "none", "false"):
        os.environ.pop("TASK_ENGINE_HISTORY_DB", None)
    else:
        os.environ["TASK_ENGINE_HISTORY_DB"] = str(
            Path(history_db).expanduser().resolve()
        )


def _list_service_descriptors(packages: list[str]) -> int:
    descriptors, conflicts = discover_packages(packages)
    for d in descriptors:
        print(json.dumps({"name": d.name, "module": d.module_path}, ensure_ascii=False))
    for item in conflicts:
        print(json.dumps({"error": item}, ensure_ascii=False))
    return 2 if conflicts else 0


def _run_engine_kwargs(
    args: argparse.Namespace,
    packages: list[str],
    extensions: list[Any],
    config_store: ConfigStore,
) -> dict[str, Any]:
    return {
        "tasks_package": packages,
        "http_host": args.http_host,
        "http_port": args.http_port,
        "only": args.only,
        "once": args.once,
        "watch_dirs": args.watch_dir,
        "scan_interval": args.scan_interval,
        "enable_hot_registry": not args.no_hot_registry,
        "auto_start_new": args.auto_start_new,
        "api_port": args.api_port,
        "auth_token": args.auth_token,
        "rbac_config": args.rbac_config,
        "require_rbac": args.require_rbac,
        "audit_log": args.audit_log,
        "approvals_db": args.approvals_db,
        "isolation_all": args.isolation,
        "coordination": args.coordination,
        "redis_url": args.redis_url,
        "instance_id": args.instance_id,
        "zone": args.zone,
        "capacity": args.capacity,
        "key_prefix": args.key_prefix,
        "daemon": args.daemon,
        "log_file": args.log_file,
        "log_max_bytes": args.log_max_bytes,
        "log_backups": args.log_backups,
        "worker_process": args.worker_process,
        "worker_options": {
            "max_workers": args.worker_max,
            "scale_up_cpu": args.worker_scale_up_cpu,
            "scale_down_cpu": args.worker_scale_down_cpu,
            "scale_up_windows": args.worker_scale_up_windows,
            "scale_up_tasks": args.worker_scale_up_tasks,
            "sample_interval": args.worker_sample_interval,
            "cooldown": args.worker_scale_cooldown,
            "scale_down_idle": args.worker_scale_down_idle,
        },
        "job_db": args.job_db,
        "job_concurrency": args.job_concurrency,
        "job_lease_seconds": args.job_lease,
        "job_max_attempts": args.job_max_attempts,
        "job_max_pending": args.max_pending_runs,
        "job_max_queue": args.max_queue,
        "extensions": extensions,
        "extension_args": args,
        "redis_stream_url": args.redis_stream_url,
        "redis_stream": args.redis_stream,
        "redis_group": args.redis_group,
        "redis_result_stream": args.redis_result_stream,
        "redis_ingest_journal": args.redis_ingest_journal,
        "nng_ingest_journal": args.nng_ingest_journal,
        "nng_bind_url": args.nng_bind,
        "nng_result_pub_url": args.nng_result_pub,
        "nng_socket_type": args.nng_socket_type,
        "config_store": config_store,
    }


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

    args = _parse_run_args(argv, config_store, config_defaults, extensions)
    _apply_history_db(args)
    packages = normalize_packages(args.tasks_package) or ["task_engine.tasks"]
    if args.list_services:
        return _list_service_descriptors(packages)
    return run_engine(**_run_engine_kwargs(args, packages, extensions, config_store))


if __name__ == "__main__":
    sys.exit(main())
