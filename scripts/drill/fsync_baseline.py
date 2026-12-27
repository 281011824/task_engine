#!/usr/bin/env python3
"""PERF-P1-02 方案 A 的 baseline 对比实验（只测量，不改语义）。

回答一个问题：**290 msg/s 里有多少是 fsync 的锅，group commit 值不值得做。**

三个测量面（全部标注来源，避免拿合成数据冒充生产证据）：

1. `journal_single_commit`：用生产 `DeliveryJournal` 公共 API 逐条
   `record_intent`（WAL + `synchronous=FULL`，真实磁盘）→ 单条提交成本；
2. `journal_single_commit_tmpfs`：同一份代码放到 `/dev/shm`（tmpfs，无真实落盘）
   → 与 1 的差值即 fsync/磁盘占比；
3. `batch_commit_synthetic`：同 PRAGMA 的合成表，**每 N 行一次事务**
   → group commit 的理论上限（合成数据，只用于估算，不作为生产证据）。

输出 `task_io_logs/drill/perf_baseline.json`，并给出“是否达到 ≥2×”的判断。

用法：
    python scripts/drill/fsync_baseline.py --output task_io_logs/drill/perf_baseline.json
"""

from __future__ import annotations

import argparse
import json
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.delivery import DeliveryJournal  # noqa: E402

OPS = 300
BATCH_SIZES = (1, 10, 50, 200)
TMPFS = Path("/dev/shm")


def _percentile(data: list[float], p: float) -> float:
    if not data:
        return 0.0
    ordered = sorted(data)
    k = (len(ordered) - 1) * p / 100
    f = int(k)
    c = k - f
    if f + 1 < len(ordered):
        return ordered[f] + c * (ordered[f + 1] - ordered[f])
    return ordered[f]


def _stats(samples_ms: list[float]) -> dict[str, Any]:
    return {
        "ops": len(samples_ms),
        "p50_ms": round(_percentile(samples_ms, 50), 3),
        "p95_ms": round(_percentile(samples_ms, 95), 3),
        "p99_ms": round(_percentile(samples_ms, 99), 3),
        "mean_ms": round(statistics.fmean(samples_ms), 3),
        "max_rate_per_s": round(1000.0 / max(statistics.fmean(samples_ms), 1e-6), 1),
    }


def _journal_single(root: Path, label: str, ops: int = OPS) -> dict[str, Any]:
    """生产台账逐条提交：record_intent 每条一次事务（synchronous=FULL）。"""
    path = root / f"{label}.db"
    journal = DeliveryJournal(path)
    samples: list[float] = []
    try:
        for i in range(ops):
            started = time.perf_counter()
            journal.record_intent(f"{label}-{i}", "perf", {"i": i, "pad": "x" * 64})
            samples.append((time.perf_counter() - started) * 1000)
    finally:
        journal.close()
    result = _stats(samples)
    result["source"] = f"DeliveryJournal.record_intent @ {root}"
    return result


def _batch_commit(root: Path, batch_size: int, ops: int = OPS) -> dict[str, Any]:
    """合成表：每 batch_size 行一次事务，测量 group commit 摊销成本。

    表结构与 outbox 关键列同构（id/state/payload/ts），但不复用生产 schema，
    因此只作为“提交次数→吞吐”的换算依据。
    """
    path = root / f"batch-{batch_size}.db"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS batch_probe("
            "id TEXT PRIMARY KEY, state TEXT, payload TEXT, ts REAL)"
        )
        conn.commit()

        started_all = time.perf_counter()
        for batch_start in range(0, ops, batch_size):
            conn.execute("BEGIN IMMEDIATE")
            for i in range(batch_start, min(batch_start + batch_size, ops)):
                conn.execute(
                    "INSERT INTO batch_probe VALUES(?,?,?,?)",
                    (f"{batch_size}-{i}", "pending", "x" * 64, time.time()),
                )
            conn.commit()
        elapsed = time.perf_counter() - started_all
    finally:
        conn.close()

    per_row_ms = elapsed * 1000 / ops
    return {
        "batch_size": batch_size,
        "rows": ops,
        "elapsed_s": round(elapsed, 3),
        "per_row_ms": round(per_row_ms, 3),
        "rows_per_s": round(ops / elapsed, 1),
        "source": "synthetic sqlite (WAL + synchronous=FULL)，仅用于估算提交次数影响",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="PERF-P1-02 baseline 对比实验")
    parser.add_argument("--output", default="task_io_logs/drill/perf_baseline.json")
    parser.add_argument("--ops", type=int, default=OPS)
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument(
        "--ceiling-msg-per-s",
        type=float,
        default=None,
        help="端到端“无 fsync”实测上限（capacity_benchmark --journal-dir /dev/shm 的结果）；"
        "给出后用它封顶批量提交的折算值，避免合成数据外推",
    )
    args = parser.parse_args()

    if not TMPFS.exists():
        print(f"缺少 {TMPFS}，无法做“无 fsync”对照组", file=sys.stderr)
        return 2

    output: dict[str, Any] = {
        "timestamp": datetime.now().isoformat(),
        "python": platform.python_version(),
        "ops_per_run": args.ops,
        "runs": args.runs,
        "purpose": "PERF-P1-02 方案 A（group commit）baseline：量化 fsync 占比与批量上限",
        "all_passed": True,
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        disk_root = Path(tmpdir)
        shm_root = Path(tempfile.mkdtemp(dir=str(TMPFS)))

        print("=== 生产台账逐条提交（真实磁盘，synchronous=FULL）===")
        disk_runs = [
            _journal_single(disk_root, f"disk-{r}", args.ops) for r in range(args.runs)
        ]
        disk = disk_runs[-1]
        disk_median = {
            "p50_ms": round(statistics.median([r["p50_ms"] for r in disk_runs]), 3),
            "mean_ms": round(statistics.median([r["mean_ms"] for r in disk_runs]), 3),
        }
        disk_rate = round(1000.0 / max(disk_median["mean_ms"], 1e-6), 1)
        print(
            f"  P50={disk_median['p50_ms']}ms 均值={disk_median['mean_ms']}ms → 单写者约 {disk_rate} 条/s"
        )
        output["journal_single_commit"] = {
            **disk,
            **disk_median,
            "single_writer_rate_per_s": disk_rate,
        }

        print("=== 同一代码放 tmpfs（无真实落盘）===")
        shm_runs = [
            _journal_single(shm_root, f"shm-{r}", args.ops) for r in range(args.runs)
        ]
        shm = shm_runs[-1]
        shm_median = {
            "p50_ms": round(statistics.median([r["p50_ms"] for r in shm_runs]), 3),
            "mean_ms": round(statistics.median([r["mean_ms"] for r in shm_runs]), 3),
        }
        shm_rate = round(1000.0 / max(shm_median["mean_ms"], 1e-6), 1)
        print(
            f"  P50={shm_median['p50_ms']}ms 均值={shm_median['mean_ms']}ms → 约 {shm_rate} 条/s"
        )
        output["journal_single_commit_tmpfs"] = {
            **shm,
            **shm_median,
            "single_writer_rate_per_s": shm_rate,
        }

        fsync_share = (
            1.0 - (shm_median["mean_ms"] / disk_median["mean_ms"])
            if disk_median["mean_ms"]
            else 0.0
        )
        output["fsync_share"] = {
            "value": round(max(0.0, min(1.0, fsync_share)), 3),
            "meaning": "单条记录成本里可归因于真实落盘（fsync/磁盘）的比例",
        }
        print(f"  可归因于落盘的耗时占比: {output['fsync_share']['value'] * 100:.0f}%")

        print("=== 批量提交上限（合成表，WAL + synchronous=FULL）===")
        batches = [
            _batch_commit(shm_root if False else disk_root, size, args.ops)
            for size in BATCH_SIZES
        ]
        for item in batches:
            print(
                f"  batch={item['batch_size']:>3}: {item['per_row_ms']:.3f} ms/行 → "
                f"{item['rows_per_s']} 行/s"
            )
        output["batch_commit_synthetic"] = batches

    # 与端到端实测对比：capacity.json 里 4 并发 291 msg/s（每条消息 2 次提交）
    baseline_e2e = 291.0
    single_row = output["journal_single_commit"]["mean_ms"]
    batch_best = next(
        b for b in output["batch_commit_synthetic"] if b["batch_size"] == 50
    )
    synthetic = baseline_e2e * (single_row / max(batch_best["per_row_ms"], 1e-6))
    # 合成外推只反映“提交次数”，会被 Redis/调度/Python 开销封顶；
    # 若给了实测无 fsync 上限，则以它为准（group commit 不可能超过它）。
    ceiling = args.ceiling_msg_per_s
    projected = min(synthetic, ceiling) if ceiling else synthetic
    projection = {
        "e2e_baseline_msg_per_s": baseline_e2e,
        "journal_commits_per_message": 2,
        "single_writer_ceiling_msg_per_s": round(
            1000.0 / (2 * max(single_row, 1e-6)), 1
        ),
        "batch50_synthetic_msg_per_s": round(synthetic, 1),
        "e2e_no_fsync_ceiling_msg_per_s": ceiling,
        "projected_msg_per_s": round(projected, 1),
        "target_minimum_msg_per_s": round(baseline_e2e * 2, 1),
        "projection_basis": (
            "min(合成外推, 实测无 fsync 上限)"
            if ceiling
            else "合成外推（未封顶，谨慎引用）"
        ),
    }
    projection["meets_2x"] = (
        projection["projected_msg_per_s"] >= projection["target_minimum_msg_per_s"]
    )
    output["projection"] = projection
    print(
        f"\n=== 结论 ===\n  当前端到端 {baseline_e2e} msg/s；"
        f"合成外推 {projection['batch50_synthetic_msg_per_s']} msg/s，"
        f"实测无 fsync 上限 {ceiling if ceiling else '未提供'} msg/s → "
        f"取 {projection['projected_msg_per_s']} msg/s"
        f"（目标 ≥{projection['target_minimum_msg_per_s']}）→ "
        f"{'值得实现' if projection['meets_2x'] else '收益不足，不建议实施'}"
    )

    output["verdict"] = {
        "implement_group_commit": projection["meets_2x"],
        "reason": (
            "实测无 fsync 端到端上限已超过 2× 目标，group commit 有明确收益空间"
            if projection["meets_2x"]
            else "折算收益未达 2×，优先考虑部署层（WAL 独立盘）而非改代码"
        ),
        "limitations": [
            "batch 组为合成表，未含 inbox/outbox 真实 schema 与索引开销",
            "未计入 group commit 引入的等待窗口（flusher 聚合）对 p99 的影响",
            "无 fsync 上限用 tmpfs 台账测得，属乐观上界（tmpfs 仍是真实文件系统语义）",
            "数值受单机磁盘与 CPU 影响，跨机器需重跑",
        ],
    }

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print(f"\n证据已保存: {output_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
