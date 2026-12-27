"""交易运行时：加载规则、消费 tick、触发下单、异步保存状态。"""

from __future__ import annotations

import copy
import logging
import math
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from task_engine.core.delivery import DeliveryJournal
from task_engine.core.events import utc_ms_now

from .engine import evaluate
from .executor import OrderExecutor
from .feed import RedisTickFeed
from .models import Rule, Tick, parse_rule
from .order_stream import (
    OrderStreamError,
    OrderStreamPolicy,
    OrderStreamRetention,
    render_order_stream_metrics,
)
from .store import RuleStore

log = logging.getLogger(__name__)

# 判定「连续异常价是否属于同一新档位」的容差：同一档位内波动不该超 2%。
_REBASELINE_SPREAD_PCT = 2.0

# 脏 tick 日志限流窗口：同类别同 symbol 每 N 秒最多一行，其余折叠成计数汇总。
# 闸门计数（/state 的 ticks_* ）才是可靠信号；日志只用于「看一眼发生了什么」。
_DIRTY_LOG_INTERVAL = 5.0

# 限流表的键上限（category:symbol）。全市场盯盘时 symbol 会持续轮换，
# 只增不减的字典是典型的长期运行缓慢膨胀；超过上限就整体重置，
# 代价只是各 symbol 多打一行日志，不影响计数与丢弃行为。
_DIRTY_LOG_KEYS_MAX = 4096


def _parse_ts(value: Any) -> float | None:
    """把交易所时间戳归一成 epoch 秒；无法解析返回 None。

    支持 ISO-8601（`Z` / `+08:00` 混用）与 int/float epoch（秒或毫秒）。
    必须归一后比较：直接按字符串字典序比 `...05Z` 与 `...+08:00` 会把
    同一时刻误判成乱序。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number / 1000.0 if abs(number) > 1e11 else number
    text = str(value).strip()
    if not text:
        return None
    try:
        if any(ch in text for ch in "T:-"):
            # py3.10 的 fromisoformat 不认末尾 Z，先换成显式偏移
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        number = float(text)
        return number / 1000.0 if abs(number) > 1e11 else number
    except (TypeError, ValueError, OverflowError, OSError):
        return None


class TradingRuntime:
    """单线程评估 + 有界下单队列；所有对外方法线程安全。"""

    def __init__(
        self,
        *,
        rules_path: str,
        journal_path: str | None = None,
        redis_url: str,
        tick_channel: str,
        snapshot_prefix: str,
        order_stream: str,
        order_stream_policy: OrderStreamPolicy | None = None,
        dry_run: bool = True,
        enable_feed: bool = True,
        max_queue: int = 1000,
        max_per_second: float = 50.0,
        publish: Callable[[str, dict[str, Any]], None] | None = None,
        tick_observer: Callable[[Tick], None] | None = None,
        price_deviation_pct: float | None = 30.0,
        feed_silence_halt_seconds: float | None = None,
        price_rebaseline_ticks: int = 3,
        price_rebaseline_min_seconds: float | None = 3.0,
        price_rebaseline_max_move_pct: float | None = 50.0,
    ) -> None:
        if price_deviation_pct is not None and price_deviation_pct <= 0:
            raise ValueError("price_deviation_pct must be > 0 or None")
        if feed_silence_halt_seconds is not None and feed_silence_halt_seconds <= 0:
            raise ValueError("feed_silence_halt_seconds must be > 0 or None")
        if price_rebaseline_ticks < 0:
            raise ValueError("price_rebaseline_ticks must be >= 0")
        if (
            price_rebaseline_min_seconds is not None
            and price_rebaseline_min_seconds < 0
        ):
            raise ValueError("price_rebaseline_min_seconds must be >= 0 or None")
        if (
            price_rebaseline_max_move_pct is not None
            and price_rebaseline_max_move_pct <= 0
        ):
            raise ValueError("price_rebaseline_max_move_pct must be > 0 or None")
        if (
            price_deviation_pct is not None
            and price_rebaseline_max_move_pct is not None
            and price_rebaseline_max_move_pct <= price_deviation_pct
            and price_rebaseline_ticks > 0
        ):
            # 换档只对「已判脏的 tick」生效，可接受的换档幅度却更小，等于把
            # 兜底路径整个关掉：不报错（配置本身合法），但必须让它可见。
            log.warning(
                "price baseline re-base is unreachable: max_move_pct=%s <= "
                "price_deviation_pct=%s (every anomaly is refused)",
                price_rebaseline_max_move_pct,
                price_deviation_pct,
            )
        self._lock = threading.RLock()
        self._order_stream_name = order_stream
        self._order_stream_policy = order_stream_policy
        self._order_stream_retention = (
            OrderStreamRetention(order_stream_policy, redis_url=redis_url)
            if order_stream_policy is not None and order_stream_policy.enabled
            else None
        )
        self._order_stream_stop = threading.Event()
        self._order_stream_thread: threading.Thread | None = None
        self._order_stream_last_alert_level = ""
        self._order_stream_snapshot = self._initial_order_stream_snapshot()
        self._publish = publish or (lambda account, payload: None)
        self._tick_observer = tick_observer
        self._store = RuleStore(rules_path)
        self._rules: dict[str, Rule] = {}
        self._by_symbol: dict[str, list[str]] = {}
        self._last_price: dict[str, tuple[float, str]] = {}
        self._last_exchange_ts: dict[str, float] = {}
        self._suspect_prices: dict[str, list[float]] = {}
        # 当前换档窗口里第一条可疑价的到达时刻（monotonic），用于「条数 + 时间」双确认
        self._suspect_since: dict[str, float] = {}
        self._price_deviation_pct = price_deviation_pct
        self._feed_silence_halt_seconds = feed_silence_halt_seconds
        self._price_rebaseline_ticks = price_rebaseline_ticks
        self._price_rebaseline_min_seconds = price_rebaseline_min_seconds
        self._price_rebaseline_max_move_pct = price_rebaseline_max_move_pct
        # 看门狗检查粒度必须小于阈值，否则 0.5s 阈值要等 1s 才被看到
        self._saver_wait = (
            1.0
            if feed_silence_halt_seconds is None
            else max(0.05, min(1.0, feed_silence_halt_seconds / 2.0))
        )
        self._started_monotonic: float | None = None
        self._last_tick_monotonic: float | None = None
        # 每个 symbol 最后一条被接纳 tick 的时刻：看门狗是全局的，多 symbol 时
        # 「某个 symbol 断了」不会体现在 last_tick_age 上，这里单独留存
        self._last_symbol_tick: dict[str, float] = {}
        # 脏 tick 日志限流：key = 类别:symbol → (窗口起点, 窗口内被压掉的行数)
        self._dirty_logs: dict[str, tuple[float, int]] = {}
        self._halted = False
        self._halt_reason = ""
        self._feed_status = "disabled" if not enable_feed else "idle"
        self.ticks = 0
        self.ticks_snapshot = 0
        self.ticks_out_of_order = 0
        self.ticks_price_anomaly = 0
        self.ticks_bad_ts = 0
        self.price_rebaselined = 0
        self.decisions = 0
        self.state_save_errors = 0

        # 意图台账与规则状态同目录：去重判断必须跨重启有效，不能只靠进程内集合
        self._journal = DeliveryJournal(
            journal_path or str(Path(rules_path).with_suffix(".delivery.db"))
        )
        self._executor = OrderExecutor(
            journal=self._journal,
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
        if self._order_stream_retention is not None:
            self._order_stream_stop.clear()
            self._order_stream_thread = threading.Thread(
                target=self._order_stream_monitor_loop,
                name="trading-order-stream-monitor",
                daemon=True,
            )
            self._order_stream_thread.start()
        log.info(
            "trading runtime started: rules=%d feed=%s dry_run=%s halted=%s",
            len(self._rules),
            bool(self._feed),
            self._executor.dry_run,
            self._halted,
        )

    def stop(self) -> None:
        self._order_stream_stop.set()
        if self._order_stream_thread is not None:
            self._order_stream_thread.join(2.0)
            self._order_stream_thread = None
        if self._feed is not None:
            self._feed.stop()
        self._executor.stop()
        self._saver_stop.set()
        self._dirty.set()
        if self._saver is not None:
            self._saver.join(2.0)
        self._save_now()
        if self._order_stream_retention is not None:
            self._order_stream_retention.close()
        self._journal.close()
        log.info("trading runtime stopped")

    # ------------------------------------------------------------ 规则管理
    def add_rule(self, payload: dict[str, Any]) -> Rule:
        rule = parse_rule(payload)
        with self._lock:
            if rule.rule_id in self._rules:
                raise ValueError(f"rule already exists: {rule.rule_id}")
            was_armed = self._watchdog_armed_locked()
            self._rules[rule.rule_id] = rule
            self._by_symbol.setdefault(rule.symbol, []).append(rule.rule_id)
            if not was_armed:
                # 从「没有活跃规则」变成「有」：重开静默窗口，否则会拿旧起算点立刻误刹
                self._reopen_watchdog_locked()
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
            self._prune_dirty_logs_locked(rule.symbol)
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

    def rearm_rule(self, rule_id: str) -> dict[str, Any] | None:
        """把 triggered 的规则复位成 active 并交回评估；规则不存在返回 None。

        下单失败后规则已经是 `triggered`（并发数已计入决策），`resume()` 不会
        重发。是否重发属于资金决策，只能由运维确认（未成交 / 已撤单）后显式
        调用；对非 triggered 的规则是幂等的，直接返回当前快照。

        复位会自增 `rearm_count`（参与 `intent_id`）：否则「已成功发出」的单
        复位后仍是同一个键，被执行器去重窗口当成重放静默吞掉，规则转回
        `triggered` 却不会有任何订单发出去。
        """
        with self._lock:
            rule = self._rules.get(rule_id)
            if rule is None:
                return None
            if rule.status == "triggered":
                was_armed = self._watchdog_armed_locked()
                rule.status = "active"
                rule.triggered_at = None
                rule.trigger_reason = None
                rule.rearm_count += 1
                symbols = self._by_symbol.setdefault(rule.symbol, [])
                if rule_id not in symbols:
                    symbols.append(rule_id)
                if not was_armed:
                    self._reopen_watchdog_locked()
                try:
                    self._store.save(list(self._rules.values()))
                except OSError as exc:
                    self.state_save_errors += 1
                    log.error("trading state save failed: %s", exc)
                snapshot = rule.to_dict()
            else:
                return rule.to_dict()
        self._dirty.set()
        log.warning("rule re-armed by operator: %s %s", rule_id, rule.symbol)
        return snapshot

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
            # 恢复后重开静默窗口并清掉过期基线：否则旧起算点会让引擎在
            # resume 后 1 秒内被再次刹车，旧基线也会把已换档的行情永久判脏。
            self._started_monotonic = time.monotonic()
            self._last_tick_monotonic = None
            self._last_price.clear()
            self._last_exchange_ts.clear()
            self._last_symbol_tick.clear()
            self._suspect_prices.clear()
            self._suspect_since.clear()
            self._dirty_logs.clear()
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
                "ticks_bad_ts": self.ticks_bad_ts,
                "price_rebaselined": self.price_rebaselined,
                "last_tick_age": self._last_tick_age(),
                "symbol_tick_age": self._symbol_tick_age(),
                "price_deviation_pct": self._price_deviation_pct,
                "price_rebaseline_ticks": self._price_rebaseline_ticks,
                "price_rebaseline_min_seconds": self._price_rebaseline_min_seconds,
                "price_rebaseline_max_move_pct": self._price_rebaseline_max_move_pct,
                "rebaseline": self._rebaseline_state(),
                "feed_silence_halt_seconds": self._feed_silence_halt_seconds,
                "dirty_log_keys": len(self._dirty_logs),
                "decisions": self.decisions,
                "orders_sent": self._executor.sent,
                "orders_failed": self._executor.failed,
                "orders_deduped": self._executor.deduped,
                "orders_pending": self._executor.pending,
                "orders_abandoned": self._executor.abandoned,
                "delivery": self._journal.stats(),
                "brake_armed": self._executor.brake_armed,
                "order_queue": self._executor.queue_depth,
                "order_stream": copy.deepcopy(self._order_stream_snapshot),
                "feed_status": self._feed_status,
                "state_save_errors": self.state_save_errors,
            }

    # ------------------------------------------------------ 订单流监控/维护
    def _initial_order_stream_snapshot(self) -> dict[str, Any]:
        policy = self._order_stream_policy
        if policy is None or not policy.enabled:
            return {
                "configured": False,
                "available": False,
                "stream": self._order_stream_name,
                "level": "warning",
                "alerts": [
                    {
                        "code": "order_stream_monitor_disabled",
                        "level": "warning",
                        "message": "订单流容量监控未启用；实盘部署必须启用",
                    }
                ],
                "sampled_at": None,
            }
        return {
            "configured": True,
            "available": False,
            "stream": policy.stream,
            "archive_stream": policy.archive_name,
            "level": "warning",
            "alerts": [
                {
                    "code": "stream_not_sampled",
                    "level": "warning",
                    "message": "订单流监控尚未完成首次采样",
                }
            ],
            "sampled_at": None,
            "policy": {
                "stream": policy.stream,
                "archive_stream": policy.archive_name,
                "warn_entries": policy.warn_entries,
                "critical_entries": policy.critical_entries,
                "warn_pending": policy.warn_pending,
                "critical_pending": policy.critical_pending,
                "warn_age_seconds": policy.warn_age_seconds,
                "critical_age_seconds": policy.critical_age_seconds,
                "warn_memory_bytes": policy.warn_memory_bytes,
                "critical_memory_bytes": policy.critical_memory_bytes,
                "warn_redis_ratio": policy.warn_redis_ratio,
                "critical_redis_ratio": policy.critical_redis_ratio,
                "sample_interval_seconds": policy.sample_interval_seconds,
                "archive_maxlen": policy.archive_maxlen,
                "max_entries_per_run": policy.max_entries_per_run,
            },
        }

    def _order_stream_monitor_loop(self) -> None:
        policy = self._order_stream_policy
        if policy is None:
            return
        while not self._order_stream_stop.is_set():
            try:
                self.refresh_order_stream()
            except Exception:
                log.exception("order stream monitor loop error")
            if self._order_stream_stop.wait(policy.sample_interval_seconds):
                break

    def refresh_order_stream(self) -> dict[str, Any]:
        """立即采样订单流并更新缓存快照；探测失败转为 critical 告警快照。"""
        retention = self._order_stream_retention
        if retention is None:
            raise RuntimeError("order stream monitoring is disabled")
        try:
            snapshot = retention.inspect()
        except OrderStreamError as exc:
            snapshot = {
                "configured": True,
                "available": False,
                "stream": self._order_stream_name,
                "archive_stream": (
                    self._order_stream_policy.archive_name
                    if self._order_stream_policy is not None
                    else None
                ),
                "level": "critical",
                "alerts": [
                    {
                        "code": "stream_probe_failed",
                        "level": "critical",
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                ],
                "error": f"{type(exc).__name__}: {exc}",
                "sampled_at": time.time(),
            }
        with self._lock:
            self._order_stream_snapshot = snapshot
            level = str(snapshot.get("level") or "unknown")
            previous = self._order_stream_last_alert_level
            self._order_stream_last_alert_level = level
            alerts = snapshot.get("alerts") or []
        if level != "ok" and level != previous:
            summary = "; ".join(
                f"{item.get('code')}({item.get('level')})"
                for item in alerts
                if isinstance(item, dict)
            )
            log.error(
                "order stream alert stream=%s level=%s alerts=%s",
                snapshot.get("stream"),
                level,
                summary,
            )
        elif level == "ok" and previous not in ("", "ok"):
            log.warning(
                "order stream alert recovered stream=%s", snapshot.get("stream")
            )
        return snapshot

    def order_stream_metrics(self) -> str:
        with self._lock:
            snapshot = copy.deepcopy(self._order_stream_snapshot)
        return render_order_stream_metrics(snapshot)

    def prune_order_stream(self, *, dry_run: bool = False) -> dict[str, Any]:
        """归档并裁剪已确认旧订单；未配置消费组/归档失败时 fail-closed。"""
        retention = self._order_stream_retention
        if retention is None:
            raise RuntimeError("order stream retention is disabled")
        result = retention.prune(dry_run=dry_run)
        if not dry_run:
            self.refresh_order_stream()
            log.warning(
                "order stream pruned stream=%s archived=%d pruned=%d boundary=%s",
                result.get("stream"),
                int(result.get("archived") or 0),
                int(result.get("pruned") or 0),
                result.get("boundary"),
            )
        return result

    def _rebaseline_state(self) -> dict[str, Any]:
        """换档路径是否真的可达：配置写错时面板要能直接看见，而不是只翻启动日志。

        `price_rebaseline_ticks=0` 是主动关闭（enabled=False），与「配置互斥导致
        永久不可达」（enabled=True/reachable=False）必须能区分开，否则面板会把
        一个刻意的配置报成故障。
        """
        if self._price_rebaseline_ticks <= 0:
            return {"enabled": False, "reachable": False, "blocked_reason": "disabled"}
        deviation = self._price_deviation_pct
        max_move = self._price_rebaseline_max_move_pct
        if deviation is not None and max_move is not None and max_move <= deviation:
            return {
                "enabled": True,
                "reachable": False,
                "blocked_reason": "max_move_pct<=price_deviation_pct",
            }
        return {"enabled": True, "reachable": True, "blocked_reason": ""}

    # ------------------------------------------------------------ tick 入口
    def on_tick(self, tick: Tick) -> None:
        """由行情线程调用；评估在同一线程内串行完成，保证顺序确定。

        脏行情统一在 `_admit_tick` 拦截：只有通过的 tick 才更新价格基线、
        静默计时和 observer（SSE），保证「行情视图」与「决策视图」一致。
        """
        fatal_reason = ""
        admitted = False
        with self._lock:
            self.ticks += 1
            verdict = self._admit_tick(tick)
            if verdict != "dropped":
                admitted = True
                self._last_price[tick.symbol] = (tick.price, tick.ts_engine)
                self._last_tick_monotonic = time.monotonic()
                self._last_symbol_tick[tick.symbol] = self._last_tick_monotonic
                if verdict == "rebaselined":
                    # 换档价只用来重设基线：让这条报价直接参与评估，等于
                    # 允许「连刷几条相同脏价 → 在脏价位触发止损」。
                    log.warning(
                        "rebaselined tick not evaluated: %s price=%s",
                        tick.symbol,
                        tick.price,
                    )
                elif verdict == "snapshot":
                    self.ticks_snapshot += 1
                elif not self._halted:
                    fatal_reason = self._evaluate_tick(tick)
        if admitted and self._tick_observer is not None:
            try:
                self._tick_observer(tick)
            except Exception:
                log.exception("tick observer failed")
        if fatal_reason:
            self.halt(fatal_reason)

    # ------------------------------------------------------------ 内部
    def _admit_tick(self, tick: Tick) -> str:
        """脏行情闸门；返回 ``"live"`` / ``"snapshot"`` / ``"rebaselined"`` / ``"dropped"``。

        - 非有限价格（NaN/Inf）直接丢弃：否则所有 `</>` 比较都为 False，
          会绕过全部闸门并写坏价格基线；
        - `ts_exchange` 回退视为乱序，整条丢弃且不回退 `_last_price`；
        - 价格相对上一 tick（无历史时相对 `entry_price`）偏离超阈值视为脏数据；
        - 连续 `price_rebaseline_ticks` 个价位合理、且持续足够久的异常价视为
          行情换档，重设基线；换档那条只更新基线，不进入触发评估。
        """
        if not math.isfinite(tick.price):
            self.ticks_price_anomaly += 1
            self._log_tick_drop(
                "non_finite",
                tick.symbol,
                logging.WARNING,
                "non-finite price dropped: %s price=%r",
                tick.symbol,
                tick.price,
            )
            return "dropped"
        stamp: float | None = None
        if tick.ts_exchange is not None:
            stamp = _parse_ts(tick.ts_exchange)
            if stamp is None:
                # 时区/格式/类型混用不该让 tick 抛异常，记一次计数后跳过单调校验
                self.ticks_bad_ts += 1
                self._log_tick_drop(
                    "bad_ts",
                    tick.symbol,
                    logging.WARNING,
                    "unparsable ts_exchange ignored: %s %r",
                    tick.symbol,
                    tick.ts_exchange,
                )
            else:
                last = self._last_exchange_ts.get(tick.symbol)
                if last is not None and stamp < last:
                    self.ticks_out_of_order += 1
                    self._log_tick_drop(
                        "out_of_order",
                        tick.symbol,
                        logging.WARNING,
                        "out-of-order tick dropped: %s price=%s ts=%s (last %s)",
                        tick.symbol,
                        tick.price,
                        tick.ts_exchange,
                        last,
                    )
                    return "dropped"
        previous = self._last_price.get(tick.symbol)
        if previous is None and not self._entry_prices(tick.symbol):
            # 无任何参照（首个 tick 且该 symbol 没有规则）时不建立基线：
            # 此时判断不了价格是否离谱，写进去会把后续正常价格永久判脏。
            return "dropped"
        verdict = "snapshot" if tick.source == "snapshot" else "live"
        if self._tick_price_is_anomalous(tick, previous):
            if not self._rebaseline_locked(tick):
                self.ticks_price_anomaly += 1
                self._log_tick_drop(
                    "anomaly",
                    tick.symbol,
                    logging.WARNING,
                    "price anomaly dropped: %s price=%s previous=%s limit=%s%%",
                    tick.symbol,
                    tick.price,
                    previous[0] if previous is not None else None,
                    self._price_deviation_pct,
                )
                return "dropped"
            # 快照本来就不评估，无需换档标记
            if verdict != "snapshot":
                verdict = "rebaselined"
        # 交易所时间戳只在 tick 被接纳后推进：先推进会让一条「价脏但 ts 最新」
        # 的 tick 把随后的正常 tick 判成乱序丢掉。
        if stamp is not None:
            self._last_exchange_ts[tick.symbol] = stamp
        self._suspect_prices.pop(tick.symbol, None)
        self._suspect_since.pop(tick.symbol, None)
        return verdict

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

    def _rebaseline_locked(self, tick: Tick) -> bool:
        """连续 N 个「价位合理且持续够久」的一致异常价 → 重设基线；返回是否已重设。

        没有这条兜底，一次跳空或一次脏 tick 会让该 symbol 的正常价格永久
        判脏，止损再也发不出去（基线锁死）。`price_rebaseline_ticks=0` 关闭
        自动重设，只能靠 `resume()` 手工复位。

        但「条数到了就换档」本身是可被利用的：行情源卡死重放、快照回灌或
        桩数据都会连刷几条一致的离谱价，若直接换档，止损会在错误价位被
        触发（100 → 0.01 ×3 → 以 0.01 触发市价卖单）。因此换档还要满足：

        - 相对现基线（无基线时相对最接近的 `entry_price`）的变动不超过
          `price_rebaseline_max_move_pct`（默认 50%，A 股单日涨跌停远小于它）；
        - 一致价必须持续 `price_rebaseline_min_seconds`（默认 3s），而不是
          几百毫秒内连刷三条。
        """
        limit = self._price_rebaseline_ticks
        if limit <= 0:
            return False
        suspects = self._suspect_prices.setdefault(tick.symbol, [])
        if not suspects:
            self._suspect_since[tick.symbol] = time.monotonic()
        suspects.append(tick.price)
        del suspects[:-limit]
        low = min(suspects)
        high = max(suspects)
        if low <= 0 or (high - low) / low * 100.0 > _REBASELINE_SPREAD_PCT:
            # 与窗口内的价格不一致：以当前价重开窗口（否则单个脏 print 会把
            # 后面一致的新档位价格一直挡住，等于没有兜底）。
            suspects.clear()
            suspects.append(tick.price)
            self._suspect_since[tick.symbol] = time.monotonic()
            return False
        if len(suspects) < limit:
            return False
        previous = self._last_price.get(tick.symbol)
        if not self._rebaseline_is_plausible(tick.symbol, tick.price, previous):
            self._log_tick_drop(
                "rebase_refused",
                tick.symbol,
                logging.ERROR,
                "price baseline re-base refused: %s %s -> %.6g exceeds %s%% move limit",
                tick.symbol,
                f"{previous[0]:.6g}" if previous is not None else "n/a",
                tick.price,
                self._price_rebaseline_max_move_pct,
            )
            return False
        span = time.monotonic() - self._suspect_since[tick.symbol]
        if (
            self._price_rebaseline_min_seconds is not None
            and span < self._price_rebaseline_min_seconds
        ):
            self._log_tick_drop(
                "rebase_deferred",
                tick.symbol,
                logging.WARNING,
                "price baseline re-base deferred: %s %.6g consistent for %.2fs < %ss",
                tick.symbol,
                tick.price,
                span,
                self._price_rebaseline_min_seconds,
            )
            return False
        log.critical(
            "price baseline re-based: %s %s -> %.6g after %d consistent ticks in %.2fs",
            tick.symbol,
            f"{previous[0]:.6g}" if previous is not None else "n/a",
            tick.price,
            limit,
            span,
        )
        self.price_rebaselined += 1
        suspects.clear()
        return True

    def _rebaseline_is_plausible(
        self, symbol: str, price: float, previous: tuple[float, str] | None
    ) -> bool:
        """换档目标价是否落在「合理价位」内，而不是一条离谱的脏价。

        有历史基线时相对基线比较；还没有基线（symbol 从未被接纳过）时相对
        最接近的 `entry_price` 比较——用最接近的那条是为了不让离场太远的
        规则把一次正常换档挡死，同时仍能拦住 100 → 0.01 这类数量级错误。
        """
        limit = self._price_rebaseline_max_move_pct
        if limit is None:
            return True
        if previous is not None and previous[0] > 0:
            reference = previous[0]
        else:
            references = self._entry_prices(symbol)
            if not references:
                return True
            reference = min(references, key=lambda item: abs(price - item))
        return not self._deviates(price, reference, limit)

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

    def _last_tick_age(self) -> float | None:
        if self._last_tick_monotonic is None:
            return None
        return round(time.monotonic() - self._last_tick_monotonic, 3)

    def _symbol_tick_age(self) -> dict[str, float | None]:
        """每个 symbol 距上一条被接纳 tick 的秒数（只列有活跃规则的 symbol）。

        静默看门狗是全局的（任一 symbol 有 tick 就续命），多 symbol 部署下
        「某个 symbol 断流」不会体现在 `last_tick_age` 上，这里逐个暴露便于
        定位；`None` 表示该 symbol 至今没有通过闸门的 tick。
        """
        now = time.monotonic()
        ages: dict[str, float | None] = {}
        for symbol in sorted(
            {rule.symbol for rule in self._rules.values() if rule.status == "active"}
        ):
            stamp = self._last_symbol_tick.get(symbol)
            ages[symbol] = None if stamp is None else round(now - stamp, 3)
        return ages

    def _prune_dirty_logs_locked(self, symbol: str) -> None:
        """symbol 已无任何规则时回收它的限流键（调用方需持锁）。

        只删日志限流条目，不影响闸门计数；若之后该 symbol 再出现脏 tick，
        会重新建一条键（最多多打一行日志）。
        """
        if any(rule.symbol == symbol for rule in self._rules.values()):
            return
        suffix = f":{symbol}"
        for key in [k for k in self._dirty_logs if k.endswith(suffix)]:
            del self._dirty_logs[key]

    def _log_tick_drop(
        self, category: str, symbol: str, level: int, message: str, *args: Any
    ) -> None:
        """脏 tick 日志限流：同类别同 symbol 每 `_DIRTY_LOG_INTERVAL` 秒最多一行。

        闸门计数（`/state` 的 `ticks_*`）才是可靠信号；每条脏 tick 都写一行，
        行情源卡死重放时会产生上千行/秒的日志风暴（实测 1,000 条/s ≈ 150 KB/s
        持续灌盘）。限流只压日志，不影响计数与丢弃行为；窗口内被压掉的行数会
        在下一行后面补一条 `suppressed N` 汇总，因此信息不会丢。
        """
        now = time.monotonic()
        key = f"{category}:{symbol}"
        if key not in self._dirty_logs and len(self._dirty_logs) >= _DIRTY_LOG_KEYS_MAX:
            # 键数封顶：宁可重置后少量重复日志，也不让字典随 symbol 轮换无限增长
            self._dirty_logs.clear()
        previous = self._dirty_logs.get(key)
        if previous is not None and now - previous[0] < _DIRTY_LOG_INTERVAL:
            self._dirty_logs[key] = (previous[0], previous[1] + 1)
            return
        suppressed = 0 if previous is None else previous[1]
        self._dirty_logs[key] = (now, 0)
        log.log(level, message, *args)
        if suppressed:
            log.log(
                level,
                "%s: suppressed %d similar lines in the last %gs",
                key,
                suppressed,
                _DIRTY_LOG_INTERVAL,
            )

    def _check_feed_silence(self) -> None:
        """行情静默看门狗：仅当启用 feed、配置了阈值且有活跃规则时生效。

        默认关闭（`feed_silence_halt_seconds=None`），否则非交易时段的正常
        静默会在开盘前就把引擎刹停。没有活跃规则时也不武装：此时该 symbol
        的首个 tick 会被闸门丢弃（无基线、无可参照规则），静默计时永远不
        续命，行情正常也会在阈值一到就误刹。

        检测粒度是 saver 线程的 `_saver_wait`（阈值/2，上限 1s），所以实际
        刹停时刻落在 [阈值, 阈值×1.5]；这是巡检间隔，不是计时被重置。
        """
        limit = self._feed_silence_halt_seconds
        if limit is None or self._feed is None:
            return
        with self._lock:
            if not self._watchdog_armed_locked():
                return
        anchor = self._last_tick_monotonic
        if anchor is None:
            anchor = self._started_monotonic
        if anchor is None:
            return
        age = time.monotonic() - anchor
        if age >= limit:
            self.halt(f"feed silent for {age:.1f}s (limit {limit:.1f}s)")

    def _watchdog_armed_locked(self) -> bool:
        return any(rule.status == "active" for rule in self._rules.values())

    def _reopen_watchdog_locked(self) -> None:
        """重开静默窗口：看门狗从「未武装」变成「武装」时不能沿用旧起算点。

        否则重启后规则全是 `triggered`、行情照常推送的引擎，运维补一条规则
        或 rearm 一下就会拿引擎启动时刻当起算点，立刻被判定成行情静默。
        """
        self._started_monotonic = time.monotonic()
        self._last_tick_monotonic = None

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
            if self._dirty.wait(self._saver_wait):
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
