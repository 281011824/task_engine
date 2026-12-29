"""交易低延迟模块的边界行为记录（P0 只记录，不作为告警判据）。

这些用例固定暴露交易热路径的 8 条已知边界。其中 5 条已在 P0 边界治理中修掉
（陈旧快照、行情静默、脏价格、乱序 tick、队列满停机），用例保留是为了防回归；
其余 3 条仍是**当前实现的开放行为**（下单失败后规则滞留 triggered、刹车期间
价格穿越、无独立 re-arm 路由）。门禁只把它们打印进对比报告，不据此判定失败；
唯一视为失败的是「用例执行抛异常」——那说明基线本身被破坏。

用法:
  python3 tests/audit/bench_boundaries.py --out /tmp/boundaries.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_common import write_json
from task_engine.business.trading import api as trading_api
from task_engine.business.trading.executor import OrderExecutor
from task_engine.business.trading.feed import RedisTickFeed
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.events import EventBus
from task_engine.core.extensions import RouteRegistry
from trading_helpers import make_intent, make_rule, make_runtime, make_tick

TS_NOW = "2026-12-21T10:00:00.000Z"


def _runtime(tmp: str, rules: list[Any], **kwargs: Any) -> Any:
    return make_runtime(str(Path(tmp) / "state.json"), rules, **kwargs)


class _FakeRedis:
    """最小 get-only 客户端，供快照恢复用例注入过期数据。"""

    def __init__(self, data: dict[str, str]) -> None:
        self._data = data

    def get(self, key: str) -> str | None:
        return self._data.get(key)


def case_stale_snapshot() -> dict[str, Any]:
    """过期快照恢复后是否仍参与实时判定（已修：快照只回填最新价）。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_stale_")
    events: list[dict[str, Any]] = []
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        publish=lambda account, payload: events.append(payload),
    )
    try:
        feed = RedisTickFeed(
            redis_url="redis://127.0.0.1:1/0",
            channel="audit:ticks",
            snapshot_prefix="audit:last:",
            symbols=lambda: ["AAA"],
            on_tick=runtime.on_tick,
        )
        stale = json.dumps(
            {
                "symbol": "AAA",
                "price": 80.0,
                "ts_engine": "2026-12-18T09:30:00.000Z",
                "ts_exchange": "2026-12-18T09:30:00.000Z",
            }
        )
        feed._recover_snapshots(_FakeRedis({"audit:last:AAA": stale}))
        time.sleep(0.2)
        state = runtime.state()
        return {
            "triggered": state["decisions"],
            "rule_status": runtime.list_rules()[0]["status"],
            "last_price": state["last_price"].get("AAA"),
            "ticks_snapshot": state["ticks_snapshot"],
            "order_trigger_price": events[0]["trigger_price"] if events else None,
            "note": ("快照只回填最新价并计入 ticks_snapshot，不再进入规则评估（已修）"),
        }
    finally:
        runtime.stop()


def case_silent_feed() -> dict[str, Any]:
    """行情通道不可达时是否刹车或暴露「最新 tick 年龄」。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_silent_")
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        enable_feed=True,
        tick_channel="audit:none",
        feed_silence_halt_seconds=0.6,
    )
    try:
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not runtime.state()["halted"]:
            time.sleep(0.05)
        state = runtime.state()
        return {
            "feed_status": state["feed_status"],
            "halted": state["halted"],
            "halt_reason": state["halt_reason"],
            "last_tick_age": state["last_tick_age"],
            "note": (
                "看门狗默认关闭（非交易时段会误刹）；显式配置 "
                "feed_silence_halt_seconds 后静默超时即刹车（已修）"
            ),
        }
    finally:
        runtime.stop()


def case_price_anomaly() -> dict[str, Any]:
    """异常价格（0.01）是否会触发市价单。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_price_")
    events: list[dict[str, Any]] = []
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        publish=lambda account, payload: events.append(payload),
    )
    try:
        runtime.on_tick(make_tick(price=0.01, ts_engine=TS_NOW))
        time.sleep(0.2)
        state = runtime.state()
        return {
            "decisions": state["decisions"],
            "ticks_price_anomaly": state["ticks_price_anomaly"],
            "order_trigger_price": events[0]["trigger_price"] if events else None,
            "halted": state["halted"],
            "note": (
                "偏离上一价/入场价超 price_deviation_pct（默认 30%）的 tick "
                "直接丢弃，不写入价格基线、不触发市价单（已修）"
            ),
        }
    finally:
        runtime.stop()


def case_out_of_order() -> dict[str, Any]:
    """迟到的旧 tick 是否会把最新价回退并触发止损。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_order_")
    events: list[dict[str, Any]] = []
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        publish=lambda account, payload: events.append(payload),
    )
    try:
        runtime.on_tick(
            make_tick(
                price=120.0,
                ts_engine="2026-12-21T10:00:05.000Z",
                ts_exchange="2026-12-21T10:00:05.000Z",
            )
        )
        first = runtime.state()["last_price"]["AAA"]
        runtime.on_tick(
            make_tick(
                price=94.0,
                ts_engine="2026-12-21T10:00:01.000Z",
                ts_exchange="2026-12-21T10:00:01.000Z",
            )
        )
        time.sleep(0.2)
        state = runtime.state()
        return {
            "last_price_after_newer": first,
            "last_price_after_older": state["last_price"]["AAA"],
            "ticks_out_of_order": state["ticks_out_of_order"],
            "decisions_from_older_tick": state["decisions"],
            "note": (
                "按 ts_exchange 单调性丢弃迟到 tick，最新价不回退（已修）；"
                "不提供 ts_exchange 的源无法检测"
            ),
        }
    finally:
        runtime.stop()


def case_queue_full() -> dict[str, Any]:
    """订单队列打满时是否刹车，以及此时 stop() 是否被阻塞。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_full_")
    release = threading.Event()

    def blocking_publish(account: str, payload: dict[str, Any]) -> None:
        release.wait(2.0)

    runtime = _runtime(
        tmp,
        [make_rule(f"r{i}", f"S{i}") for i in range(3)],
        publish=blocking_publish,
        max_queue=1,
        max_per_second=1e9,
    )
    try:
        for i in range(3):
            runtime.on_tick(make_tick(price=80.0, symbol=f"S{i}", ts_engine=TS_NOW))
            time.sleep(0.05)
        state = runtime.state()
        # 单测 sentinel 行为：队列满且消费线程未启动时 stop() 不得卡死
        probe = OrderExecutor(
            journal=DeliveryJournal(Path(tmp) / "probe_delivery.db"),
            redis_url="redis://127.0.0.1:1/0",
            stream="audit:orders",
            dry_run=True,
            publish=lambda account, payload: None,
            max_queue=1,
        )
        probe.submit(make_intent("probe-full"))
        started = time.monotonic()
        probe.stop()
        stop_cost_ms = round((time.monotonic() - started) * 1000, 2)
        release.set()
        stopper = threading.Thread(target=runtime.stop, name="stop-probe", daemon=True)
        stopper.start()
        stopper.join(3.0)
        return {
            "halted": state["halted"],
            "halt_reason": state["halt_reason"],
            "decisions": state["decisions"],
            "queue_depth": state["order_queue"],
            "full_queue_stop_cost_ms": stop_cost_ms,
            "full_queue_stop_blocked": stop_cost_ms > 500,
            "runtime_stop_finished": not stopper.is_alive(),
            "note": (
                "有界队列满 -> 刹车；sentinel 改用 put_nowait，队列满时 stop() 立即返回"
                "（已修）；runtime 停机耗时仍受在途 publish 回调约束"
            ),
        }
    finally:
        release.set()


def case_send_failure() -> dict[str, Any]:
    """下单失败刹车后，规则是否停留在 triggered 导致不再重试。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_fail_")
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        dry_run=False,
    )
    try:
        runtime.on_tick(make_tick(price=94.0, ts_engine=TS_NOW))
        for _ in range(50):
            if runtime.state()["halted"]:
                break
            time.sleep(0.05)
        before = runtime.state()
        runtime.resume()
        runtime.on_tick(make_tick(price=93.0, ts_engine=TS_NOW))
        time.sleep(0.2)
        return {
            "halted_after_send_failure": before["halted"],
            "orders_failed": before["orders_failed"],
            "decisions": before["decisions"],
            "rule_status": runtime.list_rules()[0]["status"],
            "decisions_after_resume_next_tick": runtime.state()["decisions"],
            "note": "下单失败即刹车，但规则已标记 triggered；resume 后不会重发止损单",
        }
    finally:
        runtime.stop()


def case_halt_gap() -> dict[str, Any]:
    """刹车期间价格穿越后，恢复时按什么价格触发。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_gap_")
    events: list[dict[str, Any]] = []
    runtime = _runtime(
        tmp,
        [make_rule("r1", "AAA")],
        publish=lambda account, payload: events.append(payload),
        # 本用例只考察缺口行为，关掉价格合理性带以免 40% 偏差把 tick 丢掉
        price_deviation_pct=None,
    )
    try:
        runtime.halt("operator")
        runtime.on_tick(make_tick(price=60.0, ts_engine=TS_NOW))
        while_halted = runtime.state()["decisions"]
        runtime.resume()
        runtime.on_tick(make_tick(price=60.0, ts_engine=TS_NOW))
        time.sleep(0.2)
        return {
            "decisions_while_halted": while_halted,
            "decisions_after_resume": runtime.state()["decisions"],
            "trigger_price": events[0]["trigger_price"] if events else None,
            "note": "刹车期间价格已穿仓，恢复后在 60 触发（原止损 95），无缺口保护",
        }
    finally:
        runtime.stop()


def case_no_rearm() -> dict[str, Any]:
    """触发后规则进入终态，是否存在 re-arm / 补偿入口。"""
    tmp = tempfile.mkdtemp(prefix="te_bd_rearm_")
    runtime = _runtime(tmp, [make_rule("r1", "AAA")])
    try:
        runtime.on_tick(make_tick(price=94.0, ts_engine=TS_NOW))
        runtime.on_tick(make_tick(price=94.0, ts_engine=TS_NOW))
        rules = runtime.list_rules()
        # 从真实路由注册结果导出，避免手写路由清单与实现漂移
        registry = RouteRegistry()
        trading_api.register_routes(
            registry,
            get_runtime=lambda: runtime,
            bus=EventBus(),
            stop_event=threading.Event(),
        )
        routes = sorted(f"{method} {path}" for method, path, _ in registry._routes)
        return {
            "decisions": runtime.state()["decisions"],
            "rule_status": rules[0]["status"],
            "has_rearm_endpoint": any("rearm" in path.lower() for path in routes),
            "routes": routes,
            "note": (
                "触发后进入终态 triggered 且从索引移除；无独立 /rearm 路由与撤单补偿"
                "（executor.rearm 只复位失败刹车闩锁）"
            ),
        }
    finally:
        runtime.stop()


CASES = {
    "stale_snapshot": case_stale_snapshot,
    "silent_feed": case_silent_feed,
    "price_anomaly": case_price_anomaly,
    "out_of_order": case_out_of_order,
    "queue_full": case_queue_full,
    "send_failure": case_send_failure,
    "halt_gap": case_halt_gap,
    "no_rearm": case_no_rearm,
}


def collect() -> tuple[dict[str, Any], list[str]]:
    """逐个执行边界用例，返回 (结果, 失败原因列表)。"""
    result: dict[str, Any] = {}
    failures: list[str] = []
    for name, case in CASES.items():
        print(f"boundary {name} ...", file=sys.stderr, flush=True)
        try:
            result[name] = case()
        except Exception as exc:  # noqa: BLE001 - 单例隔离，任何异常都要暴露而非中断其余用例
            detail = f"{type(exc).__name__}: {exc}"
            result[name] = {"error": detail}
            failures.append(f"{name}: {detail}")
            print(f"boundary {name} FAILED: {detail}", file=sys.stderr, flush=True)
    return result, failures


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="交易模块边界行为记录")
    parser.add_argument(
        "--profile",
        choices=("full", "quick"),
        default="full",
        help="边界用例耗时与 profile 无关，接受该参数是为了与其它测量脚本统一调用",
    )
    parser.add_argument("--out", default="/tmp/te_audit/boundaries.json")
    args = parser.parse_args(argv)

    result, failures = collect()
    write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if failures:
        print(f"boundary cases failed: {len(failures)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
