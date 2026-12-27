"""交易业务扩展：只在加载本扩展时才向核心注册规则/行情/订单能力。"""

from __future__ import annotations

import argparse
import logging
import os
from typing import Any

from task_engine.core.extensions import Extension, ExtensionContext

from .api import ORDER_TOPIC, TICK_TOPIC, register_routes
from .order_stream import OrderStreamPolicy
from .runtime import TradingRuntime

log = logging.getLogger(__name__)


def _optional_positive(value: float | None) -> float | None:
    """CLI 用 `<=0` 表示「关闭」；转成运行时约定的 None，避免两套语义。"""
    if value is None or value <= 0:
        return None
    return value


def _optional_positive_int(value: int | None) -> int | None:
    if value is None or value <= 0:
        return None
    return value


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
            "--trading-order-stream-archive",
            default=None,
            help="订单归档 Stream（默认 <order-stream>:archive）",
        )
        parser.add_argument(
            "--trading-order-stream-archive-maxlen",
            type=int,
            default=0,
            help="归档 Stream 最大长度；<=0 表示不设上限（归档保留由外部备份负责）",
        )
        parser.add_argument(
            "--trading-order-stream-warn-entries",
            type=int,
            default=100_000,
            help="订单流长度告警阈值（默认 100000）",
        )
        parser.add_argument(
            "--trading-order-stream-critical-entries",
            type=int,
            default=500_000,
            help="订单流长度严重告警阈值（默认 500000）",
        )
        parser.add_argument(
            "--trading-order-stream-warn-pending",
            type=int,
            default=1_000,
            help="订单流总 PENDING 告警阈值（默认 1000）",
        )
        parser.add_argument(
            "--trading-order-stream-critical-pending",
            type=int,
            default=10_000,
            help="订单流总 PENDING 严重告警阈值（默认 10000）",
        )
        parser.add_argument(
            "--trading-order-stream-warn-age-seconds",
            type=float,
            default=3600.0,
            help="最老消息年龄告警阈值（秒，默认 3600）",
        )
        parser.add_argument(
            "--trading-order-stream-critical-age-seconds",
            type=float,
            default=21600.0,
            help="最老消息年龄严重告警阈值（秒，默认 21600）",
        )
        parser.add_argument(
            "--trading-order-stream-warn-memory-mb",
            type=float,
            default=256.0,
            help="订单流内存水位告警阈值（MB，默认 256）",
        )
        parser.add_argument(
            "--trading-order-stream-critical-memory-mb",
            type=float,
            default=1024.0,
            help="订单流内存水位严重告警阈值（MB，默认 1024）",
        )
        parser.add_argument(
            "--trading-order-stream-sample-interval",
            type=float,
            default=10.0,
            help="订单流容量采样间隔（秒，默认 10）",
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
        parser.add_argument(
            "--trading-price-deviation-pct",
            type=float,
            default=30.0,
            help="脏价格闸门阈值（相对上一价的偏离百分比，默认 30；<=0 表示关闭）",
        )
        parser.add_argument(
            "--trading-feed-silence-seconds",
            type=float,
            default=None,
            help="行情静默刹车阈值（秒）；缺省关闭，非交易时段不会误刹",
        )
        parser.add_argument(
            "--trading-rebaseline-ticks",
            type=int,
            default=3,
            help="连续多少个一致的异常价视为行情换档并重设基线（默认 3；0 关闭）",
        )
        parser.add_argument(
            "--trading-rebaseline-min-seconds",
            type=float,
            default=3.0,
            help="换档所需的最短持续时间（秒）；默认 3，0 表示只按条数判定",
        )
        parser.add_argument(
            "--trading-rebaseline-max-move-pct",
            type=float,
            default=50.0,
            help="换档允许相对现基线的最大变动（%%）；默认 50，<=0 表示不限制",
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

        order_stream_policy = OrderStreamPolicy(
            stream=args.trading_order_stream,
            archive_stream=getattr(args, "trading_order_stream_archive", None),
            archive_maxlen=_optional_positive_int(
                getattr(args, "trading_order_stream_archive_maxlen", 0)
            ),
            warn_entries=getattr(args, "trading_order_stream_warn_entries", 100_000),
            critical_entries=getattr(
                args, "trading_order_stream_critical_entries", 500_000
            ),
            warn_pending=getattr(args, "trading_order_stream_warn_pending", 1_000),
            critical_pending=getattr(
                args, "trading_order_stream_critical_pending", 10_000
            ),
            warn_age_seconds=getattr(
                args, "trading_order_stream_warn_age_seconds", 3600.0
            ),
            critical_age_seconds=getattr(
                args, "trading_order_stream_critical_age_seconds", 21600.0
            ),
            warn_memory_bytes=int(
                getattr(args, "trading_order_stream_warn_memory_mb", 256.0)
                * 1024
                * 1024
            ),
            critical_memory_bytes=int(
                getattr(args, "trading_order_stream_critical_memory_mb", 1024.0)
                * 1024
                * 1024
            ),
            sample_interval_seconds=getattr(
                args, "trading_order_stream_sample_interval", 10.0
            ),
        )
        self._runtime = TradingRuntime(
            rules_path=state_path,
            redis_url=redis_url,
            tick_channel=args.trading_channel,
            snapshot_prefix=args.trading_snapshot_prefix,
            order_stream=args.trading_order_stream,
            order_stream_policy=order_stream_policy,
            dry_run=not args.trading_live,
            max_per_second=args.trading_max_order_rate,
            publish=publish_order_event,
            tick_observer=observe_tick,
            price_deviation_pct=_optional_positive(args.trading_price_deviation_pct),
            feed_silence_halt_seconds=_optional_positive(
                args.trading_feed_silence_seconds
            ),
            price_rebaseline_ticks=args.trading_rebaseline_ticks,
            price_rebaseline_min_seconds=_optional_positive(
                args.trading_rebaseline_min_seconds
            ),
            price_rebaseline_max_move_pct=_optional_positive(
                args.trading_rebaseline_max_move_pct
            ),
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

    def metrics(self) -> str:
        if self._runtime is None:
            return ""
        return self._runtime.order_stream_metrics()


EXPORT = TradingExtension
