"""HTTP API 大处理函数（从 api_server.py 按职责拆出，行为保持不变）。"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import Any

from task_engine.common.logging_utils import current_request_id
from task_engine.core.coordination.models import TASK_STATUS_ACTIVE, DesiredState
from task_engine.core.events import utc_ms_now
from task_engine.core.job_queue import QueueFull
from task_engine.core.params import build_params
from task_engine.core.task_levels import (
    DEFAULT_LEVEL,
    level_for_priority,
    normalize_level,
    priority_for_level,
)

logger = logging.getLogger("task_engine.network.http.api_server")


def resolve_task_level(
    payload: dict[str, Any], *, required: bool = False
) -> tuple[str, int]:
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


def handle_panel(server: Any, handler: Any) -> None:
    """单文件面板：HTML/CSS/JS 全部内嵌，不引入前端构建链。"""
    if not server._panel_enabled:
        handler._send_json(404, {"error": "panel disabled"})
        return
    try:
        html = server.PANEL_FILE.read_text(encoding="utf-8")
    except OSError as exc:
        handler._send_json(500, {"error": f"panel.html 读取失败：{exc}"})
        return
    handler._send_text(200, html, "text/html; charset=utf-8")


def handle_create_service_coord(
    server: Any, handler: Any, payload: dict[str, Any]
) -> None:
    """协调模式注册 service：校验参数并写 DesiredState（重名/异常映射明确 HTTP 码）。"""
    task_name, class_path, file_path, class_name, version = server._resolve_task_spec(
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
        handler._send_json(400, {"error": "kwargs must be an object with string keys"})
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
        ok, new_gen, current = server._store.put_cas(desired, expected)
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
                "current": server._desired_public(current) if current else None,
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
            "desired": server._desired_public(current or desired),
            "source": "coordination",
            "hint": "GET /api/v1/services/{name} to observe convergence",
        },
    )


def handle_run_once(server: Any, handler: Any, payload: dict[str, Any]) -> None:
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
    parsed = _parse_run_request(handler, payload)
    if parsed is None:
        return
    service_name, class_path, kwargs, level, priority = parsed

    if server._job_store is not None:
        _handle_durable_run(
            server,
            handler,
            service_name=service_name,
            class_path=class_path,
            kwargs=kwargs,
            level=level,
            priority=priority,
        )
        return

    resolved = _build_in_memory_target(
        server, handler, service_name, class_path, kwargs
    )
    if resolved is None:
        return
    target, label = resolved

    task_id = str(uuid.uuid4())
    if not server._run_slots.acquire(blocking=False):
        handler._send_json(
            429,
            {
                "error": "too many pending tasks",
                "limit": server._max_pending_runs,
                "retry_after": 1,
            },
        )
        return
    _register_pending_task(server, task_id, label)
    try:
        request_id = getattr(handler, "request_id", "") or current_request_id()
        server._submit_task(task_id, target, label, request_id=request_id)
    except Exception:
        with contextlib.suppress(ValueError):
            server._run_slots.release()
        with server._task_lock:
            server._task_results.pop(task_id, None)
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


def _parse_run_request(
    handler: Any, payload: dict[str, Any]
) -> tuple[str | None, str | None, dict[str, Any], str, int] | None:
    service_name = payload.get("service")
    class_path = payload.get("class")
    kwargs = payload.get("kwargs") or {}
    try:
        level, priority = resolve_task_level(payload)
    except ValueError as exc:
        handler._send_json(400, {"error": str(exc)})
        return None

    # 🔒 H-1：kwargs 必须是对象，避免非 dict 结构被 ** 展开
    if not isinstance(kwargs, dict):
        handler._send_json(400, {"error": "kwargs must be object"})
        return None
    if not service_name and not class_path:
        handler._send_json(400, {"error": "need 'service' or 'class'"})
        return None
    if not service_name:
        if not isinstance(class_path, str) or not class_path.strip():
            handler._send_json(
                400,
                {
                    "error": "invalid class_path",
                    "hint": "'class' must be a non-empty string",
                },
            )
            return None
        class_path = class_path.strip()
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
        return None
    return (
        str(service_name) if service_name else None,
        str(class_path) if class_path else None,
        kwargs,
        level,
        priority,
    )


def _handle_durable_run(
    server: Any,
    handler: Any,
    *,
    service_name: str | None,
    class_path: str | None,
    kwargs: dict[str, Any],
    level: str,
    priority: int,
) -> None:
    label = _resolve_durable_label(server, handler, service_name, class_path, kwargs)
    if label is None:
        return
    if server._job_store.pending_count() >= server._max_pending_runs:
        handler._send_json(
            429,
            {
                "error": "too many pending tasks",
                "limit": server._max_pending_runs,
                "retry_after": 1,
            },
        )
        return
    try:
        job_id = server._job_store.enqueue(
            class_path=class_path,
            service_name=service_name,
            kwargs=kwargs,
            label=label,
            request_id=getattr(handler, "request_id", "") or current_request_id(),
            max_attempts=server._job_max_attempts,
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
    if server._job_runner is not None:
        server._job_runner.wake()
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


def _resolve_durable_label(
    server: Any,
    handler: Any,
    service_name: str | None,
    class_path: str | None,
    kwargs: dict[str, Any],
) -> str | None:
    if service_name:
        if server._find_service(service_name) is None:
            handler._send_json(
                404,
                {"error": "service not found", "name": service_name},
            )
            return None
        return f"service:{service_name}"
    cls = server._load_task_class(str(class_path))
    if cls is None:
        handler._send_json(
            400,
            {"error": "unknown task class", "class": class_path},
        )
        return None
    schema = cls.params_schema
    if kwargs and schema is not None:
        try:
            build_params(schema, kwargs)
        except (TypeError, ValueError) as exc:
            handler._send_json(400, {"error": "bad kwargs", "detail": str(exc)})
            return None
    return f"class:{str(class_path).split('.')[-1]}"


def _build_in_memory_target(
    server: Any,
    handler: Any,
    service_name: str | None,
    class_path: str | None,
    kwargs: dict[str, Any],
) -> tuple[Any, str] | None:
    if server._worker is not None:
        if service_name:
            if server._find_service(service_name) is None:
                handler._send_json(
                    404, {"error": "service not found", "name": service_name}
                )
                return None
            target = lambda: server._worker.run_service_once(service_name)  # noqa: E731
            return target, f"service:{service_name}"
        class_path_str = str(class_path)
        cls = server._load_task_class(class_path_str)
        if cls is None:
            handler._send_json(
                400,
                {"error": "unknown task class", "class": class_path},
            )
            return None
        target = lambda: server._worker.run_class_once(class_path_str, kwargs)  # noqa: E731
        return target, f"class:{class_path_str.split('.')[-1]}"
    if service_name:
        svc = server._find_service(service_name)
        if svc is None:
            handler._send_json(
                404, {"error": "service not found", "name": service_name}
            )
            return None
        return svc.execute_once, f"service:{service_name}"
    class_path_str = class_path or ""
    cls = server._load_task_class(class_path_str)
    if cls is None:
        handler._send_json(400, {"error": "unknown task class", "class": class_path})
        return None
    try:
        temp = cls(**kwargs)
    except (TypeError, ValueError) as exc:
        logger.error("api: bad kwargs for %s: %s", class_path, exc)
        handler._send_json(400, {"error": "bad kwargs", "detail": str(exc)})
        return None
    return temp.execute_once, f"class:{class_path_str.split('.')[-1]}"


def _register_pending_task(server: Any, task_id: str, label: str) -> None:
    with server._task_lock:
        server._cleanup_task_results()  # AF-02 fix: 写入前检查上限
        now_iso = utc_ms_now()
        server._task_results[task_id] = {
            "task_id": task_id,
            "seq": next(server._task_seq),
            "label": label,
            "status": "pending",
            "result": None,
            "error": None,
            "created_at": now_iso,
            "started_at": None,
            "heartbeat_at": now_iso,
            "finished_at": None,
        }
