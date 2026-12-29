"""业务扩展机制：核心只定义契约与路由注册，不感知具体业务。

接入一个新业务只需：
1. 在业务包内实现 ``Extension`` 子类；
2. 启动时通过 ``--extension <module>[:<Class>]`` 加载；
3. 在 ``register_cli`` / ``register_routes`` / ``start`` 中注册自己的参数、路由和运行时。
"""

from __future__ import annotations

import argparse
import importlib
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from task_engine.core.events import EventBus

log = logging.getLogger(__name__)

RouteHandler = Callable[[Any, str], None]


class RouteRegistry:
    """扩展路由表；按 method + path 精确或前缀匹配。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._routes: list[tuple[str, str, RouteHandler]] = []

    def add(self, method: str, path: str, handler: RouteHandler) -> None:
        method = method.upper()
        if method not in {"GET", "POST", "DELETE", "PUT"}:
            raise ValueError(f"unsupported method: {method}")
        if not path.startswith("/"):
            raise ValueError(f"route path must start with '/': {path}")
        with self._lock:
            if any(m == method and p == path for m, p, _ in self._routes):
                raise ValueError(f"duplicate route: {method} {path}")
            self._routes.append((method, path, handler))

    def dispatch(self, method: str, path: str, handler: Any) -> bool:
        method = method.upper()
        with self._lock:
            routes = sorted(self._routes, key=lambda item: len(item[1]), reverse=True)
        for route_method, route_path, route_handler in routes:
            if route_method != method:
                continue
            if path == route_path or path.startswith(route_path.rstrip("/") + "/"):
                route_handler(handler, path)
                return True
        return False


@dataclass
class ExtensionContext:
    """扩展启动上下文：CLI 参数、事件总线与扩展路由注册表。"""

    args: argparse.Namespace
    event_bus: EventBus
    routes: RouteRegistry
    state_dir: str
    stop_event: threading.Event


class Extension:
    """业务扩展基类；默认实现全部为空，按需覆盖。"""

    name = "extension"
    required = False  # True：启动失败时引擎必须拒绝启动，禁止静默降级

    def register_cli(self, parser: argparse.ArgumentParser) -> None:
        """注册本业务自己的命令行参数。"""

    def register_routes(self, ctx: ExtensionContext) -> None:
        """注册本业务的 HTTP 路由；在 APIServer 启动前调用。"""

    def start(self, ctx: ExtensionContext) -> None:
        """启动业务运行时；路由处理函数应在此之后可安全访问运行时状态。"""

    def stop(self) -> None:
        """停止业务运行时；应在服务停止前调用。"""

    def status(self) -> dict[str, Any]:
        return {"name": self.name}

    def metrics(self) -> str:
        """可选的 Prometheus exposition 片段；由健康服务 /metrics 汇总。"""
        return ""


def load_extensions(specs: list[str]) -> list[Extension]:
    """按 ``module[:Class]`` 加载扩展；缺省读取模块级 ``EXPORT``。"""
    loaded: list[Extension] = []
    for spec in specs:
        module_name, _, class_name = spec.partition(":")
        module = importlib.import_module(module_name)
        target = getattr(module, class_name or "EXPORT", None)
        if target is None:
            raise ImportError(
                f"extension '{spec}': module has no attribute '{class_name or 'EXPORT'}'"
            )
        extension = target() if isinstance(target, type) else target
        if not isinstance(extension, Extension):
            raise TypeError(f"extension '{spec}' must inherit core Extension")
        loaded.append(extension)
    return loaded
