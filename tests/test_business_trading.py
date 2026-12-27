"""交易热路径：规则评估、状态持久化、dry-run 执行与 API 测试。"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

import pytest
from task_engine.business.trading import TradingRuntime
from task_engine.business.trading import runtime as trading_runtime
from task_engine.business.trading.api import ORDER_TOPIC, TICK_TOPIC, register_routes
from task_engine.business.trading.engine import evaluate
from task_engine.business.trading.executor import OrderExecutor
from task_engine.business.trading.extension import TradingExtension, _optional_positive
from task_engine.business.trading.models import OrderIntent, Rule, Tick, parse_rule
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.events import EventBus, utc_ms_now
from task_engine.core.extensions import ExtensionContext, RouteRegistry
from task_engine.network.http.api_server import APIServer

SYMBOL = "600519.SH"


def _rule(**overrides) -> Rule:
    payload = {
        "symbol": SYMBOL,
        "account": "acc",
        "side": "long",
        "qty": 100,
        "entry_price": 100.0,
        "stop_loss": 95.0,
        **overrides,
    }
    return parse_rule(payload)


def _journal(tmp_path, name: str = "orders.db") -> DeliveryJournal:
    return DeliveryJournal(tmp_path / name)


def _tick(price: float) -> Tick:
    return Tick(symbol=SYMBOL, price=price, ts_engine=utc_ms_now())


def _runtime(tmp_path, **kwargs) -> TradingRuntime:
    runtime = TradingRuntime(
        rules_path=str(tmp_path / "state.json"),
        redis_url="redis://127.0.0.1:1/0",
        tick_channel="test:ticks",
        snapshot_prefix="test:last:",
        order_stream="test:orders",
        dry_run=True,
        enable_feed=kwargs.pop("enable_feed", False),
        **kwargs,
    )
    runtime.start()
    return runtime


# ---------------------------------------------------------------- 规则校验
def test_parse_rule_rejects_bad_arguments() -> None:
    with pytest.raises(ValueError):
        _rule(side="flat")
    with pytest.raises(ValueError):
        _rule(stop_loss=101.0)  # long 止损必须在 entry 下方
    with pytest.raises(ValueError):
        _rule(take_profit=99.0)
    with pytest.raises(ValueError):
        parse_rule({"symbol": SYMBOL, "side": "long", "qty": 1, "entry_price": 100})
    with pytest.raises(ValueError):
        _rule(qty=0)


@pytest.mark.parametrize(
    "field", ["entry_price", "qty", "stop_loss", "take_profit", "trailing_distance"]
)
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_parse_rule_rejects_non_finite_numbers(field, value) -> None:
    """inf / nan 必须挡在规则入库前。

    `inf <= 0` 为 False 能穿过下界校验，而 `entry_price=inf` 会让偏离闸门
    恒为 False（`abs(p-inf)/inf` 是 nan），等于把该规则的价格校验整个关掉。
    """
    payload = {
        "symbol": SYMBOL,
        "side": "long",
        "qty": 1,
        "entry_price": 100,
        "stop_loss": 95,
    }
    payload[field] = value
    with pytest.raises(ValueError, match="must be a finite number"):
        parse_rule(payload)


# ---------------------------------------------------------------- 评估逻辑
def test_long_stop_loss_triggers_once() -> None:
    rule = _rule()
    assert evaluate(rule, _tick(96)) is None
    intent = evaluate(rule, _tick(95))
    assert intent is not None
    assert intent.reason == "stop_loss" and intent.side == "sell"
    assert intent.qty == 100 and intent.client_order_id == intent.intent_id


def test_intent_id_is_deterministic_per_rule_and_reason() -> None:
    rule = _rule(rule_id="fixed-rule")
    first = evaluate(rule, _tick(95.0))
    replay = evaluate(rule, _tick(94.0))  # 崩溃重放：价格与时间戳都不同
    assert first is not None and replay is not None
    assert first.intent_id == replay.intent_id
    assert len(first.intent_id) == 32

    same_id_other_reason = _rule(
        rule_id="fixed-rule", stop_loss=None, take_profit=110.0
    )
    same_id_other_reason.created_at = rule.created_at  # 只让 reason 变化
    other = evaluate(same_id_other_reason, _tick(110.0))
    assert other is not None and other.intent_id != first.intent_id

    # 同 rule_id 但新建实例（created_at 不同）→ 不能与旧规则撞键，否则新单被当重放丢弃
    recreated = _rule(rule_id="fixed-rule")
    recreated.created_at = "2099-01-01T00:00:00.000Z"
    again = evaluate(recreated, _tick(95.0))
    assert again is not None and again.intent_id != first.intent_id


def test_long_take_profit() -> None:
    rule = _rule(stop_loss=None, take_profit=110.0)
    assert evaluate(rule, _tick(109.9)) is None
    intent = evaluate(rule, _tick(110.0))
    assert intent is not None and intent.reason == "take_profit"


def test_long_trailing_stop_uses_high_watermark() -> None:
    rule = _rule(stop_loss=None, trailing_distance=5.0)
    assert evaluate(rule, _tick(110.0)) is None
    assert rule.high_watermark == 110.0
    assert evaluate(rule, _tick(105.5)) is None  # 110 - 5 = 105
    intent = evaluate(rule, _tick(105.0))
    assert intent is not None and intent.reason == "trailing_stop"


def test_stop_loss_has_priority_over_trailing() -> None:
    rule = _rule(stop_loss=95.0, trailing_distance=5.0)
    evaluate(rule, _tick(110.0))
    intent = evaluate(rule, _tick(94.0))
    assert intent is not None and intent.reason == "stop_loss"


def test_short_rules_are_mirrored() -> None:
    rule = _rule(side="short", stop_loss=105.0)
    intent = evaluate(rule, _tick(106.0))
    assert intent is not None and intent.side == "buy" and intent.reason == "stop_loss"

    target = _rule(side="short", stop_loss=None, take_profit=90.0)
    decision = evaluate(target, _tick(89.0))
    assert decision is not None and decision.reason == "take_profit"


# ---------------------------------------------------------------- 持久化
def test_store_roundtrip(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    rule = runtime.add_rule(
        {
            "symbol": SYMBOL,
            "account": "acc",
            "side": "long",
            "qty": 100,
            "entry_price": 100.0,
            "stop_loss": 95.0,
            "trailing_distance": 5.0,
        }
    )
    runtime.stop()

    restored = _runtime(tmp_path)
    try:
        rules = restored.list_rules()
        assert [item["rule_id"] for item in rules] == [rule.rule_id]
    finally:
        restored.stop()


# ---------------------------------------------------------------- dry-run 执行器
def test_executor_dry_run_publishes_event(tmp_path) -> None:
    events: list[tuple[str, dict]] = []
    executor = OrderExecutor(
        journal=_journal(tmp_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
    )
    intent = OrderIntent(
        intent_id="i1",
        rule_id="r1",
        account="acc",
        symbol=SYMBOL,
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )
    executor.start()
    try:
        assert executor.submit(intent) is True
        deadline = time.time() + 2
        while not events and time.time() < deadline:
            time.sleep(0.01)
    finally:
        executor.stop()
    assert events[0][0] == "acc"
    assert events[0][1]["status"] == "dry_run"
    assert events[0][1]["client_order_id"] == "i1"


def test_executor_dedupes_same_intent_id(tmp_path) -> None:
    events: list[tuple[str, dict]] = []
    executor = OrderExecutor(
        journal=_journal(tmp_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
    )
    intent = OrderIntent(
        intent_id="dup-key",
        rule_id="r1",
        account="acc",
        symbol=SYMBOL,
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )
    executor.start()
    try:
        assert executor.submit(intent) is True
        assert executor.submit(intent) is True  # 重放视为幂等成功，不触发刹车
        deadline = time.time() + 2
        while not events and time.time() < deadline:
            time.sleep(0.01)
        time.sleep(0.05)
    finally:
        executor.stop()
    assert executor.deduped == 1
    assert [payload["status"] for _, payload in events] == ["dry_run"]


def test_executor_dedupe_survives_restart(tmp_path) -> None:
    """去重依据是持久台账：重启后同一个 intent_id 仍不得产生第二笔订单。"""
    events: list[tuple[str, dict]] = []
    journal_path = tmp_path / "orders.db"
    intent = OrderIntent(
        intent_id="durable-key",
        rule_id="r1",
        account="acc",
        symbol=SYMBOL,
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )
    first = OrderExecutor(
        journal=DeliveryJournal(journal_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
    )
    first.start()
    try:
        assert first.submit(intent) is True
        _wait_until(lambda: len(events) == 1)
    finally:
        first.stop()

    second = OrderExecutor(
        journal=DeliveryJournal(journal_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
    )
    second.start()
    try:
        assert second.submit(intent) is True  # 幂等成功，但不再发送
        time.sleep(0.1)
    finally:
        second.stop()
    assert second.deduped == 1
    assert len(events) == 1


def test_restart_does_not_replay_unpublished_intent(tmp_path) -> None:
    """重启前登记但未发出的意图：只标 failed 并计数，绝不自动补发。"""
    journal_path = tmp_path / "orders.db"
    journal = DeliveryJournal(journal_path)
    journal.record_intent("leftover", "test:orders", {"intent_id": "leftover"})
    journal.close()

    events: list[tuple[str, dict]] = []
    executor = OrderExecutor(
        journal=DeliveryJournal(journal_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
    )
    executor.start()
    try:
        time.sleep(0.1)
        assert executor.abandoned == 1
        assert executor.pending == 0
    finally:
        executor.stop()
    assert events == []

    check = DeliveryJournal(journal_path)
    try:
        snapshot = check.intent("leftover")
        assert snapshot is not None
        assert snapshot["state"] == "failed"
        assert "restarted" in snapshot["last_error"]
    finally:
        check.close()


def test_fatal_brake_rearms_after_resume(tmp_path, monkeypatch) -> None:
    halts: list[str] = []
    executor = OrderExecutor(
        journal=_journal(tmp_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=False,
        publish=lambda account, payload: None,
        on_fatal=halts.append,
    )

    def _boom(event: dict) -> None:
        raise ConnectionError("channel down")

    monkeypatch.setattr(executor, "_xadd", _boom)
    intent = OrderIntent(
        intent_id="fatal-key",
        rule_id="r1",
        account="acc",
        symbol=SYMBOL,
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )
    executor._dispatch(intent)
    assert halts == ["order channel send failed"]
    assert executor.brake_armed is False

    executor._dispatch(intent)  # 闩锁期内不重复刹车
    assert len(halts) == 1

    executor.rearm()
    assert executor.brake_armed is True
    executor._dispatch(intent)
    assert len(halts) == 2  # 复位后通道再坏必须再次刹车


# ---------------------------------------------------------------- 运行时
def test_runtime_triggers_and_halts(tmp_path) -> None:
    bus = EventBus()
    bus.register_topic(ORDER_TOPIC, history=100)
    sub = bus.subscribe(ORDER_TOPIC, last_event_id=0)
    runtime = _runtime(
        tmp_path,
        publish=lambda account, payload: bus.publish(ORDER_TOPIC, payload, key=account),
    )
    try:
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        runtime.on_tick(_tick(96.0))
        assert runtime.state()["decisions"] == 0

        runtime.on_tick(_tick(94.0))
        assert runtime.state()["decisions"] == 1
        assert runtime.list_rules()[0]["status"] == "triggered"

        batch = sub.poll(2.0)
        assert batch.events and batch.events[0].payload["reason"] == "stop_loss"

        # 已触发的规则不会再次下单
        runtime.on_tick(_tick(90.0))
        assert runtime.state()["decisions"] == 1

        # 刹车后不再产生新决策
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 90.0,
                "stop_loss": 85.0,
            }
        )
        runtime.halt("test")
        runtime.on_tick(_tick(80.0))
        assert runtime.state()["decisions"] == 1
        assert runtime.state()["halted"] is True
    finally:
        if sub is not None:
            sub.close()
        runtime.stop()


def test_runtime_restores_triggered_state(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    runtime.add_rule(
        {
            "symbol": SYMBOL,
            "account": "acc",
            "side": "long",
            "qty": 100,
            "entry_price": 100.0,
            "stop_loss": 95.0,
        }
    )
    runtime.on_tick(_tick(94.0))
    runtime.stop()  # 触发后立即保存

    restored = _runtime(tmp_path)
    try:
        assert restored.state()["rules_active"] == 0
        assert restored.list_rules()[0]["status"] == "triggered"
    finally:
        restored.stop()


def test_rejected_submit_keeps_rule_active_and_replays_same_intent(
    tmp_path, monkeypatch
) -> None:
    runtime = _runtime(tmp_path)
    submitted: list[OrderIntent] = []

    def _reject(intent: OrderIntent) -> bool:
        submitted.append(intent)
        return False

    try:
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        monkeypatch.setattr(runtime._executor, "submit", _reject)
        runtime.on_tick(_tick(94.0))

        state = runtime.state()
        assert state["halted"] is True
        assert state["decisions"] == 0
        # 没入队就不能标记已触发，否则 resume 后这笔止损永远不会再发
        assert runtime.list_rules()[0]["status"] == "active"

        runtime.resume()

        def _accept(intent: OrderIntent) -> bool:
            submitted.append(intent)
            return True

        monkeypatch.setattr(runtime._executor, "submit", _accept)
        runtime.on_tick(_tick(93.0))  # 恢复后重放，价格已变

        assert len(submitted) == 2
        assert submitted[1].intent_id == submitted[0].intent_id
        assert runtime.state()["decisions"] == 1
        assert runtime.list_rules()[0]["status"] == "triggered"
    finally:
        runtime.stop()


def test_resume_rearms_the_fatal_brake(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    try:
        runtime._executor._fatal("order channel send failed")
        assert runtime.state()["halted"] is True
        assert runtime.state()["brake_armed"] is False

        runtime.resume()
        assert runtime.state()["halted"] is False
        assert runtime.state()["brake_armed"] is True
    finally:
        runtime.stop()


# ---------------------------------------------------------------- 脏行情与停机
def test_snapshot_tick_only_backfills_price(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    try:
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        runtime.on_tick(
            Tick(symbol=SYMBOL, price=94.0, ts_engine=utc_ms_now(), source="snapshot")
        )
        state = runtime.state()
        assert state["decisions"] == 0
        assert state["ticks_snapshot"] == 1
        assert state["last_price"][SYMBOL]["price"] == 94.0
        assert runtime.list_rules()[0]["status"] == "active"
    finally:
        runtime.stop()


def test_out_of_order_tick_does_not_roll_back_price(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    try:
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        runtime.on_tick(
            Tick(
                symbol=SYMBOL,
                price=120.0,
                ts_engine=utc_ms_now(),
                ts_exchange="2026-12-21T10:00:05.000Z",
            )
        )
        runtime.on_tick(
            Tick(
                symbol=SYMBOL,
                price=94.0,
                ts_engine=utc_ms_now(),
                ts_exchange="2026-12-21T10:00:01.000Z",
            )
        )
        state = runtime.state()
        assert state["ticks_out_of_order"] == 1
        assert state["last_price"][SYMBOL]["price"] == 120.0
        assert state["decisions"] == 0
        assert runtime.list_rules()[0]["status"] == "active"
    finally:
        runtime.stop()


def test_price_anomaly_is_dropped_without_poisoning_baseline(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    try:
        runtime.add_rule(
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        runtime.on_tick(_tick(0.01))  # 首笔 tick 相对 entry_price 剥离谱
        state = runtime.state()
        assert state["ticks_price_anomaly"] == 1
        assert state["decisions"] == 0
        assert SYMBOL not in state["last_price"]

        runtime.on_tick(_tick(94.0))  # 正常 tick 不被脏价格污染，可正常触发
        assert runtime.state()["decisions"] == 1
        assert runtime.state()["last_price"][SYMBOL]["price"] == 94.0

        runtime.on_tick(_tick(0.01))  # 已建基线后脏 tick 也不回退最新价
        state = runtime.state()
        assert state["ticks_price_anomaly"] == 2
        assert state["last_price"][SYMBOL]["price"] == 94.0
        assert state["decisions"] == 1
    finally:
        runtime.stop()


def test_executor_stop_with_full_queue_does_not_block(tmp_path) -> None:
    events: list[tuple[str, dict]] = []
    executor = OrderExecutor(
        journal=_journal(tmp_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=True,
        publish=lambda account, payload: events.append((account, payload)),
        max_queue=2,
    )
    intents = [
        OrderIntent(
            intent_id=f"full-{i}",
            rule_id="r1",
            account="acc",
            symbol=SYMBOL,
            side="sell",
            qty=100,
            order_type="market",
            reason="stop_loss",
            trigger_price=95.0,
            ts_engine=utc_ms_now(),
        )
        for i in range(2)
    ]
    # 不启动消费线程，把有界队列占满后停机
    for intent in intents:
        assert executor.submit(intent) is True
    assert executor.queue_depth == 2

    started = time.monotonic()
    executor.stop()
    assert time.monotonic() - started < 1.5
    assert [payload["status"] for _, payload in events] == ["canceled", "canceled"]


def test_feed_silence_watchdog_halts_when_enabled(tmp_path) -> None:
    runtime = _runtime(tmp_path, enable_feed=True, feed_silence_halt_seconds=0.2)
    try:
        _add_stop_rule(runtime)  # 看门狗只在有活跃规则时才武装
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not runtime.state()["halted"]:
            time.sleep(0.05)
        state = runtime.state()
        assert state["halted"] is True
        assert "feed silent" in state["halt_reason"]
        assert state["last_tick_age"] is None
    finally:
        runtime.stop()


def test_feed_silence_watchdog_is_off_by_default(tmp_path) -> None:
    runtime = _runtime(tmp_path, enable_feed=True)
    try:
        time.sleep(1.2)  # 至少跨过一次 saver 巡检
        assert runtime.state()["halted"] is False
        assert runtime.state()["feed_silence_halt_seconds"] is None
    finally:
        runtime.stop()


# ---------------------------------------------------------------- 闸门边界回归
def _add_stop_rule(runtime: TradingRuntime) -> None:
    runtime.add_rule(
        {
            "symbol": SYMBOL,
            "account": "acc",
            "side": "long",
            "qty": 100,
            "entry_price": 100.0,
            "stop_loss": 95.0,
        }
    )


def test_tick_without_rules_does_not_lock_baseline(tmp_path) -> None:
    """首个脏 tick 落在「还没有规则」的 symbol 上时不能写进价格基线。"""
    runtime = _runtime(tmp_path)
    try:
        runtime.on_tick(_tick(0.01))
        assert SYMBOL not in runtime.state()["last_price"]

        _add_stop_rule(runtime)
        runtime.on_tick(_tick(94.0))  # 相对 entry_price 正常，应能触发
        assert runtime.state()["decisions"] == 1
    finally:
        runtime.stop()


def test_consistent_anomalies_rebaseline_instead_of_deadlock(tmp_path) -> None:
    """一次脏 tick 之后行情换档，不能把该 symbol 的正常价格永久判脏。"""
    runtime = _runtime(
        tmp_path, price_rebaseline_ticks=3, price_rebaseline_min_seconds=0
    )
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        runtime.on_tick(_tick(0.01))
        assert runtime.state()["ticks_price_anomaly"] == 1

        # 60 相对 100 偏离 40%，单条被判脏；连续 3 条一致且在涨跌停带内 → 重设基线
        for _ in range(3):
            runtime.on_tick(_tick(60.0))
        state = runtime.state()
        assert state["price_rebaselined"] == 1
        assert state["last_price"][SYMBOL]["price"] == 60.0
        assert state["decisions"] == 0  # 换档那条只更新基线，不参与触发

        runtime.on_tick(_tick(60.0))  # 换档之后的新档位正常评估
        assert runtime.state()["decisions"] == 1  # 60 <= 95，止损在新基线下触发
    finally:
        runtime.stop()


def test_dirty_price_burst_cannot_rebaseline_or_order(tmp_path) -> None:
    """100 → 0.01 ×3 不能翻基线，更不能在 0.01 触发止损单。"""
    runtime = _runtime(tmp_path, price_rebaseline_ticks=3)
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        for _ in range(3):
            runtime.on_tick(_tick(0.01))
        state = runtime.state()
        assert state["price_rebaselined"] == 0
        assert state["last_price"][SYMBOL]["price"] == 100.0
        assert state["decisions"] == 0
        assert runtime.list_rules()[0]["status"] == "active"

        runtime.on_tick(_tick(94.0))  # 真实价格回来仍能正常评估
        assert runtime.state()["decisions"] == 1
    finally:
        runtime.stop()


def test_rebaseline_requires_sustained_window(tmp_path) -> None:
    """换档要「条数 + 时间」双确认：毫秒内连刷三条一致价不足以翻基线。"""
    runtime = _runtime(
        tmp_path,
        price_rebaseline_ticks=3,
        price_rebaseline_min_seconds=0.3,
    )
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        for _ in range(3):
            runtime.on_tick(_tick(60.0))
        state = runtime.state()
        assert state["price_rebaselined"] == 0
        assert state["ticks_price_anomaly"] == 3
        assert state["last_price"][SYMBOL]["price"] == 100.0

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and runtime.state()["price_rebaselined"] == 0:
            runtime.on_tick(_tick(60.0))
            time.sleep(0.05)
        state = runtime.state()
        assert state["price_rebaselined"] == 1
        assert state["last_price"][SYMBOL]["price"] == 60.0
        assert state["decisions"] == 0  # 换档那条不评估
        assert runtime.list_rules()[0]["status"] == "active"

        runtime.on_tick(_tick(60.0))
        assert runtime.state()["decisions"] == 1
        assert runtime.list_rules()[0]["status"] == "triggered"
    finally:
        runtime.stop()


def test_feed_watchdog_not_armed_without_active_rules(tmp_path) -> None:
    """没有活跃规则时不武装静默看门狗。

    该 symbol 的首个 tick 会被闸门丢弃（无基线、无可参照规则），静默计时
    永远不续命；若照常武装，行情正常也会在阈值一到就误刹。
    """
    runtime = _runtime(tmp_path, enable_feed=True, feed_silence_halt_seconds=0.5)
    try:
        time.sleep(1.0)
        assert runtime.state()["halted"] is False

        _add_stop_rule(runtime)  # 武装：起算点必须重开，不能拿引擎启动时刻
        time.sleep(0.15)
        assert runtime.state()["halted"] is False

        time.sleep(1.2)  # 有活跃规则且真的没有行情 → 该刹
        assert runtime.state()["halted"] is True
        assert "feed silent" in runtime.state()["halt_reason"]
    finally:
        runtime.stop()


def test_dirty_tick_logs_are_rate_limited(tmp_path, caplog, monkeypatch) -> None:
    """脏价洪泛不能把日志刷成风暴：同 symbol 同类别按窗口折叠成计数汇总。

    `/state` 的 `ticks_price_anomaly` 仍是逐条计数，限流只作用于日志。
    """
    monkeypatch.setattr(trading_runtime, "_DIRTY_LOG_INTERVAL", 0.05)
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        with caplog.at_level(
            logging.WARNING, logger="task_engine.business.trading.runtime"
        ):
            caplog.clear()
            for _ in range(50):
                runtime.on_tick(_tick(0.01))
            first_burst = [
                record
                for record in caplog.records
                if "price anomaly dropped" in record.getMessage()
            ]
            assert len(first_burst) == 1  # 50 条脏 tick 只写 1 行

            time.sleep(0.06)  # 跨过限流窗口
            runtime.on_tick(_tick(0.01))
        lines = [
            record.getMessage()
            for record in caplog.records
            if "price anomaly dropped" in record.getMessage()
        ]
        assert len(lines) == 2
        assert any("suppressed 49" in record.getMessage() for record in caplog.records)
        assert runtime.state()["ticks_price_anomaly"] == 51
    finally:
        runtime.stop()


def test_unreachable_rebaseline_warns(tmp_path, caplog) -> None:
    """换档幅度上限不大于脏价阈值时换档路径不可达，必须告警而不是静默失效。

    换档只对「已判脏」的 tick 生效（偏差 > price_deviation_pct），可接受的
    换档幅度却更小，两者叠加等于把兜底路径整个关掉。
    """
    with caplog.at_level(
        logging.WARNING, logger="task_engine.business.trading.runtime"
    ):
        runtime = _runtime(
            tmp_path, price_deviation_pct=30.0, price_rebaseline_max_move_pct=20.0
        )
    try:
        assert any(
            "re-base is unreachable" in record.getMessage() for record in caplog.records
        )
    finally:
        runtime.stop()


def test_state_exposes_rebaseline_reachability(tmp_path) -> None:
    """换档可达性必须能在 /state 里看到，不能只留在启动日志里。"""
    runtime = _runtime(tmp_path)
    try:
        assert runtime.state()["rebaseline"] == {
            "enabled": True,
            "reachable": True,
            "blocked_reason": "",
        }
    finally:
        runtime.stop()

    blocked = _runtime(
        tmp_path, price_deviation_pct=30.0, price_rebaseline_max_move_pct=20.0
    )
    try:
        assert blocked.state()["rebaseline"] == {
            "enabled": True,
            "reachable": False,
            "blocked_reason": "max_move_pct<=price_deviation_pct",
        }
    finally:
        blocked.stop()

    disabled = _runtime(tmp_path, price_rebaseline_ticks=0)
    try:
        # 主动关闭不能与「配置互斥导致不可达」混为一谈
        assert disabled.state()["rebaseline"] == {
            "enabled": False,
            "reachable": False,
            "blocked_reason": "disabled",
        }
    finally:
        disabled.stop()


def test_dirty_log_keys_are_pruned_when_symbol_loses_rules(tmp_path) -> None:
    """symbol 的规则全删后，它的日志限流键要回收，避免长期运行只增不减。"""
    runtime = _runtime(tmp_path)
    try:
        first = runtime.add_rule(
            {
                "symbol": SYMBOL,
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            }
        )
        second = runtime.add_rule(
            {
                "symbol": "000001.SZ",
                "side": "long",
                "qty": 100,
                "entry_price": 10.0,
                "stop_loss": 9.0,
            }
        )
        runtime._log_tick_drop("non_finite", SYMBOL, logging.WARNING, "x")
        runtime._log_tick_drop("non_finite", "000001.SZ", logging.WARNING, "x")
        assert runtime.state()["dirty_log_keys"] == 2

        assert runtime.delete_rule(first.rule_id) is True
        assert runtime.state()["dirty_log_keys"] == 1
        assert set(runtime._dirty_logs) == {"non_finite:000001.SZ"}

        assert runtime.delete_rule(second.rule_id) is True
        assert runtime.state()["dirty_log_keys"] == 0
    finally:
        runtime.stop()


def test_dirty_log_keys_are_capped(tmp_path, monkeypatch) -> None:
    """限流表必须有上限：持续轮换 symbol 时不能无限膨胀。"""
    monkeypatch.setattr(trading_runtime, "_DIRTY_LOG_KEYS_MAX", 2)
    runtime = _runtime(tmp_path)
    try:
        for index in range(5):
            runtime._log_tick_drop("non_finite", f"S{index}", logging.WARNING, "x")
        assert runtime.state()["dirty_log_keys"] <= 2
    finally:
        runtime.stop()


def test_state_exposes_per_symbol_tick_age(tmp_path) -> None:
    """多 symbol 下要能看出「哪个 symbol 断流」，全局 last_tick_age 做不到。"""
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        runtime.add_rule(
            {
                "symbol": "000001.SZ",
                "side": "long",
                "qty": 100,
                "entry_price": 10.0,
                "stop_loss": 9.0,
            }
        )
        assert runtime.state()["symbol_tick_age"] == {SYMBOL: None, "000001.SZ": None}

        runtime.on_tick(_tick(100.0))
        ages = runtime.state()["symbol_tick_age"]
        assert ages[SYMBOL] is not None and ages[SYMBOL] >= 0
        assert ages["000001.SZ"] is None  # 该 symbol 从未收到通过闸门的 tick
        assert runtime.state()["last_tick_age"] is not None
    finally:
        runtime.stop()


def test_dirty_price_tick_does_not_poison_exchange_ts(tmp_path) -> None:
    """「价脏但 ts 最新」的 tick 不能把随后一条正常 tick 判成乱序丢掉。"""
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(
            Tick(
                SYMBOL,
                100.0,
                utc_ms_now(),
                ts_exchange="2026-12-23T10:00:00Z",
            )
        )
        runtime.on_tick(
            Tick(SYMBOL, 0.01, utc_ms_now(), ts_exchange="2026-12-23T10:00:09Z")
        )
        assert runtime.state()["ticks_price_anomaly"] == 1

        runtime.on_tick(
            Tick(SYMBOL, 94.0, utc_ms_now(), ts_exchange="2026-12-23T10:00:05Z")
        )
        state = runtime.state()
        assert state["ticks_out_of_order"] == 0
        assert state["decisions"] == 1
    finally:
        runtime.stop()


def test_dirty_ticks_do_not_refresh_feed_silence_clock(tmp_path) -> None:
    """被闸门丢弃的 tick 不能给静默看门狗续命。"""
    runtime = _runtime(tmp_path, enable_feed=True, feed_silence_halt_seconds=0.3)
    try:
        _add_stop_rule(runtime)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            runtime.on_tick(Tick(SYMBOL, 0.01, utc_ms_now()))  # 全部判脏
            time.sleep(0.05)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not runtime.state()["halted"]:
            time.sleep(0.05)
        state = runtime.state()
        assert state["halted"] is True
        assert "feed silent" in state["halt_reason"]
        assert state["ticks_price_anomaly"] > 0
    finally:
        runtime.stop()


def test_resume_reopens_feed_silence_window(tmp_path) -> None:
    """resume 后不能沿用旧的静默起算点导致 1 秒内被再次刹车。"""
    runtime = _runtime(tmp_path, enable_feed=True, feed_silence_halt_seconds=1.0)
    try:
        _add_stop_rule(runtime)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not runtime.state()["halted"]:
            time.sleep(0.05)
        assert runtime.state()["halted"] is True

        runtime.resume()
        assert runtime.state()["halted"] is False
        time.sleep(0.3)  # 旧实现会在这里因为旧起算点再次刹车
        assert runtime.state()["halted"] is False
        assert runtime.state()["last_tick_age"] is None
    finally:
        runtime.stop()


def test_ts_exchange_formats_are_normalized(tmp_path) -> None:
    """Z / +08:00 / epoch 毫秒混用不能误判乱序，坏格式只计数不抛异常。"""
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(
            Tick(
                SYMBOL,
                100.0,
                utc_ms_now(),
                ts_exchange="2026-12-23T09:30:00+08:00",  # = 01:30:00Z
            )
        )
        latest = datetime(2026, 12, 23, 1, 30, 6, tzinfo=timezone.utc)
        runtime.on_tick(
            Tick(
                SYMBOL,
                94.0,
                utc_ms_now(),
                ts_exchange=int(latest.timestamp() * 1000),  # 毫秒 epoch，更新
            )
        )
        state = runtime.state()
        assert state["ticks_out_of_order"] == 0
        assert state["ticks_bad_ts"] == 0
        assert state["decisions"] == 1

        runtime.on_tick(Tick(SYMBOL, 93.0, utc_ms_now(), ts_exchange="not-a-time"))
        assert runtime.state()["ticks_bad_ts"] == 1  # 坏格式跳过校验，不进乱序
    finally:
        runtime.stop()


def test_observer_only_sees_admitted_ticks(tmp_path) -> None:
    """SSE/observer 不能把被闸门丢弃的脏 tick 推给前端。"""
    seen: list[float] = []
    runtime = _runtime(tmp_path, tick_observer=lambda tick: seen.append(tick.price))
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        runtime.on_tick(_tick(0.01))
        assert seen == [100.0]
    finally:
        runtime.stop()


def test_non_finite_price_is_dropped(tmp_path) -> None:
    """NaN 的所有比较都为 False，必须在闸门最前面拦掉。"""
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(float("nan")))
        state = runtime.state()
        assert SYMBOL not in state["last_price"]
        assert state["ticks_price_anomaly"] == 1
        assert state["decisions"] == 0

        runtime.on_tick(_tick(94.0))
        assert runtime.state()["decisions"] == 1
    finally:
        runtime.stop()


def test_extension_wires_gate_params_from_cli(tmp_path) -> None:
    """新闸门参数必须能从 CLI 透传到运行时。"""
    parser = argparse.ArgumentParser()
    extension = TradingExtension()
    extension.register_cli(parser)
    args = parser.parse_args(
        [
            "--trading-price-deviation-pct",
            "5",
            "--trading-feed-silence-seconds",
            "2",
            "--trading-rebaseline-ticks",
            "4",
            "--trading-rebaseline-min-seconds",
            "5",
            "--trading-rebaseline-max-move-pct",
            "0",
        ]
    )
    ctx = ExtensionContext(
        args=args,
        event_bus=EventBus(),
        routes=RouteRegistry(),
        state_dir=str(tmp_path),
        stop_event=threading.Event(),
    )
    args.trading_state = str(tmp_path / "state.json")  # 不依赖 run.py 的默认路径
    extension.start(ctx)
    try:
        state = extension.status()["trading"]
        assert state["price_deviation_pct"] == 5.0
        assert state["feed_silence_halt_seconds"] == 2.0
        assert state["price_rebaseline_ticks"] == 4
        assert state["price_rebaseline_min_seconds"] == 5.0
        assert state["price_rebaseline_max_move_pct"] is None  # CLI 的 <=0 = 不限制
    finally:
        extension.stop()

    # CLI 的 <=0 约定映射为「关闭」，与运行时 None 语义一致
    assert _optional_positive(0.0) is None
    assert _optional_positive(-1.0) is None
    assert _optional_positive(2.5) == 2.5


# ---------------------------------------------------------------- 规则复位 / 失败重发
def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition not met in time")


def test_triggered_rule_can_be_rearmed(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    try:
        _add_stop_rule(runtime)
        rule_id = runtime.list_rules()[0]["rule_id"]
        runtime.on_tick(_tick(94.0))
        assert runtime.list_rules()[0]["status"] == "triggered"
        assert runtime.state()["rules_active"] == 0

        snapshot = runtime.rearm_rule(rule_id)
        assert snapshot is not None and snapshot["status"] == "active"
        assert runtime.state()["rules_active"] == 1
        assert runtime.rearm_rule(rule_id)["status"] == "active"  # 幂等
        assert runtime.rearm_rule("missing") is None

        runtime.on_tick(_tick(94.0))  # 复位后可再次触发
        assert runtime.state()["decisions"] == 2
    finally:
        runtime.stop()


def test_rearm_after_successful_dispatch_sends_new_order(tmp_path) -> None:
    """已成功发出的单 rearm 之后必须能真正重发。

    `intent_id` 参与 `rearm_count`；否则复位后的规则拿回同一个键，被执行器
    去重窗口当成重放静默吞掉——规则转回 triggered 却没有任何订单发出。
    """
    events: list[dict] = []
    runtime = _runtime(
        tmp_path, publish=lambda account, payload: events.append(payload)
    )
    try:
        _add_stop_rule(runtime)
        rule_id = runtime.list_rules()[0]["rule_id"]
        runtime.on_tick(_tick(94.0))
        _wait_until(lambda: runtime.state()["orders_sent"] == 1)
        first_order_id = events[0]["client_order_id"]

        snapshot = runtime.rearm_rule(rule_id)
        assert snapshot is not None and snapshot["rearm_count"] == 1

        runtime.on_tick(_tick(94.0))
        _wait_until(lambda: runtime.state()["orders_sent"] == 2)
        state = runtime.state()
        assert state["orders_deduped"] == 0
        assert events[-1]["client_order_id"] != first_order_id
    finally:
        runtime.stop()


def test_failed_dispatch_releases_dedupe_window(tmp_path) -> None:
    """发送失败的单没到券商，rearm 后同一个 intent_id 必须能重发。"""
    events: list[dict] = []
    executor = OrderExecutor(
        journal=_journal(tmp_path),
        redis_url="redis://127.0.0.1:1/0",
        stream="test:orders",
        dry_run=False,
        publish=lambda account, payload: events.append(payload),
        max_per_second=1000.0,
    )
    intent = OrderIntent(
        intent_id="dedupe-fail-1",
        rule_id="r1",
        account="acc",
        symbol=SYMBOL,
        side="sell",
        qty=100,
        order_type="market",
        reason="stop_loss",
        trigger_price=95.0,
        ts_engine=utc_ms_now(),
    )

    def boom(event: dict) -> None:
        raise RuntimeError("channel down")

    executor._xadd = boom  # type: ignore[method-assign]
    executor.start()
    try:
        assert executor.submit(intent) is True
        _wait_until(lambda: any(e["status"] == "failed" for e in events))

        executor._xadd = lambda event: None  # type: ignore[method-assign]
        assert executor.submit(intent) is True  # 去重窗口已释放
        _wait_until(lambda: any(e["status"] == "submitted" for e in events))
        assert executor.sent == 1
        assert executor.deduped == 0
    finally:
        executor.stop()


def test_halted_runtime_never_orders_through_gap(tmp_path) -> None:
    events: list[dict] = []
    runtime = _runtime(tmp_path, publish=lambda a, p: events.append(p))
    try:
        _add_stop_rule(runtime)
        runtime.on_tick(_tick(100.0))
        runtime.halt("operator")
        for price in (80.0, 78.0, 76.0):  # 已跌破 95，但刹车期间不得下单
            runtime.on_tick(_tick(price))
        assert runtime.state()["decisions"] == 0
        assert events == []
        assert runtime.list_rules()[0]["status"] == "active"
    finally:
        runtime.stop()


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (
            {
                "symbol": "",
                "side": "long",
                "qty": 1,
                "entry_price": 100,
                "stop_loss": 95,
            },
            "symbol is required",
        ),
        (
            {
                "symbol": "A",
                "side": "buy",
                "qty": 1,
                "entry_price": 100,
                "stop_loss": 95,
            },
            "side must be one of",
        ),
        (
            {
                "symbol": "A",
                "side": "long",
                "qty": 0,
                "entry_price": 100,
                "stop_loss": 95,
            },
            "qty must be > 0",
        ),
        (
            {"symbol": "A", "side": "long", "qty": 1, "entry_price": 100},
            "need at least one of",
        ),
        (
            {
                "symbol": "A",
                "side": "long",
                "qty": 1,
                "entry_price": 100,
                "stop_loss": 100,
            },
            "long stop_loss must be below",
        ),
        (
            {
                "symbol": "A",
                "side": "long",
                "qty": 1,
                "entry_price": 100,
                "take_profit": 99,
            },
            "long take_profit must be above",
        ),
        (
            {
                "symbol": "A",
                "side": "short",
                "qty": 1,
                "entry_price": 100,
                "stop_loss": 99,
            },
            "short stop_loss must be above",
        ),
        (
            {
                "symbol": "A",
                "side": "short",
                "qty": 1,
                "entry_price": 100,
                "take_profit": 101,
            },
            "short take_profit must be below",
        ),
        (
            {
                "symbol": "A",
                "side": "long",
                "qty": 1,
                "entry_price": 100,
                "stop_loss": "abc",
            },
            "stop_loss must be a number",
        ),
    ],
)
def test_parse_rule_rejects_bad_payload(payload, message) -> None:
    with pytest.raises(ValueError, match=message):
        parse_rule(payload)


def test_parse_rule_sets_trailing_watermark() -> None:
    long_rule = parse_rule(
        {
            "symbol": "A",
            "side": "LONG",
            "qty": 1,
            "entry_price": 100,
            "trailing_distance": 5,
        }
    )
    assert long_rule.side == "long" and long_rule.high_watermark == 100.0
    short_rule = parse_rule(
        {
            "symbol": "A",
            "side": "short",
            "qty": 1,
            "entry_price": 100,
            "trailing_distance": 5,
        }
    )
    assert short_rule.low_watermark == 100.0 and short_rule.high_watermark is None


# ---------------------------------------------------------------- API
def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _http(method: str, url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=5) as response:
        return response.status, json.loads(response.read())


def test_trading_api_crud_and_halt(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    bus = EventBus()
    bus.register_topic(ORDER_TOPIC, history=100)
    bus.register_topic(TICK_TOPIC, history=10)
    routes = RouteRegistry()
    stop_event = threading.Event()
    register_routes(
        routes,
        get_runtime=lambda: runtime,
        bus=bus,
        stop_event=stop_event,
    )
    port = _free_port()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        extension_routes=routes,
    )
    api.start()
    base = f"http://127.0.0.1:{port}/api/v1/trading"
    try:
        status, body = _http(
            "POST",
            f"{base}/rules",
            {
                "symbol": SYMBOL,
                "account": "acc",
                "side": "long",
                "qty": 100,
                "entry_price": 100.0,
                "stop_loss": 95.0,
            },
        )
        assert status == 201
        rule_id = body["rule"]["rule_id"]

        assert _http("GET", f"{base}/state")[1]["rules_active"] == 1
        assert _http("GET", f"{base}/rules")[1]["count"] == 1

        halted = _http("POST", f"{base}/halt", {"reason": "test"})[1]
        assert halted["halted"] is True and halted["halt_reason"] == "test"
        assert _http("POST", f"{base}/resume")[1]["halted"] is False

        # 规则触发后由运维显式复位；未知规则 404
        runtime.on_tick(Tick(symbol=SYMBOL, price=94.0, ts_engine=utc_ms_now()))
        assert runtime.list_rules()[0]["status"] == "triggered"
        status, body = _http("POST", f"{base}/rearm", {"rule_id": rule_id})
        assert status == 200 and body["rearmed"] is True
        assert body["rule"]["status"] == "active"
        with pytest.raises(urllib.error.HTTPError) as missing:
            _http("POST", f"{base}/rearm", {"rule_id": "nope"})
        assert missing.value.code == 404
        with pytest.raises(urllib.error.HTTPError) as bad:
            _http("POST", f"{base}/rearm", {})
        assert bad.value.code == 400

        assert _http("DELETE", f"{base}/rules/{rule_id}")[1]["deleted"] is True
        assert _http("GET", f"{base}/rules")[1]["count"] == 0
    finally:
        stop_event.set()
        api.stop()
        runtime.stop()


def _read_sse_event(resp, expected: str, limit: int = 80) -> dict:
    for _ in range(limit):
        line = resp.readline()
        if not line:
            raise AssertionError("SSE 连接提前结束")
        if line.startswith(f"event: {expected}".encode()):
            data_line = resp.readline()
            assert data_line.startswith(b"data: ")
            return json.loads(data_line[len(b"data: ") :])
    raise AssertionError(f"未收到 {expected} 事件")


def test_business_sse_streams(tmp_path) -> None:
    runtime = _runtime(tmp_path)
    bus = EventBus()
    bus.register_topic(ORDER_TOPIC, history=100)
    bus.register_topic(TICK_TOPIC, history=10)
    routes = RouteRegistry()
    stop_event = threading.Event()
    register_routes(
        routes,
        get_runtime=lambda: runtime,
        bus=bus,
        stop_event=stop_event,
    )
    port = _free_port()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=port,
        auth_token="",
        extension_routes=routes,
    )
    api.start()
    try:
        ticks = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/v1/stream/ticks?symbols={SYMBOL}", timeout=5
        )
        try:
            bus.publish(TICK_TOPIC, {"symbol": SYMBOL, "price": 101.0}, key=SYMBOL)
            tick_event = _read_sse_event(ticks, "tick")
            assert tick_event["symbol"] == SYMBOL and tick_event["kind"] == "tick"
        finally:
            ticks.close()

        orders = urllib.request.urlopen(
            f"http://127.0.0.1:{port}/api/v1/stream/orders"
            f"?client_id=acc&last_event_id=0",
            timeout=5,
        )
        try:
            bus.publish(
                ORDER_TOPIC, {"account": "acc", "reason": "stop_loss"}, key="acc"
            )
            order_event = _read_sse_event(orders, "order")
            assert order_event["account"] == "acc"
            assert order_event["kind"] == "order"
        finally:
            orders.close()
    finally:
        stop_event.set()
        api.stop()
        runtime.stop()
