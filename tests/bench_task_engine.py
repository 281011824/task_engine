"""task_engine 性能基准（单进程，结果输出 JSON）。

用法：python bench_task_engine.py <out.json>
覆盖：EventBus / JobQueue / ThreadService / trading.evaluate /
      TradingRuntime.on_tick / HTTP(API 提交、端到端、/health) / RSS
"""

from __future__ import annotations

import json
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_PKG_ROOT = Path(__file__).resolve().parents[2]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from task_engine import ThreadService  # noqa: E402
from task_engine.business.trading.engine import evaluate  # noqa: E402
from task_engine.business.trading.models import Rule, Tick  # noqa: E402
from task_engine.business.trading.runtime import TradingRuntime  # noqa: E402
from task_engine.core.events import EventBus  # noqa: E402
from task_engine.core.job_queue import JobQueueStore  # noqa: E402
from task_engine.network.http.api_server import APIServer  # noqa: E402
from task_engine.network.http.health import HealthServer  # noqa: E402


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def stats(name: str, ops: int, elapsed: float, lat: list[float]) -> dict:
    lat_ms = [x * 1000.0 for x in lat]
    return {
        "name": name,
        "ops": ops,
        "elapsed_s": round(elapsed, 3),
        "ops_per_s": round(ops / elapsed, 1) if elapsed > 0 else 0.0,
        "p50_ms": round(pct(lat_ms, 50), 4),
        "p95_ms": round(pct(lat_ms, 95), 4),
        "p99_ms": round(pct(lat_ms, 99), 4),
        "mean_ms": round(statistics.fmean(lat_ms), 4) if lat_ms else 0.0,
    }


# ------------------------------------------------------------------ EventBus
def bench_events(n: int = 50_000) -> dict:
    bus = EventBus()
    bus.register_topic("bench", history=n + 10)
    sub = bus.subscribe("bench")
    lat: list[float] = []
    received = 0

    def consumer() -> None:
        nonlocal received
        while received < n:
            batch = sub.poll(0.2)
            now = time.perf_counter()
            for ev in batch.events:
                lat.append(now - ev.payload["t"])
                received += 1

    t = threading.Thread(target=consumer, daemon=True)
    t.start()
    t0 = time.perf_counter()
    for i in range(n):
        bus.publish("bench", {"i": i, "t": time.perf_counter()})
    publish_elapsed = time.perf_counter() - t0
    t.join(10.0)
    consume_elapsed = time.perf_counter() - t0

    # 合并订阅功能校验：同 key 只保留最后一条
    sub2 = bus.subscribe("bench", conflate_key="symbol")
    for i in range(100):
        bus.publish("bench", {"symbol": f"S{i % 10}", "i": i})
    batch2 = sub2.poll(0.1)
    conflate_ok = len(batch2.events) == 10 and sum(batch2.dropped.values()) == 90
    sub.close()
    sub2.close()

    out = stats("eventbus.publish(1 sub, inline poll)", n, publish_elapsed, lat)
    out["consume_ops_per_s"] = round(n / consume_elapsed, 1)
    out["publish_to_consume_p50_ms"] = round(pct([x * 1000 for x in lat], 50), 4)
    out["publish_to_consume_p95_ms"] = round(pct([x * 1000 for x in lat], 95), 4)
    out["conflate_ok"] = conflate_ok
    return out


# ------------------------------------------------------------------ JobQueue
def bench_jobs(n: int = 3_000) -> dict:
    with tempfile.TemporaryDirectory() as td:
        q = JobQueueStore(Path(td) / "jobs.db")
        lat_enq: list[float] = []
        t0 = time.perf_counter()
        for i in range(n):
            s = time.perf_counter()
            q.enqueue(service_name="bench", kwargs={"i": i}, label=f"job-{i}")
            lat_enq.append(time.perf_counter() - s)
        enq_elapsed = time.perf_counter() - t0

        lat_claim: list[float] = []
        lat_ok: list[float] = []
        drained = 0
        t1 = time.perf_counter()
        while True:
            s = time.perf_counter()
            job = q.claim(owner="bench", lease_seconds=30.0)
            lat_claim.append(time.perf_counter() - s)
            if job is None:
                lat_claim.pop()
                break
            s2 = time.perf_counter()
            ok = q.succeed(job["id"], job["lease_token"], {"ok": True, "i": drained})
            lat_ok.append(time.perf_counter() - s2)
            assert ok
            drained += 1
        drain_elapsed = time.perf_counter() - t1
        left = q.pending_count()
        q.close()

    enq = stats("jobqueue.enqueue(sqlite WAL)", n, enq_elapsed, lat_enq)
    claim = stats("jobqueue.claim", drained, drain_elapsed, lat_claim)
    ok = stats("jobqueue.succeed", drained, drain_elapsed, lat_ok)
    return {
        "enqueue": enq,
        "claim": claim,
        "succeed": ok,
        "drained": drained,
        "left_pending": left,
        "claim_plus_succeed_per_s": round(drained / drain_elapsed, 1),
    }


# ------------------------------------------------------------------ ThreadService
class _BenchTask(ThreadService):
    name = "bench"

    def run_once(self):
        self._n = getattr(self, "_n", 0) + 1
        return self._n

    def idle_seconds(self) -> float:
        return 60.0


def bench_service(n: int = 100_000) -> dict:
    svc = _BenchTask()
    lat: list[float] = []
    t0 = time.perf_counter()
    for _ in range(n):
        s = time.perf_counter()
        svc.execute_once()
        lat.append(time.perf_counter() - s)
    elapsed = time.perf_counter() - t0
    out = stats("thread_service.execute_once", n, elapsed, lat)

    lat_snap: list[float] = []
    t1 = time.perf_counter()
    for _ in range(n):
        s = time.perf_counter()
        svc.snapshot()
        lat_snap.append(time.perf_counter() - s)
    out2 = stats("thread_service.snapshot", n, time.perf_counter() - t1, lat_snap)
    return {"execute_once": out, "snapshot": out2}


# ------------------------------------------------------------------ trading
def bench_trading(n: int = 500_000, ticks: int = 50_000) -> dict:
    rule = Rule(
        rule_id="r1",
        account="a",
        symbol="S0",
        side="long",
        qty=1.0,
        entry_price=100.0,
        stop_loss=90.0,
        take_profit=200.0,
        trailing_distance=5.0,
    )
    tick = Tick(symbol="S0", price=100.0, ts_engine="2026-01-01T00:00:00Z")
    lat: list[float] = []
    t0 = time.perf_counter()
    for _ in range(n):
        s = time.perf_counter()
        evaluate(rule, tick)
        lat.append(time.perf_counter() - s)
    ev = stats("trading.evaluate(pure)", n, time.perf_counter() - t0, lat)

    with tempfile.TemporaryDirectory() as td:
        rt = TradingRuntime(
            rules_path=str(Path(td) / "rules.json"),
            redis_url="redis://localhost:6379/2",
            tick_channel="bench:ticks",
            snapshot_prefix="bench:snap",
            order_stream="bench:orders",
            dry_run=True,
            enable_feed=False,
            publish=lambda account, payload: None,
        )
        for i in range(100):
            rt.add_rule(
                {
                    "rule_id": f"r{i}",
                    "account": "a",
                    "symbol": f"S{i}",
                    "side": "long",
                    "qty": 1,
                    "entry_price": 100,
                    "stop_loss": 90,
                    "take_profit": 200,
                }
            )
        rt.start()
        lat_t: list[float] = []
        t1 = time.perf_counter()
        for i in range(ticks):
            s = time.perf_counter()
            rt.on_tick(
                Tick(
                    symbol=f"S{i % 100}", price=100.0, ts_engine="2026-01-01T00:00:00Z"
                )
            )
            lat_t.append(time.perf_counter() - s)
        on_tick = stats(
            "trading.runtime.on_tick(100 rules)", ticks, time.perf_counter() - t1, lat_t
        )
        state = rt.state()
        rt.stop()
    return {
        "evaluate": ev,
        "on_tick": on_tick,
        "ticks_counted": state["ticks"],
        "decisions": state["decisions"],
    }


# ------------------------------------------------------------------ HTTP
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _req(method: str, url: str, body: dict | None = None, timeout: float = 10.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _run_once_task(api_base: str) -> tuple[float, float, str]:
    t0 = time.perf_counter()
    created = _req(
        "POST",
        f"{api_base}/api/v1/run",
        {"class": "task_engine.tasks.hello_world.HelloWorldTask"},
    )
    submit = time.perf_counter() - t0
    task_id = created["task_id"]
    while True:
        data = _req("GET", f"{api_base}/api/v1/run/{task_id}")
        if data.get("status") in ("done", "error"):
            return submit, time.perf_counter() - t0, data.get("status", "?")
        time.sleep(0.005)


def bench_http(
    seq: int = 100, conc_workers: int = 8, per_worker: int = 50, health_n: int = 2000
) -> dict:
    svc = _BenchTask()
    hport = _free_port()
    health = HealthServer(services=[svc], host="127.0.0.1", port=hport)
    health.start()
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=0,
        preload_modules=["task_engine.tasks"],
        auth_token="",
    )
    api.start()
    aport = api._actual_port
    api_base = f"http://127.0.0.1:{aport}"
    health_base = f"http://127.0.0.1:{hport}"

    try:
        lat_submit: list[float] = []
        lat_e2e: list[float] = []
        statuses: dict[str, int] = {}
        for _ in range(seq):
            sub, e2e, st = _run_once_task(api_base)
            lat_submit.append(sub)
            lat_e2e.append(e2e)
            statuses[st] = statuses.get(st, 0) + 1
        seq_out = stats("api.run submit latency", seq, sum(lat_e2e), lat_submit)
        e2e_out = stats("api.run end-to-end", seq, sum(lat_e2e), lat_e2e)

        lat_conc: list[float] = []
        lock = threading.Lock()
        errs: list[str] = []

        def worker() -> None:
            for _ in range(per_worker):
                try:
                    _, e2e, st = _run_once_task(api_base)
                    if st != "done":
                        with lock:
                            errs.append(st)
                    with lock:
                        lat_conc.append(e2e)
                except Exception as exc:  # noqa: BLE001
                    with lock:
                        errs.append(f"{type(exc).__name__}: {exc}")

        t0 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=conc_workers) as pool:
            for f in [pool.submit(worker) for _ in range(conc_workers)]:
                f.result()
        conc_elapsed = time.perf_counter() - t0
        conc_out = stats(
            f"api.run end-to-end ({conc_workers} clients)",
            len(lat_conc),
            conc_elapsed,
            lat_conc,
        )
        conc_out["throughput_runs_per_s"] = round(len(lat_conc) / conc_elapsed, 1)
        conc_out["errors"] = len(errs)
        conc_out["error_samples"] = errs[:3]

        lat_h: list[float] = []
        hlock = threading.Lock()

        def hworker() -> None:
            local: list[float] = []
            for _ in range(health_n // conc_workers):
                s = time.perf_counter()
                _req("GET", f"{health_base}/health")
                local.append(time.perf_counter() - s)
            with hlock:
                lat_h.extend(local)

        t1 = time.perf_counter()
        with ThreadPoolExecutor(max_workers=conc_workers) as pool:
            for f in [pool.submit(hworker) for _ in range(conc_workers)]:
                f.result()
        h_elapsed = time.perf_counter() - t1
        health_out = stats(
            f"health GET ({conc_workers} clients)", len(lat_h), h_elapsed, lat_h
        )
        health_out["qps"] = round(len(lat_h) / h_elapsed, 1)
        return {
            "sequential_submit": seq_out,
            "sequential_e2e": e2e_out,
            "statuses": statuses,
            "concurrent_e2e": conc_out,
            "health": health_out,
            "api_port": aport,
        }
    finally:
        api.stop()
        health.stop()


def rss_mb() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return round(int(line.split()[1]) / 1024.0, 1)
    return 0.0


def main() -> int:
    out_path = sys.argv[1] if len(sys.argv) > 1 else "/tmp/bench.json"
    result: dict = {
        "env": {
            "python": sys.version.split()[0],
            "platform": sys.platform,
            "cpu_count": os.cpu_count(),
            "rss_start_mb": rss_mb(),
        }
    }
    result["events"] = bench_events()
    result["jobs"] = bench_jobs()
    result["service"] = bench_service()
    result["trading"] = bench_trading()
    result["http"] = bench_http()
    result["env"]["rss_end_mb"] = rss_mb()
    Path(out_path).write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
