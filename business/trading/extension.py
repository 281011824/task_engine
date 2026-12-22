"""交易业务扩展：只在加载本扩展时才向核心注册规则/行情/订单能力。"""

from __future__ import annotations

import argparse
import logging
import os
from typing import Any

from task_engine.core.extensions import Extension, ExtensionContext

from .api import ORDER_TOPIC, TICK_TOPIC, register_routes
from .runtime import TradingRuntime

log = logging.getLogger(__name__)


class TradingExtension(Extension):
    name = "trading"

    def __init__(self) -> None:
        self._runtime: TradingRuntime | None = None

    def register_cli(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--trading-redis-url",
            default=None,
            help="行情/订单 Redis URL（默认复用 --redis-url）",
        )
        parser.add_argument(
            "--trading-channel",
            default="md:ticks",
            help="行情 Pub/Sub 频道（默认 md:ticks）",
        )
        parser.add_argument(
            "--trading-snapshot-prefix",
            default="md:last:",
            help="最新行情快照 key 前缀（默认 md:last:）",
        )
        parser.add_argument(
            "--trading-order-stream",
            default="trading:orders",
            help="订单指令 Redis Stream（默认 trading:orders）",
        )
        parser.add_argument(
            "--trading-state",
            default=None,
            help="规则状态文件（默认 <state-dir>/trading_state.json）",
        )
        parser.add_argument(
            "--trading-live",
            action="store_true",
            help="真实下单；缺省 dry-run，只发决策事件",
        )
        parser.add_argument(
            "--trading-max-order-rate",
            type=float,
            default=50.0,
            help="每秒最大下单指令数（默认 50）",
        )

    def register_routes(self, ctx: ExtensionContext) -> None:
        register_routes(
            ctx.routes,
            get_runtime=lambda: self._runtime,
            bus=ctx.event_bus,
            stop_event=ctx.stop_event,
        )

    def start(self, ctx: ExtensionContext) -> None:
        args = ctx.args
        redis_url = (
            getattr(args, "trading_redis_url", None)
            or getattr(args, "redis_url", None)
            or "redis://127.0.0.1:6379/0"
        )
        state_path = getattr(args, "trading_state", None) or os.path.join(
            ctx.state_dir, "trading_state.json"
        )
        bus = ctx.event_bus
        bus.register_topic(TICK_TOPIC, history=256, max_subscribers=64)
        bus.register_topic(ORDER_TOPIC, history=1000, max_subscribers=256)

        def publish_order_event(account: str, payload: dict[str, Any]) -> None:
            bus.publish(ORDER_TOPIC, payload, key=account)

        def observe_tick(tick) -> None:
            bus.publish(
                TICK_TOPIC,
                {
                    "symbol": tick.symbol,
                    "price": tick.price,
                    "ts_engine": tick.ts_engine,
                    "ts_exchange": tick.ts_exchange,
                    "source": tick.source,
                },
                key=tick.symbol,
            )

        self._runtime = TradingRuntime(
            rules_path=state_path,
            redis_url=redis_url,
            tick_channel=args.trading_channel,
            snapshot_prefix=args.trading_snapshot_prefix,
            order_stream=args.trading_order_stream,
            dry_run=not args.trading_live,
            max_per_second=args.trading_max_order_rate,
            publish=publish_order_event,
            tick_observer=observe_tick,
        )
        self._runtime.start()
        log.info(
            "trading extension started: topic=%s stream=%s dry_run=%s",
            args.trading_channel,
            args.trading_order_stream,
            not args.trading_live,
        )

    def stop(self) -> None:
        if self._runtime is not None:
            self._runtime.stop()
            self._runtime = None

    def status(self) -> dict[str, Any]:
        if self._runtime is None:
            return {"name": self.name, "running": False}
        return {"name": self.name, "running": True, "trading": self._runtime.state()}


EXPORT = TradingExtension
