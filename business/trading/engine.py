"""纯函数式规则评估；不碰 I/O，便于单测和延迟控制。"""

from __future__ import annotations

import uuid

from task_engine.core.events import utc_ms_now

from .models import OrderIntent, Rule, Tick


def evaluate(rule: Rule, tick: Tick) -> OrderIntent | None:
    """按 tick 评估一条规则；触发时返回订单指令，并更新规则水位。"""
    price = tick.price
    if price <= 0:
        return None

    if rule.side == "long":
        if rule.trailing_distance is not None:
            rule.high_watermark = max(rule.high_watermark or rule.entry_price, price)
        if rule.stop_loss is not None and price <= rule.stop_loss:
            return _intent(rule, tick, "stop_loss", "sell")
        if (
            rule.trailing_distance is not None
            and rule.high_watermark is not None
            and price <= rule.high_watermark - rule.trailing_distance
        ):
            return _intent(rule, tick, "trailing_stop", "sell")
        if rule.take_profit is not None and price >= rule.take_profit:
            return _intent(rule, tick, "take_profit", "sell")
    else:
        if rule.trailing_distance is not None:
            rule.low_watermark = min(rule.low_watermark or rule.entry_price, price)
        if rule.stop_loss is not None and price >= rule.stop_loss:
            return _intent(rule, tick, "stop_loss", "buy")
        if (
            rule.trailing_distance is not None
            and rule.low_watermark is not None
            and price >= rule.low_watermark + rule.trailing_distance
        ):
            return _intent(rule, tick, "trailing_stop", "buy")
        if rule.take_profit is not None and price <= rule.take_profit:
            return _intent(rule, tick, "take_profit", "buy")
    return None


def _intent(rule: Rule, tick: Tick, reason: str, side: str) -> OrderIntent:
    return OrderIntent(
        intent_id=uuid.uuid4().hex,
        rule_id=rule.rule_id,
        account=rule.account,
        symbol=rule.symbol,
        side=side,
        qty=rule.qty,
        order_type="market",
        reason=reason,
        trigger_price=tick.price,
        ts_engine=utc_ms_now(),
        ts_exchange=tick.ts_exchange,
    )
