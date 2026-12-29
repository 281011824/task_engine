"""服务自动发现 + 依赖注入。

引擎启动时扫描 ``tasks_package`` 下所有 .py 文件，
找出继承 ThreadService 的子类，按构造器签名反射注入依赖。

新增任务的最小接入清单：
1. 在 ``tasks/`` 下放一个 .py 文件
2. 定义 ``ThreadService`` 子类 + 设置 ``name`` 类属性
3. Done — runner 自动发现、自动注入、自动启动
"""

from __future__ import annotations

import importlib
import inspect
import logging
import os
import pkgutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .base import ThreadService
from .params import ParamContractError

logger = logging.getLogger(__name__)


@dataclass
class ServiceDescriptor:
    """发现到的服务元信息。"""

    name: str  # = ThreadService.name 类属性
    cls: type[ThreadService]
    module_path: str


_SKIP_FILES = {"__init__.py", "base.py", "registry.py", "health.py"}
_TRUTHY = frozenset({"1", "true", "yes", "on"})
# 样例/外部引用任务默认不进入生产加载集合，必须显式打开（fail-closed）。
_OPTIONAL_TASK_MODULES = {
    "video_samples": "TASK_ENGINE_ENABLE_VIDEO_SAMPLES",
}


def optional_task_module_enabled(module_name: str) -> bool:
    """可选任务模块是否被显式启用；未列出的模块始终启用。"""
    env_key = _OPTIONAL_TASK_MODULES.get(module_name)
    if env_key is None:
        return True
    raw = os.environ.get(env_key, "").strip().lower()
    return raw in _TRUTHY


def discover_services(
    tasks_package: str = "task_engine.tasks",
) -> list[ServiceDescriptor]:
    """扫描包，返回所有 ThreadService 子类。

    返回顺序按 name 排序，保证稳定。
    """
    pkg = importlib.import_module(tasks_package)
    pkg_path = Path(pkg.__file__).parent  # type: ignore[arg-type]
    results: list[ServiceDescriptor] = []
    seen_names: set[str] = set()

    for module_info in pkgutil.iter_modules([str(pkg_path)]):
        if module_info.name.startswith("_") or module_info.name in _SKIP_FILES:
            continue
        if not optional_task_module_enabled(module_info.name):
            logger.info(
                "optional task module %s skipped by default; set %s=1 to enable",
                module_info.name,
                _OPTIONAL_TASK_MODULES.get(module_info.name, ""),
            )
            continue
        try:
            mod = importlib.import_module(f"{tasks_package}.{module_info.name}")
        except Exception:
            logger.debug("failed to import %s, skip", module_info.name, exc_info=True)
            continue

        for attr_name in dir(mod):
            if attr_name.startswith("_"):
                continue
            try:
                obj = getattr(mod, attr_name)
            except Exception:
                logger.debug(
                    "registry: failed to inspect %s.%s, skip",
                    module_info.name,
                    attr_name,
                    exc_info=True,
                )
                continue
            if (
                inspect.isclass(obj)
                and issubclass(obj, ThreadService)
                and obj is not ThreadService
                and obj.__module__ == mod.__name__
            ):
                discovered_name = getattr(obj, "name", "")
                if not discovered_name:
                    continue
                svc_name = obj.name
                if svc_name in seen_names:
                    continue
                seen_names.add(svc_name)
                results.append(
                    ServiceDescriptor(
                        name=svc_name,
                        cls=obj,
                        module_path=mod.__name__,
                    )
                )

    results.sort(key=lambda d: d.name)
    return results


def discover_packages(
    tasks_packages: Sequence[str],
) -> tuple[list[ServiceDescriptor], list[str]]:
    """按顺序扫描多个任务包，返回 ``(合并后的描述符, 冲突说明)``。

    同名服务**不合并、不覆盖**：冲突会以「服务名 → 两个来源模块」的形式返回，
    由调用方决定拒绝启动（引擎默认行为，失败要响）还是改名。

    设计意图：让「引擎内置任务 + 多个外部子项目」在同一进程里统一调控，
    同时把跨包重名这种会静默覆盖的问题挡在启动阶段。
    """
    merged: list[ServiceDescriptor] = []
    origins: dict[str, str] = {}
    conflicts: list[str] = []
    for package in tasks_packages:
        for descriptor in discover_services(package):
            previous = origins.get(descriptor.name)
            if previous is not None:
                if previous != descriptor.module_path:
                    conflicts.append(
                        f"服务名 {descriptor.name!r} 冲突："
                        f"{previous} 与 {descriptor.module_path}"
                    )
                continue
            origins[descriptor.name] = descriptor.module_path
            merged.append(descriptor)
    merged.sort(key=lambda d: d.name)
    return merged, conflicts


def build_service_kwargs(
    cls: type[ThreadService],
    *,
    stop_timeout: float = 10.0,
    max_backoff_seconds: float = 30.0,
    recovery_on_success: bool = True,
    extra_deps: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """按构造器签名筛选可注入参数（供线程内/子进程构造共用）。

    ``params`` 来自 ``config/tasks/<name>.json``：命中签名参数的直接注入，
    其余交给 ``params_schema`` 校验；既不在签名、又没有 schema 的键直接报错，
    避免配置写错却静默不生效。
    """
    sig = inspect.signature(cls.__init__)
    bound = dict(extra_deps or {})
    bound.setdefault("stop_timeout", stop_timeout)
    bound.setdefault("max_backoff_seconds", max_backoff_seconds)
    bound.setdefault("recovery_on_success", recovery_on_success)

    kwargs: dict[str, Any] = {}
    # 严格只传构造器签名显式声明的 + 在 bound 里有值的参数
    # 不在构造器签名里的 bound 项（如 weather_api）不会被传给不需要它的 Service
    for param_name in sig.parameters:
        if param_name in ("self", "name"):
            continue
        if param_name in bound:
            kwargs[param_name] = bound[param_name]

    if params:
        has_schema = getattr(cls, "params_schema", None) is not None
        has_var_kw = any(
            item.kind is inspect.Parameter.VAR_KEYWORD
            for item in sig.parameters.values()
        )
        unknown: list[str] = []
        for key, value in params.items():
            if key in ("self", "name"):
                continue
            if key in kwargs or key in sig.parameters or has_schema or has_var_kw:
                kwargs[key] = value
            else:
                unknown.append(key)
        if unknown:
            raise ParamContractError(
                f"{cls.__name__} 不接受配置参数 {sorted(unknown)}；"
                "请改 config/tasks/<task>.json 或给任务补 params_schema"
            )
    return kwargs


def construct_service(
    descriptor: ServiceDescriptor,
    *,
    stop_timeout: float = 10.0,
    max_backoff_seconds: float = 30.0,
    recovery_on_success: bool = True,
    extra_deps: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
) -> ThreadService:
    """按构造器签名反射注入依赖，创建服务实例。"""
    kwargs = build_service_kwargs(
        descriptor.cls,
        stop_timeout=stop_timeout,
        max_backoff_seconds=max_backoff_seconds,
        recovery_on_success=recovery_on_success,
        extra_deps=extra_deps,
        params=params,
    )
    return descriptor.cls(**kwargs)
