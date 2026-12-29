"""统一日志上下文与结构化日志格式（O-01）。

- ``request_id`` / ``trace_id`` 通过 ``contextvars`` 在请求/任务线程内传播；
- 文本格式保留可读性并附带 ``request_id``/``trace_id`` 与结构化字段；
- 文件日志默认输出单行 JSON（deterministic、字段脱敏、异常文本脱敏），
  可通过环境变量 ``TASK_ENGINE_LOG_FORMAT=text`` 切回文本格式；
- 日志路径不得因序列化/脱敏失败而抛异常，但脱敏规则仍复用
  ``common.redaction``，未知对象转字符串前不做静默丢弃。
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from task_engine.common.redaction import redact, redact_text

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
_REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "task_engine_request_id", default=""
)
_TRACE_ID: contextvars.ContextVar[str] = contextvars.ContextVar(
    "task_engine_trace_id", default=""
)

_STANDARD_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "message",
        "asctime",
    }
)


def new_request_id() -> str:
    """生成新的请求 ID（32 位十六进制）。"""
    return uuid.uuid4().hex


def normalize_request_id(value: str | None) -> str:
    """规范化外部传入的请求 ID；缺失或非法时生成新 ID，绝不原样拼接控制字符。"""
    if isinstance(value, str):
        candidate = value.strip()
        if candidate and _SAFE_ID_RE.fullmatch(candidate):
            return candidate
    return new_request_id()


def current_request_id() -> str:
    return _REQUEST_ID.get()


def current_trace_id() -> str:
    return _TRACE_ID.get()


@dataclass
class LogContext:
    """一次请求/任务绑定的上下文凭据，必须在 finally/退出时 reset。"""

    request_id: str
    trace_id: str
    _request_token: Any = field(default=None, repr=False)
    _trace_token: Any = field(default=None, repr=False)
    _reset_done: bool = field(default=False, repr=False)

    def reset(self) -> None:
        if self._reset_done:
            return
        self._reset_done = True
        if self._request_token is not None:
            _REQUEST_ID.reset(self._request_token)
        if self._trace_token is not None:
            _TRACE_ID.reset(self._trace_token)


def bind_log_context(
    request_id: str | None = None,
    *,
    trace_id: str | None = None,
    reuse_current_trace: bool = True,
) -> LogContext:
    """绑定 request_id/trace_id；返回可重置的 LogContext。"""
    install_log_context_factory()
    rid = normalize_request_id(request_id)
    if trace_id is not None and str(trace_id).strip():
        tid = normalize_request_id(trace_id)
    elif reuse_current_trace and _TRACE_ID.get():
        tid = _TRACE_ID.get()
    else:
        tid = rid
    request_token = _REQUEST_ID.set(rid)
    trace_token = _TRACE_ID.set(tid)
    return LogContext(
        request_id=rid,
        trace_id=tid,
        _request_token=request_token,
        _trace_token=trace_token,
    )


@contextmanager
def request_log_context(
    request_id: str | None = None,
    *,
    trace_id: str | None = None,
) -> Iterator[LogContext]:
    """上下文管理器形式；退出时恢复上一层上下文。"""
    context = bind_log_context(request_id, trace_id=trace_id)
    try:
        yield context
    finally:
        context.reset()


def _record_extras(record: logging.LogRecord) -> dict[str, Any]:
    extras: dict[str, Any] = {}
    for key, value in record.__dict__.items():
        if (
            key in _STANDARD_ATTRS
            or key.startswith("_")
            or key
            in (
                "request_id",
                "trace_id",
            )
        ):
            continue
        if callable(value):
            continue
        extras[key] = redact(value)
    return extras


def _record_identity(record: logging.LogRecord) -> tuple[str, str]:
    request_id = getattr(record, "request_id", "") or current_request_id()
    trace_id = getattr(record, "trace_id", "") or current_trace_id()
    return str(request_id), str(trace_id)


class StructuredFormatter(logging.Formatter):
    """单行 JSON 日志格式；字段排序、脱敏，异常文本同样脱敏。"""

    def format(self, record: logging.LogRecord) -> str:
        request_id, trace_id = _record_identity(record)
        payload: dict[str, Any] = {
            "asctime": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "thread": record.threadName,
            "request_id": request_id,
            "trace_id": trace_id,
            "message": redact_text(record.getMessage()),
        }
        extras = _record_extras(record)
        for key in sorted(extras):
            if key not in payload:
                payload[key] = extras[key]
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        if record.stack_info:
            payload["stack"] = redact_text(self.formatStack(record.stack_info))
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


class ContextTextFormatter(logging.Formatter):
    """保留文本可读性，同时输出 request_id/trace_id 与结构化扩展字段。"""

    def format(self, record: logging.LogRecord) -> str:
        request_id, trace_id = _record_identity(record)
        lines = super().format(record)
        extras = _record_extras(record)
        context = f" request_id={request_id or '-'} trace_id={trace_id or '-'}"
        rendered = " ".join(
            f"{key}={json.dumps(extras[key], ensure_ascii=False, sort_keys=True, default=str)}"
            for key in sorted(extras)
        )
        return f"{lines}{context}" + (f" {rendered}" if rendered else "")


_FACTORY_INSTALLED = False
_FACTORY_LOCK = threading.Lock()


def install_log_context_factory() -> None:
    """让每条日志在创建时捕获当前上下文，跨线程/延迟格式化时也不丢失。"""
    global _FACTORY_INSTALLED
    if _FACTORY_INSTALLED:
        return
    with _FACTORY_LOCK:
        if _FACTORY_INSTALLED:
            return
        old_factory = logging.getLogRecordFactory()

        def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
            record = old_factory(*args, **kwargs)
            if not getattr(record, "request_id", ""):
                record.request_id = current_request_id()
            if not getattr(record, "trace_id", ""):
                record.trace_id = current_trace_id()
            return record

        logging.setLogRecordFactory(factory)
        _FACTORY_INSTALLED = True


__all__ = [
    "ContextTextFormatter",
    "LogContext",
    "StructuredFormatter",
    "bind_log_context",
    "current_request_id",
    "current_trace_id",
    "install_log_context_factory",
    "new_request_id",
    "normalize_request_id",
    "request_log_context",
]
