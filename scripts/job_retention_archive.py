#!/usr/bin/env python3
"""终态 job 保留/归档与容量评估 CLI（BATCH-37 / P-05）。

仅操作显式 ``--job-db`` 指定的 SQLite 文件，绝不触碰审计/审批/运行历史库：

- 默认（无 ``--dry-run`` / ``--apply``）：只读统计与容量评估（不修改 jobs/归档表）；
- ``--dry-run``：计算按时间保留 + 容量上限的候选项与预计归档/删除量，不写库；
- ``--apply``：显式执行先归档后删除与过期归档清理（必须由用户指定路径）。

输出脱敏 JSON，统一带 ``dry_run`` / ``applied`` / ``local_only`` 字段；
参数非法返回 2，数据库/操作失败返回 1。

用法::

    python scripts/job_retention_archive.py --job-db task_io_logs/jobs.db
    python scripts/job_retention_archive.py --job-db /path/jobs.db --dry-run
    python scripts/job_retention_archive.py --job-db /path/jobs.db --apply \
        --output task_io_logs/release/job_retention_capacity.json
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from task_engine.core.job_queue import JobQueueStore  # noqa: E402


def _build_report(
    store: JobQueueStore,
    *,
    mode: str,
    stamp: float,
) -> dict[str, Any]:
    report: dict[str, Any] = {
        "local_only": True,
        "job_db": store.path,
        "mode": mode,
        "dry_run": mode != "apply",
        "applied": mode == "apply",
        "now": stamp,
        "policy": store.prune_policy(),
        "archive_stats": store.archive_stats(now=stamp),
        "capacity": store.capacity_report(now=stamp),
        "retention": None,
    }
    if mode in ("dry_run", "apply"):
        report["retention"] = store.prune_terminal(now=stamp, dry_run=mode != "apply")
        if mode == "apply":
            report["archive_stats_after"] = store.archive_stats(now=stamp)
            report["capacity_after"] = store.capacity_report(now=stamp)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="终态 job 保留/归档与容量评估")
    parser.add_argument(
        "--job-db",
        required=True,
        help="显式指定 jobs.db 路径（不会默认指向业务库，也不会自动创建）",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="只计算按时间/容量的清理计划，不修改数据库",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="显式执行先归档后删除与过期归档清理",
    )
    parser.add_argument(
        "--retention-seconds",
        type=float,
        default=None,
        help="覆盖终态 job 时间保留秒数（默认使用 JobQueueStore 7 天策略）",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="覆盖终态 job 容量上限（第二道防线，默认使用 JobQueueStore 2000）",
    )
    parser.add_argument(
        "--now",
        type=float,
        default=None,
        help="评估/清理使用的时钟时间戳（默认当前时间，测试用于确定性）",
    )
    parser.add_argument("--output", default=None, help="可选 JSON 输出文件路径")
    args = parser.parse_args(argv)

    path = Path(args.job_db).expanduser().resolve()
    if not path.is_file():
        print(f"job db 不存在或不是文件：{path}", file=sys.stderr)
        return 2
    mode = "apply" if args.apply else "dry_run" if args.dry_run else "stats"
    if args.now is not None and not math.isfinite(args.now):
        print(f"参数错误: --now 必须是有限数字，实际为 {args.now!r}", file=sys.stderr)
        return 2
    stamp = time.time() if args.now is None else float(args.now)

    store_kwargs: dict[str, Any] = {}
    if args.retention_seconds is not None:
        store_kwargs["terminal_retention_seconds"] = args.retention_seconds
    if args.max_rows is not None:
        store_kwargs["max_terminal_jobs"] = args.max_rows
    try:
        store = JobQueueStore(path, **store_kwargs)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        print(f"打开任务队列失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    try:
        report = _build_report(store, mode=mode, stamp=stamp)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2
    except (sqlite3.Error, OSError, RuntimeError) as exc:
        print(f"任务保留/归档操作失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()

    body = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.output:
        try:
            output = Path(args.output).expanduser().resolve()
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(body, encoding="utf-8")
        except OSError as exc:
            print(f"写入输出文件失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    print(body, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
