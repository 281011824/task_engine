"""HTTP API Handler（BATCH-41 从 api_server.py 嵌套类抽离为模块级）。

保持原端点/鉴权/审计/错误语义；仅将 server_ref 闭包替换为 self._api 注入。
"""

from __future__ import annotations

import json
import logging
from http.server import BaseHTTPRequestHandler
from typing import Any

from task_engine.common.logging_utils import (
    LogContext,
    bind_log_context,
    normalize_request_id,
)
from task_engine.core.security.secrets import token_matches
from task_engine.network.http.api_routes import build_routes, match_route
from task_engine.network.http.handlers import resolve_task_level as _resolve_task_level

logger = logging.getLogger("task_engine.network.http.api_server")

_MAX_PAYLOAD = 1_048_576


class APIHandler(BaseHTTPRequestHandler):
    """模块级 HTTP Handler：通过 server.api_server 注入 APIServer，无闭包/类级全局状态。"""

    timeout = 30.0
    request_id = ""

    def __init__(self, request: Any, client_address: Any, server: Any) -> None:
        api = getattr(server, "api_server", None)
        if api is None:
            raise RuntimeError("HTTP server missing api_server")
        self._api: Any = api
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        # 按 APIServer 配置覆盖读超时；不写类级状态，避免多实例串扰
        self.connection.settimeout(float(self._api._read_timeout_seconds))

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
        ring = self._api._auth_tokens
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
        retry_after = self._api._auth_limiter.retry_after(client_ip)
        if retry_after > 0:
            self._api._auth_limiter.record_throttled()
            self._send_json(
                429,
                {
                    "error": "too many failed authentication attempts",
                    "retry_after": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )
            return False
        gate = self._api._security
        if gate is None:
            # 写请求一律鉴权，不因扩展路由不在 /api/v1 前缀下而裸奔
            if (
                method != "GET" or path.startswith("/api/v1/")
            ) and not self._is_authenticated():
                self._api._auth_limiter.record_failure(client_ip)
                self._send_auth_required()
                return False
            self._api._auth_limiter.record_success(client_ip)
            return True
        decision = gate.evaluate(
            method=method,
            path=path,
            token=self._request_token(),
            approval_id=self.headers.get("X-Approval-Id", ""),
            target=path,
        )
        if decision.allowed:
            self._api._auth_limiter.record_success(client_ip)
            return True
        if decision.status == 401:
            self._api._auth_limiter.record_failure(client_ip)
            self._send_auth_required()
        else:
            self._api._auth_limiter.record_success(client_ip)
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
            return False, {"error": f"payload too large ({length}>{_MAX_PAYLOAD})"}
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
    # ---------------------------------------------------------- GET / POST / DELETE 路由表分发
    _GET_ROUTES = build_routes(
        (
            (r"^/api/v1/audit$", "_get_audit"),
            (r"^/api/v1/workers$", "_get_workers"),
            (r"^/api/v1/history$", "_get_history"),
            (r"^/api/v1/services$", "_get_services"),
            (r"^/api/v1/services/(.+)$", "_get_services"),
            (r"^/api/v1/run/(.+)$", "_get_run_result"),
            (r"^/api/v1/jobs$", "_get_jobs"),
            (r"^/api/v1/task-types$", "_get_task_types"),
            (r"^/api/v1/tasks$", "_get_tasks"),
            (r"^/api/v1/tasks/(.+)$", "_get_tasks"),
            (r"^/panel/?$", "_get_panel"),
            (r"^/api/v1/panel/state$", "_get_panel_state"),
            (r"^/api/v1/config$", "_get_config"),
            (r"^/api/v1/config/tasks/(.+)$", "_get_config"),
            (r"^/api/v1/external/tasks$", "_get_external"),
            (r"^/api/v1/external/tasks/(.+)$", "_get_external"),
            (r"^/api(?:/v1/?)?$", "_get_root"),
        )
    )
    _POST_PRE_ROUTES = build_routes(
        (
            (r"^/api/v1/config/tasks/(.+)$", "_post_config_task"),
            (r"^/api/v1/engine/(?:stop|restart)$", "_post_engine_control"),
            (r"^/api/v1/services/(.+)/restart$", "_post_service_restart"),
            (r"^/api/v1/external/tasks$", "_post_external_register"),
            (r"^/api/v1/external/tasks/(.+)$", "_post_external_task"),
            (r"^/api/v1/services/(.+)$", "_post_service_control"),
            (r"^/api/v1/discover$", "_post_discover"),
        )
    )
    _POST_BODY_ROUTES = build_routes(
        (
            (r"^/api/v1/services$", "_post_create_service"),
            (r"^/api/v1/run$", "_post_run_once"),
            (r"^/api/v1/jobs/(.+)$", "_post_jobs_action"),
        )
    )
    _DELETE_ROUTES = build_routes(
        (
            (r"^/api/v1/external/tasks/(.+)$", "_delete_external"),
            (r"^/api/v1/config/tasks/(.+)$", "_delete_config_task"),
            (r"^/api/v1/services/(.+)$", "_delete_service"),
        )
    )

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        # 仅保留 /api /api/v1 /api/v1/ 三个无数据的发现入口公开
        if path.startswith("/api/v1/") and path != "/api/v1/":
            if not self._guard(path, "GET"):
                return
        route = match_route(self._GET_ROUTES, path)
        if route is not None:
            getattr(self, route.handler)(path)
            return
        if self._api._dispatch_extension(self, path):
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not self._guard(path, "POST"):
            return
        if self._api._dispatch_extension(self, path):
            return
        route = match_route(self._POST_PRE_ROUTES, path)
        if route is not None:
            getattr(self, route.handler)(path)
            return
        ok, payload = self._read_json_optional()
        if not ok:
            self._send_json(400, payload)
            return
        route = match_route(self._POST_BODY_ROUTES, path)
        if route is not None:
            getattr(self, route.handler)(path, payload)
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_DELETE(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if not self._guard(path, "DELETE"):
            return
        route = match_route(self._DELETE_ROUTES, path)
        if route is not None:
            getattr(self, route.handler)(path)
            return
        if self._api._dispatch_extension(self, path):
            return
        self._send_json(404, {"error": "not found"})

    def _get_audit(self, path: str) -> None:
        if path == "/api/v1/audit":
            self._api._handle_audit(self)
            return

        # /api/v1/workers → Worker 池视图（Phase 2）

    def _get_workers(self, path: str) -> None:
        if path == "/api/v1/workers":
            self._api._handle_workers(self)
            return

        # /api/v1/history?service=xxx&limit=20 → 持久化运行历史

    def _get_history(self, path: str) -> None:
        if path == "/api/v1/history":
            self._api._handle_history(self)
            return

        # /api/v1/services          → 列表
        # /api/v1/services/{name}   → 详情

    def _get_services(self, path: str) -> None:
        if path == "/api/v1/services":
            if self._api._coordination:
                self._send_json(200, self._api._coord_list_view())
                return
            items = []
            # M-3：持锁取快照，避免与 POST/DELETE 并发修改冲突
            with self._api._list_lock:
                services_snapshot = list(self._api._services)
            for svc in services_snapshot:
                snap = svc.snapshot()
                items.append(
                    {
                        "name": svc.name,
                        "alive": svc.alive,
                        "snapshot": snap,
                        "last_result": snap.get("last_result"),  # 从 snapshot 安全取
                    }
                )
            self._send_json(200, {"services": items, "count": len(items)})

        elif path.startswith("/api/v1/services/"):
            name = path[len("/api/v1/services/") :]
            if self._api._coordination:
                view = self._api._coord_detail_view(name)
                if view is None:
                    self._send_json(404, {"error": "desired not found", "name": name})
                else:
                    self._send_json(200, view)
                return
            found = self._api._find_service(name)
            if found is None:
                self._send_json(404, {"error": "service not found", "name": name})
            else:
                snap = found.snapshot()
                self._send_json(
                    200,
                    {
                        "name": found.name,
                        "alive": found.alive,
                        "snapshot": snap,
                        "last_result": snap.get("last_result"),  # 从 snapshot 安全取
                    },
                )

        # /api/v1/run/{task_id}     → 查一次性任务结果

    def _get_run_result(self, path: str) -> None:
        if path.startswith("/api/v1/run/"):
            task_id = path[len("/api/v1/run/") :]
            entry = None
            if self._api._job_store is not None:
                entry = self._api._job_store.get(task_id)
            if entry is None:
                with self._api._task_lock:
                    entry = self._api._task_results.get(task_id)
            if entry is None:
                self._send_json(404, {"error": "task not found", "task_id": task_id})
            else:
                self._send_json(200, entry)

        # 🆕 /api/v1/jobs → 持久队列最近任务（含死信）

    def _get_jobs(self, path: str) -> None:
        if path == "/api/v1/jobs":
            if self._api._job_store is None:
                self._send_json(404, {"error": "job queue not enabled"})
            else:
                try:
                    query = self._api._parse_query(self)
                    limit = int(query.get("limit", "50"))
                    status = query.get("status") or None
                    jobs = self._api._job_store.list(limit, status=status)
                except (ValueError, TypeError) as exc:
                    self._send_json(400, {"error": str(exc)})
                else:
                    jobs_payload: dict[str, Any] = {
                        "jobs": jobs,
                        "count": len(jobs),
                        "pending": self._api._job_store.pending_count(),
                    }
                    if self._api._job_runner is not None:
                        jobs_payload["runner_pool"] = self._api._job_runner.pool_stats()
                        jobs_payload["runner_timeout"] = (
                            self._api._job_runner.timeout_stats()
                        )
                    self._send_json(200, jobs_payload)

        # /api/v1/task-types        → 列出可用的任务类

    def _get_task_types(self, path: str) -> None:
        if path == "/api/v1/task-types":
            if self._api._registry is not None:
                self._send_json(
                    200,
                    {
                        "task_types": self._api._registry.list(include_history=True),
                        "stats": self._api._registry.stats(),
                        "source": "hot_registry",
                    },
                )
            else:
                self._send_json(
                    200,
                    {
                        "task_types": self._api._list_task_types(),
                        "modules": self._api._preload_modules,
                        "source": "reflection",
                    },
                )

        # 🆕 /api/v1/tasks           → TaskManager 运行中 task_id + 外部任务租约

    def _get_tasks(self, path: str) -> None:
        if path == "/api/v1/tasks":
            tasks = (
                self._api._task_manager.list_tasks()
                if self._api._task_manager is not None
                else []
            )
            payload: dict[str, Any] = {"tasks": tasks, "count": len(tasks)}
            if self._api._external is not None:
                external = self._api._external.snapshot()
                payload["external"] = external
                payload["external_count"] = external["count"]
            if self._api._task_manager is None and not payload.get("external_count"):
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
            if self._api._task_manager is None:
                self._send_json(404, {"error": "task_manager not configured"})
            else:
                t = self._api._task_manager.get_task(task_id)
                if t is None:
                    self._send_json(
                        404, {"error": "task not found", "task_id": task_id}
                    )
                else:
                    self._send_json(200, t)

        # 🆕 统一面板与配置目录

    def _get_panel(self, path: str) -> None:
        if path in ("/panel", "/panel/"):
            self._api._handle_panel(self)

    def _get_panel_state(self, path: str) -> None:
        if path == "/api/v1/panel/state":
            self._api._handle_panel_state(self)

    def _get_config(self, path: str) -> None:
        if path == "/api/v1/config":
            self._api._handle_config(self)

        elif path.startswith("/api/v1/config/tasks/"):
            self._api._handle_config_task(self, path[len("/api/v1/config/tasks/") :])

        # 🆕 /api/v1/external/tasks[/{id}[/commands]] → 外部任务租约

    def _get_external(self, path: str) -> None:
        if path == "/api/v1/external/tasks":
            self._api._handle_external_list(self)

        elif path.startswith("/api/v1/external/tasks/"):
            rest = path[len("/api/v1/external/tasks/") :]
            if rest.endswith("/commands"):
                self._api._handle_external_commands(self, rest[: -len("/commands")])
            elif "/commands/" in rest:
                task_id, command_id = rest.split("/commands/", 1)
                self._api._handle_external_command_detail(self, task_id, command_id)
            else:
                self._api._handle_external_detail(self, rest)

        # 根路径：发现入口

    def _get_root(self, path: str) -> None:
        if path in ("/api", "/api/v1", "/api/v1/"):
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

    def _post_config_task(self, path: str) -> None:
        if path.startswith("/api/v1/config/tasks/"):
            ok, payload = self._read_json()
            if not ok:
                self._send_json(400, payload)
                return
            self._api._handle_config_task_save(
                self, path[len("/api/v1/config/tasks/") :], payload
            )
            return

    def _post_engine_control(self, path: str) -> None:
        if path in ("/api/v1/engine/stop", "/api/v1/engine/restart"):
            self._api._handle_engine_control(self, path.rsplit("/", 1)[-1])
            return

    def _post_service_restart(self, path: str) -> None:
        if path.startswith("/api/v1/services/") and path.endswith("/restart"):
            name = path[len("/api/v1/services/") : -len("/restart")]
            self._api._handle_restart_service(self, name)
            return

        # 🆕 外部任务租约：注册 / 心跳 / 控制指令（body 均可选，自行读取）

    def _post_external_register(self, path: str) -> None:
        if path == "/api/v1/external/tasks":
            ok, payload = self._read_json()
            if not ok:
                self._send_json(400, payload)
                return
            self._api._handle_external_register(self, payload)
            return

    def _post_external_task(self, path: str) -> None:
        if path.startswith("/api/v1/external/tasks/"):
            rest = path[len("/api/v1/external/tasks/") :]
            if rest.endswith("/heartbeat"):
                ok, payload = self._read_json_optional()
                if not ok:
                    self._send_json(400, payload)
                    return
                self._api._handle_external_heartbeat(
                    self, rest[: -len("/heartbeat")], payload
                )
                return
            if "/commands/" in rest and rest.endswith("/ack"):
                task_id, command_id = rest[: -len("/ack")].split("/commands/", 1)
                ok, payload = self._read_json()
                if not ok:
                    self._send_json(400, payload)
                    return
                self._api._handle_external_command_ack(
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
                    self._api._handle_external_control(
                        self, rest[: -len(suffix)], command, payload
                    )
                    return

        # 🆕 POST /api/v1/services/{name}/pause|resume|terminate 允许空 body
        #    先处理这些路由（不需要 JSON body）
        self._send_json(404, {"error": "not found", "path": path})

    def _post_service_control(self, path: str) -> None:
        if path.startswith("/api/v1/services/"):
            rest = path[len("/api/v1/services/") :]
            # 协调模式：pause/resume 仅作用于本机实例；terminate 写全局 stopped
            if self._api._coordination:
                for _act in ("/terminate", "/pause", "/resume"):
                    if rest.endswith(_act):
                        _name = rest[: -len(_act)]
                        if _act == "/terminate":
                            self._api._handle_delete_service_coord(self, _name)
                            return
                        _agent = self._api._agent
                        if _agent is None:
                            self._send_json(
                                501,
                                {"error": "agent not available on this instance"},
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
                                    "instance_id": self._api._instance_id,
                                },
                            )
                        return
            if rest.endswith("/pause"):
                name = rest[: -len("/pause")]
                svc = self._api._find_service(name)
                if svc is None:
                    self._send_json(404, {"error": "service not found", "name": name})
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
                svc = self._api._find_service(name)
                if svc is None:
                    self._send_json(404, {"error": "service not found", "name": name})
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
                svc = self._api._find_service(name)
                if svc is None:
                    self._send_json(404, {"error": "service not found", "name": name})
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
                with self._api._list_lock:  # AF-01 fix
                    if svc in self._api._services:
                        self._api._services.remove(svc)
                self._send_json(200, {"status": "terminated", "name": name})
                return

        # POST /api/v1/discover → 立即扫描任务目录（无需 body）
        self._send_json(404, {"error": "not found", "path": path})

    def _post_discover(self, path: str) -> None:
        if path == "/api/v1/discover":
            if self._api._registry is None:
                self._send_json(501, {"error": "hot registry not enabled"})
            else:
                diff = self._api._registry.refresh()
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "diff": diff,
                        "stats": self._api._registry.stats(),
                    },
                )
            return

        # 其余 POST 路由：body 可选（空 body 视为 {}，字段校验在各分支内）
        # 动作类端点（jobs/{id}/retry、services/{name}/pause 等）本来就没有 body，
        # 一律要求非空会把这些合法调用误判成 400。
        ok, payload = self._read_json_optional()

    def _post_create_service(self, path: str, payload: dict) -> None:
        if path == "/api/v1/services":
            try:
                self._api._handle_create_service(self, payload)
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

    def _post_run_once(self, path: str, payload: dict) -> None:
        if path == "/api/v1/run":
            try:
                self._api._handle_run_once(self, payload)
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

    def _post_jobs_action(self, path: str, payload: dict) -> None:
        if path.startswith("/api/v1/jobs/"):
            if self._api._job_store is None:
                self._send_json(404, {"error": "job queue not enabled"})
                return
            rest = path[len("/api/v1/jobs/") :]
            if rest.endswith("/retry"):
                job_id = rest[: -len("/retry")]
                if not job_id:
                    self._send_json(400, {"error": "job id required"})
                    return
                if not self._api._job_store.requeue(job_id):
                    self._send_json(
                        409,
                        {
                            "error": "job is not in dead state",
                            "task_id": job_id,
                        },
                    )
                    return
                if self._api._job_runner is not None:
                    self._api._job_runner.wake()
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
                    level, priority = _resolve_task_level(payload, required=True)
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                if not self._api._job_store.reprioritize(job_id, priority, level=level):
                    self._send_json(
                        409,
                        {
                            "error": "job is not pending",
                            "task_id": job_id,
                        },
                    )
                    return
                if self._api._job_runner is not None:
                    self._api._job_runner.wake()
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

    def _delete_external(self, path: str) -> None:
        task_id = path[len("/api/v1/external/tasks/") :]
        self._api._handle_external_delete(self, task_id)

    def _delete_config_task(self, path: str) -> None:
        name = path[len("/api/v1/config/tasks/") :]
        self._api._handle_config_task_delete(self, name)

    def _delete_service(self, path: str) -> None:
        name = path[len("/api/v1/services/") :]
        self._api._handle_delete_service(self, name)
