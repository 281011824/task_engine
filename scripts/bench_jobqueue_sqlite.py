"""SQLite JobQueue 可复现吞吐基线（条件化容量结论，不是绝对上限）。

输出 JSON 包含硬件/软件环境元数据与 enqueue/claim 吞吐，便于在相同环境
对比回归；跨机器/跨 SQLite 版本/跨 WAL 配置的数字不可直接比较。
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from task_engine.core.job_queue import JobQueueStore


def run_benchmark(ops: int = 200, retries: int = 3) -> dict[str, Any]:
    if isinstance(ops, bool) or not isinstance(ops, int) or ops <= 0:
        raise ValueError(f"ops must be a positive int, got {ops!r}")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
        raise ValueError(f"retries must be >= 0, got {retries!r}")
    runs: list[dict[str, float]] = []
    with tempfile.TemporaryDirectory(prefix="task-engine-sqlite-bench-") as tmp:
        for _ in range(retries):
            db_path = Path(tmp) / f"jobs-{len(runs)}.db"
            store = JobQueueStore(str(db_path))
            try:
                started = time.perf_counter()
                for index in range(ops):
                    store.enqueue(
                        class_path="bench.Job",
                        kwargs={"i": index},
                        max_attempts=5,
                    )
                enqueue_elapsed = time.perf_counter() - started

                started = time.perf_counter()
                claimed = 0
                while claimed < ops:
                    job = store.claim(owner="bench", lease_seconds=30.0)
                    if job is None:
                        break
                    claimed += 1
                claim_elapsed = time.perf_counter() - started
                runs.append(
                    {
                        "enqueue_ops_per_second": round(ops / enqueue_elapsed, 2),
                        "claim_ops_per_second": round(claimed / claim_elapsed, 2)
                        if claim_elapsed > 0
                        else 0.0,
                        "claimed": float(claimed),
                    }
                )
            finally:
                store.close()
    return {
        "schema": "task_engine.sqlite_queue_benchmark",
        "version": 1,
        "environment": {
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "cpu_count": os.cpu_count(),
            "clock": "time.perf_counter",
        },
        "parameters": {"ops": ops, "runs": len(runs), "journal_mode": "WAL"},
        "runs": runs,
        "conclusion_scope": (
            "single-host local microbenchmark; store environment metadata with "
            "any capacity claim and re-run before comparing"
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ops", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args(argv)
    try:
        payload = run_benchmark(ops=args.ops, retries=args.runs)
    except ValueError as exc:
        parser.error(str(exc))
    rendered = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
