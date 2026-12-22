"""交易热路径：规则评估、状态持久化、dry-run 执行与 API 测试。"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.request

import pytest
from task_engine.business.trading import TradingRuntime
from task_engine.business.trading.api import ORDER_TOPIC, TICK_TOPIC, register_routes
from task_engine.business.trading.engine import evaluate
from task_engine.business.trading.executor import OrderExecutor
from task_engine.business.trading.models import OrderIntent, Rule, Tick, parse_rule
from task_engine.core.events import EventBus, utc_ms_now
from task_engine.core.extensions import RouteRegistry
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
        enable_feed=False,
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


# ---------------------------------------------------------------- 评估逻辑
def test_long_stop_loss_triggers_once() -> None:
    rule = _rule()
    assert evaluate(rule, _tick(96)) is None
    intent = evaluate(rule, _tick(95))
    assert intent is not None
    assert intent.reason == "stop_loss" and intent.side == "sell"
    assert intent.qty == 100 and intent.client_order_id == intent.intent_id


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
def test_executor_dry_run_publishes_event() -> None:
    events: list[tuple[str, dict]] = []
    executor = OrderExecutor(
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
