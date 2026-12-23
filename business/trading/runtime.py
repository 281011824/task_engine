"""交易运行时：加载规则、消费 tick、触发下单、异步保存状态。"""

from __future__ import annotations

import logging
import threading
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
    ) -> None:
        self._lock = threading.RLock()
        self._publish = publish or (lambda account, payload: None)
        self._tick_observer = tick_observer
        self._store = RuleStore(rules_path)
        self._rules: dict[str, Rule] = {}
        self._by_symbol: dict[str, list[str]] = {}
        self._last_price: dict[str, tuple[float, str]] = {}
        self._halted = False
        self._halt_reason = ""
        self._feed_status = "disabled" if not enable_feed else "idle"
        self.ticks = 0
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
        """由行情线程调用；评估在同一线程内串行完成，保证顺序确定。"""
        fatal_reason = ""
        with self._lock:
            self.ticks += 1
            self._last_price[tick.symbol] = (tick.price, tick.ts_engine)
            if not self._halted:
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
                        fatal_reason = "order queue full"
                        break
                    rule.status = "triggered"
                    rule.triggered_at = intent.ts_engine
                    rule.trigger_reason = intent.reason
                    self._by_symbol[tick.symbol].remove(rule_id)
                    self.decisions += 1
                    self._dirty.set()
        if self._tick_observer is not None:
            try:
                self._tick_observer(tick)
            except Exception:
                log.exception("tick observer failed")
        if fatal_reason:
            self.halt(fatal_reason)

    # ------------------------------------------------------------ 内部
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

    def _save_now(self) -> None:
        with self._lock:
            snapshot = [rule.to_dict() for rule in self._rules.values()]
        try:
            self._store.save([Rule.from_dict(item) for item in snapshot])
        except OSError as exc:
            self.state_save_errors += 1
            log.error("trading state save failed: %s", exc)
