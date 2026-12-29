"""通用 SSE 输出工具；不包含任何业务语义。"""

from __future__ import annotations

import json
from typing import Any


def start(handler) -> bool:
    """发送 SSE 响应头，之后由调用方循环写帧。"""
    try:
        handler.send_response(200)
        handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
        request_id = getattr(handler, "request_id", "")
        if request_id:
            handler.send_header("X-Request-ID", request_id)
        handler.send_header("Cache-Control", "no-cache")
        handler.send_header("Connection", "close")
        handler.send_header("X-Accel-Buffering", "no")
        handler.end_headers()
        handler.close_connection = True
        handler.wfile.write(b"retry: 3000\n\n")
        handler.wfile.flush()
        return True
    except OSError:
        return False


def send(
    handler, event: str, data: dict[str, Any], event_id: int | None = None
) -> bool:
    lines = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event}")
    lines.append("data: " + json.dumps(data, ensure_ascii=False))
    return _write(handler, ("\n".join(lines) + "\n\n").encode("utf-8"))


def ping(handler) -> bool:
    return _write(handler, b": ping\n\n")


def _write(handler, frame: bytes) -> bool:
    try:
        handler.wfile.write(frame)
        handler.wfile.flush()
        return True
    except OSError:
        return False
