"""轻量健康检查 HTTP 端点（纯 stdlib，无外部依赖）。

暴露 4 个端点：
- GET /health   → 依赖连通性
- GET /status   → 各服务 alive / runs / errors
- GET /ready    → 所有服务 alive + NNG + Redis 连通
- GET /metrics  → Prometheus exposition 格式指标（零依赖手写）
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler
from typing import Any

from task_engine.common.logging_utils import (
    LogContext,
    bind_log_context,
    normalize_request_id,
)
from task_engine.core.base import ThreadService
from task_engine.core.external import ExternalTaskRegistry
from task_engine.core.security.secrets import (
    SecretError,
    parse_token_ring,
    record_old_token_rejection,
    record_rotation_attempt,
    record_rotation_failure,
    record_rotation_success,
    token_matches,
)
from task_engine.network.http.bounded_server import BoundedThreadingHTTPServer

logger = logging.getLogger(__name__)


def _is_loopback_host(host: str) -> bool:
    """判断监听地址是否为回环地址（空串/wildcard 都视为非回环）。"""
    h = (host or "").strip().lower()
    return h in ("localhost", "::1", "127.0.0.1") or h.startswith("127.")


def _validate_health_limits(
    max_concurrent_requests: int,
    max_connections_per_second: float | None,
    read_timeout_seconds: float,
    total_request_timeout_seconds: float | None,
) -> None:
    if (
        isinstance(max_concurrent_requests, bool)
        or not isinstance(max_concurrent_requests, int)
        or max_concurrent_requests < 1
    ):
        raise ValueError(
            f"max_concurrent_requests must be a positive int, got {max_concurrent_requests!r}"
        )
    if max_connections_per_second is not None and (
        isinstance(max_connections_per_second, bool)
        or not isinstance(max_connections_per_second, (int, float))
        or max_connections_per_second <= 0
    ):
        raise ValueError(
            "max_connections_per_second must be > 0 or None, "
            f"got {max_connections_per_second!r}"
        )
    if (
        isinstance(read_timeout_seconds, bool)
        or not isinstance(read_timeout_seconds, (int, float))
        or read_timeout_seconds <= 0
    ):
        raise ValueError(
            f"read_timeout_seconds must be > 0, got {read_timeout_seconds!r}"
        )
    if total_request_timeout_seconds is not None and (
        isinstance(total_request_timeout_seconds, bool)
        or not isinstance(total_request_timeout_seconds, (int, float))
        or total_request_timeout_seconds <= 0
    ):
        raise ValueError(
            "total_request_timeout_seconds must be > 0 or None, "
            f"got {total_request_timeout_seconds!r}"
        )


def _make_health_handler(server_ref: HealthServer) -> type[BaseHTTPRequestHandler]:
    """用闭包绑定 server_ref 到 Handler，避免类属性在多实例间互相覆盖。"""

    class _Handler(BaseHTTPRequestHandler):
        # 慢客户端读取超时，避免健康端点线程长期占用
        timeout = server_ref._read_timeout_seconds
        request_id = ""

        def end_headers(self) -> None:
            mark = getattr(self.server, "mark_response_started", None)
            if callable(mark):
                mark(self.connection)
            super().end_headers()

        def parse_request(self) -> bool:
            previous = getattr(self, "_log_context", None)
            if isinstance(previous, LogContext):
                previous.reset()
            self._log_context = None
            if not super().parse_request():
                self.request_id = ""
                return False
            rid = normalize_request_id(self.headers.get("X-Request-ID"))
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
            logger.debug("health: " + fmt % args)

        def _client_ip(self) -> str:
            return str(self.client_address[0]) if self.client_address else "-"

        def _log_response(self, status: int) -> None:
            logger.info(
                "health request",
                extra={
                    "method": getattr(self, "command", "") or "",
                    "path": str(getattr(self, "path", "")).split("?", 1)[0],
                    "status": status,
                    "remote": self._client_ip(),
                },
            )

        def _send_json(self, status: int, payload: dict) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            if self.request_id:
                self.send_header("X-Request-ID", self.request_id)
            self.send_header("Content-Length", str(len(body)))
            self._log_response(status)
            self.end_headers()
            self.wfile.write(body)

        def _send_text(
            self,
            status: int,
            body: str,
            content_type: str = "text/plain; charset=utf-8",
        ) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            if self.request_id:
                self.send_header("X-Request-ID", self.request_id)
            self.send_header("Content-Length", str(len(raw)))
            self._log_response(status)
            self.end_headers()
            self.wfile.write(raw)

        def _auth_ok(self) -> bool:
            """🔒 敏感端点鉴权：有 token 时恒时校验 ring；无 token 时仅允许回环。"""
            ring = server_ref._auth_tokens
            if ring:
                auth = self.headers.get("Authorization", "")
                bearer = auth[7:] if auth.startswith("Bearer ") else ""
                x_auth = self.headers.get("X-Auth-Token", "")
                ok = token_matches(bearer, ring) or token_matches(x_auth, ring)
                if not ok:
                    record_old_token_rejection()
                return ok
            return server_ref._bind_is_loopback

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(
                    200, {"status": "ok", "dependencies": server_ref.deps()}
                )
            elif path in ("/status", "/metrics") and not self._auth_ok():
                self._send_json(
                    401,
                    {
                        "error": "unauthorized",
                        "hint": "set auth_token when binding non-loopback",
                    },
                )
            elif path == "/status":
                st = server_ref.status()
                payload = {"services": st, "count": len(st)}
                external = server_ref.external_snapshot()
                if external is not None:
                    payload["external"] = external
                self._send_json(200, payload)
            elif path == "/ready":
                ready, checks = server_ref._ready_checks()
                self._send_json(
                    200 if ready else 503,
                    {"ready": ready, "checks": checks},
                )
            elif path == "/metrics":
                self._send_text(
                    200,
                    server_ref._metrics(),
                    "text/plain; version=0.0.4; charset=utf-8",
                )
            elif path == "/":
                self._send_json(
                    200, {"endpoints": ["/health", "/status", "/ready", "/metrics"]}
                )
            else:
                self._send_json(404, {"error": "not found"})

    return _Handler


class HealthServer:
    """轻量健康检查 HTTP 端点（纯 stdlib，无外部依赖）。

    暴露 4 个端点：
    - GET /health   → 依赖连通性
    - GET /status   → 各服务 alive / runs / errors / last_result
    - GET /ready    → 进程 + 所有服务 + NNG + Redis
    - GET /metrics  → Prometheus exposition 格式（零外部依赖）
    """

    def __init__(
        self,
        services: list[ThreadService],
        host: str = "127.0.0.1",
        port: int = 0,
        deps_probe: dict[str, bool] | None = None,
        nng_ctrl: ThreadService | None = None,
        redis_client: Any | None = None,
        auth_token: str = "",
        external_registry: ExternalTaskRegistry | None = None,
        metrics_provider: Callable[[], str] | None = None,
        extra_checks: Callable[[], dict[str, bool]] | None = None,
        max_concurrent_requests: int = 64,
        read_timeout_seconds: float = 5.0,
        max_connections_per_second: float | None = None,
        total_request_timeout_seconds: float | None = None,
    ) -> None:
        _validate_health_limits(
            max_concurrent_requests,
            max_connections_per_second,
            read_timeout_seconds,
            total_request_timeout_seconds,
        )
        self._services = services  # 共享引用（与 APIServer 共用同一份 services list，动态增删同步可见）
        self._external = (
            external_registry  # 🆕 外部任务租约（None = 未启用，/status 不输出该区块）
        )
        self._host = host
        self._port = port
        self._deps = deps_probe or {}
        self._nng_ctrl = nng_ctrl
        self._redis_client = redis_client
        self._extra_checks = extra_checks
        self._max_concurrent_requests = max_concurrent_requests
        self._read_timeout_seconds = float(read_timeout_seconds)
        self._max_connections_per_second = (
            None
            if max_connections_per_second is None
            else float(max_connections_per_second)
        )
        self._total_request_timeout_seconds = (
            None
            if total_request_timeout_seconds is None
            else float(total_request_timeout_seconds)
        )
        # 🔒 只读鉴权 token（支持换行分隔的多 token ring；空串 = 开发态）
        ring_active = isinstance(auth_token, str) and bool(auth_token.strip())
        if ring_active:
            record_rotation_attempt()
        try:
            self._auth_tokens = parse_token_ring(auth_token)
        except SecretError as exc:
            if ring_active:
                record_rotation_failure()
            raise ValueError(str(exc)) from exc
        if ring_active:
            record_rotation_success()
        self._auth_token = auth_token
        # 🆕 额外指标提供者（队列 / Worker / 外部任务），返回已格式化的 exposition 片段
        self._metrics_provider = metrics_provider
        self._bind_is_loopback = _is_loopback_host(host)
        self._actual_port = 0
        self._thread: threading.Thread | None = None
        self._httpd: BoundedThreadingHTTPServer | None = None

        # 🔒 非回环 + 空 token：/health /ready 保持公开，但敏感端点 /status /metrics 关闭
        if not self._auth_tokens and not self._bind_is_loopback:
            logger.warning(
                "HealthServer 监听 %r 非回环且未设置 auth_token：/status 与 /metrics 将返回 401",
                host,
            )

        # 用闭包绑定 self 到 Handler，避免类属性 _server 在多实例时互相覆盖
        handler_cls = _make_health_handler(self)

        try:
            self._httpd = BoundedThreadingHTTPServer(
                (host, port),
                handler_cls,
                max_concurrent_requests=self._max_concurrent_requests,
                max_connections_per_second=self._max_connections_per_second,
                total_request_timeout_seconds=self._total_request_timeout_seconds,
            )
        except OSError as exc:
            logger.warning("HealthServer bind %s:%s failed: %s", host, port, exc)
            self._httpd = None
            return
        self._actual_port = self._httpd.server_address[1]
        self._thread = None

    # ------------------------------------------------------------------ 指标生成

    @staticmethod
    def _escape_label(value: str) -> str:
        """Prometheus label value escape（仅限 \n 和 \\）。"""
        return value.replace("\\", "\\\\").replace("\n", "\\n")

    def _metrics(self) -> str:
        """生成 Prometheus exposition 格式字符串。

        零外部依赖：手写格式，不 import prometheus_client。
        """
        lines: list[str] = []

        # AF-01 fix: 快照避免 APIServer append/remove 并发 RuntimeError
        services = list(self._services)

        # --- task_run_total ---
        lines.append("# HELP task_run_total Total run count per service")
        lines.append("# TYPE task_run_total counter")
        for svc in services:
            snap = svc.snapshot()
            name = self._escape_label(svc.name)
            lines.append(f'task_run_total{{name="{name}"}} {snap["runs"]}')

        # --- task_paused_gauge ---
        lines.append("# HELP task_paused_gauge Paused state (0=running, 1=paused)")
        lines.append("# TYPE task_paused_gauge gauge")
        for svc in services:
            snap = svc.snapshot()
            name = self._escape_label(svc.name)
            lines.append(
                f'task_paused_gauge{{name="{name}"}} {1 if snap["paused"] else 0}'
            )

        # --- task_errors_total ---
        lines.append("# HELP task_errors_total Total error count per service")
        lines.append("# TYPE task_errors_total counter")
        for svc in services:
            snap = svc.snapshot()
            name = self._escape_label(svc.name)
            lines.append(f'task_errors_total{{name="{name}"}} {snap["errors"]}')

        # --- task_service_alive ---
        lines.append("# HELP task_service_alive Service thread alive (1=alive, 0=dead)")
        lines.append("# TYPE task_service_alive gauge")
        for svc in services:
            name = self._escape_label(svc.name)
            lines.append(f'task_service_alive{{name="{name}"}} {1 if svc.alive else 0}')

        # --- nng_control_connected ---
        lines.append(
            "# HELP nng_control_connected NNG control plane alive (1=alive, 0=down)"
        )
        lines.append("# TYPE nng_control_connected gauge")
        nng_val = 0
        if self._nng_ctrl is not None:
            try:
                nng_val = 1 if self._nng_ctrl.alive else 0
            except Exception:
                nng_val = 0
        lines.append(f"nng_control_connected {nng_val}")

        # --- task_ready：/ready 的同一判据，供 Prometheus 直接告警（不必依赖 blackbox）
        ready, _ = self._ready_checks()
        lines.append("# HELP task_ready Engine readiness (1=ready, 0=not ready)")
        lines.append("# TYPE task_ready gauge")
        lines.append(f"task_ready {1 if ready else 0}")

        # --- 扩展指标（队列 / Worker / 外部任务），由 run.py 注入
        if self._metrics_provider is not None:
            try:
                extra = self._metrics_provider()
            except Exception:
                logger.warning("metrics_provider failed", exc_info=True)
            else:
                if extra:
                    lines.append(extra.rstrip("\n"))

        return "\n".join(lines) + "\n"

    # ------------------------------------------------------------------ Ready 检查

    def _ready_checks(self) -> tuple[bool, dict[str, bool]]:
        """综合就绪性检查：进程 + 服务 + NNG + Redis。"""
        checks: dict[str, bool] = {}

        # 进程存活
        checks["process"] = True  # self 存在即进程存活

        # 所有 Service 都必须 alive 才算就绪。
        # 用 any 会让"部分服务静默死亡"（例如交易线程）仍然报 ready=1，告警永不触发；
        # 人工 pause 不影响 alive（base.alive 只看线程是否存活），因此不会误报。
        # AF-01 fix: 快照避免并发 RuntimeError
        services_snap = list(self._services)
        checks["services"] = (
            all(svc.alive for svc in services_snap) if services_snap else False
        )

        # NNG alive（如果注入了 nng_ctrl）
        if self._nng_ctrl is not None:
            try:
                checks["nng"] = bool(self._nng_ctrl.alive)
            except Exception:
                checks["nng"] = False
        else:
            checks["nng"] = True  # 未启用 → 跳过（不影响 ready）

        # Redis ping（如果注入了 redis_client）
        if self._redis_client is not None:
            try:
                checks["redis"] = bool(self._redis_client.ping())
            except Exception:
                checks["redis"] = False
        else:
            checks["redis"] = True  # 未启用 → 跳过

        # 额外依赖检查（扩展健康 / 关键组件运行态）；异常必须显式判未就绪
        if self._extra_checks is not None:
            try:
                extra = self._extra_checks()
                if isinstance(extra, dict):
                    for name, ok in extra.items():
                        checks[str(name)] = bool(ok)
            except Exception as exc:
                logger.error("health: extra readiness checks failed: %s", exc)
                checks["extra_checks"] = False

        all_ok = all(checks.values())
        return all_ok, checks

    # ------------------------------------------------------------------ 通用接口

    @property
    def address(self) -> str:
        return f"{self._host}:{self._actual_port}"

    def budget_stats(self) -> dict[str, Any]:
        """健康端点并发预算与过载统计（观测/压测用）。"""
        snapshot = {
            "accepted_requests": 0,
            "rejected_requests": 0,
            "rate_limited_requests": 0,
            "active_requests": 0,
            "max_active_requests": 0,
        }
        httpd = self._httpd
        if isinstance(httpd, BoundedThreadingHTTPServer):
            snapshot = httpd.budget_snapshot()
        return {
            "max_concurrent_requests": self._max_concurrent_requests,
            "max_connections_per_second": self._max_connections_per_second,
            "total_request_timeout_seconds": self._total_request_timeout_seconds,
            "read_timeout_seconds": int(self._read_timeout_seconds * 1000),
            "accepted_requests": snapshot["accepted_requests"],
            "rejected_requests": snapshot["rejected_requests"],
            "rate_limited_requests": snapshot.get("rate_limited_requests", 0),
            "active_requests": snapshot["active_requests"],
            "max_active_requests": snapshot["max_active_requests"],
            "deadline_expired_requests": snapshot.get("deadline_expired_requests", 0),
        }

    def status(self) -> dict[str, dict]:
        # AF-01 fix: 快照避免 APIServer append/remove 并发 RuntimeError
        services = list(self._services)
        return {
            svc.name: {
                "alive": svc.alive,
                **svc.snapshot(),
            }
            for svc in services
        }

    def deps(self) -> dict[str, bool]:
        return dict(self._deps)

    def external_snapshot(self) -> dict | None:
        """外部任务租约视图；未注入注册表时返回 None（不输出空区块）。"""
        if self._external is None:
            return None
        return self._external.snapshot()

    def start(self) -> None:
        if self._httpd is None:
            return
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="health-httpd",
            daemon=True,
        )
        self._thread.start()
        logger.info("HealthServer on http://%s/health", self.address)

    def stop(self) -> None:
        # shutdown() 只能在 serve_forever 已启动时调用，否则会永久等待
        if self._httpd is None:
            return
        if self._thread is not None and self._thread.is_alive():
            self._httpd.shutdown()
        self._httpd.server_close()
        self._httpd = None
