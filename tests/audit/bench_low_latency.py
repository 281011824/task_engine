"""低延迟链路测量：tick -> 评估 -> 订单 -> SSE，含并发干扰。

用法:
  python3 tests/audit/bench_low_latency.py --profile full --out /tmp/low.json

输出为 JSON，键路径与 `slo.json` 的 `path` 字段一一对应。
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

if __package__ in (None, ""):  # 直接以脚本运行时，让同级模块可导入
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_common import (
    env_info,
    percentile,
    stat_summary,
    temp_dir,
    write_json,
)
from task_engine.business.trading import api as trading_api
from task_engine.business.trading.engine import evaluate
from task_engine.business.trading.executor import OrderExecutor
from task_engine.business.trading.feed import RedisTickFeed
from task_engine.business.trading.models import Tick
from task_engine.core.delivery import DeliveryJournal
from task_engine.core.events import EventBus, utc_ms_now
from task_engine.core.extensions import RouteRegistry
from task_engine.network.http.api_server import APIServer
from trading_helpers import (
    make_intent,
    make_rules,
    make_runtime,
    make_tick,
)

TS = "2026-01-01T00:00:00.000Z"


def profile_counts(profile: str) -> dict[str, Any]:
    """按 profile 返回各子测量的规模；full 用于基线，quick 用于快速回归。"""
    full = profile == "full"
    return {
        "evaluate": 500_000 if full else 60_000,
        "scale_ticks_small": 100_000 if full else 20_000,
        "scale_ticks_big": 8_000 if full else 1_500,
        "adds": 15 if full else 6,
        "add_seconds": 2.0 if full else 1.0,
        "order_cases": (
            [(50.0, 1), (50.0, 10), (50.0, 50), (1000.0, 10), (1000.0, 50)]
            if full
            else [(50.0, 1), (1000.0, 10)]
        ),
        "executor_noop": 20_000 if full else 800,
        "executor_slow": 300 if full else 100,
        "sse_ticks": 400 if full else 60,
        "interference_seconds": 2.0 if full else 1.0,
        "feed_decode": 100_000 if full else 20_000,
    }


def bench_evaluate(n: int) -> dict[str, Any]:
    """纯函数判定：单条规则的触发判断开销。"""
    rule = make_rules(1, stop_loss=50.0)[0]
    tick = make_tick()
    lat: list[float] = []
    started = time.perf_counter()
    for _ in range(n):
        begin = time.perf_counter_ns()
        evaluate(rule, tick)
        lat.append((time.perf_counter_ns() - begin) / 1e6)
    elapsed = time.perf_counter() - started
    out = stat_summary("evaluate(1 rule)", lat, elapsed)
    out["us_per_call"] = round(elapsed / n * 1e6, 3)
    return out


def bench_on_tick_scaling(counts: dict[str, Any]) -> dict[str, Any]:
    """同一 symbol 上规则数增长时，单次 on_tick 的耗时（暴露 O(R) 索引）。"""
    result: dict[str, Any] = {}
    for rule_count in (1, 100, 1000, 5000):
        path = str(Path(temp_dir(f"te_scale{rule_count}_")) / "state.json")
        runtime = make_runtime(path, make_rules(rule_count))
        ticks = (
            counts["scale_ticks_big"]
            if rule_count > 1000
            else counts["scale_ticks_small"]
        )
        lat: list[float] = []
        try:
            started = time.perf_counter()
            for _ in range(ticks):
                begin = time.perf_counter_ns()
                runtime.on_tick(make_tick())
                lat.append((time.perf_counter_ns() - begin) / 1e6)
            elapsed = time.perf_counter() - started
            result[f"{rule_count}_rules"] = stat_summary(
                f"on_tick({rule_count} rules same symbol)", lat, elapsed
            )
        finally:
            runtime.stop()
    return result


def bench_add_rule_blocking(counts: dict[str, Any]) -> dict[str, Any]:
    """规则写盘（含 fsync）是否阻塞行情热路径。"""
    path = str(Path(temp_dir("te_addrule_")) / "state.json")
    runtime = make_runtime(path, make_rules(1))
    lat: list[float] = []
    gaps: list[float] = []
    add_lat: list[float] = []
    stop = threading.Event()

    def ticker() -> None:
        last = time.perf_counter_ns()
        while not stop.is_set():
            begin = time.perf_counter_ns()
            runtime.on_tick(make_tick())
            now = time.perf_counter_ns()
            lat.append((now - begin) / 1e6)
            gaps.append((begin - last) / 1e6)
            last = begin

    thread = threading.Thread(target=ticker, name="audit-ticker", daemon=True)
    thread.start()
    time.sleep(0.3)
    try:
        for _ in range(counts["adds"]):
            begin = time.perf_counter_ns()
            runtime.add_rule(
                {
                    "symbol": "AAA",
                    "account": "acc",
                    "side": "long",
                    "qty": 1,
                    "entry_price": 100.0,
                    "stop_loss": 50.0,
                }
            )
            add_lat.append((time.perf_counter_ns() - begin) / 1e6)
            time.sleep(0.02)
        remaining = counts["add_seconds"] - 0.3 - counts["adds"] * 0.02
        time.sleep(max(0.2, remaining))
    finally:
        stop.set()
        thread.join(2.0)
        rules_total = runtime.state()["rules_total"]
        runtime.stop()
    return {
        "on_tick_under_add_rule": stat_summary("on_tick while add_rule fsync", lat),
        "tick_gap": stat_summary("inter-tick gap while add_rule", gaps),
        "add_rule": stat_summary("add_rule(save+fsync, holds runtime lock)", add_lat),
        "rules_total": rules_total,
    }


def _order_cycle(rate: float, burst: int) -> tuple[list[float], int]:
    """跑一轮（burst 笔同时触发），返回本轮延迟与结束后队列深度。"""
    path = str(Path(temp_dir(f"te_order{burst}_")) / "state.json")
    rules = make_rules(burst, stop_loss=95.0, symbol_prefix="S")
    events: list[tuple[str, int]] = []
    lock = threading.Lock()
    done = threading.Event()

    def publish(account: str, payload: dict[str, Any]) -> None:
        with lock:
            events.append((payload["rule_id"], time.perf_counter_ns()))
            if len(events) >= burst:
                done.set()

    runtime = make_runtime(path, rules, publish=publish, max_per_second=rate)
    try:
        submits: dict[str, int] = {}
        for i in range(burst):
            submits[f"r{i}"] = time.perf_counter_ns()
            runtime.on_tick(make_tick(price=94.0, symbol=f"S{i}"))
        if not done.wait(10.0):
            raise RuntimeError(
                f"rate={rate} burst={burst}: 仅收到 {len(events)}/{burst} 个订单事件"
            )
        with lock:
            lat = [(ts - submits[rid]) / 1e6 for rid, ts in events]
        return lat, int(runtime.state()["order_queue"])
    finally:
        runtime.stop()


def _order_case(rate: float, burst: int, cycles: int) -> dict[str, Any]:
    """多轮采样后汇总；单笔场景用多轮消除「一轮一个样本」的偶然性。"""
    lat: list[float] = []
    queue_depth = 0
    for _ in range(cycles):
        cycle_lat, queue_depth = _order_cycle(rate, burst)
        lat.extend(cycle_lat)
    out = stat_summary(f"tick->order publish (rate={int(rate)}/s, burst={burst})", lat)
    out["queue_depth_after"] = queue_depth
    return out


def bench_order_latency(counts: dict[str, Any]) -> dict[str, Any]:
    """决策 -> 订单发布回调的端到端延迟（含执行器限速排队）。"""
    return {
        f"rate{int(rate)}_burst{burst}": _order_case(
            rate, burst, 30 if burst == 1 else 1
        )
        for rate, burst in counts["order_cases"]
    }


def _run_executor(n: int, slow_ms: float) -> dict[str, Any]:
    events: list[float] = []
    lock = threading.Lock()
    done = threading.Event()

    def publish(account: str, payload: dict[str, Any]) -> None:
        if slow_ms:
            time.sleep(slow_ms / 1000.0)
        with lock:
            events.append(time.perf_counter_ns())
            if len(events) >= n:
                done.set()

    executor = OrderExecutor(
        journal=DeliveryJournal(
            Path(tempfile.mkdtemp(prefix="te_bench_lat_")) / "d.db"
        ),
        redis_url="redis://127.0.0.1:1/0",
        stream="audit:orders",
        dry_run=True,
        publish=publish,
        max_queue=n + 10,
        max_per_second=1e9,
    )
    executor.start()
    submits: list[int] = []
    try:
        started = time.perf_counter()
        for i in range(n):
            submits.append(time.perf_counter_ns())
            executor.submit(make_intent(f"i{i}"))
        if not done.wait(30.0):
            raise RuntimeError(
                f"executor publish={slow_ms}ms: 仅完成 {len(events)}/{n}"
            )
        elapsed = time.perf_counter() - started
        sent = executor.sent
        failed = executor.failed
    finally:
        executor.stop()
    with lock:
        lat = [
            (event - submit) / 1e6
            for submit, event in zip(submits, events, strict=True)
        ]
    out = stat_summary(f"executor dispatch (publish={slow_ms}ms)", lat, elapsed)
    out["sent"] = sent
    out["failed"] = failed
    return out


def bench_executor_ceiling(counts: dict[str, Any]) -> dict[str, Any]:
    """执行器在「发布零耗时」与「发布 1ms」两种条件下的吞吐上限。"""
    return {
        "noop_publish": _run_executor(counts["executor_noop"], 0.0),
        "slow_publish_1ms": _run_executor(counts["executor_slow"], 1.0),
    }


def _sse_reader(
    url: str,
    out: list[float],
    stop: threading.Event,
    errors: list[str],
) -> None:
    """持续读取 SSE，把 data.t_send 与本地时钟之差记为延迟（ms）。"""
    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            while not stop.is_set():
                line = resp.readline()
                if not line:
                    return
                if not line.startswith(b"data: "):
                    continue
                data = json.loads(line[len(b"data: ") :])
                if "t_send" in data:
                    out.append((time.perf_counter() - data["t_send"]) * 1000.0)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        errors.append(f"{url}: {type(exc).__name__}: {exc}")


def _serve_trading_runtime(
    runtime: Any, bus: EventBus, stop: threading.Event
) -> APIServer:
    """把交易扩展路由挂到临时 APIServer 上，返回已启动的实例。"""
    routes = RouteRegistry()
    trading_api.register_routes(
        routes, get_runtime=lambda: runtime, bus=bus, stop_event=stop
    )
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=0,
        auth_token="",
        extension_routes=routes,
    )
    api.start()
    return api


def bench_sse(
    ticks: int,
    spacing_ms: float,
    load_workers: int,
    errors: list[str],
) -> dict[str, Any]:
    """publish -> SSE 客户端可见的延迟；`load_workers` 制造 HTTP 并发干扰。"""
    path = str(Path(temp_dir("te_sse_")) / "state.json")
    rules = make_rules(1, stop_loss=95.0)
    bus = EventBus()
    bus.register_topic("market.ticks", history=256, max_subscribers=64)
    bus.register_topic("trading.orders", history=1000, max_subscribers=256)

    def observer(tick: Tick) -> None:
        bus.publish(
            "market.ticks",
            {
                "symbol": tick.symbol,
                "price": tick.price,
                "ts_engine": tick.ts_engine,
                "ts_exchange": tick.ts_exchange,
                "source": tick.source,
                "t_send": time.perf_counter(),
            },
            key=tick.symbol,
        )

    def publish_order(account: str, payload: dict[str, Any]) -> None:
        payload["t_send"] = time.perf_counter()
        bus.publish("trading.orders", payload, key=account)

    runtime = make_runtime(
        path,
        rules,
        publish=publish_order,
        observer=observer,
        max_per_second=1000.0,
    )
    stop = threading.Event()
    api = _serve_trading_runtime(runtime, bus, stop)
    base = f"http://127.0.0.1:{api._actual_port}"
    tick_lat: list[float] = []
    order_lat: list[float] = []
    threads = [
        threading.Thread(
            target=_sse_reader,
            name="sse-ticks",
            daemon=True,
            args=(f"{base}/api/v1/stream/ticks?symbols=AAA", tick_lat, stop, errors),
        ),
        threading.Thread(
            target=_sse_reader,
            name="sse-orders",
            daemon=True,
            args=(
                f"{base}/api/v1/stream/orders?client_id=acc&last_event_id=0",
                order_lat,
                stop,
                errors,
            ),
        ),
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.6)

    load_stop = threading.Event()
    load_qps: list[float] = []
    load_errors: list[str] = []

    def http_load() -> None:
        count = 0
        started = time.perf_counter()
        while not load_stop.is_set():
            try:
                with urllib.request.urlopen(
                    f"{base}/api/v1/trading/state", timeout=5
                ) as resp:
                    resp.read()
                count += 1
            except (urllib.error.URLError, TimeoutError) as exc:
                load_errors.append(f"{type(exc).__name__}: {exc}")
                load_stop.set()
        load_qps.append(count / max(1e-6, time.perf_counter() - started))

    loaders = [
        threading.Thread(target=http_load, name=f"load-{i}", daemon=True)
        for i in range(load_workers)
    ]
    for thread in loaders:
        thread.start()

    try:
        for _ in range(ticks):
            runtime.on_tick(make_tick(ts_engine=utc_ms_now()))
            time.sleep(spacing_ms / 1000.0)
        time.sleep(0.5)
        runtime.on_tick(make_tick(price=94.0, ts_engine=utc_ms_now()))
        time.sleep(0.5)
    finally:
        load_stop.set()
        stop.set()
        for thread in threads:
            thread.join(1.0)
        for thread in loaders:
            thread.join(1.0)
        api.stop()
        runtime.stop()
    if len(tick_lat) < max(1, ticks // 2):
        raise RuntimeError(
            f"SSE 只收到 {len(tick_lat)}/{ticks} 个 tick，订阅链路不可信"
        )
    if not order_lat:
        raise RuntimeError("决策后未收到任何 SSE 订单事件")
    if load_workers and not load_qps:
        raise RuntimeError("HTTP 负载线程未产出任何吞吐数据")
    return {
        "tick_sse": stat_summary(
            f"publish->SSE client (load={load_workers})", tick_lat
        ),
        "order_sse": stat_summary(
            f"decision->SSE client (load={load_workers})", order_lat
        ),
        "http_load_qps": (round(statistics.fmean(load_qps), 1) if load_qps else 0.0),
        "ticks_arrived": len(tick_lat),
        "load_errors": load_errors,
    }


def bench_interference(seconds: float, errors: list[str]) -> dict[str, Any]:
    """1kHz 行情下叠加 HTTP / CPU 干扰，观察 on_tick 与 tick 间隔抖动。"""
    path = str(Path(temp_dir("te_interf_")) / "state.json")
    rules = make_rules(1, stop_loss=95.0)
    runtime = make_runtime(path, rules)
    stop = threading.Event()
    api = _serve_trading_runtime(runtime, EventBus(), stop)
    base = f"http://127.0.0.1:{api._actual_port}"
    result: dict[str, Any] = {}

    def measure(tag: str, kind: str, workers: int) -> None:
        lat: list[float] = []
        gaps: list[float] = []
        tick_stop = threading.Event()
        load_stop = threading.Event()
        counters = {"ops": 0}

        def ticker() -> None:
            last = time.perf_counter_ns()
            while not tick_stop.is_set():
                begin = time.perf_counter_ns()
                runtime.on_tick(make_tick(ts_engine=utc_ms_now()))
                now = time.perf_counter_ns()
                lat.append((now - begin) / 1e6)
                gaps.append((begin - last) / 1e6)
                last = begin
                time.sleep(0.001)

        def http_load() -> None:
            while not load_stop.is_set():
                try:
                    with urllib.request.urlopen(
                        f"{base}/api/v1/trading/state", timeout=5
                    ) as resp:
                        resp.read()
                    counters["ops"] += 1
                except (urllib.error.URLError, TimeoutError) as exc:
                    errors.append(f"http_load: {type(exc).__name__}: {exc}")
                    return

        def cpu_load() -> None:
            while not load_stop.is_set():
                acc = 0
                for i in range(200_000):
                    acc += i * i
                counters["ops"] += 1

        thread = threading.Thread(target=ticker, name=f"tick-{tag}", daemon=True)
        thread.start()
        loaders = []
        target: Callable[[], None] = http_load if kind == "http" else cpu_load
        for _ in range(workers):
            worker = threading.Thread(target=target, name=f"{kind}-{tag}", daemon=True)
            worker.start()
            loaders.append(worker)
        time.sleep(seconds)
        tick_stop.set()
        load_stop.set()
        thread.join(2.0)
        for worker in loaders:
            worker.join(1.0)
        if thread.is_alive():
            raise RuntimeError(f"{tag}: ticker 线程未在 2s 内退出，结果不可信")
        if kind == "http" and counters["ops"] == 0:
            raise RuntimeError(
                f"{tag}: HTTP 负载一次都没成功，不能把空载数字当作干扰结果"
            )
        out = stat_summary(f"on_tick 1kHz ({tag})", lat)
        out["gap_p99_ms"] = round(percentile(gaps, 99), 4)
        out["gap_max_ms"] = round(max(gaps), 4) if gaps else 0.0
        out["load_ops"] = counters["ops"]
        result[tag] = out

    try:
        measure("idle", "none", 0)
        measure("http8", "http", 8)
        measure("cpu4", "cpu", 4)
    finally:
        stop.set()
        api.stop()
        runtime.stop()
    return result


def bench_feed_decode(n: int) -> dict[str, Any]:
    """行情解码与时间戳格式化开销（不含网络）。"""
    feed = RedisTickFeed(
        redis_url="redis://127.0.0.1:1/0",
        channel="audit:ticks",
        snapshot_prefix="audit:last:",
        symbols=list,
        on_tick=lambda tick: None,
    )
    raw = json.dumps(
        {
            "symbol": "AAA",
            "price": 100.25,
            "ts_engine": "2026-12-21T10:00:00.000Z",
            "ts_exchange": "2026-12-21T10:00:00.000Z",
        }
    )
    lat: list[float] = []
    started = time.perf_counter()
    for _ in range(n):
        begin = time.perf_counter_ns()
        feed._handle(raw)
        lat.append((time.perf_counter_ns() - begin) / 1e6)
    elapsed = time.perf_counter() - started
    decode = stat_summary("feed._handle (json decode + Tick)", lat, elapsed)
    decode["us_per_tick"] = round(elapsed / n * 1e6, 3)

    lat2: list[float] = []
    started = time.perf_counter()
    for _ in range(n):
        begin = time.perf_counter_ns()
        utc_ms_now()
        lat2.append((time.perf_counter_ns() - begin) / 1e6)
    return {
        "feed_decode": decode,
        "utc_ms_now": stat_summary("utc_ms_now()", lat2),
        "errors": feed.errors,
    }


def collect(profile: str) -> dict[str, Any]:
    """执行全部低延迟子测量并返回结果字典。"""
    counts = profile_counts(profile)
    sse_errors: list[str] = []
    interference_errors: list[str] = []
    return {
        "env": env_info(),
        "profile": profile,
        "evaluate": bench_evaluate(counts["evaluate"]),
        "on_tick_scaling": bench_on_tick_scaling(counts),
        "add_rule_blocking": bench_add_rule_blocking(counts),
        "order_latency": bench_order_latency(counts),
        "executor_ceiling": bench_executor_ceiling(counts),
        "sse_idle": bench_sse(counts["sse_ticks"], 5.0, 0, sse_errors),
        "sse_http_load": bench_sse(counts["sse_ticks"], 5.0, 4, sse_errors),
        "interference": bench_interference(
            counts["interference_seconds"], interference_errors
        ),
        "feed_decode": bench_feed_decode(counts["feed_decode"]),
        "sse_errors": sse_errors,
        "interference_errors": interference_errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="task_engine 低延迟链路测量")
    parser.add_argument("--profile", choices=("full", "quick"), default="full")
    parser.add_argument("--out", default="/tmp/te_audit/low_latency.json")
    args = parser.parse_args(argv)

    result = collect(args.profile)
    write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
