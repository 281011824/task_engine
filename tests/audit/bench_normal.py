"""常规延迟链路测量：持久队列端到端、并发吞吐、饱和与 CPU 干扰。

用法:
  python3 tests/audit/bench_normal.py --profile full --out /tmp/normal.json
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from audit_common import (
    env_info,
    free_port,
    http_request,
    poll_run,
    rss_mb,
    stat_summary,
    write_json,
)
from task_engine.core.job_queue import JobQueueStore
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer

FAST_CLASS = "bench_tasks.FastTask"
SLEEP_CLASS = "bench_tasks.Sleep20Task"
CPU_CLASS = "bench_tasks.CpuTask"


def profile_counts(profile: str) -> dict[str, int]:
    """按 profile 返回样本量；quick 只保证链路可用，不用于对标基线。"""
    full = profile == "full"
    return {
        "sequential_fast": 300 if full else 40,
        "sequential_sleep": 40 if full else 10,
        "concurrent_clients": 8,
        "concurrent_per_client": 30 if full else 10,
        "saturation": 64 if full else 32,
        "health_probes": 200 if full else 100,
        "cpu_jobs": 8,
        "cpu_job_ms": 800 if full else 400,
    }


def start_api(
    tmp: str, *, durable: bool, concurrency: int = 8
) -> tuple[APIServer, str]:
    """启动临时 APIServer；durable=True 时挂持久队列。"""
    store = JobQueueStore(Path(tmp) / "jobs.db") if durable else None
    api = APIServer(
        services=[],
        host="127.0.0.1",
        port=0,
        auth_token="",
        preload_modules=["task_engine.tasks", "bench_tasks"],
        job_store=store,
        job_concurrency=concurrency,
        job_lease_seconds=300.0,
        job_max_attempts=3,
    )
    api.start()
    return api, f"http://127.0.0.1:{api._actual_port}"


def bench_sequential(durable: bool, counts: dict[str, int]) -> dict[str, Any]:
    """串行提交：空任务端到端 + 固定睡眠任务的调度附加开销。"""
    tmp = tempfile.mkdtemp(prefix="te_norm_")
    api, base = start_api(tmp, durable=durable)
    try:
        submit_lat: list[float] = []
        e2e_lat: list[float] = []
        statuses: dict[str, int] = {}
        for _ in range(counts["sequential_fast"]):
            submit_ms, e2e_ms, state = poll_run(base, FAST_CLASS)
            submit_lat.append(submit_ms)
            e2e_lat.append(e2e_ms)
            statuses[state] = statuses.get(state, 0) + 1

        sleep_lat: list[float] = []
        for _ in range(counts["sequential_sleep"]):
            _, e2e_ms, state = poll_run(base, SLEEP_CLASS, {"ms": 20})
            sleep_lat.append(e2e_ms)
            statuses[state] = statuses.get(state, 0) + 1
        sleep_summary = stat_summary("end-to-end sleep20ms", sleep_lat, digits=3)
        sleep_summary["overhead_ms_p50"] = round(sleep_summary["p50_ms"] - 20.0, 3)
        return {
            "durable": durable,
            "submit": stat_summary("submit (POST /run)", submit_lat, digits=3),
            "e2e_fast": stat_summary("end-to-end (submit->done)", e2e_lat, digits=3),
            "e2e_sleep20": sleep_summary,
            "statuses": statuses,
        }
    finally:
        api.stop()


def bench_concurrent(durable: bool, counts: dict[str, int]) -> dict[str, Any]:
    """多客户端并发端到端，统计吞吐与错误数。"""
    tmp = tempfile.mkdtemp(prefix="te_norm_")
    api, base = start_api(tmp, durable=durable)
    lat: list[float] = []
    errors: list[str] = []
    lock = threading.Lock()
    clients = counts["concurrent_clients"]
    per_client = counts["concurrent_per_client"]

    def worker() -> None:
        for _ in range(per_client):
            try:
                _, e2e_ms, state = poll_run(base, FAST_CLASS)
            except (RuntimeError, TimeoutError) as exc:
                with lock:
                    errors.append(f"{type(exc).__name__}: {exc}")
                return
            if state != "done":
                with lock:
                    errors.append(state)
                return
            with lock:
                lat.append(e2e_ms)

    try:
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=clients) as pool:
            futures = [pool.submit(worker) for _ in range(clients)]
            for future in futures:
                future.result()
        elapsed = time.perf_counter() - started
        out = stat_summary(f"end-to-end {clients} clients", lat, elapsed)
        out["errors"] = len(errors)
        out["error_samples"] = errors[:3]
        return out
    finally:
        api.stop()


def bench_saturation(durable: bool, counts: dict[str, int]) -> dict[str, Any]:
    """瞬时并发提交：记录 HTTP 状态码分布（202 接受 / 429 拒绝）。"""
    tmp = tempfile.mkdtemp(prefix="te_norm_")
    api, base = start_api(tmp, durable=durable)
    codes: dict[str, int] = {}
    lock = threading.Lock()
    total = counts["saturation"]

    def submit() -> None:
        try:
            status, _ = http_request(
                "POST",
                f"{base}/api/v1/run",
                {"class": SLEEP_CLASS, "kwargs": {"ms": 100}},
            )
            code = str(status)
        except (RuntimeError, OSError) as exc:
            # 连接被重置也是饱和现象的一种，按类型计入状态码分布而不是吞掉
            code = f"transport:{type(exc).__name__}"
        with lock:
            codes[code] = codes.get(code, 0) + 1

    try:
        with ThreadPoolExecutor(max_workers=total) as pool:
            futures = [pool.submit(submit) for _ in range(total)]
            for future in futures:
                future.result()
        return {"concurrent_submits": total, "http_codes": codes}
    finally:
        api.stop()


def bench_health_under_cpu(counts: dict[str, int]) -> dict[str, Any]:
    """/health 在空载与 8 个 CPU 任务争用下的响应延迟。"""
    tmp = tempfile.mkdtemp(prefix="te_norm_")
    api, base = start_api(tmp, durable=False, concurrency=8)
    health_port = free_port()
    health = HealthServer(services=[], host="127.0.0.1", port=health_port)
    health.start()
    health_base = f"http://127.0.0.1:{health_port}"

    def probe(n: int) -> list[float]:
        samples: list[float] = []
        for _ in range(n):
            begin = time.perf_counter()
            http_request("GET", f"{health_base}/health", timeout=10.0)
            samples.append((time.perf_counter() - begin) * 1000.0)
            time.sleep(0.002)
        return samples

    stop = threading.Event()

    def submit_cpu_jobs() -> None:
        while not stop.is_set():
            try:
                poll_run(
                    base,
                    CPU_CLASS,
                    {"ms": counts["cpu_job_ms"]},
                    poll_s=0.005,
                )
            except (RuntimeError, TimeoutError):
                return

    try:
        idle = probe(counts["health_probes"])
        submitters = [
            threading.Thread(target=submit_cpu_jobs, name=f"cpu-{i}", daemon=True)
            for i in range(counts["cpu_jobs"])
        ]
        for thread in submitters:
            thread.start()
        time.sleep(0.3)
        loaded = probe(counts["health_probes"])
        stop.set()
        for thread in submitters:
            thread.join(1.0)
        return {
            "health_idle": stat_summary("/health idle", idle, digits=3),
            "health_cpu_load": stat_summary(
                f"/health with {counts['cpu_jobs']} CPU jobs", loaded, digits=3
            ),
        }
    finally:
        stop.set()
        health.stop()
        api.stop()


def collect(profile: str) -> dict[str, Any]:
    counts = profile_counts(profile)
    return {
        "env": env_info(),
        "profile": profile,
        "durable_sequential": bench_sequential(True, counts),
        "memory_sequential": bench_sequential(False, counts),
        "durable_concurrent": bench_concurrent(True, counts),
        "memory_concurrent": bench_concurrent(False, counts),
        "saturation_durable": bench_saturation(True, counts),
        "saturation_memory": bench_saturation(False, counts),
        "health_under_cpu": bench_health_under_cpu(counts),
        "rss_end_mb": rss_mb(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="task_engine 常规延迟链路测量")
    parser.add_argument("--profile", choices=("full", "quick"), default="full")
    parser.add_argument("--out", default="/tmp/te_audit/normal.json")
    args = parser.parse_args(argv)

    result = collect(args.profile)
    write_json(args.out, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
