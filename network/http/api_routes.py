"""轻量路由表：路径正则 → Handler 方法名（BATCH-41 R12-P1-1）。

路由只负责匹配，不包含业务语义；鉴权/审计仍由 APIHandler 原逻辑执行。
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Route:
    """一条路径正则到 Handler 方法名的路由映射。"""

    pattern: re.Pattern[str]
    handler: str


def build_routes(specs: tuple[tuple[str, str], ...]) -> tuple[Route, ...]:
    """把 (正则, handler 名) 序列编译为不可变路由表；非法正则显式抛错。"""
    return tuple(Route(re.compile(pattern), handler) for pattern, handler in specs)


def match_route(routes: tuple[Route, ...], path: str) -> Route | None:
    """按声明顺序返回首个匹配路由；未匹配返回 None（不吞正则异常）。"""
    for route in routes:
        if route.pattern.match(path):
            return route
    return None
