"""任务参数契约：用 dataclass 声明入参，在构造/注册阶段一次性校验。

用法::

    from dataclasses import dataclass
    from task_engine import TaskParams

    @dataclass(frozen=True)
    class ImageProcParams(TaskParams):
        threshold: int | None = None
        interval: float = 15.0

        def __post_init__(self) -> None:
            if self.interval <= 0:
                raise ValueError("interval must be > 0")

    class ImageProcTask(ThreadService):
        params_schema = ImageProcParams

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.interval = self.params.interval

校验失败统一抛 :class:`ParamContractError`（``ValueError`` 子类），
APIServer 会把它映射为 HTTP 400，而不是等到运行期才炸。
"""

from __future__ import annotations

import logging
import types
from collections.abc import Mapping
from dataclasses import MISSING, dataclass, fields
from typing import Any, Union, get_args, get_origin, get_type_hints

logger = logging.getLogger(__name__)


class ParamContractError(ValueError):
    """任务参数与声明契约不一致（未知参数 / 缺参 / 类型错误）。"""


@dataclass(frozen=True)
class TaskParams:
    """任务参数基类；子类用 dataclass 字段声明可接受的参数。"""

    def as_dict(self) -> dict[str, Any]:
        """返回参数快照，便于写日志 / 写入 last_result。"""
        return {field.name: getattr(self, field.name) for field in fields(self)}


def _type_name(expected: Any) -> str:
    if isinstance(expected, type):
        return expected.__name__
    return str(expected).replace("typing.", "")


def _check_type(name: str, value: Any, expected: Any) -> Any:
    """按注解校验单个参数；float 接受 int（并归一化为 float），其余严格匹配。"""
    if expected is Any:
        return value

    origin = get_origin(expected)
    if origin in (Union, types.UnionType):
        options = get_args(expected)
        if value is None:
            if type(None) in options:
                return None
            raise ParamContractError(
                f"parameter '{name}' must be {_type_name(expected)}, got None"
            )
        for option in options:
            if option is type(None):
                continue
            try:
                return _check_type(name, value, option)
            except ParamContractError:
                logger.debug(
                    "params: value for %s does not match union member %s; try next",
                    name,
                    option,
                )
                continue
        raise ParamContractError(
            f"parameter '{name}' must be {_type_name(expected)}, "
            f"got {type(value).__name__} ({value!r})"
        )

    if value is None:
        raise ParamContractError(
            f"parameter '{name}' must be {_type_name(expected)}, got None"
        )
    if expected is bool:
        if isinstance(value, bool):
            return value
    elif expected is int:
        # bool 是 int 的子类，必须显式排除，否则 True 会被当成 1
        if isinstance(value, int) and not isinstance(value, bool):
            return value
    elif expected is float:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    elif expected is str:
        if isinstance(value, str):
            return value
    elif origin in (list, dict, tuple, set):
        if isinstance(value, origin):
            return value
    elif isinstance(expected, type) and isinstance(value, expected):
        return value

    raise ParamContractError(
        f"parameter '{name}' must be {_type_name(expected)}, "
        f"got {type(value).__name__} ({value!r})"
    )


def build_params(schema: type[TaskParams], values: Mapping[str, Any]) -> TaskParams:
    """按 ``schema`` 校验并构造参数对象。

    - 未知参数直接报错，并列出可用参数（避免拼写错误被静默忽略）
    - 未传且有默认值的字段走默认值；无默认值则报缺参
    - 类型检查遵循 ``get_type_hints``，支持 ``X | None``
    """
    declared = {field.name: field for field in fields(schema)}
    unknown = sorted(set(values) - set(declared))
    if unknown:
        allowed = ", ".join(sorted(declared)) or "(none)"
        raise ParamContractError(
            f"unknown parameter(s): {', '.join(unknown)}; allowed: {allowed}"
        )

    hints = get_type_hints(schema)
    cleaned: dict[str, Any] = {}
    missing: list[str] = []
    for name, field in declared.items():
        if name in values:
            value = values[name]
        elif field.default is not MISSING:
            value = field.default
        elif field.default_factory is not MISSING:
            value = field.default_factory()
        else:
            missing.append(name)
            continue
        cleaned[name] = _check_type(name, value, hints.get(name, Any))

    if missing:
        raise ParamContractError(
            f"missing required parameter(s): {', '.join(sorted(missing))}"
        )
    return schema(**cleaned)
