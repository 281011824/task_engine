"""task_engine/adapter — 桥接层，让 task_engine 通用引擎跑 stock_services 业务。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
设计原则（见 integration_plan.md ADR D1：方案 B）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  1. task_engine/core/*.py 零改动 —— 保持"最小通用引擎"纯度
  2. StockServiceBase 在 task_engine ThreadService 之上叠加 stock_services 调度语义：
     idle_seconds() 桥接 work_windows / trading_day_only / interval / idle_interval
  3. construct_stock_service() 反射注入 stock_services 固定五依赖池
  4. HealthServer + APIServer + Transport 直接从 task_engine 导入，无适配层
  5. 双基类并存过渡期：stock_services/services/base.py ThreadService 保留至 2027-02-15

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
与原 stock_services/services/base.py 的差异
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  | 特性                 | stock_services/base.py       | task_engine/adapter/bridge.py |
  |----------------------|------------------------------|-------------------------------|
  | 基类                 | ABC + 自实现循环              | 继承 task_engine ThreadService |
  | logger 前缀          | stock_services.{name}        | stock_services.{name}（覆盖父类） |
  | last_result          | ❌ 无                        | ✅ 继承 task_engine，线程安全 |
  | snapshot()           | ❌ 无                        | ✅ 继承 task_engine           |
  | _metrics_lock        | ❌ 无                        | ✅ 继承 task_engine           |
  | idle_seconds 语义     | 各 Service 硬编码            | 桥接 TaskSchedule 参数       |
  | run_with_retry 分工  | Service 自行封装             | Service 自行封装（不变）       |
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import datetime as _dt
import inspect
import logging
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------ task_engine 核心（零修改）
from task_engine.core.base import ThreadService as _TaskEngineThreadService
from task_engine.core.registry import ServiceDescriptor as _ServiceDescriptor

# ================================================================== StockServiceBase
# ==================================================================


class StockServiceBase(_TaskEngineThreadService):
    """桥接 stock_services TaskSchedule 调度语义 + task_engine 线程安全能力。

    stock_services TaskSchedule 四参数：
      - interval: float              执行时段内跑一轮的间隔（秒）
      - work_windows: tuple[str,...] 交易时段窗口（如 "09:25-11:32"）
      - idle_interval: float         非执行时段休眠秒数（长休眠，如 30s）
      - trading_day_only: bool       非交易日是否跳过

    TaskEngine ThreadService 只有 idle_seconds() 一个钩子。
    StockServiceBase 把 TaskSchedule 四参数浓缩为：

        def idle_seconds(self) -> float:
            if calendar.is_trading_time(now, schedule.work_windows, schedule.trading_day_only):
                return schedule.interval     # 执行时段 → 短间隔
            else:
                return schedule.idle_interval # 非执行时段 → 长休眠

    用法（stock_services Service 子类）：
    ```python
    from task_engine.adapters import StockServiceBase, construct_stock_service

    class BasketWeightService(StockServiceBase):
        def __init__(self, db, snapshots, settings, *, calendar=None):
            # schedule 和 calendar 由 construct_stock_service 注入
            # 构造器里用 self._schedule / self._calendar 读取
            super().__init__(
                db=db, snapshots=snapshots, settings=settings,
                calendar=calendar, stop_timeout=settings.service_stop_timeout,
            )

        def run_once(self):
            # 业务逻辑（与原 stock_services 实现完全一致）
            ...
    ```
    """

    def __init__(
        self,
        *,
        # ===== 基类参数 =====
        name: str = "",
        stop_timeout: float = 10.0,
        max_backoff_seconds: float = 30.0,
        recovery_on_success: bool = True,
        # ===== 桥接层参数 =====
        schedule: Any = None,  # TaskSchedule frozen dataclass
        calendar: Any = None,  # TradingCalendar
        # ===== stock_services 五依赖池（按构造器签名匹配注入）=====
        db: Any = None,
        snapshots: Any = None,
        outputs: Any = None,
        settings: Any = None,
        # ===== 其他：允许 Service 子类自己加参数 =====
        **kwargs: Any,
    ) -> None:
        # 1. task_engine ThreadService 基类初始化
        super().__init__(
            name=name,
            stop_timeout=stop_timeout,
            max_backoff_seconds=max_backoff_seconds,
            recovery_on_success=recovery_on_success,
        )

        # 2. logger 前缀覆盖为 stock_services.{name}（与原实现一致）
        #    task_engine ThreadService 默认用 task_engine.{name}，
        #    让 stock_services 老日志 grep 继续命中
        self.logger = logging.getLogger(f"stock_services.{self.name}")

        # 3. 保存桥接参数
        self._schedule = schedule
        self._calendar = calendar

        # 4. 保存 stock_services 五依赖池
        self._db = db
        self._snapshots = snapshots
        self._outputs = outputs
        self._settings = settings

        # 5. 记录上一次是否在执行时段（用于边界日志）
        self._last_in_work_window = True

        # 6. kwargs 透传给 Service 子类（如 reload_interval_seconds）
        for k, v in kwargs.items():
            setattr(self, f"_{k}", v)

    def idle_seconds(self) -> float:
        """把 work_windows + trading_day_only 转成具体休眠秒数。

        优先级：schedule.idle_interval（非执行时段长休眠）
               > schedule.interval（执行时段短循环）
               > task_engine 默认 1.0s
        """
        # schedule 没注入 → 用 task_engine 默认（Service 子类自己 override）
        if self._schedule is None:
            return super().idle_seconds()

        # calendar 没注入 → 兜底：按 interval 跑
        if self._calendar is None:
            return getattr(self._schedule, "interval", 1.0)

        # 正常路径：用 TradingCalendar 判断交易时段
        try:
            now = _dt.datetime.now()
            # worktime.py TradingCalendar.is_trading_time 只接受 (moment=None)，
            # work_windows 和 trading_day_only 已在构造函数中存入 self._windows / self._require_trading_day
            if self._calendar.is_trading_time(now):
                in_work = True
            else:
                in_work = False
        except Exception:
            # 交易日历异常不能杀死线程 → 安全降级：按 interval 继续
            self.logger.exception(
                "%s calendar.is_trading_time failed, fallback interval", self.name
            )
            return getattr(self._schedule, "interval", 1.0)

        # 边界日志：进入 / 退出执行时段
        if in_work != self._last_in_work_window:
            if in_work:
                self.logger.info(
                    "%s → 进入执行时段 (interval=%.1fs)",
                    self.name,
                    getattr(self._schedule, "interval", 1.0),
                )
            else:
                idle = getattr(self._schedule, "idle_interval", 30.0)
                self.logger.info("%s → 退出执行时段，进入 %.1fs 休眠", self.name, idle)
            self._last_in_work_window = in_work

        return (
            getattr(self._schedule, "interval", 1.0)
            if in_work
            else getattr(self._schedule, "idle_interval", 30.0)
        )


# ================================================================== construct_stock_service
# ==================================================================


def construct_stock_service(
    service_class: type,
    *,
    # ===== 固定桥接参数（可选，None 自动补）=====
    schedule: Any = None,
    calendar: Any = None,
    # ===== stock_services 五依赖池 =====
    db: Any = None,
    snapshots: Any = None,
    outputs: Any = None,
    settings: Any = None,
    # ===== task_engine ThreadService 基类参数 =====
    stop_timeout: float = 10.0,
    max_backoff_seconds: float = 30.0,
    recovery_on_success: bool = True,
    # ===== 测试专用：允许用 Mock 兜底缺失的必需依赖（生产必须 False）=====
    allow_mock_deps: bool = False,
    # ===== 其他依赖池成员（forward-compat）=====
    **extra_deps: Any,
) -> StockServiceBase:
    """构造 stock_services Service — 反射匹配五依赖池 + TaskSchedule 桥接。

    两种基类都支持：
      A) StockServiceBase 子类   → 正常构造（Service 继承 adapter 基类）
      B) stock_services ThreadService 子类 → 动态注入 task_engine 能力层（见 _patch_with_task_engine_features）

    Phase 1 过渡期 stock_services 4 个 Service 子类都继承自己的 ThreadService → 走路径 B。
    后续 Service 新写 → 直接继承 StockServiceBase → 走路径 A。

    反射匹配优先级（参数名 → 值）：
      ① bridge_params: schedule, calendar
      ② task_engine_base_params: stop_timeout, max_backoff_seconds, recovery_on_success
      ③ stock_five_deps: db, snapshots, outputs, settings
      ④ extra_deps: **extra_deps（如 provider, manager, reload_interval_seconds）
    """
    # 1. 类型校验
    if not isinstance(service_class, type):
        raise TypeError(f"service_class must be a type, got {type(service_class)}")

    # 2. 准备参数字典
    bridge_params = {"schedule": schedule, "calendar": calendar}
    base_params = {
        "stop_timeout": stop_timeout,
        "max_backoff_seconds": max_backoff_seconds,
        "recovery_on_success": recovery_on_success,
    }

    # H-4：不再静默补 settings/schedule/calendar。
    # 缺失的必需依赖会在下面的反射阶段收集，默认显式报错；
    # 仅当调用方显式 allow_mock_deps=True（测试）时才用 Mock 兜底。

    five_deps = {
        "db": db,
        "snapshots": snapshots,
        "outputs": outputs,
        "settings": settings,
    }
    all_deps: dict[str, Any] = {
        **bridge_params,
        **base_params,
        **five_deps,
        **extra_deps,
    }

    # 3. 反射匹配 Service 子类 __init__ 参数
    sig = inspect.signature(service_class.__init__)  # type: ignore[misc]
    bound_kwargs: dict[str, Any] = {}
    accepts_kwargs = any(
        p.kind in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL)
        for p in sig.parameters.values()
        if p.name != "self"
    )
    missing_required: list[str] = []
    for pname, param in sig.parameters.items():
        if pname == "self":
            continue
        if pname in all_deps:
            val = all_deps[pname]
            # 有值 → 正常注入；无值但参数有默认值 → 传 None 交给 Service 自行兜底
            if val is not None or param.default is not inspect.Parameter.empty:
                bound_kwargs[pname] = val
            else:
                # H-4：必需依赖缺失，记录下来，稍后显式失败（不再静默 Mock）
                missing_required.append(pname)
        elif pname == "name":
            name_val = getattr(service_class, "name", "")
            if name_val:
                bound_kwargs["name"] = name_val
            elif param.default is not inspect.Parameter.empty:
                bound_kwargs[pname] = param.default
        elif accepts_kwargs and pname in ("kwargs", "extra_deps"):
            # 过滤掉 None 值再透传
            filtered_deps = {k: v for k, v in all_deps.items() if v is not None}
            bound_kwargs[pname] = filtered_deps
        elif param.default is inspect.Parameter.empty and param.kind in (
            inspect.Parameter.POSITIONAL_ONLY,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            # H-4：必需参数但没在依赖池里，同样记录为缺失
            missing_required.append(pname)

    if missing_required:
        if not allow_mock_deps:
            raise TypeError(
                f"construct_stock_service({service_class.__name__}) 缺少必需依赖: "
                f"{sorted(set(missing_required))}。生产环境必须注入真实依赖；"
                f"仅测试可显式传 allow_mock_deps=True 使用 Mock 兜底。"
            )
        for pname in missing_required:
            if pname == "settings":
                bound_kwargs[pname] = _make_minimal_settings()
            elif pname == "schedule":
                bound_kwargs[pname] = _MinimalSettings._Sched()
            else:
                bound_kwargs[pname] = _AttrAccessMock()

    # 4. 构造实例
    try:
        instance = service_class(**bound_kwargs)
    except TypeError:
        logging.getLogger("task_engine.adapters").exception(
            "construct_stock_service %s failed (bound_kwargs keys=%s)",
            service_class.__name__,
            list(bound_kwargs.keys()),
        )
        raise

    # 5. 路径 B：动态注入 task_engine 能力层
    #    stock_services ThreadService 子类没有 last_result / snapshot() / _metrics_lock
    #    也没有 schedule + calendar 桥接。动态 patch 这些能力。
    if not isinstance(instance, StockServiceBase):
        _patch_with_task_engine_features(
            instance,
            schedule=schedule,
            calendar=calendar,
        )

    return instance


def _patch_with_task_engine_features(
    instance: Any,
    *,
    schedule: Any,
    calendar: Any,
) -> None:
    """给 stock_services ThreadService 子类动态注入 task_engine 能力层。

    注入内容：
      ① _metrics_lock (threading.Lock) + last_result 属性
      ② snapshot() 方法（线程安全读 run_count / error_count / last_result / **paused**）
      ③ _schedule + _calendar + _last_in_work_window
      ④ override idle_seconds() 桥接 TaskSchedule
      ⑤ 覆盖 logger 前缀为 task_engine.{name}（让 HealthServer 观测到一致的日志）
      ⑥ pause() / resume() / is_paused + _pause_event / _paused（**base.py v1 新加**）
      ⑦ override _loop() 加 pause 检查（**base.py v1 新加**）
    """
    import threading as _th

    svc_name = getattr(instance, "name", "<unknown>")

    # ① 线程安全层
    if not hasattr(instance, "_metrics_lock"):
        instance._metrics_lock = _th.Lock()
    if not hasattr(instance, "last_result"):
        instance.last_result = None

    # ⑥ pause/resume 状态（**base.py v1 桥接**）
    if not hasattr(instance, "_pause_event"):
        instance._pause_event = _th.Event()
        instance._pause_event.set()  # 初始 = 未暂停
    if not hasattr(instance, "_paused"):
        instance._paused = False

    # ② snapshot() 方法（**扩展含 paused**）
    if not hasattr(instance, "snapshot"):

        def _snapshot() -> dict:
            lock = instance._metrics_lock
            with lock:
                return {
                    "runs": instance.run_count,
                    "errors": instance.error_count,
                    "last_result": instance.last_result,
                    "paused": getattr(instance, "_paused", False),
                }

        instance.snapshot = _snapshot

    # ⑥ pause / resume（**动态注入方法**，同时维护 instance.is_paused 属性）
    if not hasattr(instance, "pause"):

        def _pause() -> None:
            instance._pause_event.clear()
            instance._paused = True
            instance.is_paused = True
            logging.getLogger("task_engine.adapters").info("%s patched-pause", svc_name)

        instance.pause = _pause

    if not hasattr(instance, "resume"):

        def _resume() -> None:
            instance._pause_event.set()
            instance._paused = False
            instance.is_paused = False
            logging.getLogger("task_engine.adapters").info(
                "%s patched-resume", svc_name
            )

        instance.resume = _resume

    # 初始化 is_paused 实例属性（简单字段，避免类级别 property 对已存在实例不生效的 Python 行为）
    if not hasattr(instance, "is_paused"):
        instance.is_paused = False

    # ③ 桥接参数（H-3 修复：绝不覆盖 Service 自身已有的 _schedule / _calendar）
    had_schedule = getattr(instance, "_schedule", None) is not None
    if schedule is not None and not had_schedule:
        instance._schedule = schedule
    if calendar is not None and getattr(instance, "_calendar", None) is None:
        instance._calendar = calendar
    instance._last_in_work_window = True

    # ④ override idle_seconds
    original_idle = instance.idle_seconds if hasattr(instance, "idle_seconds") else None

    def _bridged_idle_seconds() -> float:
        sched = getattr(instance, "_schedule", None)
        cal = getattr(instance, "_calendar", None)
        if sched is None or cal is None:
            return original_idle() if original_idle else 1.0
        try:
            now = _dt.datetime.now()
            # worktime.py TradingCalendar.is_trading_time 只接受 (moment=None)
            in_work = cal.is_trading_time(now)
        except Exception:
            logging.getLogger("task_engine.adapters").exception(
                "%s calendar check failed, fallback original idle", svc_name
            )
            return original_idle() if original_idle else 1.0

        if in_work != instance._last_in_work_window:
            if in_work:
                logging.getLogger("task_engine.adapters").info(
                    "%s → 进入执行时段", svc_name
                )
            else:
                logging.getLogger("task_engine.adapters").info(
                    "%s → 退出执行时段", svc_name
                )
            instance._last_in_work_window = in_work

        return (
            getattr(sched, "interval", 1.0)
            if in_work
            else getattr(sched, "idle_interval", 30.0)
        )

    # H-3：Service 自带调度计划时保留其原生 idle_seconds，避免覆盖 config.toml 配置；
    #      只有完全没有调度计划的 Service 才使用桥接实现。
    if not had_schedule:
        instance.idle_seconds = _bridged_idle_seconds

    # ⑦ 包装 run_once — 加 pause 检查（**DRY violation 修复 AF-12**）
    #    stock_services ThreadService._loop() 无 pause 检查 —— 这里只包装 run_once，
    #    不在重写整个 _loop（指数退避 / idle clamp / consecutive_errors / stop_event.wait
    #    全部委托给 stock_services ThreadService._loop 原生实现，消除双实现长期分叉）。
    #    pause 时 run_once() 什么都不做直接 return → stock_services ThreadService._loop
    #    里 consecutive_errors 不变、run_count 不增 —— 与 ThreadService base.py 行为一致。
    original_run_once = instance.run_once
    if callable(original_run_once) and not hasattr(instance.run_once, "_patched_pause"):

        def _wrapped_run_once():
            # pause_event.clear() = 暂停中 → 跳过；set() = 正常执行
            if not instance._pause_event.is_set():
                return  # ⏸ 暂停中，什么都不做
            result = original_run_once()
            instance.last_result = result
            return result

        setattr(_wrapped_run_once, "_patched_pause", True)  # noqa: B010
        instance.run_once = _wrapped_run_once


# ================================================================== discover_stock_services
# ==================================================================


def discover_stock_services(
    package: str = "stock_services.services",
) -> list[_ServiceDescriptor]:
    """扫描 package 下所有 ThreadService 子类（**不区分基类来源**）。

    与 task_engine.core.registry.discover_services 不同：
      - task_engine 用 issubclass(obj, task_engine ThreadService) —— 只能发现 task_engine 自己的
      - discover_stock_services 用 duck-typing 特征检测：
        类必须有 name 类属性 + run_once 抽象方法 + start()/stop() 方法
      - 这样 stock_services ThreadService 子类也能被发现（Phase 1 过渡期必备）

    顺序按 name 排序，保证稳定。
    """
    import importlib as _il
    import pkgutil as _pu

    try:
        pkg = _il.import_module(package)
    except Exception:
        logging.getLogger("task_engine.adapters").exception(
            "discover_stock_services: import %s failed", package
        )
        return []

    pkg_file = getattr(pkg, "__file__", None)
    if not pkg_file:
        logging.getLogger("task_engine.adapters").warning(
            "discover_stock_services: package %s has no __file__, skip", package
        )
        return []
    pkg_path = Path(pkg_file).parent
    results: list[_ServiceDescriptor] = []
    seen_names: set[str] = set()

    # 尝试找 stock_services ThreadService 基类（存在说明在 stock_services 包里）
    _StockBase: type | None
    try:
        from stock_services.services.base import ThreadService as _ImportedStockBase

        _StockBase = _ImportedStockBase
    except ImportError:
        _StockBase = None

    _SKIP = {"__init__.py", "base.py", "registry.py"}

    for mod_info in _pu.iter_modules([str(pkg_path)]):
        if mod_info.name.startswith("_") or mod_info.name in _SKIP:
            continue
        try:
            mod = _il.import_module(f"{package}.{mod_info.name}")
        except Exception:
            continue

        for attr_name in dir(mod):
            if attr_name.startswith("_"):
                continue
            try:
                obj = getattr(mod, attr_name)
            except Exception:
                continue

            if not (inspect.isclass(obj) and obj.__module__ == mod.__name__):
                continue

            # 基类检测（两种都认可）
            is_thread_service = False
            if (
                issubclass(obj, _TaskEngineThreadService)
                and obj is not _TaskEngineThreadService
            ):
                is_thread_service = True
            elif (
                _StockBase is not None
                and issubclass(obj, _StockBase)
                and obj is not _StockBase
            ):
                is_thread_service = True

            if not is_thread_service:
                continue

            svc_name = getattr(obj, "name", "")
            if not svc_name or svc_name in seen_names:
                continue
            seen_names.add(svc_name)
            results.append(
                _ServiceDescriptor(name=svc_name, cls=obj, module_path=mod.__name__)
            )

    results.sort(key=lambda d: d.name)
    return results


# ================================================================== 内部辅助
# ==================================================================


class _MinimalSettings:
    """mock 对象，给 Service 子类 __init__ 传最小可用 settings。

    任何遗漏的属性访问都返回 None（__getattr__ 兜底）。
    """

    # 显式声明常用属性
    service_stop_timeout: float = 10.0
    old_price_key_prefixes: tuple = ("stock:xttrade:price:", "mds:price:")
    tushare_artifact_dir: str = "/opt/stock_pro/files/tushare"

    class _Sched:
        interval: float = 5.0
        work_windows: tuple = ("09:00-15:00",)
        idle_interval: float = 60.0
        trading_day_only: bool = True

    basket_schedule = _Sched()
    limit_schedule = _Sched()
    subscription_schedule = _Sched()
    screen_schedule = _Sched()

    def __getattr__(self, name: str) -> None:
        return None


def _make_minimal_settings() -> _MinimalSettings:
    return _MinimalSettings()


class _AttrAccessMock:
    """通用 Mock —— 任何属性访问都返回 None；方法调用返回默认值。

    给 Service 子类 __init__ 里需要 db/snapshots/outputs/calendar 但 Phase 1 自测没连接时用。
    """

    def __getattr__(self, name: str) -> Any:
        # is_trading_time / is_workday 返回 True（让 idle_seconds 桥接层正常工作）
        if name in ("is_trading_time", "is_workday"):

            def _mock(*_args: Any, **_kwargs: Any) -> bool:
                return True

            return _mock
        # 其他方法调用返回 None
        if name.startswith("_"):
            return None

        def _noop(*_args: Any, **_kwargs: Any) -> None:
            return None

        return _noop

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "_AttrAccessMock"
