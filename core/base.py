"""带优雅停止能力的后台线程服务基类（stock_services 的最小副本）。

用法::

    class MyTask(ThreadService):
        name = "my_task"

        def __init__(self, *, my_param=None, **kwargs):
            super().__init__(**kwargs)
            self.my_param = my_param

        def run_once(self):
            self.logger.info("doing work ...")
            # do real work

        def idle_seconds(self) -> float:
            return 10.0  # 每 10 秒跑一次
"""

from __future__ import annotations

import asyncio
import copy
import functools
import inspect
import logging
import threading
import time
import traceback
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any, TypeVar, cast

from .history import RunHistoryStore
from .params import TaskParams, build_params

# L-P1-01：进程内「同名实例租约」。
# stop() 超时的实例会把线程标成 abandoned，而引擎侧往往已把它移出服务列表
# （`/terminate`、DELETE、worker stop_service、面板重启）。此时如果再 new 一个
# 同名实例并 start()，两个线程会同时执行同一个任务（双跑），且旧线程不再被
# 任何注册表跟踪。这里按 name 维护进程内租约：只要上一个同名实例的线程还活着，
# 就拒绝启动第二个实例（fail-closed），直到它真正退出。
_LIVE_LEASES: dict[str, ThreadService] = {}
_LEASE_LOCK = threading.Lock()


def live_instance_names() -> tuple[str, ...]:
    """当前持有租约的服务名（排障 / 测试断言用）。"""
    with _LEASE_LOCK:
        return tuple(sorted(_LIVE_LEASES))


_ServiceMethod = TypeVar("_ServiceMethod", bound=Callable[..., Any])


async def _resolve_awaitable(value: Awaitable[Any]) -> Any:
    return await value


def _history_recorded(func: _ServiceMethod) -> _ServiceMethod:
    """包装 run_once：记录耗时/结果/异常，再把原返回值或异常透传给调用方。"""
    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(self: ThreadService, *args: Any, **kwargs: Any) -> Any:
            started = time.perf_counter()
            started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            try:
                result = await func(self, *args, **kwargs)
            except Exception as exc:
                self.last_elapsed_ms = (time.perf_counter() - started) * 1000
                self._record_run(
                    ok=False,
                    started=started,
                    started_at=started_at,
                    error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
                )
                raise
            self.last_elapsed_ms = (time.perf_counter() - started) * 1000
            self._record_run(
                ok=True,
                started=started,
                started_at=started_at,
                result=result,
            )
            return result

        cast(Any, async_wrapper)._history_recorded = True
        return cast(_ServiceMethod, async_wrapper)

    @functools.wraps(func)
    def wrapper(self: ThreadService, *args: Any, **kwargs: Any) -> Any:
        started = time.perf_counter()
        started_at = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        try:
            result = func(self, *args, **kwargs)
        except Exception as exc:
            self.last_elapsed_ms = (time.perf_counter() - started) * 1000
            self._record_run(
                ok=False,
                started=started,
                started_at=started_at,
                error=f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}",
            )
            raise
        self.last_elapsed_ms = (time.perf_counter() - started) * 1000
        self._record_run(
            ok=True,
            started=started,
            started_at=started_at,
            result=result,
        )
        return result

    cast(Any, wrapper)._history_recorded = True
    return cast(_ServiceMethod, wrapper)


class ThreadService(ABC):
    """周期性执行 ``run_once()`` 的守护线程。

    特性：
    - Event.wait 代替 time.sleep，停止立即唤醒
    - 指数退避 + 成功恢复连续错误计数
    - 单次异常只记录，线程不会静默退出
    - 子类必须设置 ``name`` 类属性

    三个需要子类实现/覆盖的方法：
    ================================
    1. ``run_once()``      — 核心业务逻辑（必须实现）
    2. ``idle_seconds()``  — 本轮结束后休眠秒数（可选，默认 1.0s）
    3. ``__init__(...)``   — 自定义构造器参数（可选）
    """

    name: str = ""  # 子类必须覆盖

    # 🔒 远程执行白名单开关（H-1）：只有显式置 True 的子类，才允许经
    # transport.dispatch() / APIServer 从外部按类路径实例化执行。
    # 默认 False，防止任意可导入的 ThreadService 子类被远程触发。
    remote_invocable: bool = False

    # 🆕 参数契约：声明后，构造器收到的额外参数会按 dataclass 校验，
    # 未知参数 / 类型错误 / 缺参统一抛 ParamContractError（ValueError 子类）。
    params_schema: type[TaskParams] | None = None

    # 🆕 执行载体声明：thread / async / process / auto（默认）。
    # auto 仅在 thread 与 async 之间自动决策（协程 run_once → async）；
    # process 必须显式声明。解析与校验见 core/execution.py。
    execution: str = "auto"

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """自动包装子类的 run_once，使循环执行与 HTTP 一次性执行都写入历史。"""
        super().__init_subclass__(**kwargs)
        func = cls.__dict__.get("run_once")
        if func is not None and not getattr(func, "_history_recorded", False):
            cls.run_once = _history_recorded(func)  # type: ignore[method-assign]

    def __init__(
        self,
        *,
        name: str = "",
        stop_timeout: float = 10.0,
        max_backoff_seconds: float = 30.0,
        recovery_on_success: bool = True,
        **extra: Any,
    ) -> None:
        self.name = name or self.__class__.name
        self.logger = logging.getLogger(f"task_engine.{self.name}")

        self.params: TaskParams | None = None
        if self.params_schema is not None:
            self.params = build_params(self.params_schema, extra)
        elif extra:
            unexpected = ", ".join(sorted(extra))
            raise TypeError(
                f"{self.__class__.__name__} got unexpected keyword argument(s): "
                f"{unexpected}; declare a params_schema to accept task parameters"
            )

        self._stop_timeout = stop_timeout
        self._max_backoff = max(max_backoff_seconds, 1.0)
        self._recovery_on_success = recovery_on_success
        self._stop_event = threading.Event()
        self._pause_event = (
            threading.Event()
        )  # 🔧 暂停控制：set=运行中(未暂停), clear=暂停
        self._pause_event.set()  # 初始 = 未暂停
        self._paused = False  # 当前状态标志（线程安全读取）
        self._thread: threading.Thread | None = None
        self._abandoned = False  # M-5: 上次 stop 超时，禁止重启
        self._lifecycle_lock = threading.RLock()  # M-5: 串行化 start/stop，避免并发双启
        self._metrics_lock = threading.Lock()  # run_count / error_count 跨线程读写保护
        # 监控指标（HealthServer / 外部轮询会读）
        self.run_count = 0
        self.error_count = 0
        self.last_result: object | None = None  # 子类可以填 run_once 的产物
        self.last_elapsed_ms = 0.0  # 🆕 最近一次执行耗时（扩缩容采样用）

        # 🆕 运行历史：启用时恢复上次成功结果，便于重启后继续查看
        self._history = RunHistoryStore.from_env()
        if self._history is not None:
            try:
                previous = self._history.last_result(self.name)
            except Exception:
                self.logger.exception(
                    "load history last_result failed for %s", self.name
                )
            else:
                if previous is not None:
                    self.last_result = previous

    # ------------------------------------------------------------------ 生命周期
    def _acquire_lease(self) -> bool:
        """抢占同名实例租约；被仍存活的同名实例持有时返回 False。"""
        with _LEASE_LOCK:
            holder = _LIVE_LEASES.get(self.name)
            if holder is not None and holder is not self and holder.alive:
                self.logger.error(
                    "%s 的同名实例（id=%s）线程仍存活，拒绝启动第二个实例；"
                    "请等待其退出或重启进程",
                    self.name,
                    id(holder),
                )
                return False
            _LIVE_LEASES[self.name] = self
            return True

    def _release_lease(self) -> None:
        """线程已确认退出后释放租约（重复调用安全）。"""
        with _LEASE_LOCK:
            if _LIVE_LEASES.get(self.name) is self:
                _LIVE_LEASES.pop(self.name, None)

    def start(self) -> bool:
        """启动任务线程。重复调用返回 False（不报错）。

        M-5：上一次 stop() 超时后线程仍存活时，禁止重启（否则会与旧线程
        并发执行 run_once）；如需恢复请重建实例。

        L-P1-01：重建实例也不行 —— 同名租约在旧线程真正退出前不放行，
        避免「旧实例被移出注册表 + 新实例启动」造成的双跑。
        """
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                self.logger.warning("%s already running", self.name)
                return False
            if self._abandoned:
                self.logger.error(
                    "%s 上次停止超时且旧线程仍存活，禁止重启；请重建实例",
                    self.name,
                )
                return False
            if not self._acquire_lease():
                return False
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._loop,
                name=f"svc-{self.name}",
                daemon=True,
            )
            self._thread.start()
            self.logger.info("%s started", self.name)
            return True

    def stop(self) -> None:
        """通知线程停止并等待（最多 stop_timeout 秒）。

        M-5：超时未退出时保留线程引用并标记 abandoned，使 alive 反映真实状态，
        同时阻止再次 start() 造成双线程并发。
        """
        with self._lifecycle_lock:
            self._stop_event.set()
            thread = self._thread
            if thread is not None:
                thread.join(self._stop_timeout)
                if thread.is_alive():
                    self._abandoned = True
                    self.logger.error(
                        "%s did not stop within %.1fs (daemon, abandoned; restart disabled)",
                        self.name,
                        self._stop_timeout,
                    )
                else:
                    self._thread = None
                    self._release_lease()
            snap = self.snapshot()
            self.logger.info(
                "%s stopped (runs=%s errors=%s)",
                self.name,
                snap["runs"],
                snap["errors"],
            )

    @property
    def alive(self) -> bool:
        """线程是否在跑。HealthServer 会读这个。"""
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------ 暂停 / 恢复
    def pause(self) -> None:
        """请求暂停当前任务。下一个 idle 检查点生效（不打断正在执行的 run_once）。"""
        self._pause_event.clear()
        self._paused = True
        self.logger.info("%s paused", self.name)

    def resume(self) -> None:
        """恢复暂停的任务。"""
        self._pause_event.set()
        self._paused = False
        self.logger.info("%s resumed", self.name)

    @property
    def is_paused(self) -> bool:
        """当前是否处于暂停状态。"""
        return self._paused

    def snapshot(self) -> dict:
        """加锁读取当前监控指标 + 最近一次结果（供 HealthServer / APIServer / 外部轮询使用）。

        返回值：{"runs": int, "errors": int, "last_result": Any | None, "paused": bool}

        🔒 last_result deep copy — 防止子类 run_once() mutate dict/list 时外部看到中间态
        （LO-HIGH-001 修复：浅拷贝 reference 会导致竞态）。
        """
        with self._metrics_lock:
            return {
                "runs": self.run_count,
                "errors": self.error_count,
                "last_result": copy.deepcopy(self.last_result),
                "paused": self._paused,
                "last_elapsed_ms": self.last_elapsed_ms,
                "interval_seconds": float(self.idle_seconds()),
            }

    def _record_run(
        self,
        *,
        ok: bool,
        started: float,
        started_at: str,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        """把一次执行写入历史；写失败只记录日志，不影响任务本身。"""
        store = getattr(self, "_history", None)
        if store is None:
            return
        payload = result if result is not None else self.last_result
        try:
            store.record(
                self.name,
                ok=ok,
                started_at=started_at,
                finished_at=datetime.now(timezone.utc).isoformat(
                    timespec="milliseconds"
                ),
                elapsed_ms=(time.perf_counter() - started) * 1000,
                result=payload,
                error=error,
            )
        except Exception:
            self.logger.exception("history write failed for %s", self.name)

    # ------------------------------------------------------------------ 循环
    def execute_once(self) -> Any:
        """同步执行一次 run_once；若它是 async 函数则在本线程跑独立事件循环。

        这样异步任务仍由线程池承载，不要求整个引擎改成 asyncio；
        并发度由 job-concurrency / 服务线程数控制。
        """
        result = self.run_once()
        if inspect.isawaitable(result):
            return asyncio.run(_resolve_awaitable(result))
        return result

    def _should_execute(self) -> bool:
        """执行循环内部钩子；定时任务用它把唤醒与到期解耦。"""
        return True

    def _loop(self) -> None:
        """守护线程主循环。

        🔒 原子性保证：每次 run_once() + 指标更新 作为一个完整迭代单元。
        指数退避只作用于 run_once 连续错误 —— idle_seconds 异常独立处理。
        pause_event.clear() → 暂停（跳过 run_once），set() → 正常。
        stop_event.set() → Event.wait() 立即唤醒并退出循环。

        🛡️ 容错：except Exception 捕获 run_once/idle_seconds 常规异常；
        while 循环外层 except BaseException 兜底 KeyboardInterrupt / SystemExit /
        asyncio.CancelledError 等，防止 daemon 线程静默退出无日志（LO-HIGH-003）。
        """
        consecutive_errors = 0
        try:
            while not self._stop_event.is_set():
                if self._pause_event.is_set():
                    # ✅ 未暂停 → 正常执行 run_once
                    try:
                        if self._should_execute():
                            self.execute_once()
                            with self._metrics_lock:
                                self.run_count += 1
                            if consecutive_errors > 0 and self._recovery_on_success:
                                self.logger.info(
                                    "%s recovered from %d consecutive errors",
                                    self.name,
                                    consecutive_errors,
                                )
                            consecutive_errors = 0
                    except Exception:
                        with self._metrics_lock:
                            self.error_count += 1
                        consecutive_errors += 1
                        self.logger.exception("%s run_once failed", self.name)
                else:
                    # ⏸ 暂停中 → 跳过 run_once，consecutive_errors 保持不变
                    pass

                # idle_seconds 异常独立于 consecutive_errors — 不并入退避计数
                try:
                    raw_delay = self.idle_seconds()
                    if raw_delay < 0:
                        # LO-HIGH-002: idle 返回负数 → tight loop 风险，记为错误并警告
                        with self._metrics_lock:
                            self.error_count += 1
                        self.logger.warning(
                            "%s idle_seconds() returned negative (%.3fs), clamp to 0.1s",
                            self.name,
                            raw_delay,
                        )
                        delay = 0.1
                    else:
                        # 最小 100ms 防止 delay=0 造成 tight loop
                        delay = max(raw_delay, 0.1)
                except Exception:
                    with self._metrics_lock:
                        self.error_count += 1
                    self.logger.exception("%s idle_seconds failed", self.name)
                    delay = self._max_backoff  # 只给固定长休眠，不触发指数退避

                if consecutive_errors and self._pause_event.is_set():
                    delay = min(
                        max(delay, 1.0) * (2 ** min(consecutive_errors, 5)),
                        self._max_backoff,
                    )
                self._stop_event.wait(delay)

        except BaseException as exc:
            # LO-HIGH-003 兜底：daemon 线程非正常退出（KeyboardInterrupt / SystemExit / CancelledError）
            # Thread.is_alive() 仍然返回 True（Thread 只要 start 过），但 _loop 实际已死。
            # 这里打 critical 让运维有日志可查，而不是静默退出。
            self.logger.critical(
                "%s _loop terminated abnormally: %s (%s)",
                self.name,
                exc,
                type(exc).__name__,
            )
            with self._metrics_lock:
                self.error_count += 1
            raise

    @abstractmethod
    def run_once(self) -> Any:
        """执行一次业务逻辑（必须实现）。"""

    def idle_seconds(self) -> float:
        """本轮结束后的休眠秒数（默认 1.0s，子类可覆盖）。"""
        return 1.0
