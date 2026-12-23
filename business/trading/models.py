"""交易热路径的数据模型与输入校验。"""

from __future__ import annotations

import math
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

from task_engine.core.events import utc_ms_now

_SIDES = ("long", "short")


@dataclass(frozen=True)
class Tick:
    symbol: str
    price: float
    ts_engine: str
    # 交易所时间戳允许 str（ISO-8601）或 int/float（epoch 秒/毫秒）：
    # 不同行情源混用是常态，归一比较放在 runtime 里做。
    ts_exchange: str | int | float | None = None
    source: str = "live"


@dataclass
class Rule:
    """一条持仓风控规则；rule_id 也是幂等键的一部分。"""

    rule_id: str
    account: str
    symbol: str
    side: str
    qty: float
    entry_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    trailing_distance: float | None = None
    status: str = "active"
    high_watermark: float | None = None
    low_watermark: float | None = None
    triggered_at: str | None = None
    trigger_reason: str | None = None
    # 运维 rearm 的次数：参与 intent_id，保证「已成功发出」的单复位后能真正重发
    rearm_count: int = 0
    created_at: str = field(default_factory=utc_ms_now)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Rule:
        return cls(
            **{key: data[key] for key in cls.__dataclass_fields__ if key in data}
        )


@dataclass(frozen=True)
class OrderIntent:
    intent_id: str
    rule_id: str
    account: str
    symbol: str
    side: str
    qty: float
    order_type: str
    reason: str
    trigger_price: float
    ts_engine: str
    ts_exchange: str | int | float | None = None

    @property
    def client_order_id(self) -> str:
        """券商侧幂等键：同一 intent 重发不会产生第二笔订单。"""
        return self.intent_id

    def to_dict(self, *, dry_run: bool) -> dict[str, Any]:
        return {**asdict(self), "client_order_id": self.intent_id, "dry_run": dry_run}


def _positive(value: Any, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    # inf / nan 必须单独拦：`inf <= 0` 为 False 能穿过下界校验，而
    # `entry_price=inf` 会让偏离闸门恒为 False（abs(p-inf)/inf 是 nan），
    # 等于把该规则之下的价格校验整个关掉。
    if not math.isfinite(number):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    if number <= 0:
        raise ValueError(f"{name} must be > 0, got {number}")
    return number


def _optional_number(payload: dict[str, Any], key: str) -> float | None:
    raw = payload.get(key)
    return None if raw is None else _positive(raw, key)


def _symbol(payload: dict[str, Any]) -> str:
    symbol = str(payload.get("symbol") or "").strip()
    if not symbol:
        raise ValueError("symbol is required")
    return symbol


def _side(payload: dict[str, Any]) -> str:
    side = str(payload.get("side") or "").lower()
    if side not in _SIDES:
        raise ValueError(f"side must be one of {list(_SIDES)}")
    return side


# 止损/止盈相对入场价的方向：用数据描述四条约束，避免四份 if 分叉。
# key=(side, kind)，value=(比较函数, 错误信息)。
_BAND_CHECKS: dict[tuple[str, str], tuple[Callable[[float, float], bool], str]] = {
    ("long", "stop_loss"): (
        lambda value, entry: value < entry,
        "long stop_loss must be below entry_price",
    ),
    ("long", "take_profit"): (
        lambda value, entry: value > entry,
        "long take_profit must be above entry_price",
    ),
    ("short", "stop_loss"): (
        lambda value, entry: value > entry,
        "short stop_loss must be above entry_price",
    ),
    ("short", "take_profit"): (
        lambda value, entry: value < entry,
        "short take_profit must be below entry_price",
    ),
}


def _check_band(side: str, kind: str, value: float | None, entry_price: float) -> None:
    if value is None:
        return
    ok, message = _BAND_CHECKS[(side, kind)]
    if not ok(value, entry_price):
        raise ValueError(message)


def parse_rule(payload: dict[str, Any]) -> Rule:
    """校验并构造规则；错误信息直接暴露给调用方（API 400）。

    规则解析是资金边界：字段与方向约束都集中在这里，单测逐条固化。
    """
    if not isinstance(payload, dict):
        raise TypeError("rule payload must be an object")
    side = _side(payload)
    entry_price = _positive(payload.get("entry_price"), "entry_price")
    stop_loss = _optional_number(payload, "stop_loss")
    take_profit = _optional_number(payload, "take_profit")
    trailing = _optional_number(payload, "trailing_distance")
    if stop_loss is None and take_profit is None and trailing is None:
        raise ValueError(
            "need at least one of stop_loss / take_profit / trailing_distance"
        )
    _check_band(side, "stop_loss", stop_loss, entry_price)
    _check_band(side, "take_profit", take_profit, entry_price)

    return Rule(
        rule_id=str(payload.get("rule_id") or uuid.uuid4().hex),
        account=str(payload.get("account") or "default").strip(),
        symbol=_symbol(payload),
        side=side,
        qty=_positive(payload.get("qty"), "qty"),
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        trailing_distance=trailing,
        high_watermark=entry_price if side == "long" and trailing else None,
        low_watermark=entry_price if side == "short" and trailing else None,
    )
