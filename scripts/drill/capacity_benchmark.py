#!/usr/bin/env python3
"""容量基准（BATCH-5 / BATCH-6 修正版）。

按 BATCH-5 复核意见修正证据强度：

- 消息吞吐与延迟走**真实 Redis Streams + 真实 dispatch + 并发消费者**，
  证据里显式标注 ``backend`` / ``concurrency`` / ``latency_scope``；
- 内存同时记录 ``tracemalloc`` 堆峰值与进程 RSS（``/proc/self/status``），
  避免用“Python 堆很小”冒充内存容量；
- Redis 不可用时默认**失败退出**（不允许静默降级为 mock 数据冒充容量），
  仅在显式 ``--allow-missing-redis`` 时记录为 skipped。

用法：
    python scripts/drill/capacity_benchmark.py \
        --redis-url "redis://:PASS@127.0.0.1:6379/2" \
        --messages 1000 --concurrency 4 \
        --output task_io_logs/drill/capacity.json
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.delivery import DeliveryJournal
from task_engine.core.scheduling import WindowLedger
from task_engine.tasks.redis_consumer import RedisConsumerTask


def _percentile(data: list[float], p: float) -> float:
    """线性插值百分位。"""
    if not data:
        return 0.0
    ordered = sorted(data)
    k = (len(ordered) - 1) * p / 100
    f = int(k)
    c = k - f
    if f + 1 < len(ordered):
        return ordered[f] + c * (ordered[f + 1] - ordered[f])
    return ordered[f]


def _proc_status() -> dict[str, float]:
    """读取本进程 RSS/HWM（KB → MB）。"""
    values: dict[str, float] = {}
    try:
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                key, raw = line.split(":", 1)
                values[key] = round(float(raw.strip().split()[0]) / 1024.0, 2)
    except OSError:
        pass
    return {"rss_mb": values.get("VmRSS", 0.0), "peak_rss_mb": values.get("VmHWM", 0.0)}


def _default_redis_url() -> str | None:
    """优先环境变量；本地开发回退到 ~/.rediscli 的密码 + db 2（与测试同库）。"""
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
    if url:
        return url
    cred = Path.home() / ".rediscli"
    if cred.exists():
        for line in cred.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("-a "):
                return f"redis://:{line[3:].strip()}@127.0.0.1:6379/2"
    return None


# ------------------------------------------------------------ 消息吞吐（真实 Redis）
def bench_message_throughput(
    redis_url: str,
    messages: int = 1000,
    concurrency: int = 4,
    journal_dir: Path | None = None,
    group_commit_ms: float = 0.0,
    shared_journal: bool = False,
    pipelined_commit: bool = False,
    max_messages_per_poll: int = 1,
    ack_batch_size: int = 1,
) -> dict[str, Any]:
    """真实 Redis Streams：并发消费者处理 messages 条消息。

    ``journal_dir`` 可指向 tmpfs（如 ``/dev/shm``），用于测“去掉真实落盘后的
    吞吐上限”，为 PERF-P1-02 的 group commit 收益提供对照。

    ``group_commit_ms > 0`` 打开分组提交（BATCH-13）；``shared_journal=True``
    让所有消费者共用一个 inbox 台账（单进程多消费线程的部署形态），这是分组
    提交唯一能产生批量效应的拓扑 —— 每个进程一个台账时写者是串行的，fsync
    无法被合并。

    ``pipelined_commit=True`` 打开跨消息提交流水线（BATCH-14）：把上一条消息的
    complete 与下一条消息的 begin 合并成一次 commit。批量读取条数由
    ``max_messages_per_poll`` 决定，只有 >1 时流水线才有可合并的下一条。
    """
    print(f"=== 消息吞吐（真实 Redis，{concurrency} 并发，{messages} 条）===")
    print(
        f"  journal: shared={shared_journal} group_commit={group_commit_ms}ms "
        f"pipelined={pipelined_commit} poll={max_messages_per_poll} "
        f"dir={journal_dir or 'tempfile(default)'}"
    )
    run_id = f"{int(time.time() * 1000)}"
    stream = f"task_engine:drill:run_requests:{run_id}"
    result_stream = f"task_engine:drill:results:{run_id}"
    group = "drill-grp"

    import redis as redis_lib
    from task_engine.network import transport

    client = redis_lib.Redis.from_url(redis_url, decode_responses=True)
    info = client.info("server")
    redis_version = info.get("redis_version", "unknown")

    dispatches: list[float] = []  # 每条消息的 dispatch 耗时（ms）
    done = threading.Event()
    lock = threading.Lock()
    counters = {"done": 0}
    transport_any: Any = transport
    real_dispatch = transport.dispatch

    def timed_dispatch(req):
        started = time.perf_counter()
        try:
            return real_dispatch(req)
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            with lock:
                dispatches.append(elapsed_ms)
                counters["done"] += 1
                if counters["done"] >= messages:
                    done.set()

    # 每个并发消费者一个独立 inbox 台账（模拟多进程各自的本地台账）；
    # shared_journal=True 时共用一个台账，用于测分组提交的批量效应。
    tmpdir = (
        str(journal_dir) if journal_dir else tempfile.mkdtemp(prefix="te-capacity-")
    )
    consumers: list[RedisConsumerTask] = []
    threads: list[threading.Thread] = []
    stop = threading.Event()
    end_to_end: list[float] = []  # 取到消息 → XACK 返回（含 inbox 两次提交）
    shared_ledger: DeliveryJournal | None = None

    def worker(idx: int) -> None:
        consumer = consumers[idx]
        idle = 0.0
        while not stop.is_set():
            before = counters["done"]
            consumer.run_once()
            if counters["done"] > before:
                idle = 0.0
            else:
                idle += 0.05
                if idle > 5.0:
                    stop.set()

    try:
        if shared_journal:
            shared_ledger = DeliveryJournal(
                Path(tmpdir) / "ingest-shared.db",
                group_commit_window_ms=group_commit_ms,
            )
        for i in range(concurrency):
            journal_kwargs: dict[str, Any]
            if shared_ledger is not None:
                journal_kwargs = {"journal": shared_ledger}
            else:
                journal_kwargs = {
                    "journal_path": Path(tmpdir) / f"ingest-{i}.db",
                    "journal_group_commit_ms": group_commit_ms,
                }
            consumers.append(
                RedisConsumerTask(
                    redis_url=redis_url,
                    stream=stream,
                    group=group,
                    consumer_name=f"drill-{run_id}-{i}",
                    result_stream=result_stream,
                    block_ms=100,
                    max_messages_per_poll=max_messages_per_poll,
                    pipelined_commit=pipelined_commit,
                    ack_batch_size=ack_batch_size,
                    **journal_kwargs,
                )
            )
            assert consumers[-1]._redis is not None, "Redis 连接或 group 创建失败"

        def _timed_process(consumer: RedisConsumerTask) -> None:
            """记录单条消息从取到到 ACK 的墙钟耗时（含分组提交的等待）。"""
            original = consumer._process_message

            def wrapper(msg_id, fields):
                started = time.perf_counter()
                try:
                    return original(msg_id, fields)
                finally:
                    elapsed_ms = (time.perf_counter() - started) * 1000
                    with lock:
                        end_to_end.append(elapsed_ms)

            consumer._process_message = wrapper  # type: ignore[method-assign]

        for consumer in consumers:
            _timed_process(consumer)

        payload = json.dumps(
            {
                "class_path": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "bench"},
            }
        )
        # 预热一条，避免把首次建连/导入算进吞吐
        client.xadd(stream, {"json": payload})
        warmup_entries = client.xrange(stream, count=1)
        if not warmup_entries:
            raise RuntimeError("warmup message missing after XADD")
        warmup_id = warmup_entries[0][0]
        if warmup_id is None:
            raise RuntimeError("warmup message has no id")
        consumers[0].run_once()
        client.xdel(stream, warmup_id)  # 预热消息已 ACK，删除正文
        counters["done"] = 0
        dispatches.clear()
        end_to_end.clear()

        transport_any.dispatch = timed_dispatch
        with lock:
            counters["done"] = 0

        start = time.perf_counter()
        for _ in range(messages):
            client.xadd(stream, {"json": payload})

        for idx in range(concurrency):
            t = threading.Thread(target=worker, args=(idx,), daemon=True)
            threads.append(t)
            t.start()

        if not done.wait(timeout=120.0):
            raise AssertionError(
                f"吞吐基准超时：{counters['done']}/{messages} 条未在 120s 内处理完"
            )
        stop.set()
        for t in threads:
            t.join(timeout=10.0)
        drain_s = time.perf_counter() - start

        transport_any.dispatch = real_dispatch

        pending = client.xpending(stream, group)
        pending_count = int(pending.get("pending", 0)) if pending else 0
        processed = counters["done"]
        assert processed == messages, f"应处理 {messages} 条，实际 {processed}"
        assert pending_count == 0, f"PEL 必须清空，实际 {pending_count}"

        result = {
            "backend": "redis",
            "redis_version": redis_version,
            "concurrency": concurrency,
            "messages": messages,
            "drain_s": round(drain_s, 3),
            "throughput_msg_per_s": round(messages / drain_s, 1),
            "latency_scope": "dispatch 执行耗时（不含排队/取数/写结果）",
            "dispatch_p50_ms": round(_percentile(dispatches, 50), 2),
            "dispatch_p95_ms": round(_percentile(dispatches, 95), 2),
            "dispatch_p99_ms": round(_percentile(dispatches, 99), 2),
            "end_to_end_scope": "取到消息 → XACK 返回（含 inbox begin/complete 两次提交与结果写入）",
            "end_to_end_p50_ms": round(_percentile(end_to_end, 50), 2),
            "end_to_end_p95_ms": round(_percentile(end_to_end, 95), 2),
            "end_to_end_p99_ms": round(_percentile(end_to_end, 99), 2),
            "pending_after": pending_count,
            "processed": processed,
            "journal_shared": shared_journal,
            "journal_group_commit_ms": group_commit_ms,
            "pipelined_commit": pipelined_commit,
            "max_messages_per_poll": max_messages_per_poll,
            "ack_batch_size": ack_batch_size,
        }
        print(
            f"  吞吐: {result['throughput_msg_per_s']} msg/s（{concurrency} 并发，"
            f"drain={result['drain_s']}s）"
        )
        print(
            f"  dispatch P50={result['dispatch_p50_ms']}ms "
            f"P95={result['dispatch_p95_ms']}ms P99={result['dispatch_p99_ms']}ms；PEL={pending_count}"
        )
        print(
            f"  端到端 P50={result['end_to_end_p50_ms']}ms "
            f"P95={result['end_to_end_p95_ms']}ms P99={result['end_to_end_p99_ms']}ms"
        )
        # 证明分组提交确实发生了：写次数 vs 实际 commit 次数（共享台账只算一次）
        ledgers = {
            id(c._journal): c._journal for c in consumers if c._journal is not None
        }
        batching = [j.stats()["commit_batching"] for j in ledgers.values()]  # type: ignore[union-attr]
        result["journal_writes"] = sum(s["batched_writes"] for s in batching)
        result["journal_commits"] = sum(s["commits"] for s in batching)
        print(
            f"  台账: {result['journal_writes']} 次写 / {result['journal_commits']} 次 commit"
            f"（{len(batching)} 个台账）"
        )
        return result
    finally:
        transport_any.dispatch = real_dispatch
        stop.set()
        for c in consumers:
            try:
                c.stop()
            except Exception:  # noqa: BLE001 - 清理失败不应掩盖基准结果
                pass
        if shared_ledger is not None:
            shared_ledger.close()
        for key in (stream, result_stream):
            try:
                client.delete(key)
            except Exception:  # noqa: BLE001
                pass


# ------------------------------------------------------------ 台账写入延迟
def bench_window_ledger_write(operations: int = 1000) -> dict[str, Any]:
    """窗口台账 begin+complete 的端到端延迟（SQLite synchronous=FULL）。"""
    print(f"=== 窗口台账写入延迟（{operations} 次 begin+complete）===")
    with tempfile.TemporaryDirectory() as tmpdir:
        ledger = WindowLedger(Path(tmpdir) / "schedule.db")
        latencies: list[float] = []
        try:
            for i in range(operations):
                key = (
                    f"2026-01-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}.000"
                )
                started = time.perf_counter()
                ledger.begin_window("bench", key)
                ledger.complete_window("bench", key, {"i": i})
                latencies.append((time.perf_counter() - started) * 1000)
        finally:
            ledger.close()
        result = {
            "operations": operations,
            "latency_scope": "begin+complete 端到端（含 fsync）",
            "p50_ms": round(_percentile(latencies, 50), 2),
            "p95_ms": round(_percentile(latencies, 95), 2),
            "p99_ms": round(_percentile(latencies, 99), 2),
        }
        print(
            f"  P50={result['p50_ms']}ms P95={result['p95_ms']}ms P99={result['p99_ms']}ms"
        )
        return result


# ------------------------------------------------------------ 内存
def bench_memory_usage(operations: int = 1000) -> dict[str, Any]:
    """1000 条意图的堆峰值与进程 RSS（两者口径不同，分别记录）。"""
    print(f"=== 内存（{operations} 条意图）===")
    import tracemalloc

    before = _proc_status()
    with tempfile.TemporaryDirectory() as tmpdir:
        journal = DeliveryJournal(Path(tmpdir) / "ingest.db")
        tracemalloc.start()
        try:
            for i in range(operations):
                journal.record_intent(f"mem-{i}", "bench", {"i": i, "pad": "x" * 64})
            current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
            journal.close()
    after = _proc_status()
    result = {
        "operations": operations,
        "tracemalloc_current_mb": round(current / 1024 / 1024, 3),
        "tracemalloc_peak_mb": round(peak / 1024 / 1024, 3),
        "rss_before_mb": before.get("rss_mb", 0.0),
        "rss_after_mb": after.get("rss_mb", 0.0),
        "rss_delta_mb": round(after.get("rss_mb", 0.0) - before.get("rss_mb", 0.0), 2),
        "peak_rss_mb": after.get("peak_rss_mb", 0.0),
        "note": "tracemalloc 仅统计 Python 堆；容量判断以 rss_delta_mb / peak_rss_mb 为准",
    }
    print(
        f"  堆峰值={result['tracemalloc_peak_mb']}MB，RSS {result['rss_before_mb']}"
        f"→{result['rss_after_mb']}MB（Δ{result['rss_delta_mb']}MB）"
    )
    return result


def _median_result(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """多轮取中位数；整数字段保持整数，避免 ``1000.0`` 这类失真写法。"""
    merged: dict[str, Any] = {}
    for key in runs[0]:
        values = [r[key] for r in runs]
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) for v in values
        ):
            merged[key] = runs[0][key]
            continue
        median = statistics.median(values)
        merged[key] = (
            int(median) if all(isinstance(v, int) for v in values) else round(median, 2)
        )
    return merged


def main() -> int:
    parser = argparse.ArgumentParser(description="容量基准")
    parser.add_argument("--output", default="task_io_logs/drill/capacity.json")
    parser.add_argument(
        "--redis-url", default=None, help="默认取 TASK_ENGINE_TEST_REDIS_URL"
    )
    parser.add_argument("--messages", type=int, default=1000)
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--operations", type=int, default=1000)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument(
        "--journal-dir",
        default=None,
        help="消费者 inbox 台账目录；指向 /dev/shm 可测“无真实落盘”的吞吐上限",
    )
    parser.add_argument(
        "--group-commit-ms",
        type=float,
        default=0.0,
        help="inbox 分组提交窗口（毫秒，0=关闭；BATCH-13 / PERF-P1-02）",
    )
    parser.add_argument(
        "--journal-shared",
        action="store_true",
        help="所有消费者共用一个 inbox 台账（分组提交只有在并发写同一台账时才有效）",
    )
    parser.add_argument(
        "--pipelined-commit",
        action="store_true",
        help="跨消息提交流水线：complete_i 与 begin_{i+1} 合并为一次 commit（BATCH-14）",
    )
    parser.add_argument(
        "--max-messages-per-poll",
        type=int,
        default=1,
        help="每次 xreadgroup 读取条数；流水线需要 >1 才有可合并的下一条",
    )
    parser.add_argument(
        "--ack-batch-size",
        type=int,
        default=1,
        help="合并 XACK 的条数上限（1=逐条 ACK；BATCH-15）",
    )
    parser.add_argument(
        "--allow-missing-redis",
        action="store_true",
        help="Redis 不可用时记录 skipped 而不是失败（离线开发用）",
    )
    args = parser.parse_args()

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "python": platform.python_version(),
        "scenarios": {},
        "all_passed": True,
    }

    redis_url = args.redis_url or _default_redis_url()
    redis_ok = False
    if redis_url:
        try:
            import redis as redis_lib

            probe = redis_lib.Redis.from_url(redis_url, socket_connect_timeout=3.0)
            probe.ping()
            redis_ok = True
        except Exception as exc:  # noqa: BLE001
            print(f"Redis 不可用: {exc}", file=sys.stderr)
    else:
        print(
            "未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
            file=sys.stderr,
        )

    if not redis_ok:
        if not args.allow_missing_redis:
            output["all_passed"] = False
            output["scenarios"]["message_throughput"] = {
                "passed": False,
                "skipped": False,
                "reason": "redis unavailable; 容量证据必须来自真实后端",
            }
            output_path = Path(args.output)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(
                json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            print("失败：无真实 Redis，拒绝用 mock 数据冒充容量证据", file=sys.stderr)
            return 1
        output["scenarios"]["message_throughput"] = {
            "skipped": True,
            "reason": "redis unavailable (--allow-missing-redis)",
        }

    # 每个场景运行多次取中位数（内存取单次）
    journal_dir = Path(args.journal_dir) if args.journal_dir else None
    if redis_ok and redis_url:
        runs = [
            bench_message_throughput(
                redis_url,
                args.messages,
                args.concurrency,
                journal_dir,
                group_commit_ms=args.group_commit_ms,
                shared_journal=args.journal_shared,
                pipelined_commit=args.pipelined_commit,
                max_messages_per_poll=args.max_messages_per_poll,
                ack_batch_size=args.ack_batch_size,
            )
            for _ in range(args.runs)
        ]
        output["scenarios"]["message_throughput"] = _median_result(runs)
        output["scenarios"]["message_throughput"]["runs"] = len(runs)
        output["scenarios"]["message_throughput"]["journal_dir"] = (
            str(journal_dir) if journal_dir else "tempfile(default)"
        )

    runs = [bench_window_ledger_write(args.operations) for _ in range(args.runs)]
    output["scenarios"]["window_ledger_write"] = _median_result(runs)
    output["scenarios"]["window_ledger_write"]["runs"] = len(runs)

    output["scenarios"]["memory_usage"] = bench_memory_usage(args.operations)

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
