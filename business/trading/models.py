"""交易热路径的数据模型与输入校验。"""

from __future__ import annotations

import uuid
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
    if number <= 0:
        raise ValueError(f"{name} must be > 0, got {number}")
    return number


def parse_rule(payload: dict[str, Any]) -> Rule:
    """校验并构造规则；错误信息直接暴露给调用方（API 400）。"""
    if not isinstance(payload, dict):
        raise TypeError("rule payload must be an object")
    symbol = str(payload.get("symbol") or "").strip()
    if not symbol:
        raise ValueError("symbol is required")
    account = str(payload.get("account") or "default").strip()
    side = str(payload.get("side") or "").lower()
    if side not in _SIDES:
        raise ValueError(f"side must be one of {list(_SIDES)}")
    qty = _positive(payload.get("qty"), "qty")
    entry_price = _positive(payload.get("entry_price"), "entry_price")

    stop_loss = payload.get("stop_loss")
    take_profit = payload.get("take_profit")
    trailing = payload.get("trailing_distance")
    stop_loss = _positive(stop_loss, "stop_loss") if stop_loss is not None else None
    take_profit = (
        _positive(take_profit, "take_profit") if take_profit is not None else None
    )
    trailing = (
        _positive(trailing, "trailing_distance") if trailing is not None else None
    )
    if stop_loss is None and take_profit is None and trailing is None:
        raise ValueError(
            "need at least one of stop_loss / take_profit / trailing_distance"
        )

    if side == "long":
        if stop_loss is not None and stop_loss >= entry_price:
            raise ValueError("long stop_loss must be below entry_price")
        if take_profit is not None and take_profit <= entry_price:
            raise ValueError("long take_profit must be above entry_price")
    else:
        if stop_loss is not None and stop_loss <= entry_price:
            raise ValueError("short stop_loss must be above entry_price")
        if take_profit is not None and take_profit >= entry_price:
            raise ValueError("short take_profit must be below entry_price")

    return Rule(
        rule_id=str(payload.get("rule_id") or uuid.uuid4().hex),
        account=account,
        symbol=symbol,
        side=side,
        qty=qty,
        entry_price=entry_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        trailing_distance=trailing,
        high_watermark=entry_price if side == "long" and trailing else None,
        low_watermark=entry_price if side == "short" and trailing else None,
    )
