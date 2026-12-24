"""Transport 统一入口 — 不管请求来自 HTTP / Redis / NNG，最终都收敛到这里。

消息 Schema（三种 Transport 完全统一）::

    {
      "class": "task_engine.tasks.network_task.NetworkTask",   # 要跑哪个任务类
      "kwargs": {"urls": ["https://example.com"], ...},       # 传给 __init__ 的参数
      "request_id": "uuid-string",                             # 请求唯一标识（结果回传用）
      "reply_to": {"redis_stream": "task_engine:results", ...}  # 可选：结果回传目标
    }

为什么 Transport 层存在？
  - HTTP handler 里不要写 importlib + run_once，保持 handler 薄
  - Redis Consumer 和 NNG Consumer 拿到消息后，调用同一个 dispatch()，不重复造轮子
  - 未来加 ZeroMQ / Kafka / gRPC，只需要写一个新 Consumer 类，dispatch() 不动

依赖：核心层**零外部依赖**（importlib 是 stdlib）。Redis / NNG 的 Consumer 类是可选的。
"""

from __future__ import annotations

import importlib
import logging
from dataclasses import dataclass, field
from typing import Any

from ..core.base import ThreadService

logger = logging.getLogger(__name__)


@dataclass
class RunRequest:
    """引擎内部统一的一次性请求对象（不管从哪来）。"""

    class_path: str  # "pkg.mod.ClassName"
    kwargs: dict = field(default_factory=dict)
    request_id: str | None = None  # 可选，结果回传用
    reply_to: dict | None = None  # 可选，{"redis_stream": "..."} / {"nng_url": "..."}

    @classmethod
    def from_dict(cls, d: dict) -> RunRequest:
        # M-1：消息体必须是 JSON 对象；数组/标量在消费端会被识别为毒消息
        if not isinstance(d, dict):
            raise ValueError("payload must be a JSON object")
        return cls(
            class_path=d.get("class") or d.get("class_path") or d.get("type") or "",
            kwargs=d.get("kwargs") or {},
            request_id=d.get("request_id"),
            reply_to=d.get("reply_to"),
        )


@dataclass
class RunResult:
    """引擎内部统一的执行结果对象。"""

    request_id: str | None
    status: str  # "done" | "error"
    result: Any | None = None
    error: str | None = None
    error_type: str | None = None

    def to_dict(self) -> dict:
        return {
            "request_id": self.request_id,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "error_type": self.error_type,
        }


# ==================================================================
# 核心：加载 + 实例化 + 执行（三种 Transport 共享）
# ==================================================================


def load_task_class(
    class_path: str,
    *,
    require_remote_invocable: bool = False,
) -> type[ThreadService] | None:
    """从 "pkg.mod.ClassName" 路径动态加载 ThreadService 子类。

    ``require_remote_invocable=True`` 时只返回显式声明
    ``remote_invocable = True`` 的子类；默认只做类型校验，
    由 :func:`dispatch` 统一执行安全门禁。
    """
    if not class_path or "." not in class_path:
        return None
    mod_path, cls_name = class_path.rsplit(".", 1)
    try:
        mod = importlib.import_module(mod_path)
    except ImportError as exc:
        logger.debug("transport: cannot import %s: %s", mod_path, exc)
        return None
    cls = getattr(mod, cls_name, None)
    if cls is None:
        return None
    if (
        not isinstance(cls, type)
        or not issubclass(cls, ThreadService)
        or cls is ThreadService
    ):
        return None
    if require_remote_invocable and not getattr(cls, "remote_invocable", False):
        logger.warning(
            "transport: %s 未声明 remote_invocable=True，拒绝加载", class_path
        )
        return None
    return cls


def _is_allowed(
    class_path: str,
    cls: type[ThreadService],
    allowed_classes: set[str] | None,
) -> bool:
    """判断某个类是否允许被远程执行。

    - 显式传入 ``allowed_classes`` 时以该集合为准（内部可信调用可放宽）
    - 否则要求类属性 ``remote_invocable = True``（默认安全边界）
    """
    if allowed_classes is not None:
        return class_path in allowed_classes
    return bool(getattr(cls, "remote_invocable", False))


def dispatch(
    req: RunRequest,
    *,
    allowed_classes: set[str] | None = None,
) -> RunResult:
    """执行一次性请求。这是引擎内部唯一的"执行入口"。

    HTTP handler / Redis Consumer / NNG Consumer 拿到消息后都调这个函数。

    🔒 H-1 安全门禁：
      - 默认只执行显式 ``remote_invocable = True`` 的任务类；
      - 如需执行其他类（内部可信调用），显式传 ``allowed_classes={...}``；
      - ``kwargs`` 必须是字符串键的 dict，避免非 JSON 结构注入。
    """
    cls = load_task_class(req.class_path)
    if cls is None:
        return RunResult(
            request_id=req.request_id,
            status="error",
            error=f"unknown task class: {req.class_path}",
            error_type="ClassNotFound",
        )

    if not _is_allowed(req.class_path, cls, allowed_classes):
        logger.warning("transport: %s 不在远程执行白名单内，拒绝执行", req.class_path)
        return RunResult(
            request_id=req.request_id,
            status="error",
            error=f"class not allowed for remote execution: {req.class_path}",
            error_type="ClassNotAllowed",
        )

    if not isinstance(req.kwargs, dict) or any(
        not isinstance(k, str) for k in req.kwargs
    ):
        return RunResult(
            request_id=req.request_id,
            status="error",
            error="kwargs must be an object with string keys",
            error_type="BadKwargs",
        )

    try:
        instance = cls(**req.kwargs)
    except TypeError as exc:
        return RunResult(
            request_id=req.request_id,
            status="error",
            error=str(exc),
            error_type="BadKwargs",
        )
    except Exception:
        # M-1：构造期任何非 TypeError 异常也必须被拦截，否则会逃出消费循环造成重投
        logger.exception("transport: instantiate %s failed", req.class_path)
        return RunResult(
            request_id=req.request_id,
            status="error",
            error="task instantiation failed",
            error_type="InstantiationError",
        )

    try:
        result = instance.execute_once()
        return RunResult(
            request_id=req.request_id,
            status="done",
            result=result
            if result is not None
            else getattr(instance, "last_result", None),
        )
    except Exception as exc:
        return RunResult(
            request_id=req.request_id,
            status="error",
            error=str(exc),
            error_type=exc.__class__.__name__,
        )
