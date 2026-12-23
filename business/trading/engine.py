"""纯函数式规则评估；不碰 I/O，便于单测和延迟控制。"""

from __future__ import annotations

import hashlib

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
        intent_id=intent_id_for(rule, reason),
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


def intent_id_for(rule: Rule, reason: str) -> str:
    """确定性幂等键：同一规则实例、同一触发原因、同一重发次数永远得到同一个 ID。

    规则是「触发一次即转 triggered」的状态机，因此 (rule_id, created_at, reason)
    在一次持仓生命周期内唯一；键里不能掺 tick 时间戳，否则崩溃重放会生成新 ID，
    券商侧 client_order_id 去重随即失效。`created_at` 保证「删掉同名规则再新建」
    不会与旧规则的键撞车（否则新单会被当成重放静默丢弃）。

    `rearm_count` 是唯一允许改变键的运维动作：`rearm_rule()` 自增它，复位后的
    规则才会生成新键并真正重发；否则「已成功发出」的单复位后会被执行器去重
    窗口当成重放静默吞掉（规则转 triggered，但没有任何订单发出）。
    """
    raw = f"{rule.rule_id}|{rule.created_at}|{reason}|{rule.rearm_count}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]
