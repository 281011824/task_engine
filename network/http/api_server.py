"""任务引擎 API Server — 动态服务管理 + 一次性任务执行。

遵守 API Design And Compatibility 原则：
  - 契约边界：消费者是外部 HTTP 客户端（REST 风格）
  - 幂等：POST /api/v1/services 按 name 幂等，重复提交同名 → 409
  - 错误模型：
      · API 层错误（malformed JSON / 未知任务类）→ 4xx
      · 任务执行错误（run_once 抛异常）→ HTTP 200 + result.error 字段
  - 输入验证：payload 限 1MB，JSON 必须可解析
  - 隔离：任意代码执行不支持（安全边界）

零外部依赖（纯 http.server / json / threading / concurrent.futures）。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
端点
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  语义 A — 长期服务管理：
    GET    /api/v1/services            列出所有运行中服务
    POST   /api/v1/services            动态注册并启动一个预定义任务类
    GET    /api/v1/services/{name}     查询单个服务状态 + last_result
    DELETE /api/v1/services/{name}     运行中停止并移除

  语义 B — 一次性请求-响应：
    POST   /api/v1/run                 一次性执行预注册任务，返回 task_id
    GET    /api/v1/run/{task_id}       查询执行结果（终态会 cache 5 分钟）

  语义 C — 业务扩展路由：
    由 ``core.extensions.Extension`` 通过 RouteRegistry 注册，核心不感知业务语义。
    未命中内置路由的请求会交给扩展路由表处理，仍然先经过统一鉴权。

  其他：
    GET    /api/v1/task-types          列出引擎里可用的任务类（"我能提交什么"）

  语义 D — 外部任务租约（不在本进程跑，但仍受引擎监控）：
    POST   /api/v1/external/tasks                    注册外部任务，返回 task_id
    POST   /api/v1/external/tasks/{id}/heartbeat     心跳 + 回传 runs/errors/last_result
    GET    /api/v1/external/tasks                    全部外部任务（含 lost 判定）
    GET    /api/v1/external/tasks/{id}               单个外部任务
    GET    /api/v1/external/tasks/{id}/commands      租出待执行/待重投指令
    GET    /api/v1/external/tasks/{id}/commands/{command_id}
                                                     查询投递与执行结果
    POST   /api/v1/external/tasks/{id}/commands/{command_id}/ack
                                                     ACK + 回传执行结果
    POST   /api/v1/external/tasks/{id}/pause|resume|terminate|stop
    DELETE /api/v1/external/tasks/{id}               注销租约
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import importlib
import itertools
import json
import logging
import math
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from task_engine.common.logging_utils import (
    LogContext,
    bind_log_context,
    current_request_id,
    normalize_request_id,
    request_log_context,
)
from task_engine.core.coordination.models import (
    TASK_STATUS_ACTIVE,
    TASK_STATUS_STOPPED,
    DesiredState,
)
from task_engine.core.events import utc_ms_now
from task_engine.core.external import (
    ExternalCommandConflict,
    ExternalCommandExpired,
    ExternalCommandNotFound,
    ExternalLeaseStale,
    ExternalTaskError,
    ExternalTaskExists,
    ExternalTaskNotFound,
    ExternalTaskRegistry,
)
from task_engine.core.history import RunHistoryStore
from task_engine.core.job_queue import JobRunner, QueueFull
from task_engine.core.params import build_params
from task_engine.core.process_service import ProcessService
from task_engine.core.security.secrets import (
    SecretError,
    parse_token_ring,
    token_matches,
)
from task_engine.core.task_levels import (
    DEFAULT_LEVEL,
    level_for_priority,
    normalize_level,
    priority_for_level,
)
from task_engine.network.http.bounded_server import BoundedThreadingHTTPServer
from task_engine.network.messaging.dataplane import parse_report

from ...core.base import ThreadService

logger = logging.getLogger(__name__)

# JSON payload 上限（字节）
_MAX_PAYLOAD = 1_048_576  # 1 MB

# SSE 空闲心跳间隔（秒）：既保活代理，也用于发现半开连接
_SSE_PING_SECONDS = 15.0


def _is_loopback_host(host: str) -> bool:
    """判断监听地址是否为回环地址（空串/wildcard 都视为非回环）。"""
    h = (host or "").strip().lower()
    return h in ("localhost", "::1", "127.0.0.1") or h.startswith("127.")


def _resolve_task_level(payload: dict, *, required: bool = False) -> tuple[str, int]:
    """把 level 或 priority 统一解析为 (level, priority)。

    level 是业务语义，priority 是内部排序值；二者同时出现时拒绝，避免歧义。
    """
    level_raw = payload.get("level")
    priority_raw = payload.get("priority")
    if level_raw is not None and priority_raw is not None:
        raise ValueError("use either level or priority, not both")
    if level_raw is not None:
        level = normalize_level(level_raw)
        return level, priority_for_level(level)
    if priority_raw is not None:
        if isinstance(priority_raw, bool) or not isinstance(priority_raw, int):
            raise ValueError("priority must be an integer")
        return level_for_priority(priority_raw), priority_raw
    if required:
        raise ValueError("need 'level' or 'priority'")
    return DEFAULT_LEVEL, priority_for_level(DEFAULT_LEVEL)


class _CreateRejected(Exception):
    """create-service 的可预期拒绝：直接映射成 HTTP 状态与响应体。"""

    def __init__(self, status: int, body: dict) -> None:
        super().__init__(str(body.get("error", "rejected")))
        self.status = status
        self.body = body


@dataclass(frozen=True)
class _CreateRequest:
    """校验通过后的 create-service 入参（worker / 本地两条分支共用）。"""

    class_path: str
    name: str
    explicit_name: str | None
    kwargs: dict
    cls: type
    rec: Any
    isolation: bool


class _AuthFailureLimiter:
    """按客户端 IP 统计认证失败并进入锁定期，防止在线暴力尝试 token/审批。

    窗口内失败达到阈值后锁定期内一律返回 429；成功认证会清空失败计数，
    不会殃及正常轮询请求。
    """

    def __init__(
        self, *, limit: int, window_seconds: float, lockout_seconds: float
    ) -> None:
        self._limit = limit
        self._window = window_seconds
        self._lockout = lockout_seconds
        self._failures: dict[str, list[float]] = {}
        self._blocked: dict[str, float] = {}
        self._throttled = 0
        self._lock = threading.Lock()

    def _expire_locked(self, now: float) -> None:
        cutoff = now - self._window
        stale = [
            ip
            for ip, marks in self._failures.items()
            if not marks or marks[-1] < cutoff
        ]
        for ip in stale:
            self._failures.pop(ip, None)
        for ip, until in list(self._blocked.items()):
            if until <= now:
                self._blocked.pop(ip, None)

    def retry_after(self, client_ip: str) -> int:
        now = time.monotonic()
        with self._lock:
            self._expire_locked(now)
            until = self._blocked.get(client_ip)
            if until is None:
                return 0
            return max(1, math.ceil(until - now))

    def record_failure(self, client_ip: str) -> int:
        """记录一次认证失败；若因此进入锁定期返回剩余秒数，否则 0。"""
        now = time.monotonic()
        with self._lock:
            self._expire_locked(now)
            marks = [
                stamp
                for stamp in self._failures.get(client_ip, [])
                if stamp >= now - self._window
            ]
            marks.append(now)
            if len(marks) >= self._limit:
                until = now + self._lockout
                self._blocked[client_ip] = until
                self._failures.pop(client_ip, None)
                return max(1, math.ceil(self._lockout))
            self._failures[client_ip] = marks
            return 0

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)

    def record_throttled(self) -> None:
        with self._lock:
            self._throttled += 1

    @property
    def throttled_requests(self) -> int:
        with self._lock:
            return self._throttled


class APIServer:
    """REST API — 运行时动态管理服务 + 一次性任务执行。

    与 HealthServer 并存但职责分离：
      HealthServer → /health /status /ready（只读健康检查）
      APIServer    → /api/v1/*（读写操作）
    """

    def __init__(
        self,
        services: list[ThreadService],
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        preload_modules: list[str] | None = None,
        task_manager: Any = None,
        auth_token: str = "",
        registry: Any = None,
        store: Any = None,
        instance_id: str = "",
        agent: Any = None,
        worker: Any = None,
        job_store: Any = None,
        job_concurrency: int = 8,
        job_lease_seconds: float = 300.0,
        job_max_attempts: int = 3,
        max_pending_runs: int = 32,
        extension_routes: Any = None,
        external_registry: ExternalTaskRegistry | None = None,
        config_store: Any = None,
        panel_settings: dict[str, Any] | None = None,
        engine_info: dict[str, Any] | None = None,
        engine_control: dict[str, Any] | None = None,
        service_control: dict[str, Any] | None = None,
        security: Any = None,
        max_concurrent_requests: int = 64,
        read_timeout_seconds: float = 5.0,
        auth_failure_limit: int = 5,
        auth_failure_window_seconds: float = 60.0,
        auth_lockout_seconds: float = 60.0,
    ) -> None:
        self._services = services  # 共享引用（与 HealthServer 共用同一份 list）
        if (
            isinstance(max_concurrent_requests, bool)
            or not isinstance(max_concurrent_requests, int)
            or max_concurrent_requests < 1
        ):
            raise ValueError(
                f"max_concurrent_requests must be a positive int, got {max_concurrent_requests!r}"
            )
        if (
            isinstance(auth_failure_limit, bool)
            or not isinstance(auth_failure_limit, int)
            or auth_failure_limit < 1
        ):
            raise ValueError(
                f"auth_failure_limit must be a positive int, got {auth_failure_limit!r}"
            )
        for name, value in (
            ("read_timeout_seconds", read_timeout_seconds),
            ("auth_failure_window_seconds", auth_failure_window_seconds),
            ("auth_lockout_seconds", auth_lockout_seconds),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value <= 0
            ):
                raise ValueError(f"{name} must be > 0, got {value!r}")
        self._max_concurrent_requests = max_concurrent_requests
        self._read_timeout_seconds = float(read_timeout_seconds)
        self._auth_limiter = _AuthFailureLimiter(
            limit=auth_failure_limit,
            window_seconds=float(auth_failure_window_seconds),
            lockout_seconds=float(auth_lockout_seconds),
        )
        # M-4：一次性执行的待处理上限（有界队列 + 拒绝策略），写错直接拒绝启动
        if isinstance(max_pending_runs, bool) or not isinstance(max_pending_runs, int):
            raise ValueError(
                f"max_pending_runs must be an int, got {max_pending_runs!r}"
            )
        if max_pending_runs < 1:
            raise ValueError(f"max_pending_runs must be >= 1, got {max_pending_runs}")
        # 🆕 统一配置目录（None = 未启用面板/配置端点）
        self._config_store = config_store
        settings = dict(panel_settings or {})
        self._panel_enabled = bool(settings.get("enabled", config_store is not None))
        self._panel_refresh = float(settings.get("refresh_interval", 1.0))
        self._engine_info = dict(engine_info or {})
        self._engine_control = dict(engine_control or {})
        self._service_control = dict(service_control or {})
        # 🆕 外部任务租约表：未注入时自建一份，保证端点始终可用（单机/测试场景）
        self._external = (
            external_registry
            if external_registry is not None
            else ExternalTaskRegistry()
        )
        self._list_lock = threading.RLock()  # AF-01 fix: 保护 append/remove + 迭代快照
        self._worker = worker  # 🆕 Manager+Worker 模式：任务操作转发给 Worker
        # 🆕 业务扩展路由表（由 Extension 在启动前注册）
        self._extension_routes = extension_routes
        # 🆕 Phase 3：一次性任务持久队列（SQLite 租约 + 重试 + 死信）
        self._job_store = job_store
        self._job_max_attempts = job_max_attempts
        self._job_runner = (
            JobRunner(
                job_store,
                self._execute_job,
                concurrency=job_concurrency,
                lease_seconds=job_lease_seconds,
                max_attempts=job_max_attempts,
                # 协调模式下同库可能有别的实例在跑任务，启动即强制回收会导致重复执行
                recover_on_start=store is None,
            )
            if job_store is not None
            else None
        )
        # L-P1-02：最近一次停机的排空结果（None = 未停机；drained=False 表示有任务被放弃写回）
        self._job_stop_report: Any = None
        self._host = host
        self._port = port
        self._actual_port = 0
        self._thread: threading.Thread | None = None
        self._httpd: BoundedThreadingHTTPServer | None = None
        self._preload_modules = preload_modules or ["task_engine.tasks"]
        self._task_manager = task_manager  # 可选 — 运行时任务状态管理
        # 🔒 鉴权 token：支持换行分隔的多 token ring（轮换灰度）；空 = 开发态兼容
        try:
            self._auth_tokens = parse_token_ring(auth_token)
        except SecretError as exc:
            raise ValueError(str(exc)) from exc
        self._auth_token = auth_token
        # 🔒 BATCH-4：RBAC + 双人审批 + 防篡改审计；None = 未启用（显式告警）
        self._security = security
        if security is None:
            logger.warning(
                "APIServer: security gate disabled — RBAC/approval/audit not enforced"
            )
        self._registry = registry  # 可选 — 热发现注册表（动态任务类型）
        # 🆕 多实例协调：store 非空即进入"期望状态"模式，写操作走 CAS desired
        self._store = store
        self._instance_id = instance_id
        self._agent = agent

        # 一次性任务执行器
        self._executor = ThreadPoolExecutor(max_workers=8, thread_name_prefix="api-run")
        self._task_results: dict[
            str, dict
        ] = {}  # task_id → {status, result, error, ...}
        self._task_seq = itertools.count(1)  # 进程内全局任务序号（单调递增）
        self._task_lock = threading.Lock()
        # SSE 等长连接的生命周期开关（业务扩展复用）
        self._stop_event = threading.Event()
        self._MAX_TASK_RESULTS = 5000  # AF-02 fix: 上限，避免一次性任务结果无限增长
        self._TASK_RESULTS_KEEP = 2000  # AF-02 fix: cleanup 后保留终态条目数

        # M-4：一次性执行的待处理上限（有界队列 + 拒绝策略），防止提交风暴堆爆内存
        self._max_pending_runs = int(max_pending_runs)
        self._run_slots = threading.BoundedSemaphore(self._max_pending_runs)
        self._futures: set[Future] = set()  # M-2: 停机时有界等待在跑任务
        self._inflight_lock = threading.Lock()

        # 🔒 H-1 修复：空 token 只允许绑定回环地址，避免控制面裸奔
        if not self._auth_tokens and not _is_loopback_host(host):
            logger.critical(
                "APIServer 拒绝启动：auth_token 为空且监听地址 %r 非回环地址。"
                "请设置 auth_token，或改用 127.0.0.1/localhost。",
                host,
            )
            self._httpd = None
            return

        # 用闭包绑定 self 到 Handler（避免类属性多实例污染）
        server_ref = self

        class _Handler(BaseHTTPRequestHandler):
            # 读请求行/请求体最长等待；超时由 BaseHTTPRequestHandler 关闭连接
            timeout = server_ref._read_timeout_seconds
            request_id = ""

            def parse_request(self) -> bool:
                previous = getattr(self, "_log_context", None)
                if isinstance(previous, LogContext):
                    previous.reset()
                self._log_context = None
                if not super().parse_request():
                    self.request_id = ""
                    return False
                supplied = self.headers.get("X-Request-ID")
                rid = normalize_request_id(supplied)
                trace_header = self.headers.get("X-Trace-ID")
                self.request_id = rid
                self._log_context = bind_log_context(
                    rid,
                    trace_id=trace_header if trace_header else rid,
                    reuse_current_trace=False,
                )
                return True

            def finish(self) -> None:
                try:
                    super().finish()
                finally:
                    context = getattr(self, "_log_context", None)
                    if isinstance(context, LogContext):
                        context.reset()
                        self._log_context = None

            def log_message(self, fmt, *args):  # noqa: A002
                logger.debug("api: " + fmt % args)

            def _log_response(self, status: int) -> None:
                logger.info(
                    "api request",
                    extra={
                        "method": getattr(self, "command", "") or "",
                        "path": str(getattr(self, "path", "")).split("?", 1)[0],
                        "status": status,
                        "remote": self._client_ip(),
                    },
                )

            def _is_authenticated(self) -> bool:
                """🔒 鉴权检查：auth_token 空串 = 跳过（开发态）。

                接受两种方式：
                  - Header: X-API-Token: <token>
                  - Header: Authorization: Bearer <token>
                """
                ring = server_ref._auth_tokens
                if not ring:
                    return True
                header_val = self.headers.get("X-API-Token") or ""
                if not header_val:
                    auth = self.headers.get("Authorization", "")
                    if auth.startswith("Bearer "):
                        header_val = auth[7:]
                # 恒时比较 ring 中每个 token，支持旧/新 token 灰度轮换
                return token_matches(header_val, ring)

            def _request_token(self) -> str:
                """取请求携带的 token（X-API-Token 优先，其次 Bearer）。"""
                token = self.headers.get("X-API-Token") or ""
                if token:
                    return token
                auth = self.headers.get("Authorization", "")
                return auth[7:] if auth.startswith("Bearer ") else ""

            def _client_ip(self) -> str:
                return str(self.client_address[0]) if self.client_address else "-"

            def _guard(self, path: str, method: str) -> bool:
                """鉴权 + RBAC + 审批 + 审计的单一入口；返回是否放行。

                - 未配置 ``security``：保持旧的单 token 行为（兼容）；
                - 已配置：主体由 token 映射解析，未知 token 一律 401；
                  角色不足或审批无效一律 403 并写审计；
                - 认证失败按 IP 限速：达到阈值后锁定期内返回 429 + Retry-After。
                """
                client_ip = self._client_ip()
                retry_after = server_ref._auth_limiter.retry_after(client_ip)
                if retry_after > 0:
                    server_ref._auth_limiter.record_throttled()
                    self._send_json(
                        429,
                        {
                            "error": "too many failed authentication attempts",
                            "retry_after": retry_after,
                        },
                        headers={"Retry-After": str(retry_after)},
                    )
                    return False
                gate = server_ref._security
                if gate is None:
                    # 写请求一律鉴权，不因扩展路由不在 /api/v1 前缀下而裸奔
                    if (
                        method != "GET" or path.startswith("/api/v1/")
                    ) and not self._is_authenticated():
                        server_ref._auth_limiter.record_failure(client_ip)
                        self._send_auth_required()
                        return False
                    server_ref._auth_limiter.record_success(client_ip)
                    return True
                decision = gate.evaluate(
                    method=method,
                    path=path,
                    token=self._request_token(),
                    approval_id=self.headers.get("X-Approval-Id", ""),
                    target=path,
                )
                if decision.allowed:
                    server_ref._auth_limiter.record_success(client_ip)
                    return True
                if decision.status == 401:
                    server_ref._auth_limiter.record_failure(client_ip)
                    self._send_auth_required()
                else:
                    server_ref._auth_limiter.record_success(client_ip)
                    self._send_json(
                        403,
                        {
                            "error": "forbidden",
                            "action": decision.action,
                            "reason": decision.reason,
                        },
                    )
                return False

            def _send_auth_required(self) -> None:
                self._send_json(401, {"error": "authentication required"})

            def _send_json(
                self,
                status: int,
                payload: Any,
                headers: dict[str, str] | None = None,
            ) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                if self.request_id:
                    self.send_header("X-Request-ID", self.request_id)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self._log_response(status)
                self.end_headers()
                self.wfile.write(body)

            def _send_text(self, status: int, text: str, content_type: str) -> None:
                body = text.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                if self.request_id:
                    self.send_header("X-Request-ID", self.request_id)
                self.send_header("Content-Length", str(len(body)))
                self._log_response(status)
                self.end_headers()
                self.wfile.write(body)

            def _content_length(self) -> int | None:
                """解析 Content-Length；缺失视为 0，非法/负数返回 None（拒绝请求）。"""
                raw = (self.headers.get("Content-Length") or "0").strip() or "0"
                try:
                    length = int(raw)
                except ValueError:
                    return None
                if length < 0:
                    return None
                return length

            def _read_json(self) -> tuple[bool, Any]:
                """读取 + 解析 JSON body。返回 (ok, payload_or_error_dict)。"""
                length = self._content_length()
                if length is None:
                    self.close_connection = True
                    return False, {"error": "invalid Content-Length"}
                if length == 0:
                    return False, {"error": "empty body"}
                if length > _MAX_PAYLOAD:
                    self.close_connection = True
                    return False, {
                        "error": f"payload too large ({length}>{_MAX_PAYLOAD})"
                    }
                raw = self.rfile.read(length)
                try:
                    return True, json.loads(raw.decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    msg = exc.msg if isinstance(exc, json.JSONDecodeError) else str(exc)
                    return False, {"error": f"invalid json: {msg}"}

            def _read_json_optional(self) -> tuple[bool, Any]:
                """允许空 body 的路由：空 body 视为 {}。"""
                length = self._content_length()
                if length is None:
                    self.close_connection = True
                    return False, {"error": "invalid Content-Length"}
                if length == 0:
                    return True, {}
                return self._read_json()

            # ---------------------------------------------------------- GET
            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]

                # 🔒 H-2 修复：读接口同样需要鉴权（防止 last_result / 任务结果泄露）
                #    仅保留 /api /api/v1 /api/v1/ 三个无数据的发现入口公开
                if path.startswith("/api/v1/") and path != "/api/v1/":
                    if not self._guard(path, "GET"):
                        return

                # /api/v1/audit → 审计事件 + 链完整性（需要 approver 及以上）
                if path == "/api/v1/audit":
                    server_ref._handle_audit(self)
                    return

                # /api/v1/workers → Worker 池视图（Phase 2）
                if path == "/api/v1/workers":
                    server_ref._handle_workers(self)
                    return

                # /api/v1/history?service=xxx&limit=20 → 持久化运行历史
                if path == "/api/v1/history":
                    server_ref._handle_history(self)
                    return

                # /api/v1/services          → 列表
                # /api/v1/services/{name}   → 详情
                if path == "/api/v1/services":
                    if server_ref._coordination:
                        self._send_json(200, server_ref._coord_list_view())
                        return
                    items = []
                    # M-3：持锁取快照，避免与 POST/DELETE 并发修改冲突
                    with server_ref._list_lock:
                        services_snapshot = list(server_ref._services)
                    for svc in services_snapshot:
                        snap = svc.snapshot()
                        items.append(
                            {
                                "name": svc.name,
                                "alive": svc.alive,
                                "snapshot": snap,
                                "last_result": snap.get(
                                    "last_result"
                                ),  # 从 snapshot 安全取
                            }
                        )
                    self._send_json(200, {"services": items, "count": len(items)})

                elif path.startswith("/api/v1/services/"):
                    name = path[len("/api/v1/services/") :]
                    if server_ref._coordination:
                        view = server_ref._coord_detail_view(name)
                        if view is None:
                            self._send_json(
                                404, {"error": "desired not found", "name": name}
                            )
                        else:
                            self._send_json(200, view)
                        return
                    found = server_ref._find_service(name)
                    if found is None:
                        self._send_json(
                            404, {"error": "service not found", "name": name}
                        )
                    else:
                        snap = found.snapshot()
                        self._send_json(
                            200,
                            {
                                "name": found.name,
                                "alive": found.alive,
                                "snapshot": snap,
                                "last_result": snap.get(
                                    "last_result"
                                ),  # 从 snapshot 安全取
                            },
                        )

                # /api/v1/run/{task_id}     → 查一次性任务结果
                elif path.startswith("/api/v1/run/"):
                    task_id = path[len("/api/v1/run/") :]
                    entry = None
                    if server_ref._job_store is not None:
                        entry = server_ref._job_store.get(task_id)
                    if entry is None:
                        with server_ref._task_lock:
                            entry = server_ref._task_results.get(task_id)
                    if entry is None:
                        self._send_json(
                            404, {"error": "task not found", "task_id": task_id}
                        )
                    else:
                        self._send_json(200, entry)

                # 🆕 /api/v1/jobs → 持久队列最近任务（含死信）
                elif path == "/api/v1/jobs":
                    if server_ref._job_store is None:
                        self._send_json(404, {"error": "job queue not enabled"})
                    else:
                        try:
                            query = server_ref._parse_query(self)
                            limit = int(query.get("limit", "50"))
                            status = query.get("status") or None
                            jobs = server_ref._job_store.list(limit, status=status)
                        except (ValueError, TypeError) as exc:
                            self._send_json(400, {"error": str(exc)})
                        else:
                            jobs_payload: dict[str, Any] = {
                                "jobs": jobs,
                                "count": len(jobs),
                                "pending": server_ref._job_store.pending_count(),
                            }
                            if server_ref._job_runner is not None:
                                jobs_payload["runner_pool"] = (
                                    server_ref._job_runner.pool_stats()
                                )
                            self._send_json(200, jobs_payload)

                # /api/v1/task-types        → 列出可用的任务类
                elif path == "/api/v1/task-types":
                    if server_ref._registry is not None:
                        self._send_json(
                            200,
                            {
                                "task_types": server_ref._registry.list(
                                    include_history=True
                                ),
                                "stats": server_ref._registry.stats(),
                                "source": "hot_registry",
                            },
                        )
                    else:
                        self._send_json(
                            200,
                            {
                                "task_types": server_ref._list_task_types(),
                                "modules": server_ref._preload_modules,
                                "source": "reflection",
                            },
                        )

                # 🆕 /api/v1/tasks           → TaskManager 运行中 task_id + 外部任务租约
                elif path == "/api/v1/tasks":
                    tasks = (
                        server_ref._task_manager.list_tasks()
                        if server_ref._task_manager is not None
                        else []
                    )
                    payload: dict[str, Any] = {"tasks": tasks, "count": len(tasks)}
                    if server_ref._external is not None:
                        external = server_ref._external.snapshot()
                        payload["external"] = external
                        payload["external_count"] = external["count"]
                    if server_ref._task_manager is None and not payload.get(
                        "external_count"
                    ):
                        self._send_json(
                            404,
                            {
                                "error": "task_manager not configured",
                                "hint": "external tasks are served here only when registered",
                            },
                        )
                    else:
                        self._send_json(200, payload)

                # 🆕 /api/v1/tasks/{id}      → TaskManager 查询单个 task（可选）
                elif path.startswith("/api/v1/tasks/"):
                    task_id = path[len("/api/v1/tasks/") :]
                    if server_ref._task_manager is None:
                        self._send_json(404, {"error": "task_manager not configured"})
                    else:
                        t = server_ref._task_manager.get_task(task_id)
                        if t is None:
                            self._send_json(
                                404, {"error": "task not found", "task_id": task_id}
                            )
                        else:
                            self._send_json(200, t)

                # 🆕 统一面板与配置目录
                elif path in ("/panel", "/panel/"):
                    server_ref._handle_panel(self)

                elif path == "/api/v1/panel/state":
                    server_ref._handle_panel_state(self)

                elif path == "/api/v1/config":
                    server_ref._handle_config(self)

                elif path.startswith("/api/v1/config/tasks/"):
                    server_ref._handle_config_task(
                        self, path[len("/api/v1/config/tasks/") :]
                    )

                # 🆕 /api/v1/external/tasks[/{id}[/commands]] → 外部任务租约
                elif path == "/api/v1/external/tasks":
                    server_ref._handle_external_list(self)

                elif path.startswith("/api/v1/external/tasks/"):
                    rest = path[len("/api/v1/external/tasks/") :]
                    if rest.endswith("/commands"):
                        server_ref._handle_external_commands(
                            self, rest[: -len("/commands")]
                        )
                    elif "/commands/" in rest:
                        task_id, command_id = rest.split("/commands/", 1)
                        server_ref._handle_external_command_detail(
                            self, task_id, command_id
                        )
                    else:
                        server_ref._handle_external_detail(self, rest)

                # 根路径：发现入口
                elif path in ("/api", "/api/v1", "/api/v1/"):
                    self._send_json(
                        200,
                        {
                            "version": "v1",
                            "endpoints": [
                                {
                                    "method": "GET",
                                    "path": "/api/v1/services",
                                    "desc": "List running services",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/services/{name}",
                                    "desc": "Get service status + last_result",
                                },
                                {
                                    "method": "POST",
                                    "path": "/api/v1/services",
                                    "desc": "Register + start a new service",
                                },
                                {
                                    "method": "DELETE",
                                    "path": "/api/v1/services/{name}",
                                    "desc": "Stop + remove a service",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/run/{task_id}",
                                    "desc": "Query one-shot task result",
                                },
                                {
                                    "method": "POST",
                                    "path": "/api/v1/run",
                                    "desc": "Execute one-shot task immediately",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/task-types",
                                    "desc": "List available task class names",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/jobs",
                                    "desc": "List durable jobs + JobRunner thread pool",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/workers",
                                    "desc": "Worker process pool + JobRunner thread pool",
                                },
                                {
                                    "method": "GET",
                                    "path": "/api/v1/external/tasks",
                                    "desc": "List external task leases",
                                },
                            ],
                        },
                    )
                elif server_ref._dispatch_extension(self, path):
                    return
                else:
                    self._send_json(404, {"error": "not found", "path": path})

            # ---------------------------------------------------------- POST
            def do_POST(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]

                # 🔒 State-changing endpoint — auth + RBAC + approval + audit
                if not self._guard(path, "POST"):
                    return

                # 业务扩展路由（自行读取 body）；未命中再走内置路由
                if server_ref._dispatch_extension(self, path):
                    return

                # 🆕 配置写入与引擎控制（面板 / 运维脚本共用）
                if path.startswith("/api/v1/config/tasks/"):
                    ok, payload = self._read_json()
                    if not ok:
                        self._send_json(400, payload)
                        return
                    server_ref._handle_config_task_save(
                        self, path[len("/api/v1/config/tasks/") :], payload
                    )
                    return
                if path in ("/api/v1/engine/stop", "/api/v1/engine/restart"):
                    server_ref._handle_engine_control(self, path.rsplit("/", 1)[-1])
                    return
                if path.startswith("/api/v1/services/") and path.endswith("/restart"):
                    name = path[len("/api/v1/services/") : -len("/restart")]
                    server_ref._handle_restart_service(self, name)
                    return

                # 🆕 外部任务租约：注册 / 心跳 / 控制指令（body 均可选，自行读取）
                if path == "/api/v1/external/tasks":
                    ok, payload = self._read_json()
                    if not ok:
                        self._send_json(400, payload)
                        return
                    server_ref._handle_external_register(self, payload)
                    return
                if path.startswith("/api/v1/external/tasks/"):
                    rest = path[len("/api/v1/external/tasks/") :]
                    if rest.endswith("/heartbeat"):
                        ok, payload = self._read_json_optional()
                        if not ok:
                            self._send_json(400, payload)
                            return
                        server_ref._handle_external_heartbeat(
                            self, rest[: -len("/heartbeat")], payload
                        )
                        return
                    if "/commands/" in rest and rest.endswith("/ack"):
                        task_id, command_id = rest[: -len("/ack")].split(
                            "/commands/", 1
                        )
                        ok, payload = self._read_json()
                        if not ok:
                            self._send_json(400, payload)
                            return
                        server_ref._handle_external_command_ack(
                            self, task_id, command_id, payload
                        )
                        return
                    for suffix, command in (
                        ("/pause", "pause"),
                        ("/resume", "resume"),
                        ("/terminate", "stop"),
                        ("/stop", "stop"),
                    ):
                        if rest.endswith(suffix):
                            ok, payload = self._read_json_optional()
                            if not ok:
                                self._send_json(400, payload)
                                return
                            server_ref._handle_external_control(
                                self, rest[: -len(suffix)], command, payload
                            )
                            return

                # 🆕 POST /api/v1/services/{name}/pause|resume|terminate 允许空 body
                #    先处理这些路由（不需要 JSON body）
                if path.startswith("/api/v1/services/"):
                    rest = path[len("/api/v1/services/") :]
                    # 协调模式：pause/resume 仅作用于本机实例；terminate 写全局 stopped
                    if server_ref._coordination:
                        for _act in ("/terminate", "/pause", "/resume"):
                            if rest.endswith(_act):
                                _name = rest[: -len(_act)]
                                if _act == "/terminate":
                                    server_ref._handle_delete_service_coord(self, _name)
                                    return
                                _agent = server_ref._agent
                                if _agent is None:
                                    self._send_json(
                                        501,
                                        {
                                            "error": "agent not available on this instance"
                                        },
                                    )
                                    return
                                _ok = (
                                    _agent.pause_task(_name)
                                    if _act == "/pause"
                                    else _agent.resume_task(_name)
                                )
                                if not _ok:
                                    self._send_json(
                                        404,
                                        {
                                            "error": "task not running on this instance",
                                            "name": _name,
                                            "hint": "it may be assigned to another instance; check GET /api/v1/services/{name}",
                                        },
                                    )
                                else:
                                    self._send_json(
                                        200,
                                        {
                                            "status": "paused"
                                            if _act == "/pause"
                                            else "running",
                                            "name": _name,
                                            "instance_id": server_ref._instance_id,
                                        },
                                    )
                                return
                    if rest.endswith("/pause"):
                        name = rest[: -len("/pause")]
                        svc = server_ref._find_service(name)
                        if svc is None:
                            self._send_json(
                                404, {"error": "service not found", "name": name}
                            )
                        else:
                            svc.pause()
                            self._send_json(
                                200,
                                {
                                    "status": "paused",
                                    "name": name,
                                    "snapshot": svc.snapshot(),
                                },
                            )
                        return
                    elif rest.endswith("/resume"):
                        name = rest[: -len("/resume")]
                        svc = server_ref._find_service(name)
                        if svc is None:
                            self._send_json(
                                404, {"error": "service not found", "name": name}
                            )
                        else:
                            svc.resume()
                            self._send_json(
                                200,
                                {
                                    "status": "running",
                                    "name": name,
                                    "snapshot": svc.snapshot(),
                                },
                            )
                        return
                    elif rest.endswith("/terminate"):
                        name = rest[: -len("/terminate")]
                        svc = server_ref._find_service(name)
                        if svc is None:
                            self._send_json(
                                404, {"error": "service not found", "name": name}
                            )
                            return
                        # 先停止并确认线程真正退出，再摘表：stop 超时后旧线程仍在跑，
                        # 不能返回 terminated 让运维误以为交易/任务已停，也不能隐藏它。
                        svc.stop()
                        if svc.alive:
                            self._send_json(
                                409,
                                {
                                    "error": "service still running after stop timeout",
                                    "name": name,
                                    "alive": True,
                                    "status": "stop_timeout",
                                },
                            )
                            return
                        with server_ref._list_lock:  # AF-01 fix
                            if svc in server_ref._services:
                                server_ref._services.remove(svc)
                        self._send_json(200, {"status": "terminated", "name": name})
                        return

                # POST /api/v1/discover → 立即扫描任务目录（无需 body）
                if path == "/api/v1/discover":
                    if server_ref._registry is None:
                        self._send_json(501, {"error": "hot registry not enabled"})
                    else:
                        diff = server_ref._registry.refresh()
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "diff": diff,
                                "stats": server_ref._registry.stats(),
                            },
                        )
                    return

                # 其余 POST 路由：body 可选（空 body 视为 {}，字段校验在各分支内）
                # 动作类端点（jobs/{id}/retry、services/{name}/pause 等）本来就没有 body，
                # 一律要求非空会把这些合法调用误判成 400。
                ok, payload = self._read_json_optional()
                if not ok:
                    self._send_json(400, payload)
                    return

                # POST /api/v1/services → 动态注册
                if path == "/api/v1/services":
                    try:
                        server_ref._handle_create_service(self, payload)
                    except ValueError as exc:
                        # 统一把 ValueError 转 400，而不是让 stdlib 直接断连
                        err_msg = str(exc)
                        if "already registered" in err_msg.lower():
                            self._send_json(
                                409,
                                {
                                    "error": "task_id conflict",
                                    "detail": err_msg,
                                    "hint": "provide a unique task_id or use POST /api/v1/run",
                                },
                            )
                        else:
                            self._send_json(
                                400,
                                {
                                    "error": "invalid field value",
                                    "detail": err_msg,
                                    "hint": "check replicas/generation/isolation/range values",
                                },
                            )
                    return

                # POST /api/v1/run → 一次性执行
                elif path == "/api/v1/run":
                    try:
                        server_ref._handle_run_once(self, payload)
                    except ValueError as exc:
                        self._send_json(
                            400,
                            {
                                "error": "invalid field value",
                                "detail": str(exc),
                            },
                        )
                    return

                # POST /api/v1/jobs/{id}/retry   → 死信重新入队
                # POST /api/v1/jobs/{id}/priority → 调整待执行任务优先级
                elif path.startswith("/api/v1/jobs/"):
                    if server_ref._job_store is None:
                        self._send_json(404, {"error": "job queue not enabled"})
                        return
                    rest = path[len("/api/v1/jobs/") :]
                    if rest.endswith("/retry"):
                        job_id = rest[: -len("/retry")]
                        if not job_id:
                            self._send_json(400, {"error": "job id required"})
                            return
                        if not server_ref._job_store.requeue(job_id):
                            self._send_json(
                                409,
                                {
                                    "error": "job is not in dead state",
                                    "task_id": job_id,
                                },
                            )
                            return
                        if server_ref._job_runner is not None:
                            server_ref._job_runner.wake()
                        self._send_json(
                            200,
                            {
                                "task_id": job_id,
                                "status": "pending",
                                "requeued": True,
                            },
                        )
                        return
                    if rest.endswith("/priority"):
                        job_id = rest[: -len("/priority")]
                        if not job_id:
                            self._send_json(400, {"error": "job id required"})
                            return
                        try:
                            level, priority = _resolve_task_level(
                                payload, required=True
                            )
                        except ValueError as exc:
                            self._send_json(400, {"error": str(exc)})
                            return
                        if not server_ref._job_store.reprioritize(
                            job_id, priority, level=level
                        ):
                            self._send_json(
                                409,
                                {
                                    "error": "job is not pending",
                                    "task_id": job_id,
                                },
                            )
                            return
                        if server_ref._job_runner is not None:
                            server_ref._job_runner.wake()
                        self._send_json(
                            200,
                            {
                                "task_id": job_id,
                                "status": "pending",
                                "level": level,
                                "priority": priority,
                                "updated": True,
                            },
                        )
                        return
                    self._send_json(404, {"error": "not found", "path": path})
                    return

                else:
                    self._send_json(404, {"error": "not found", "path": path})

            # ---------------------------------------------------------- DELETE
            def do_DELETE(self) -> None:  # noqa: N802
                path = self.path.split("?", 1)[0]

                # 🔒 State-changing endpoint — auth + RBAC + approval + audit
                if not self._guard(path, "DELETE"):
                    return

                if path.startswith("/api/v1/external/tasks/"):
                    task_id = path[len("/api/v1/external/tasks/") :]
                    server_ref._handle_external_delete(self, task_id)
                elif path.startswith("/api/v1/config/tasks/"):
                    name = path[len("/api/v1/config/tasks/") :]
                    server_ref._handle_config_task_delete(self, name)
                elif path.startswith("/api/v1/services/"):
                    name = path[len("/api/v1/services/") :]
                    server_ref._handle_delete_service(self, name)
                elif server_ref._dispatch_extension(self, path):
                    return
                else:
                    self._send_json(404, {"error": "not found"})

        # 创建 HTTP Server（带并发预算与读超时）
        try:
            self._httpd = BoundedThreadingHTTPServer(
                (host, port),
                _Handler,
                max_concurrent_requests=self._max_concurrent_requests,
            )
        except OSError as exc:
            logger.warning("APIServer bind %s:%s failed: %s", host, port, exc)
            self._httpd = None
            return
        self._actual_port = self._httpd.server_address[1]
        self._thread = None

    # ==================================================================
    # 外部接口
    # ==================================================================

    @property
    def address(self) -> str:
        return f"{self._host}:{self._actual_port}"

    def budget_stats(self) -> dict[str, int]:
        """控制面预算、并发线程与过载/限速统计（运维观测/压测证据用）。"""
        snapshot = {
            "accepted_requests": 0,
            "rejected_requests": 0,
            "active_requests": 0,
            "max_active_requests": 0,
        }
        httpd = self._httpd
        if isinstance(httpd, BoundedThreadingHTTPServer):
            snapshot = httpd.budget_snapshot()
        return {
            "max_concurrent_requests": self._max_concurrent_requests,
            "read_timeout_seconds": int(self._read_timeout_seconds * 1000),
            "accepted_requests": snapshot["accepted_requests"],
            "rejected_requests": snapshot["rejected_requests"],
            "active_requests": snapshot["active_requests"],
            "max_active_requests": snapshot["max_active_requests"],
            "auth_throttled_requests": self._auth_limiter.throttled_requests,
        }

    @property
    def _coordination(self) -> bool:
        """多实例模式：store 已注入 → 写操作走期望状态 CAS，读操作聚合全局视图。"""
        return self._store is not None

    def start(self) -> None:
        if self._httpd is None:
            return
        if self._job_runner is not None:
            self._job_runner.start()
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="api-httpd",
            daemon=True,
        )
        self._thread.start()
        logger.info("APIServer on http://%s/api/v1", self.address)

    def stop(self) -> None:
        """M-2：有界等待在跑任务，取消排队任务，未完成统一标记 error，避免挂死退出。"""
        self._stop_event.set()  # 让 SSE 连接在 1s 内退出循环
        # Phase 3 / L-P1-02：先停领取，再按 drain_timeout 排空在跑任务；
        # 超时则把被放弃的 job 显式记录出来（租约保留，重启按 at-least-once 恢复），
        # 调用方据此知道此刻是否已可以安全关闭持久队列。
        if self._job_runner is not None:
            report = self._job_runner.stop()
            self._job_stop_report = report
            if not report.drained:
                logger.error(
                    "APIServer.stop: job queue 未排空（%d 个任务仍在执行：%s）；"
                    "租约保留，重启后按 at-least-once 恢复",
                    len(report.abandoned),
                    ",".join(job_id[:8] for job_id in report.abandoned),
                )
        # 不再 wait=True——阻塞型 run_once 会让进程永远退不出去
        self._executor.shutdown(wait=False, cancel_futures=True)
        with self._inflight_lock:
            pending = list(self._futures)
        if pending:
            futures_wait(pending, timeout=5.0)  # 有界等待，最多 5s
        self._mark_unfinished_as_error("server shutting down")
        # ThreadingHTTPServer.shutdown() 必须在 serve_forever 运行时才返回 —— 未 start 时跳过
        if self._httpd is not None and self._thread is not None:
            try:
                self._httpd.shutdown()
            except Exception:
                pass
            self._httpd.server_close()
            self._httpd = None

    def _submit_task(
        self, task_id: str, target, label: str, *, request_id: str = ""
    ) -> Future:
        """M-2/M-4：提交到执行池；done 回调负责释放槽位并清理 future 集合。"""
        future = self._executor.submit(
            self._run_task, task_id, target, label, request_id
        )
        with self._inflight_lock:
            self._futures.add(future)
        future.add_done_callback(self._on_future_done)
        return future

    def _on_future_done(self, future: Future) -> None:
        with self._inflight_lock:
            self._futures.discard(future)
        try:
            self._run_slots.release()
        except ValueError:
            pass  # 已释放（例如提交失败手工释放过）

    def _mark_unfinished_as_error(self, reason: str) -> None:
        """M-2：停机时把仍未完成的一次性任务标记为 error，避免永久 pending。"""
        import datetime as _dt

        now = _dt.datetime.utcnow().isoformat() + "Z"
        with self._task_lock:
            for entry in self._task_results.values():
                if entry.get("status") in ("pending", "in_progress"):
                    entry["status"] = "error"
                    entry["error"] = {"type": "ServerShutdown", "message": reason}
                    entry["finished_at"] = now

    # ==================================================================
    # AF-02 fix: _task_results 上限清理
    # ==================================================================

    def _cleanup_task_results(self) -> None:
        """一次性任务结果超过 _MAX_TASK_RESULTS 时，清理最老的终态（done/error），
        保留最多 _TASK_RESULTS_KEEP 条终态 + 所有 pending/running。
        必须在持有 self._task_lock 时调用。
        """
        if len(self._task_results) <= self._MAX_TASK_RESULTS:
            return
        # 分离终态和进行中
        terminal = [
            (tid, entry)
            for tid, entry in self._task_results.items()
            if entry.get("status") in ("done", "error")
        ]
        in_progress = [
            (tid, entry)
            for tid, entry in self._task_results.items()
            if entry.get("status") not in ("done", "error")
        ]
        # 按 finished_at 升序（最老的排前）
        terminal.sort(key=lambda x: x[1].get("finished_at") or "")
        # 保留最新的 _TASK_RESULTS_KEEP 条终态，其余丢弃
        terminal = terminal[-self._TASK_RESULTS_KEEP :]
        self._task_results.clear()
        for tid, entry in in_progress:
            self._task_results[tid] = entry
        for tid, entry in terminal:
            self._task_results[tid] = entry

    # ==================================================================
    # 内部：服务查找
    # ==================================================================

    def _find_service(self, name: str) -> ThreadService | None:
        # AF-01 fix: 迭代前快照，避免与 append/remove 并发 RuntimeError
        with self._list_lock:
            snapshot = list(self._services)
        for svc in snapshot:
            if svc.name == name:
                return svc
        return None

    # ==================================================================
    # 内部：任务类发现（动态 import）
    # ==================================================================

    def _list_task_types(self) -> list[dict]:
        """扫描 preload_modules + 子模块，找出所有 ThreadService 子类。

        用 pkgutil.walk_packages 递归扫描子模块，解决 "import package 只加载 __init__.py" 的问题。
        """
        import pkgutil

        result = []
        seen = set()  # 防重复

        for mod_name in self._preload_modules:
            try:
                pkg = importlib.import_module(mod_name)
            except Exception as exc:
                logger.warning("api: cannot import %s: %s", mod_name, exc)
                continue

            # 先扫父包本身的 __init__
            for attr_name in dir(pkg):
                attr = getattr(pkg, attr_name)
                cls_path = f"{mod_name}.{attr_name}"
                if cls_path in seen:
                    continue
                if (
                    isinstance(attr, type)
                    and issubclass(attr, ThreadService)
                    and attr is not ThreadService
                    and getattr(attr, "name", "") != ""
                ):
                    result.append(
                        {
                            "class": cls_path,
                            "name": attr.name,
                            "module": mod_name,
                            "remote_invocable": bool(
                                getattr(attr, "remote_invocable", False)
                            ),
                        }
                    )
                    seen.add(cls_path)

            # 再扫所有子模块
            pkg_path = getattr(pkg, "__path__", None)
            if pkg_path is None:
                continue
            for _, sub_name, is_pkg in pkgutil.walk_packages(
                pkg_path, prefix=mod_name + "."
            ):
                if is_pkg:
                    continue
                try:
                    sub = importlib.import_module(sub_name)
                except Exception as exc:
                    logger.debug("api: skip %s: %s", sub_name, exc)
                    continue
                for attr_name in dir(sub):
                    attr = getattr(sub, attr_name)
                    cls_path = f"{sub_name}.{attr_name}"
                    if cls_path in seen:
                        continue
                    if (
                        isinstance(attr, type)
                        and issubclass(attr, ThreadService)
                        and attr is not ThreadService
                        and getattr(attr, "name", "") != ""
                    ):
                        result.append(
                            {
                                "class": cls_path,
                                "name": attr.name,
                                "module": sub_name,
                                "remote_invocable": bool(
                                    getattr(attr, "remote_invocable", False)
                                ),
                            }
                        )
                        seen.add(cls_path)

        return sorted(result, key=lambda x: x["name"])

    def _load_task_class(self, class_path: str) -> type[ThreadService] | None:
        """从 "pkg.mod.ClassName" 路径加载类。"""
        parts = class_path.rsplit(".", 1)
        if len(parts) != 2:
            return None
        mod_name, cls_name = parts
        try:
            mod = importlib.import_module(mod_name)
        except ImportError:
            return None
        cls = getattr(mod, cls_name, None)
        # 🔒 H-1：仅允许显式声明 remote_invocable=True 的子类被 API 实例化/执行
        if (
            cls is None
            or not isinstance(cls, type)
            or not issubclass(cls, ThreadService)
            or cls is ThreadService
            or not getattr(cls, "remote_invocable", False)
        ):
            return None
        return cls

    # ==================================================================
    # 🆕 多实例协调：写 desired + 聚合全局视图
    # ==================================================================

    @staticmethod
    def _parse_query(handler) -> dict:
        from urllib.parse import parse_qs, urlparse

        return {k: v[0] for k, v in parse_qs(urlparse(handler.path).query).items()}

    def _dispatch_extension(self, handler, path: str) -> bool:
        """把未命中内置路由的请求交给业务扩展；核心不感知具体路径。"""
        if self._extension_routes is None:
            return False
        return bool(self._extension_routes.dispatch(handler.command, path, handler))

    # ================================================================== 面板与配置
    PANEL_FILE = Path(__file__).with_name("panel.html")

    def _handle_panel(self, handler) -> None:
        """单文件面板：HTML/CSS/JS 全部内嵌，不引入前端构建链。"""
        if not self._panel_enabled:
            handler._send_json(404, {"error": "panel disabled"})
            return
        try:
            html = self.PANEL_FILE.read_text(encoding="utf-8")
        except OSError as exc:
            handler._send_json(500, {"error": f"panel.html 读取失败：{exc}"})
            return
        handler._send_text(200, html, "text/html; charset=utf-8")

    def _panel_state(self) -> dict[str, Any]:
        with self._list_lock:
            services = list(self._services)
        items: list[dict[str, Any]] = []
        for service in services:
            try:
                snapshot = service.snapshot()
            except Exception as exc:  # 单个任务快照失败不能拖垮整个面板
                snapshot = {"error": f"{type(exc).__name__}: {exc}"}
            cls = type(service)
            items.append(
                {
                    "name": service.name,
                    "class": f"{cls.__module__}.{cls.__name__}",
                    "execution": getattr(cls, "execution", "auto"),
                    "alive": service.alive,
                    **snapshot,
                }
            )
        worker_snapshot = None
        if self._worker is not None and hasattr(self._worker, "snapshot"):
            try:
                worker_snapshot = self._worker.snapshot()
            except Exception as exc:
                worker_snapshot = {"error": f"{type(exc).__name__}: {exc}"}
        return {
            "engine": {
                **self._engine_info,
                "panel": {
                    "refresh_interval": self._panel_refresh,
                    "allow_engine_control": bool(self._engine_control),
                },
            },
            "services": items,
            "external": self._external.snapshot(),
            "workers": worker_snapshot,
            "config": self._config_store.snapshot() if self._config_store else None,
        }

    def _handle_panel_state(self, handler) -> None:
        if not self._panel_enabled:
            handler._send_json(404, {"error": "panel disabled"})
            return
        handler._send_json(200, self._panel_state())

    def _handle_config(self, handler) -> None:
        if self._config_store is None:
            handler._send_json(404, {"error": "config store not configured"})
            return
        handler._send_json(200, self._config_store.snapshot())

    def _handle_config_task(self, handler, name: str) -> None:
        if self._config_store is None:
            handler._send_json(404, {"error": "config store not configured"})
            return
        raw = self._config_store.load_task_raw(name, redact_sensitive=True)
        if raw is None:
            handler._send_json(404, {"error": "task config not found", "name": name})
            return
        handler._send_json(200, raw)

    def _handle_config_task_save(self, handler, name: str, payload: Any) -> None:
        if self._config_store is None:
            handler._send_json(404, {"error": "config store not configured"})
            return
        if not isinstance(payload, dict):
            handler._send_json(400, {"error": "payload must be a JSON object"})
            return
        try:
            saved = self._config_store.save_task(name, payload)
        except Exception as exc:
            handler._send_json(400, {"error": f"{type(exc).__name__}: {exc}"})
            return
        logger.info("config updated: %s", name)
        handler._send_json(200, saved)

    def _handle_config_task_delete(self, handler, name: str) -> None:
        """从注册表删除任务：写 runtime.excluded_tasks + 删除配置记录。

        与 disable（enabled=false）的区别：任务之后不再出现在
        /api/v1/config 与 status 中，热发现也不会再把它加回来。
        """
        if self._config_store is None:
            handler._send_json(404, {"error": "config store not configured"})
            return
        if any(getattr(svc, "name", "") == name for svc in list(self._services)):
            handler._send_json(409, {"error": "task is running; stop it first"})
            return
        if name not in self._config_store.task_names():
            handler._send_json(404, {"error": f"task {name!r} not found"})
            return
        try:
            result = self._config_store.exclude_task(name)
        except Exception as exc:
            handler._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        logger.warning("task removed from registry: %s", name)
        handler._send_json(
            200,
            {
                **result,
                "hint": "从 config/engine.json 的 runtime.excluded_tasks 移除该名字并重启即可恢复；"
                "任务包内的任务会自动重建，其余需手动恢复其配置记录",
            },
        )

    def _handle_engine_control(self, handler, action: str) -> None:
        if not self._engine_control:
            handler._send_json(
                403,
                {
                    "error": "engine control disabled（panel.allow_engine_control=false）"
                },
            )
            return
        callback = self._engine_control.get(action)
        if callback is None:
            handler._send_json(400, {"error": f"unsupported action: {action}"})
            return
        # 异步执行：先回 202，再走同一套优雅停机/重启路径
        threading.Thread(target=callback, name=f"engine-{action}", daemon=True).start()
        handler._send_json(202, {"status": "accepted", "action": action})

    def _handle_restart_service(self, handler, name: str) -> None:
        """按最新 config/tasks/<name>.json 重建任务（参数调整后生效）。"""
        callback = self._service_control.get("restart")
        if callback is None:
            handler._send_json(403, {"error": "service restart not available"})
            return
        try:
            ok, message = callback(name)
        except Exception as exc:
            handler._send_json(500, {"error": f"{type(exc).__name__}: {exc}"})
            return
        handler._send_json(
            200 if ok else 400, {"name": name, "ok": ok, "message": message}
        )

    def _sync_config(self) -> None:
        """服务增删后立即刷新配置目录（周期同步兜底）。"""
        if self._config_store is None:
            return
        try:
            with self._list_lock:
                services = list(self._services)
            self._config_store.sync(services)
        except Exception as exc:
            logger.error("配置同步失败：%s: %s", type(exc).__name__, exc)

    # ================================================================== 外部任务租约
    # 外部进程（非本引擎托管）通过心跳租约登记自己；引擎只排队控制指令，
    # 由外部进程拉取执行。判活逻辑在 core/external.py，HTTP 层只做参数校验。
    def _handle_external_list(self, handler) -> None:
        handler._send_json(200, self._external.snapshot())

    def _handle_external_detail(self, handler, task_id: str) -> None:
        record = self._external.get(task_id)
        if record is None:
            handler._send_json(
                404, {"error": "external task not found", "task_id": task_id}
            )
            return
        handler._send_json(200, record)

    def _handle_external_commands(self, handler, task_id: str) -> None:
        try:
            deliveries = self._external.pull_commands(task_id)
        except ExternalTaskNotFound:
            handler._send_json(
                404,
                {
                    "error": "external task not found",
                    "task_id": task_id,
                    "hint": "re-register with POST /api/v1/external/tasks",
                },
            )
            return
        for item in deliveries:
            self._audit_external_command(
                handler,
                action="external:command:deliver",
                task_id=task_id,
                detail={
                    "command_id": item["command_id"],
                    "command": item["command"],
                    "deliveries": item["deliveries"],
                    "expires_at": item["expires_at"],
                },
            )
        handler._send_json(
            200,
            {
                "task_id": task_id,
                # 旧客户端仍可读 commands；新客户端必须使用 deliveries + ACK。
                "commands": [item["command"] for item in deliveries],
                "deliveries": deliveries,
            },
        )

    def _handle_external_command_detail(
        self, handler, task_id: str, command_id: str
    ) -> None:
        try:
            record = self._external.get_command(task_id, command_id)
        except (ExternalTaskNotFound, ExternalCommandNotFound):
            handler._send_json(
                404,
                {
                    "error": "external command not found",
                    "task_id": task_id,
                    "command_id": command_id,
                },
            )
            return
        handler._send_json(200, record)

    def _handle_external_command_ack(
        self, handler, task_id: str, command_id: str, payload: dict
    ) -> None:
        if not isinstance(payload, dict):
            handler._send_json(400, {"error": "payload must be a JSON object"})
            return
        error = payload.get("error")
        if error is not None and not isinstance(error, str):
            handler._send_json(400, {"error": "error must be a string"})
            return
        outcome = payload.get("outcome")
        if not isinstance(outcome, str):
            handler._send_json(400, {"error": "outcome must be a string"})
            return
        try:
            record = self._external.ack_command(
                task_id,
                command_id,
                outcome=outcome,
                result=payload.get("result"),
                error=error,
            )
        except (ExternalTaskNotFound, ExternalCommandNotFound):
            handler._send_json(
                404,
                {
                    "error": "external command not found",
                    "task_id": task_id,
                    "command_id": command_id,
                },
            )
            return
        except (ExternalCommandConflict, ExternalCommandExpired) as exc:
            handler._send_json(409, {"error": str(exc)})
            return
        except ExternalTaskError as exc:
            handler._send_json(400, {"error": str(exc)})
            return
        self._audit_external_command(
            handler,
            action="external:command:ack",
            task_id=task_id,
            detail={
                "command_id": command_id,
                "command_outcome": record["outcome"],
                "result": record["result"],
                "error": record["error"],
                "ack_replayed": record["ack_replayed"],
            },
        )
        handler._send_json(200, record)

    def _handle_external_register(self, handler, payload: dict) -> None:
        if not isinstance(payload, dict):
            handler._send_json(400, {"error": "payload must be a JSON object"})
            return
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip():
            handler._send_json(400, {"error": "name is required"})
            return
        task_id = payload.get("task_id")
        if task_id is not None and not isinstance(task_id, str):
            handler._send_json(400, {"error": "task_id must be a string"})
            return
        pid = payload.get("pid")
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
            handler._send_json(400, {"error": "pid must be an integer"})
            return
        meta = payload.get("meta") or {}
        if not isinstance(meta, dict):
            handler._send_json(400, {"error": "meta must be a JSON object"})
            return
        try:
            record = self._external.register(
                name,
                task_id=task_id,
                pid=pid,
                endpoint=str(payload.get("endpoint") or ""),
                meta=meta,
            )
        except ExternalTaskExists as exc:
            handler._send_json(409, {"error": str(exc)})
            return
        except ExternalTaskError as exc:
            handler._send_json(400, {"error": str(exc)})
            return
        logger.info(
            "external task registered: %s (%s)", record["name"], record["task_id"]
        )
        handler._send_json(201, record)

    def _handle_external_heartbeat(self, handler, task_id: str, payload: dict) -> None:
        body = payload if isinstance(payload, dict) else {}
        status = body.get("status")
        if status is not None and not isinstance(status, str):
            handler._send_json(400, {"error": "status must be a string"})
            return
        generation = body.get("generation")
        if generation is not None and (
            isinstance(generation, bool) or not isinstance(generation, int)
        ):
            handler._send_json(400, {"error": "generation must be an integer"})
            return
        messaging = body.get("messaging")
        if messaging is not None:
            try:
                messaging = parse_report(messaging)
            except ValueError as exc:
                handler._send_json(400, {"error": str(exc)})
                return
            if generation is None:
                handler._send_json(
                    400, {"error": "messaging requires generation（目标代际）"}
                )
                return
        try:
            record = self._external.heartbeat(
                task_id,
                status=status,
                runs=body.get("runs"),
                errors=body.get("errors"),
                last_result=body.get("last_result"),
                generation=generation,
                messaging=messaging,
            )
        except ExternalTaskNotFound:
            handler._send_json(
                404,
                {
                    "error": "external task not found",
                    "task_id": task_id,
                    "hint": "re-register with POST /api/v1/external/tasks",
                },
            )
            return
        except ExternalLeaseStale as exc:
            handler._send_json(409, {"error": str(exc)})
            return
        except (ExternalTaskError, TypeError, ValueError) as exc:
            handler._send_json(400, {"error": str(exc)})
            return
        handler._send_json(200, record)

    def _handle_external_control(
        self, handler, task_id: str, command: str, payload: dict
    ) -> None:
        if not isinstance(payload, dict):
            handler._send_json(400, {"error": "payload must be a JSON object"})
            return
        command_id = payload.get("command_id")
        if command_id is not None and not isinstance(command_id, str):
            handler._send_json(400, {"error": "command_id must be a string"})
            return
        try:
            record = self._external.enqueue_command(
                task_id, command, command_id=command_id
            )
        except ExternalTaskNotFound:
            handler._send_json(
                404, {"error": "external task not found", "task_id": task_id}
            )
            return
        except ExternalCommandConflict as exc:
            handler._send_json(409, {"error": str(exc)})
            return
        except ExternalTaskError as exc:
            handler._send_json(400, {"error": str(exc)})
            return
        command_record = record["command"]
        self._audit_external_command(
            handler,
            action="external:command:enqueue",
            task_id=task_id,
            detail={
                "command_id": command_record["command_id"],
                "command": command_record["command"],
                "created_at": command_record["created_at"],
                "expires_at": command_record["expires_at"],
                "replayed": record["replayed"],
            },
        )
        logger.info(
            "external task %s queued command %s (%s)",
            task_id,
            command,
            command_record["command_id"],
        )
        handler._send_json(202, record)

    def _audit_external_command(
        self, handler, *, action: str, task_id: str, detail: dict
    ) -> None:
        gate = self._security
        if gate is None:
            return
        gate.record_event(
            token=handler._request_token(),
            action=action,
            target=f"/api/v1/external/tasks/{task_id}/commands/{detail['command_id']}",
            outcome="allowed",
            detail=detail,
        )

    def _handle_external_delete(self, handler, task_id: str) -> None:
        if not task_id:
            handler._send_json(400, {"error": "task_id required"})
            return
        if not self._external.unregister(task_id):
            handler._send_json(
                404, {"error": "external task not found", "task_id": task_id}
            )
            return
        handler._send_json(200, {"task_id": task_id, "status": "unregistered"})

    def _handle_audit(self, handler) -> None:
        """GET /api/v1/audit — 审计事件 + 哈希链完整性（统一观测入口）。"""
        gate = self._security
        if gate is None:
            handler._send_json(
                501,
                {
                    "error": "security gate not configured",
                    "hint": "start engine with --rbac to enable RBAC/approval/audit",
                },
            )
            return
        query = parse_qs(handler.path.split("?", 1)[1] if "?" in handler.path else "")
        try:
            limit = int(query.get("limit", ["100"])[0])
        except ValueError:
            limit = 100
        action = query.get("action", [None])[0]
        actor = query.get("actor", [None])[0]
        handler._send_json(
            200,
            {
                "events": gate.audit_events(limit=limit, action=action, actor=actor),
                "stats": gate.audit_stats(),
            },
        )

    def _handle_workers(self, handler) -> None:
        """GET /api/v1/workers — Worker 池视图 + JobRunner 线程池视图。"""
        runner_pool = (
            self._job_runner.pool_stats() if self._job_runner is not None else None
        )
        if self._worker is None or not hasattr(self._worker, "worker_view"):
            payload: dict[str, Any] = {
                "enabled": False,
                "count": 0,
                "workers": [],
                "hint": "start engine with --worker-process",
            }
            if runner_pool is not None:
                payload["job_runner_pool"] = runner_pool
            handler._send_json(200, payload)
            return
        payload = {"enabled": True, **self._worker.worker_view()}
        if runner_pool is not None:
            payload["job_runner_pool"] = runner_pool
        handler._send_json(200, payload)

    def _handle_history(self, handler) -> None:
        """GET /api/v1/history?service=<name>&limit=<n> — 查询持久化运行历史。"""
        query = self._parse_query(handler)
        service = query.get("service") or None
        try:
            limit = int(query.get("limit", "20"))
        except (TypeError, ValueError):
            handler._send_json(
                400,
                {
                    "error": "limit must be integer",
                    "limit": query.get("limit"),
                },
            )
            return
        if not 1 <= limit <= 500:
            handler._send_json(
                400,
                {
                    "error": "limit out of range [1, 500]",
                    "limit": limit,
                },
            )
            return

        store = RunHistoryStore.from_env()
        if store is None:
            handler._send_json(
                200,
                {
                    "enabled": False,
                    "service": service,
                    "runs": [],
                    "hint": "start engine with --history-db <path> to enable history",
                },
            )
            return
        try:
            runs = store.recent(service=service, limit=limit)
            stats = store.stats(service=service)
        except Exception as exc:
            logger.exception("history query failed")
            handler._send_json(
                503,
                {
                    "error": "history unavailable",
                    "detail": type(exc).__name__,
                },
            )
            return
        handler._send_json(
            200,
            {
                "enabled": True,
                "service": service,
                "count": len(runs),
                "stats": stats,
                "runs": runs,
            },
        )

    def _resolve_task_spec(self, payload: dict):
        """解析 payload + registry → (task_name, class_path, file_path, class_name, version)。"""
        class_path = payload.get("class") or payload.get("type")
        svc_name = payload.get("name")
        file_path = payload.get("file_path")
        class_name = payload.get("class_name")
        version = payload.get("version")

        if file_path and class_name:
            return (
                (svc_name or class_name),
                class_path,
                file_path,
                class_name,
                (version or ""),
            )

        rec = None
        if self._registry is not None:
            key = svc_name or class_path
            if key:
                rec = self._registry.resolve(key)
        if rec is not None:
            name = svc_name or rec.name
            return (
                name,
                rec.class_path,
                rec.file,
                rec.class_name,
                (version or rec.version),
            )

        if class_path:
            default_name = class_path.rsplit(".", 1)[-1]
            return (svc_name or default_name), class_path, None, None, (version or "")
        return None, None, None, None, None

    def _handle_create_service(self, handler, payload: dict) -> None:
        if self._coordination:
            self._handle_create_service_coord(handler, payload)
            return
        try:
            request = self._parse_create_request(payload)
            if self._worker is not None:
                body = self._create_service_in_worker(request)
            else:
                body = self._create_service_locally(request, payload)
        except _CreateRejected as exc:
            handler._send_json(exc.status, exc.body)
            return
        handler._send_json(201, body)

    def _parse_create_request(self, payload: dict) -> _CreateRequest:
        """校验入参、解析任务类并做重名检查；可预期拒绝抛 ``_CreateRejected``。"""
        class_path = payload.get("class") or payload.get("type")
        svc_name = payload.get("name")
        kwargs = payload.get("kwargs") or {}

        if not class_path:
            raise _CreateRejected(400, {"error": "missing required field: class"})
        if svc_name and not isinstance(svc_name, str):
            raise _CreateRejected(400, {"error": "name must be string"})
        if not isinstance(kwargs, dict):
            raise _CreateRejected(400, {"error": "kwargs must be object"})

        # 解析任务类：优先热发现注册表（可信目录），回退反射白名单
        rec = self._registry.resolve(class_path) if self._registry is not None else None
        cls = rec.cls if rec is not None else self._load_task_class(class_path)
        if cls is None:
            raise _CreateRejected(
                400,
                {
                    "error": "unknown task class",
                    "class": class_path,
                    "hint": "GET /api/v1/task-types for available classes",
                },
            )

        # 用 payload.name 或类默认 name
        resolved_name = svc_name or (
            rec.name if rec is not None else getattr(cls, "name", "")
        )
        if self._find_service(resolved_name) is not None:
            raise _CreateRejected(
                409,
                {
                    "error": "service already exists",
                    "name": resolved_name,
                    "hint": "DELETE /api/v1/services/{name} first, or use different name",
                },
            )

        isolation = payload.get("isolation")
        if isolation is not None and not isinstance(isolation, bool):
            raise _CreateRejected(400, {"error": "isolation must be boolean"})
        if isolation is None:
            isolation = bool(getattr(cls, "process_isolated", False))
        return _CreateRequest(
            class_path=class_path,
            name=resolved_name,
            explicit_name=svc_name,
            kwargs=kwargs,
            cls=cls,
            rec=rec,
            isolation=isolation,
        )

    def _create_service_in_worker(self, request: _CreateRequest) -> dict:
        """Manager+Worker 模式：构造/启动全部转发给 Worker，Manager 只持有代理。"""
        if request.isolation:
            raise _CreateRejected(
                400, {"error": "isolation is not supported with --worker-process"}
            )
        try:
            svc = self._worker.create_service(
                class_path=request.class_path,
                name=request.name,
                kwargs=request.kwargs,
                **(
                    {"file": request.rec.file, "class_name": request.rec.class_name}
                    if request.rec is not None
                    else {}
                ),
            )
        except (TypeError, ValueError) as exc:
            logger.error("api: bad kwargs for %s: %s", request.class_path, exc)
            raise _CreateRejected(400, {"error": str(exc)}) from exc
        except Exception as exc:
            logger.exception("api: worker create %s failed", request.class_path)
            raise _CreateRejected(
                502,
                {
                    "error": "worker create failed",
                    "detail": f"{type(exc).__name__}: {exc}",
                },
            ) from exc
        with self._list_lock:
            self._services.append(svc)
        return {
            "status": "started",
            "name": request.name,
            "class": request.class_path,
            "source": "worker",
            "version": (
                getattr(request.rec, "version", "") if request.rec is not None else ""
            ),
            "isolation": False,
            "services_count": len(self._services),
        }

    def _create_service_locally(self, request: _CreateRequest, payload: dict) -> dict:
        """单机/进程隔离模式：本地构造并启动服务实例。"""
        # replicas / generation：即使单机模式下这些字段语义上归 coordination，
        # 非法值也不应被静默忽略——统一 try/except int() 做入参防御（P1-8 扩展覆盖）
        raw_replicas = payload.get("replicas")
        try:
            # 只把 None 当默认值：0 是非法入参，不能被 `or 1` 悄悄改成 1
            replicas = 1 if raw_replicas is None else int(raw_replicas)
        except (TypeError, ValueError) as exc:
            raise _CreateRejected(
                400, {"error": "replicas must be integer", "detail": str(exc)}
            ) from exc
        if replicas < 1 or replicas > 1000:
            raise _CreateRejected(
                400,
                {"error": "replicas out of range [1, 1000]", "replicas": replicas},
            )

        try:
            expected_gen = int(payload.get("generation", 0) or 0)
        except (TypeError, ValueError) as exc:
            raise _CreateRejected(
                400, {"error": "generation must be integer", "detail": str(exc)}
            ) from exc
        if expected_gen < 0:
            raise _CreateRejected(
                400, {"error": "generation must be >= 0", "generation": expected_gen}
            )

        svc: Any
        try:
            if request.isolation:
                if request.rec is not None:
                    svc = ProcessService.from_record(
                        request.rec, name=request.name, kwargs=request.kwargs
                    )
                else:
                    svc = ProcessService(
                        name=request.name,
                        class_path=request.class_path,
                        kwargs=request.kwargs,
                    )
            else:
                svc = (
                    request.cls(**request.kwargs, name=request.name)
                    if request.explicit_name
                    else request.cls(**request.kwargs)
                )
        except TypeError as exc:
            logger.error("api: bad kwargs for %s: %s", request.class_path, exc)
            raise _CreateRejected(
                400, {"error": "bad kwargs", "class": request.class_path}
            ) from exc
        except ValueError as exc:
            raise _CreateRejected(400, {"error": str(exc)}) from exc

        if not svc.start():
            detail = (
                svc.snapshot().get("last_error") if hasattr(svc, "snapshot") else None
            )
            raise _CreateRejected(
                502,
                {
                    "error": "service failed to start",
                    "name": request.name,
                    "detail": detail,
                },
            )
        with self._list_lock:  # AF-01 fix
            self._services.append(svc)
        self._sync_config()  # 动态注册立即写入 config/tasks
        return {
            "status": "started",
            "name": svc.name,
            "class": request.class_path,
            "source": "hot_registry" if request.rec is not None else "reflection",
            "version": request.rec.version if request.rec is not None else None,
            "isolation": bool(request.isolation),
            "services_count": len(self._services),
        }

    # ==================================================================
    # Handler: DELETE /api/v1/services/{name}
    # ==================================================================

    def _handle_delete_service(self, handler, name: str) -> None:
        if self._coordination:
            self._handle_delete_service_coord(handler, name)
            return
        svc = self._find_service(name)
        if svc is None:
            handler._send_json(404, {"error": "service not found", "name": name})
            return
        # 先 stop 并确认线程退出，再摘表：stop 超时（abandoned）时保留在注册表中，
        # 让 /ready 与面板继续暴露未退出实例，并返回 409 而不是假成功。
        svc.stop()
        if svc.alive:
            handler._send_json(
                409,
                {
                    "error": "service still running after stop timeout",
                    "name": name,
                    "alive": True,
                    "status": "stop_timeout",
                },
            )
            return
        with self._list_lock:  # AF-01 fix
            if svc in self._services:
                self._services.remove(svc)
        self._sync_config()
        handler._send_json(
            200,
            {
                "status": "stopped_and_removed",
                "name": name,
                "services_count": len(self._services),
            },
        )

    # ---- 协调模式实现 -------------------------------------------------
    def _handle_create_service_coord(self, handler, payload: dict) -> None:
        task_name, class_path, file_path, class_name, version = self._resolve_task_spec(
            payload
        )
        if not task_name or not (class_path or (file_path and class_name)):
            handler._send_json(
                400,
                {
                    "error": "need 'class' or resolvable 'name'",
                    "hint": "GET /api/v1/task-types for available classes",
                },
            )
            return
        kwargs = payload.get("kwargs") or {}
        if not isinstance(kwargs, dict) or any(not isinstance(k, str) for k in kwargs):
            handler._send_json(
                400, {"error": "kwargs must be an object with string keys"}
            )
            return

        # ✅ 范围校验前置：非法 int 不再让 stdlib 直接断连
        try:
            replicas = int(payload.get("replicas", 1) or 1)
        except (TypeError, ValueError) as exc:
            handler._send_json(
                400,
                {
                    "error": "replicas must be a non-negative integer",
                    "detail": str(exc),
                    "hint": "examples: 1, 2, 4",
                },
            )
            return
        if replicas < 1 or replicas > 1000:
            handler._send_json(
                400,
                {
                    "error": "replicas out of range",
                    "replicas": replicas,
                    "hint": "replicas must be in [1, 1000]",
                },
            )
            return

        isolation = payload.get("isolation")
        if isolation is None:
            isolation = True
        elif not isinstance(isolation, bool):
            handler._send_json(400, {"error": "isolation must be boolean"})
            return

        try:
            expected = int(payload.get("generation", 0) or 0)
        except (TypeError, ValueError) as exc:
            handler._send_json(
                400,
                {
                    "error": "generation must be a non-negative integer",
                    "detail": str(exc),
                    "hint": "use current generation from GET /api/v1/services/{name}",
                },
            )
            return
        if expected < 0:
            handler._send_json(
                400,
                {
                    "error": "generation must be >= 0",
                    "generation": expected,
                },
            )
            return

        desired = DesiredState(
            task=task_name,
            class_path=class_path,
            file_path=file_path,
            class_name=class_name,
            version=version,
            kwargs=kwargs,
            replicas=replicas,
            isolation=isolation,
            status=TASK_STATUS_ACTIVE,
        )
        try:
            ok, new_gen, current = self._store.put_cas(desired, expected)
        except Exception as exc:
            logger.exception("coord: put desired %s failed", task_name)
            handler._send_json(
                503, {"error": "store unavailable", "detail": type(exc).__name__}
            )
            return
        if not ok:
            handler._send_json(
                409,
                {
                    "error": "generation conflict",
                    "task": task_name,
                    "current_generation": new_gen,
                    "current": self._desired_public(current) if current else None,
                    "hint": "GET current generation, then retry with ?generation=<current>",
                },
            )
            return
        handler._send_json(
            202,
            {
                "status": "accepted",
                "task": task_name,
                "generation": new_gen,
                "desired": self._desired_public(current or desired),
                "source": "coordination",
                "hint": "GET /api/v1/services/{name} to observe convergence",
            },
        )

    def _handle_delete_service_coord(self, handler, name: str) -> None:
        from urllib.parse import parse_qs, urlparse

        q = {k: v[0] for k, v in parse_qs(urlparse(handler.path).query).items()}
        try:
            current = self._store.get(name)
        except Exception as exc:
            logger.exception("coord: get desired %s failed", name)
            handler._send_json(
                503, {"error": "store unavailable", "detail": type(exc).__name__}
            )
            return
        if current is None:
            handler._send_json(404, {"error": "desired not found", "name": name})
            return
        expected = int(q.get("generation", current.generation))
        updated = DesiredState.from_dict(current.to_dict())
        updated.status = TASK_STATUS_STOPPED
        try:
            ok, new_gen, cur = self._store.put_cas(updated, expected)
        except Exception as exc:
            logger.exception("coord: stop desired %s failed", name)
            handler._send_json(
                503, {"error": "store unavailable", "detail": type(exc).__name__}
            )
            return
        if not ok:
            handler._send_json(
                409,
                {
                    "error": "generation conflict",
                    "current_generation": new_gen,
                    "current": self._desired_public(cur) if cur else None,
                },
            )
            return
        handler._send_json(
            202,
            {
                "status": "stopped",
                "task": name,
                "generation": new_gen,
                "source": "coordination",
            },
        )

    @staticmethod
    def _desired_public(d: DesiredState | None) -> dict | None:
        if d is None:
            return None
        out = d.to_dict()
        out["kwargs"] = d.kwargs  # 还原为对象，而非 JSON 字符串
        return out

    def _coord_view_for(self, desired: DesiredState) -> dict:
        observed = []
        assignment: list[str] = []
        try:
            observed = [o.to_dict() for o in self._store.list_observed(desired.task)]
            assignment = sorted(self._store.get_assignment(desired.task))
        except Exception:
            logger.debug("coord: read observed/assignment %s failed", desired.task)
        local = None
        if self._agent is not None:
            try:
                local = self._agent.local_services().get(desired.task)
            except Exception:
                local = None
        ready = sum(
            1
            for o in observed
            if o.get("version") == desired.version and o.get("status") == "running"
        )
        return {
            "task": desired.task,
            "desired": self._desired_public(desired),
            "assignment": assignment,
            "observed": observed,
            "local": local,
            "ready_count": ready,
            "converged": ready >= max(1, desired.replicas)
            and desired.status == TASK_STATUS_ACTIVE,
        }

    def _coord_list_view(self) -> dict:
        items = [self._coord_view_for(d) for d in self._store.list()]
        return {
            "services": items,
            "count": len(items),
            "instance_id": self._instance_id,
            "mode": "coordination",
        }

    def _coord_detail_view(self, name: str) -> dict | None:
        d = self._store.get(name)
        if d is None:
            return None
        return self._coord_view_for(d)

    # ==================================================================
    # Handler: POST /api/v1/run
    # ==================================================================

    def _handle_run_once(self, handler, payload: dict) -> None:
        """一次性执行一个服务的 run_once()，不进入长期运行列表。

        请求体::

            {"service": "network"}                      ← 用已注册服务（不支持 kwargs）
            {"class": "task_engine.tasks.network_task.NetworkTask", "kwargs": {...}}  ← 临时构造
            {"class": "...", "level": "high"}            ← 等级：low / normal / high / emg
            {"class": "...", "priority": 100}           ← 兼容自定义整数优先级

        返回::

            {"task_id": "uuid", "status": "pending", "level": "high", "priority": 500}

        客户端应该 GET /api/v1/run/{task_id} 查结果。
        """
        service_name = payload.get("service")
        class_path = payload.get("class")
        kwargs = payload.get("kwargs") or {}
        try:
            level, priority = _resolve_task_level(payload)
        except ValueError as exc:
            handler._send_json(400, {"error": str(exc)})
            return

        # 🔒 H-1：kwargs 必须是对象，避免非 dict 结构被 ** 展开
        if not isinstance(kwargs, dict):
            handler._send_json(400, {"error": "kwargs must be object"})
            return

        if not service_name and not class_path:
            handler._send_json(400, {"error": "need 'service' or 'class'"})
            return

        # service 语义是"执行已注册实例的 run_once()"，不重建实例；
        # 需要覆盖参数时走 class 路径，避免 kwargs 被静默忽略。
        if service_name and kwargs:
            handler._send_json(
                400,
                {
                    "error": "kwargs not supported with 'service'",
                    "hint": "use 'class' for a one-off instance with custom params",
                },
            )
            return

        # 🆕 Phase 3：优先写入持久队列，Manager/Worker 崩溃后可恢复
        if self._job_store is not None:
            if service_name:
                if self._find_service(str(service_name)) is None:
                    handler._send_json(
                        404,
                        {
                            "error": "service not found",
                            "name": service_name,
                        },
                    )
                    return
                label = f"service:{service_name}"
            else:
                cls = self._load_task_class(str(class_path))
                if cls is None:
                    handler._send_json(
                        400,
                        {
                            "error": "unknown task class",
                            "class": class_path,
                        },
                    )
                    return
                schema = cls.params_schema
                if kwargs and schema is not None:
                    try:
                        build_params(schema, kwargs)
                    except (TypeError, ValueError) as exc:
                        handler._send_json(
                            400,
                            {
                                "error": "bad kwargs",
                                "detail": str(exc),
                            },
                        )
                        return
                label = f"class:{str(class_path).split('.')[-1]}"
            if self._job_store.pending_count() >= self._max_pending_runs:
                handler._send_json(
                    429,
                    {
                        "error": "too many pending tasks",
                        "limit": self._max_pending_runs,
                        "retry_after": 1,
                    },
                )
                return
            try:
                job_id = self._job_store.enqueue(
                    class_path=str(class_path) if class_path else None,
                    service_name=str(service_name) if service_name else None,
                    kwargs=kwargs,
                    label=label,
                    request_id=getattr(handler, "request_id", "")
                    or current_request_id(),
                    max_attempts=self._job_max_attempts,
                    priority=priority,
                    level=level,
                )
            except QueueFull as exc:
                # 容量背压是明确的可重试错误，不能混进 503 "队列不可用"
                handler._send_json(
                    429,
                    {
                        "error": "job queue is full",
                        "pending": exc.pending,
                        "limit": exc.limit,
                        "retry_after": 1,
                    },
                )
                return
            except Exception:
                logger.exception("api: enqueue durable job failed")
                handler._send_json(503, {"error": "job queue unavailable"})
                return
            if self._job_runner is not None:
                self._job_runner.wake()
            handler._send_json(
                202,
                {
                    "task_id": job_id,
                    "status": "pending",
                    "label": label,
                    "level": level,
                    "priority": priority,
                    "durable": True,
                    "request_id": handler.request_id or current_request_id(),
                    "hint": f"GET /api/v1/run/{job_id} for result",
                },
            )
            return

        task_id = str(uuid.uuid4())

        # 构造目标函数
        if self._worker is not None:
            if service_name:
                if self._find_service(service_name) is None:
                    handler._send_json(
                        404,
                        {
                            "error": "service not found",
                            "name": service_name,
                        },
                    )
                    return
                target = lambda: self._worker.run_service_once(service_name)  # noqa: E731
                label = f"service:{service_name}"
            else:
                class_path_str = class_path or ""
                cls = self._load_task_class(class_path_str)
                if cls is None:
                    handler._send_json(
                        400,
                        {
                            "error": "unknown task class",
                            "class": class_path,
                        },
                    )
                    return
                target = lambda: self._worker.run_class_once(class_path_str, kwargs)  # noqa: E731
                label = f"class:{class_path_str.split('.')[-1]}"
        elif service_name:
            svc = self._find_service(service_name)
            if svc is None:
                handler._send_json(
                    404, {"error": "service not found", "name": service_name}
                )
                return
            target = svc.execute_once
            label = f"service:{service_name}"
        else:
            class_path_str = class_path or ""
            cls = self._load_task_class(class_path_str)
            if cls is None:
                handler._send_json(
                    400, {"error": "unknown task class", "class": class_path}
                )
                return
            try:
                temp = cls(**kwargs)
            except (TypeError, ValueError) as exc:
                logger.error("api: bad kwargs for %s: %s", class_path, exc)
                handler._send_json(400, {"error": "bad kwargs", "detail": str(exc)})
                return
            target = temp.execute_once
            label = f"class:{class_path_str.split('.')[-1]}"

        # M-4：有界队列——待处理任务达到上限直接拒绝，避免 Future 无限堆积
        if not self._run_slots.acquire(blocking=False):
            handler._send_json(
                429,
                {
                    "error": "too many pending tasks",
                    "limit": self._max_pending_runs,
                    "retry_after": 1,
                },
            )
            return

        # 初始化 task entry
        with self._task_lock:
            self._cleanup_task_results()  # AF-02 fix: 写入前检查上限
            now_iso = utc_ms_now()
            self._task_results[task_id] = {
                "task_id": task_id,
                "seq": next(self._task_seq),
                "label": label,
                "status": "pending",
                "result": None,
                "error": None,
                "created_at": now_iso,
                "started_at": None,
                "heartbeat_at": now_iso,
                "finished_at": None,
            }

        # 异步执行（M-2：由 _submit_task 统一登记 future + 释放槽位）
        try:
            request_id = getattr(handler, "request_id", "") or current_request_id()
            self._submit_task(task_id, target, label, request_id=request_id)
        except Exception:
            try:
                self._run_slots.release()
            except ValueError:
                pass
            with self._task_lock:
                self._task_results.pop(task_id, None)
            logger.exception("api: submit task failed")
            handler._send_json(503, {"error": "executor unavailable"})
            return

        handler._send_json(
            202,
            {
                "task_id": task_id,
                "status": "pending",
                "label": label,
                "request_id": handler.request_id or current_request_id(),
                "hint": f"GET /api/v1/run/{task_id} for result",
            },
        )

    def _execute_job(self, job: dict) -> Any:
        """JobRunner 的实际执行器：按 service 或 class 执行一次 run_once。"""
        service_name = job.get("service_name")
        class_path = job.get("class_path")
        kwargs = job.get("kwargs") or {}
        if service_name:
            if self._worker is not None:
                return self._worker.run_service_once(str(service_name))
            svc = self._find_service(str(service_name))
            if svc is None:
                raise LookupError(f"service not found: {service_name}")
            return svc.execute_once()
        if not class_path:
            raise ValueError("job has neither service_name nor class_path")
        if self._worker is not None:
            return self._worker.run_class_once(str(class_path), kwargs)
        cls = self._load_task_class(str(class_path))
        if cls is None:
            raise LookupError(f"task class not found: {class_path}")
        return cls(**kwargs).execute_once()

    def _run_task(self, task_id: str, target, label: str, request_id: str = "") -> None:
        """线程里实际跑任务，绑定 request_id/trace_id 后写回 _task_results。"""
        with request_log_context(
            request_id=request_id or task_id,
            trace_id=task_id,
        ):
            self._run_task_inner(task_id, target, label)

    def _run_task_inner(self, task_id: str, target, label: str) -> None:
        started = utc_ms_now()
        with self._task_lock:
            entry = self._task_results.get(task_id)
            if entry is not None:
                entry["started_at"] = started
                entry["heartbeat_at"] = started
        result = None
        error = None
        try:
            result = target()
        except Exception as exc:
            logger.exception("api: %s run failed", label)
            error = {
                "type": exc.__class__.__name__,
                "message": "task execution failed",  # 不暴露 str(exc) — 防信息泄露 SE-HIGH-001
            }
        finished = utc_ms_now()
        with self._task_lock:
            self._cleanup_task_results()  # AF-02 fix: 写入前检查上限
            self._task_results[task_id].update(
                {
                    "status": "done" if error is None else "error",
                    "result": result,
                    "error": error,
                    "started_at": started,
                    "heartbeat_at": finished,
                    "finished_at": finished,
                }
            )
