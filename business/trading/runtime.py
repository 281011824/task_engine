"""交易运行时：加载规则、消费 tick、触发下单、异步保存状态。"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from task_engine.core.events import utc_ms_now

from .engine import evaluate
from .executor import OrderExecutor
from .feed import RedisTickFeed
from .models import Rule, Tick, parse_rule
from .store import RuleStore

log = logging.getLogger(__name__)


class TradingRuntime:
    """单线程评估 + 有界下单队列；所有对外方法线程安全。"""

    def __init__(
        self,
        *,
        rules_path: str,
        redis_url: str,
        tick_channel: str,
        snapshot_prefix: str,
        order_stream: str,
        dry_run: bool = True,
        enable_feed: bool = True,
        max_queue: int = 1000,
        max_per_second: float = 50.0,
        publish: Callable[[str, dict[str, Any]], None] | None = None,
        tick_observer: Callable[[Tick], None] | None = None,
        price_deviation_pct: float | None = 30.0,
        feed_silence_halt_seconds: float | None = None,
    ) -> None:
        if price_deviation_pct is not None and price_deviation_pct <= 0:
            raise ValueError("price_deviation_pct must be > 0 or None")
        if feed_silence_halt_seconds is not None and feed_silence_halt_seconds <= 0:
            raise ValueError("feed_silence_halt_seconds must be > 0 or None")
        self._lock = threading.RLock()
        self._publish = publish or (lambda account, payload: None)
        self._tick_observer = tick_observer
        self._store = RuleStore(rules_path)
        self._rules: dict[str, Rule] = {}
        self._by_symbol: dict[str, list[str]] = {}
        self._last_price: dict[str, tuple[float, str]] = {}
        self._last_exchange_ts: dict[str, str] = {}
        self._price_deviation_pct = price_deviation_pct
        self._feed_silence_halt_seconds = feed_silence_halt_seconds
        self._started_monotonic: float | None = None
        self._last_tick_monotonic: float | None = None
        self._halted = False
        self._halt_reason = ""
        self._feed_status = "disabled" if not enable_feed else "idle"
        self.ticks = 0
        self.ticks_snapshot = 0
        self.ticks_out_of_order = 0
        self.ticks_price_anomaly = 0
        self.decisions = 0
        self.state_save_errors = 0

        self._executor = OrderExecutor(
            redis_url=redis_url,
            stream=order_stream,
            dry_run=dry_run,
            publish=self._publish_event,
            on_fatal=self.halt,
            max_queue=max_queue,
            max_per_second=max_per_second,
        )
        self._feed: RedisTickFeed | None = None
        if enable_feed:
            self._feed = RedisTickFeed(
                redis_url=redis_url,
                channel=tick_channel,
                snapshot_prefix=snapshot_prefix,
                symbols=self._symbols,
                on_tick=self.on_tick,
                on_status=self._set_feed_status,
            )
        self._dirty = threading.Event()
        self._saver_stop = threading.Event()
        self._saver: threading.Thread | None = None

    # ------------------------------------------------------------ 生命周期
    def start(self) -> None:
        self._started_monotonic = time.monotonic()
        try:
            loaded = self._store.load()
        except Exception as exc:  # noqa: BLE001 — 状态损坏时刹车，而不是拖垮引擎
            log.critical("trading state load failed: %s", exc)
            self._halted = True
            self._halt_reason = f"state load failed: {type(exc).__name__}"
            loaded = []
        with self._lock:
            for rule in loaded:
                self._rules[rule.rule_id] = rule
                if rule.status == "active":
                    self._by_symbol.setdefault(rule.symbol, []).append(rule.rule_id)
        self._executor.start()
        self._saver = threading.Thread(
            target=self._saver_loop, name="trading-saver", daemon=True
        )
        self._saver.start()
        if self._feed is not None:
            self._feed.start()
        log.info(
            "trading runtime started: rules=%d feed=%s dry_run=%s halted=%s",
            len(self._rules),
            bool(self._feed),
            self._executor.dry_run,
            self._halted,
        )

    def stop(self) -> None:
        if self._feed is not None:
            self._feed.stop()
        self._executor.stop()
        self._saver_stop.set()
        self._dirty.set()
        if self._saver is not None:
            self._saver.join(2.0)
        self._save_now()
        log.info("trading runtime stopped")

    # ------------------------------------------------------------ 规则管理
    def add_rule(self, payload: dict[str, Any]) -> Rule:
        rule = parse_rule(payload)
        with self._lock:
            if rule.rule_id in self._rules:
                raise ValueError(f"rule already exists: {rule.rule_id}")
            self._rules[rule.rule_id] = rule
            self._by_symbol.setdefault(rule.symbol, []).append(rule.rule_id)
            try:
                self._store.save(list(self._rules.values()))
            except OSError as exc:
                self.state_save_errors += 1
                log.error("trading state save failed: %s", exc)
        log.info("rule added: %s %s %s", rule.rule_id, rule.symbol, rule.side)
        return rule

    def delete_rule(self, rule_id: str) -> bool:
        with self._lock:
            rule = self._rules.pop(rule_id, None)
            if rule is None:
                return False
            self._by_symbol[rule.symbol] = [
                item for item in self._by_symbol.get(rule.symbol, []) if item != rule_id
            ]
            try:
                self._store.save(list(self._rules.values()))
            except OSError as exc:
                self.state_save_errors += 1
                log.error("trading state save failed: %s", exc)
        log.info("rule deleted: %s", rule_id)
        return True

    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            return [rule.to_dict() for rule in self._rules.values()]

    def halt(self, reason: str) -> None:
        with self._lock:
            if self._halted:
                return
            self._halted = True
            self._halt_reason = reason
        log.critical("TRADING HALTED: %s", reason)

    def resume(self) -> None:
        with self._lock:
            self._halted = False
            self._halt_reason = ""
        # 重新武装刹车：否则本次 resume 之后通道再坏也不会二次刹车（fail-open）
        self._executor.rearm()
        log.warning("trading resumed by operator")

    def state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "halted": self._halted,
                "halt_reason": self._halt_reason,
                "dry_run": self._executor.dry_run,
                "rules_total": len(self._rules),
                "rules_active": sum(
                    1 for rule in self._rules.values() if rule.status == "active"
                ),
                "symbols": sorted(self._by_symbol),
                "last_price": {
                    symbol: {"price": price, "at": at}
                    for symbol, (price, at) in self._last_price.items()
                },
                "ticks": self.ticks,
                "ticks_snapshot": self.ticks_snapshot,
                "ticks_out_of_order": self.ticks_out_of_order,
                "ticks_price_anomaly": self.ticks_price_anomaly,
                "last_tick_age": self._last_tick_age(),
                "price_deviation_pct": self._price_deviation_pct,
                "feed_silence_halt_seconds": self._feed_silence_halt_seconds,
                "decisions": self.decisions,
                "orders_sent": self._executor.sent,
                "orders_failed": self._executor.failed,
                "orders_deduped": self._executor.deduped,
                "brake_armed": self._executor.brake_armed,
                "order_queue": self._executor.queue_depth,
                "feed_status": self._feed_status,
                "state_save_errors": self.state_save_errors,
            }

    # ------------------------------------------------------------ tick 入口
    def on_tick(self, tick: Tick) -> None:
        """由行情线程调用；评估在同一线程内串行完成，保证顺序确定。

        三类脏行情不进入规则评估：
        - `source="snapshot"`：断线恢复的陈旧快照只回填最新价，绝不下单；
        - `ts_exchange` 回退：迟到/乱序 tick 直接丢弃，绝不回退 `_last_price`；
        - 价格相对上一 tick（无历史时相对 `entry_price`）偏离超阈值：视为脏数据，
          丢弃并累加 `ticks_price_anomaly`，避免 `0.01` 这类 tick 触发市价单。
        """
        fatal_reason = ""
        with self._lock:
            self.ticks += 1
            self._last_tick_monotonic = time.monotonic()
            if self._exchange_ts_regressed(tick):
                self.ticks_out_of_order += 1
                log.warning(
                    "out-of-order tick dropped: %s price=%s ts_exchange=%s (last %s)",
                    tick.symbol,
                    tick.price,
                    tick.ts_exchange,
                    self._last_exchange_ts.get(tick.symbol),
                )
            else:
                previous = self._last_price.get(tick.symbol)
                if self._tick_price_is_anomalous(tick, previous):
                    self.ticks_price_anomaly += 1
                    log.warning(
                        "price anomaly dropped: %s price=%s previous=%s limit=%s%%",
                        tick.symbol,
                        tick.price,
                        previous[0] if previous is not None else None,
                        self._price_deviation_pct,
                    )
                else:
                    if tick.ts_exchange is not None:
                        self._last_exchange_ts[tick.symbol] = tick.ts_exchange
                    self._last_price[tick.symbol] = (tick.price, tick.ts_engine)
                    if tick.source == "snapshot":
                        self.ticks_snapshot += 1
                    elif not self._halted:
                        fatal_reason = self._evaluate_tick(tick)
        if self._tick_observer is not None:
            try:
                self._tick_observer(tick)
            except Exception:
                log.exception("tick observer failed")
        if fatal_reason:
            self.halt(fatal_reason)

    # ------------------------------------------------------------ 内部
    def _evaluate_tick(self, tick: Tick) -> str:
        """评估该 tick 命中的所有规则；返回刹车原因（正常为空串）。"""
        for rule_id in list(self._by_symbol.get(tick.symbol, ())):
            rule = self._rules.get(rule_id)
            if rule is None or rule.status != "active":
                continue
            intent = evaluate(rule, tick)
            if intent is None:
                continue
            # 先入队、后置状态：入队失败（队列满）时规则保持 active，
            # resume 后会用同一个确定性 intent_id 重新触发，不会丢单。
            if not self._executor.submit(intent):
                return "order queue full"
            rule.status = "triggered"
            rule.triggered_at = intent.ts_engine
            rule.trigger_reason = intent.reason
            self._by_symbol[tick.symbol].remove(rule_id)
            self.decisions += 1
            self._dirty.set()
        return ""

    def _tick_price_is_anomalous(
        self, tick: Tick, previous: tuple[float, str] | None
    ) -> bool:
        """价格是否离谱到不能参与判定（脏 tick 不得写入价格基线）。

        有历史价时相对历史价比较；首个 tick 没有历史价，则以该 symbol 上
        所有规则的 `entry_price` 为基准，且只有全部偏离超阈值才判定为脏——
        单条规则离场太远不应该让整条行情流被丢掉。
        """
        limit = self._price_deviation_pct
        if limit is None:
            return False
        if previous is not None and previous[0] > 0:
            return self._deviates(tick.price, previous[0], limit)
        references = self._entry_prices(tick.symbol)
        if not references:
            return False
        return all(self._deviates(tick.price, ref, limit) for ref in references)

    def _entry_prices(self, symbol: str) -> list[float]:
        prices: list[float] = []
        for rule_id in self._by_symbol.get(symbol, ()):
            rule = self._rules.get(rule_id)
            if rule is not None:
                prices.append(rule.entry_price)
        return prices

    @staticmethod
    def _deviates(price: float, reference: float, limit_pct: float) -> bool:
        if reference <= 0:
            return False
        return abs(price - reference) / reference * 100.0 > limit_pct

    def _exchange_ts_regressed(self, tick: Tick) -> bool:
        """交易所时间戳是否早于该 symbol 已见的最后一个。

        只比较字典序：provider 必须给同格式的 UTC ISO-8601 字符串；缺失
        `ts_exchange` 的 tick 跳过该检查（很多源只有接收时间）。
        """
        if tick.ts_exchange is None:
            return False
        last = self._last_exchange_ts.get(tick.symbol)
        return last is not None and tick.ts_exchange < last

    def _last_tick_age(self) -> float | None:
        if self._last_tick_monotonic is None:
            return None
        return round(time.monotonic() - self._last_tick_monotonic, 3)

    def _check_feed_silence(self) -> None:
        """行情静默看门狗：仅当启用 feed 且配置了阈值时生效。

        默认关闭（`feed_silence_halt_seconds=None`），否则非交易时段的正常
        静默会在开盘前就把引擎刹停。
        """
        limit = self._feed_silence_halt_seconds
        if limit is None or self._feed is None:
            return
        anchor = self._last_tick_monotonic
        if anchor is None:
            anchor = self._started_monotonic
        if anchor is None:
            return
        age = time.monotonic() - anchor
        if age >= limit:
            self.halt(f"feed silent for {age:.1f}s (limit {limit:.1f}s)")

    def _symbols(self) -> list[str]:
        with self._lock:
            return sorted(self._by_symbol)

    def _set_feed_status(self, status: str) -> None:
        self._feed_status = status

    def _publish_event(self, account: str, payload: dict[str, Any]) -> None:
        try:
            payload.setdefault("account", account)
            payload.setdefault("ts_engine", utc_ms_now())
            self._publish(account, payload)
        except Exception:
            log.exception("publish trading event failed")

    def _saver_loop(self) -> None:
        while not self._saver_stop.is_set():
            if self._dirty.wait(1.0):
                self._dirty.clear()
                self._save_now()
            self._check_feed_silence()

    def _save_now(self) -> None:
        with self._lock:
            snapshot = [rule.to_dict() for rule in self._rules.values()]
        try:
            self._store.save([Rule.from_dict(item) for item in snapshot])
        except OSError as exc:
            self.state_save_errors += 1
            log.error("trading state save failed: %s", exc)
