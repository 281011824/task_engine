"""真实 Redis 链路测量：Pub/Sub 行情 -> 决策，订单 XADD -> ack。

需要 `AUDIT_REDIS_URL`（默认不跑，避免污染业务库）。未设置时输出
`{"skipped": true, "reason": ...}` 并以 0 退出——跳过是显式声明，不是静默降级。

用法:
  AUDIT_REDIS_URL=redis://127.0.0.1:6390/0 \
    python3 tests/audit/bench_redis.py --profile full --out /tmp/redis.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_common import stat_summary, write_json
from task_engine.business.trading.executor import OrderExecutor
from task_engine.core.delivery import DeliveryJournal
from trading_helpers import (
    make_intent,
    make_rule,
    make_runtime,
)

CHANNEL = "audit:ticks"
ORDER_STREAM = "audit:orders"


def _redis_client(url: str) -> Any:
    try:
        import redis
    except ImportError as exc:
        raise RuntimeError("真实 Redis 测量需要 redis 客户端库") from exc
    return redis.Redis.from_url(url, decode_responses=True)


def bench_feed(url: str, n: int, rate: float) -> dict[str, Any]:
    """限速发布下的 publish -> on_tick 延迟与丢包。"""
    tmp = tempfile.mkdtemp(prefix="te_redis_feed_")
    path = str(Path(tmp) / "state.json")
    recv: list[int] = []
    sent: list[int] = []
    lock = threading.Lock()

    def observer(tick: Any) -> None:
        with lock:
            recv.append(time.perf_counter_ns())

    runtime = make_runtime(
        path,
        [make_rule("r1", "AAA", stop_loss=50.0)],
        redis_url=url,
        enable_feed=True,
        observer=observer,
    )
    time.sleep(0.4)
    client = _redis_client(url)
    payload = json.dumps(
        {
            "symbol": "AAA",
            "price": 100.0,
            "ts_engine": "2026-12-21T10:00:00.000Z",
        }
    )
    try:
        started = time.perf_counter()
        for _ in range(n):
            with lock:
                sent.append(time.perf_counter_ns())
            client.publish(CHANNEL, payload)
            if rate > 0:
                time.sleep(1.0 / rate)
        deadline = time.perf_counter() + 10.0
        while True:
            with lock:
                if len(recv) >= n:
                    break
            if time.perf_counter() > deadline:
                break
            time.sleep(0.002)
        elapsed = time.perf_counter() - started
        with lock:
            # recv 可能少于 sent（Pub/Sub 会丢包），差额由 loss 字段单独报告
            lat = [(end - begin) / 1e6 for begin, end in zip(sent, recv, strict=False)]
        return {
            "latency": stat_summary(
                f"redis publish->on_tick (rate={rate}/s)", lat, elapsed
            ),
            "sent": n,
            "received": len(recv),
            "loss": n - len(recv),
            "feed_status": runtime.state()["feed_status"],
            "feed_messages": runtime._feed.messages if runtime._feed else 0,
        }
    finally:
        runtime.stop()


def bench_burst(url: str, n: int) -> dict[str, Any]:
    """一次性突发发布，测量消费侧排空能力（Pub/Sub 无背压）。"""
    tmp = tempfile.mkdtemp(prefix="te_redis_burst_")
    path = str(Path(tmp) / "state.json")
    received = {"count": 0}
    lock = threading.Lock()

    def observer(tick: Any) -> None:
        with lock:
            received["count"] += 1

    runtime = make_runtime(
        path,
        [make_rule("r1", "AAA", stop_loss=50.0)],
        redis_url=url,
        enable_feed=True,
        observer=observer,
    )
    time.sleep(0.4)
    client = _redis_client(url)
    payload = json.dumps(
        {
            "symbol": "AAA",
            "price": 100.0,
            "ts_engine": "2026-12-21T10:00:00.000Z",
        }
    )
    try:
        started = time.perf_counter()
        for _ in range(n):
            client.publish(CHANNEL, payload)
        publish_elapsed = time.perf_counter() - started
        deadline = time.perf_counter() + 20.0
        while True:
            with lock:
                if received["count"] >= n:
                    break
            if time.perf_counter() > deadline:
                break
            time.sleep(0.002)
        drain = time.perf_counter() - started
        with lock:
            got = received["count"]
        return {
            "published": n,
            "received": got,
            "loss": n - got,
            "publish_elapsed_s": round(publish_elapsed, 3),
            "drain_s": round(drain, 3),
            "consume_ticks_per_s": round(got / drain, 1) if drain else 0.0,
            "note": "Pub/Sub 无背压：发布侧只受网络限制，消费能力单独测量",
        }
    finally:
        runtime.stop()


def bench_order_xadd(url: str, n: int) -> dict[str, Any]:
    """执行器真实 XADD 的 submit -> ack 延迟，并给出裸 XADD RTT 参照。"""
    client = _redis_client(url)
    client.delete(ORDER_STREAM)
    events: list[int] = []
    lock = threading.Lock()
    done = threading.Event()

    def publish(account: str, payload: dict[str, Any]) -> None:
        with lock:
            events.append(time.perf_counter_ns())
            if len(events) >= n:
                done.set()

    executor = OrderExecutor(
        journal=DeliveryJournal(
            Path(tempfile.mkdtemp(prefix="te_bench_redis_")) / "d.db"
        ),
        redis_url=url,
        stream=ORDER_STREAM,
        dry_run=False,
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
            raise RuntimeError(f"XADD 仅完成 {len(events)}/{n}")
        elapsed = time.perf_counter() - started
        sent = executor.sent
        failed = executor.failed
    finally:
        executor.stop()
    with lock:
        lat = [(end - begin) / 1e6 for begin, end in zip(submits, events, strict=True)]
    out = stat_summary("submit->XADD ack (single thread)", lat, elapsed)
    out["sent"] = sent
    out["failed"] = failed
    out["stream_len"] = client.xlen(ORDER_STREAM)

    rtt: list[float] = []
    for _ in range(200):
        begin = time.perf_counter_ns()
        client.xadd(ORDER_STREAM, {"payload": "{}"}, maxlen=100_000, approximate=True)
        rtt.append((time.perf_counter_ns() - begin) / 1e6)
    out["raw_xadd_rtt"] = stat_summary("raw XADD RTT", rtt)
    client.delete(ORDER_STREAM)
    return out


def profile_counts(profile: str) -> dict[str, int]:
    full = profile == "full"
    return {
        "feed_n": 1000 if full else 300,
        "burst_n": 5000 if full else 1000,
        "order_n": 500 if full else 150,
    }


def collect(profile: str) -> dict[str, Any]:
    url = os.environ.get("AUDIT_REDIS_URL")
    if not url:
        return {
            "skipped": True,
            "reason": "未设置 AUDIT_REDIS_URL（真实 Redis 测量默认跳过）",
        }
    counts = profile_counts(profile)
    return {
        "redis": url,
        "feed_500ps": bench_feed(url, counts["feed_n"], 500.0),
        "feed_max": bench_feed(url, counts["feed_n"], 0.0),
        "burst": bench_burst(url, counts["burst_n"]),
        "order_xadd": bench_order_xadd(url, counts["order_n"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="task_engine 真实 Redis 链路测量")
    parser.add_argument("--profile", choices=("full", "quick"), default="full")
    parser.add_argument("--out", default="/tmp/te_audit/redis.json")
    args = parser.parse_args(argv)

    result = collect(args.profile)
    write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
