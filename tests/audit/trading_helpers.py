"""交易运行时构造辅助：审计脚本共用，避免四个脚本各写一份。

这是审计包里唯一 import 业务层的模块；`common.py` 保持纯标准库，
因此门禁逻辑可以在没有 redis 依赖的环境里被单测。
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from task_engine.business.trading.models import OrderIntent, Rule, Tick
from task_engine.business.trading.runtime import TradingRuntime
from task_engine.business.trading.store import RuleStore
from task_engine.core.events import utc_ms_now

PublishFn = Callable[[str, dict[str, Any]], None]
ObserverFn = Callable[[Tick], None]


def make_rule(
    rule_id: str = "r1",
    symbol: str = "AAA",
    *,
    stop_loss: float = 95.0,
    take_profit: float = 200.0,
) -> Rule:
    """构造一条多头止损规则（入场价固定 100，便于计算触发点）。"""
    return Rule(
        rule_id=rule_id,
        account="acc",
        symbol=symbol,
        side="long",
        qty=1.0,
        entry_price=100.0,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )


def make_rules(
    n: int,
    symbol: str = "AAA",
    *,
    stop_loss: float = 50.0,
    symbol_prefix: str | None = None,
) -> list[Rule]:
    """批量构造规则；`symbol_prefix` 非空时每条规则落在不同 symbol 上。"""
    rules: list[Rule] = []
    for i in range(n):
        sym = f"{symbol_prefix}{i}" if symbol_prefix else symbol
        rules.append(make_rule(f"r{i}", sym, stop_loss=stop_loss))
    return rules


def make_tick(
    price: float = 100.0,
    symbol: str = "AAA",
    ts_engine: str = "2026-01-01T00:00:00.000Z",
    ts_exchange: str | None = None,
) -> Tick:
    """构造行情 tick；默认用固定时间戳，保证重放确定性。"""
    return Tick(
        symbol=symbol, price=price, ts_engine=ts_engine, ts_exchange=ts_exchange
    )


def make_runtime(
    state_path: str,
    rules: list[Rule],
    *,
    publish: PublishFn | None = None,
    observer: ObserverFn | None = None,
    max_queue: int = 1000,
    max_per_second: float = 50.0,
    dry_run: bool = True,
    enable_feed: bool = False,
    redis_url: str = "redis://127.0.0.1:1/0",
    tick_channel: str = "audit:ticks",
    snapshot_prefix: str = "audit:last:",
    order_stream: str = "audit:orders",
    price_deviation_pct: float | None = 30.0,
    feed_silence_halt_seconds: float | None = None,
) -> TradingRuntime:
    """落盘规则并启动运行时（不连真实 Redis，feed 默认关闭）。"""
    RuleStore(state_path).save(rules)
    runtime = TradingRuntime(
        rules_path=state_path,
        redis_url=redis_url,
        tick_channel=tick_channel,
        snapshot_prefix=snapshot_prefix,
        order_stream=order_stream,
        dry_run=dry_run,
        enable_feed=enable_feed,
        max_queue=max_queue,
        max_per_second=max_per_second,
        publish=publish or (lambda account, payload: None),
        tick_observer=observer,
        price_deviation_pct=price_deviation_pct,
        feed_silence_halt_seconds=feed_silence_halt_seconds,
    )
    runtime.start()
    return runtime


def make_intent(intent_id: str = "i1", rule_id: str = "r1") -> OrderIntent:
    """构造一条止损市价单意图。"""
    return OrderIntent(
        intent_id=intent_id,
        rule_id=rule_id,
        account="acc",
        symbol="AAA",
        side="sell",
        qty=1.0,
        order_type="market",
        reason="stop_loss",
        trigger_price=94.0,
        ts_engine=utc_ms_now(),
    )
