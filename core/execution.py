"""任务执行载体（thread / async / process）的声明与解析。

约定：

* 任务类用类属性 ``execution`` 声明期望载体，默认 ``"auto"``；
* ``auto`` 只在 thread / async 之间决策：``run_once`` 是协程函数 → async，
  否则 thread。引擎不会"猜"成进程；
* ``process`` 必须显式声明。进程隔离有硬约束（构造参数与返回值需可 pickle，
  无法与引擎共享内存对象），代价远高于线程，不该由启发式决定；
* 声明与实现不符（例如声明 async 但 ``run_once`` 是同步函数）在**启动期**报错，
  不静默降级 —— 否则用户以为跑在异步载体上，实际仍是线程。

控制与监控权始终在引擎：无论哪种载体，``start/stop/pause/resume/snapshot``
都由引擎侧统一调用（进程载体由 ``ProcessService`` 代理到子进程）。
"""

from __future__ import annotations

import inspect

AUTO = "auto"
THREAD = "thread"
ASYNC = "async"
PROCESS = "process"

#: 可声明的全部取值（``auto`` 只做决策，不会作为最终载体）
MODES = (AUTO, THREAD, ASYNC, PROCESS)
#: 解析后的真实载体
CARRIERS = (THREAD, ASYNC, PROCESS)


class ExecutionError(ValueError):
    """``execution`` 声明非法，或声明与实现不一致。启动期直接失败。"""


def _raw_mode(cls: type) -> str:
    value = getattr(cls, "execution", AUTO)
    if not isinstance(value, str):
        raise ExecutionError(
            f"{cls.__name__}.execution 必须是字符串，实际为 {type(value).__name__}"
        )
    mode = value.strip().lower()
    if mode not in MODES:
        raise ExecutionError(
            f"{cls.__name__}.execution={value!r} 非法；可选：{', '.join(MODES)}"
        )
    return mode


def is_async_task(cls: type) -> bool:
    """``run_once`` 是否协程函数（继承来的也算）。"""
    return inspect.iscoroutinefunction(getattr(cls, "run_once", None))


def resolve_execution(cls: type) -> str:
    """把类属性 ``execution`` 解析成真实载体，非法/矛盾时抛 ``ExecutionError``。

    * ``auto``   → async（协程任务） / thread（其余）
    * ``thread`` → thread（协程任务也允许：线程内跑独立事件循环）
    * ``async``  → 必须是协程任务
    * ``process``→ process（参数/返回值需可 pickle，由 ProcessService 校验）
    """
    mode = _raw_mode(cls)
    if mode == AUTO:
        return ASYNC if is_async_task(cls) else THREAD
    if mode == ASYNC and not is_async_task(cls):
        raise ExecutionError(
            f"{cls.__name__} 声明 execution='async'，但 run_once 不是协程函数"
            "（去掉 async 声明或改成 async def run_once）"
        )
    return mode


def describe(cls: type) -> str:
    """日志用：``thread(declared=auto)``。"""
    return f"{resolve_execution(cls)}(declared={_raw_mode(cls)})"


def wants_process(cls: type) -> bool:
    """是否声明为进程载体（热注册等无法提前解析的场景使用）。"""
    return resolve_execution(cls) == PROCESS


__all__ = [
    "ASYNC",
    "AUTO",
    "CARRIERS",
    "ExecutionError",
    "MODES",
    "PROCESS",
    "THREAD",
    "describe",
    "is_async_task",
    "resolve_execution",
    "wants_process",
]
