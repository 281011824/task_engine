#!/usr/bin/env python3
"""归档存储 baseline（S-P1-02）：测归档/校验/纠删码封存/恢复的初始基准数据。

为什么需要这份基线：审计留存是「长期、只增、必须可复算」的存储，选型（保留月数、
WORM 介质、冗余方式）必须建立在真实字节量与耗时上，而不是拍脑袋。这里测的是
**能力基线**（归档吞吐、校验吞吐、冗余开销、恢复耗时），与 PERF-P1-02 的
msg/s 吞吐基线不是同一件事。

用法：
    python task_engine/scripts/drill/archive_storage_baseline.py \
        --events 1200 --output task_io_logs/drill/archive_storage_baseline.json
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
import time
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.security import AuditLog
from task_engine.core.security.retention import AuditArchive, ErasureStore, month_start


def _months_ago(months: int, day: int = 15) -> float:
    broken = time.gmtime(time.time())
    year, month = broken.tm_year, broken.tm_mon - months
    while month <= 0:
        month += 12
        year -= 1
    return float(calendar.timegm((year, month, day, 12, 0, 0, 0, 0, 0)))


def _seed(log: AuditLog, events: int) -> int:
    """把 events 条事件平均铺到 3 个历史月份（保证能被整月归档）。"""
    per_month = max(1, events // 3)
    written = 0
    for offset in (3, 2, 1):
        base = _months_ago(offset)
        for index in range(per_month):
            log.record(
                actor="baseline",
                roles=("auditor", "admin"),
                action="trade.submit",
                target=f"acct-{offset}-{index:05d}",
                outcome="ok",
                detail={"amount": index * 100, "venue": "SSE", "note": "baseline"},
                now=base + index * 60,
            )
            written += 1
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--events", type=int, default=1200)
    parser.add_argument("--data-shards", type=int, default=4)
    parser.add_argument("--dir", default="task_io_logs/drill/archive_baseline")
    parser.add_argument(
        "--output", default="task_io_logs/drill/archive_storage_baseline.json"
    )
    args = parser.parse_args()

    work = Path(args.dir)
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "audit.db"
    for stale in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if stale.exists():
            stale.unlink()

    output: dict[str, Any] = {
        "generated_at": time.time(),
        "scenario": "archive_storage_baseline",
        "config": {
            "events": args.events,
            "data_shards": args.data_shards,
            "parity_shards": 1,
            "archive_layout": "audit-YYYYMM.jsonl + index.json（只读封存）",
            "redundancy": f"XOR {args.data_shards}+1（可容忍任意单分片丢失）",
        },
        "all_passed": False,
    }
    baseline: dict[str, Any] = {}
    journal = AuditLog(db_path)
    try:
        started = time.perf_counter()
        seeded = _seed(journal, args.events)
        baseline["seed_s"] = round(time.perf_counter() - started, 3)
        baseline["events"] = seeded
        baseline["seed_events_per_s"] = round(seeded / baseline["seed_s"], 1)

        archive = AuditArchive(work / "archive")
        started = time.perf_counter()
        info = archive.archive(journal, until_ts=month_start())
        baseline["archive_s"] = round(time.perf_counter() - started, 3)
        baseline["archive_records_per_s"] = round(
            info["records"] / baseline["archive_s"], 1
        )
        baseline["archive_files"] = info["files"]
        baseline["archive_records"] = info["records"]

        started = time.perf_counter()
        archived_verify = archive.verify()
        baseline["archive_verify_s"] = round(time.perf_counter() - started, 4)
        baseline["archive_verify_records_per_s"] = round(
            archived_verify["records"] / max(baseline["archive_verify_s"], 1e-9), 1
        )
        assert archived_verify["ok"], archived_verify

        pruned = journal.prune_archived(info["last_seq"], info["last_hash"])
        started = time.perf_counter()
        chain = journal.verify_chain()
        baseline["live_verify_s"] = round(time.perf_counter() - started, 4)
        baseline["pruned"] = pruned
        baseline["live_chain_intact"] = chain[0]

        store = ErasureStore(work / "parity", data_shards=args.data_shards)
        started = time.perf_counter()
        for path in archive.files:
            store.seal(path)
        baseline["ec_seal_s"] = round(time.perf_counter() - started, 3)
        started = time.perf_counter()
        ec_verify = store.verify()
        baseline["ec_verify_s"] = round(time.perf_counter() - started, 4)
        assert ec_verify["ok"], ec_verify

        stats = store.stats()
        baseline["logical_bytes"] = stats["logical_bytes"]
        baseline["physical_bytes"] = stats["physical_bytes"]
        baseline["overhead_ratio"] = stats["overhead_ratio"]
        baseline["full_copy_ratio"] = stats["full_copy_ratio"]
        baseline["space_saved_vs_full_copy"] = round(
            1 - stats["overhead_ratio"] / stats["full_copy_ratio"], 4
        )

        victim = max(archive.files, key=lambda path: path.stat().st_size)
        (store.directory / f"{victim.name}.d1").unlink()
        degraded = store.verify()
        started = time.perf_counter()
        recovered = store.recover(victim.name)
        baseline["recover_s"] = round(time.perf_counter() - started, 4)
        baseline["recover_matches_original"] = recovered == victim.read_bytes()
        baseline["degraded_detected"] = degraded["degraded"] == [victim.name]
        store.repair(victim.name)
        baseline["repaired_ok"] = store.verify()["ok"]

        baseline["archive_bytes_per_record"] = round(
            stats["logical_bytes"] / max(info["records"], 1), 1
        )
        output["baseline"] = baseline
        output["all_passed"] = bool(
            archived_verify["ok"]
            and chain[0]
            and ec_verify["ok"]
            and baseline["recover_matches_original"]
            and baseline["degraded_detected"]
            and baseline["repaired_ok"]
            and 1.0 < stats["overhead_ratio"] < 1.5
        )
        print(
            f"  事件 {seeded} 条 → 归档 {info['files']} 文件 / {info['records']} 条"
            f"（{baseline['archive_records_per_s']} 条/s）"
        )
        print(
            f"  归档校验 {baseline['archive_verify_records_per_s']} 条/s；"
            f"逻辑 {stats['logical_bytes']} B → 物理 {stats['physical_bytes']} B"
            f"（{stats['overhead_ratio']}×，整份副本需 {stats['full_copy_ratio']}×）"
        )
        print(
            f"  单分片丢失 → 检出={baseline['degraded_detected']}，"
            f"恢复 {baseline['recover_s']}s 且字节一致={baseline['recover_matches_original']}，"
            f"修复后校验={baseline['repaired_ok']}"
        )
    except Exception as exc:  # noqa: BLE001 - 基线失败必须留下证据
        output["error"] = f"{type(exc).__name__}: {exc}"
        output["baseline"] = baseline
        print(f"  FAIL: {type(exc).__name__}: {exc}")
    finally:
        journal.close()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
