#!/usr/bin/env python3
"""task_engine SQLite 维护：WAL checkpoint + 一致性备份。

用于长期运行环境的定时维护（cron / systemd timer）。不依赖引擎进程，
可以在引擎运行时执行；备份使用 SQLite backup API，保证快照一致。

示例::

    python scripts/db_maintenance.py \
        --job-db task_io_logs/jobs.db \
        --history-db task_io_logs/run_history.db \
        --backup-dir /var/backups/task_engine --keep 7
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

_CHECKPOINT_MODES = {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}


def _enabled(value: str) -> bool:
    return value.strip().lower() not in ("", "0", "off", "none", "false")


def checkpoint(path: Path, mode: str) -> dict:
    normalized = mode.strip().upper()
    if normalized not in _CHECKPOINT_MODES:
        raise ValueError(
            f"unsupported wal_checkpoint mode: {mode!r}; "
            f"allowed: {sorted(_CHECKPOINT_MODES)}"
        )
    conn = sqlite3.connect(str(path), timeout=10)
    try:
        row = conn.execute(
            f"PRAGMA wal_checkpoint({normalized})"  # nosec B608 - allowlisted mode
        ).fetchone()
    finally:
        conn.close()
    busy, log_pages, checkpointed = row
    return {
        "db": str(path),
        "mode": mode,
        "busy": bool(busy),
        "log_pages": int(log_pages),
        "checkpointed_pages": int(checkpointed),
    }


def backup(path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = backup_dir / f"{path.stem}-{stamp}.db"
    source = sqlite3.connect(str(path), timeout=10)
    dest = sqlite3.connect(str(target))
    try:
        source.backup(dest)
    except Exception:
        dest.close()
        source.close()
        target.unlink(missing_ok=True)
        raise
    else:
        dest.close()
        source.close()
    target.chmod(0o640)
    return target


def prune(backup_dir: Path, stem: str, keep: int) -> list[str]:
    if keep < 1:
        return []
    files = sorted(backup_dir.glob(f"{stem}-*.db"), key=lambda p: p.stat().st_mtime)
    removed = []
    for old in files[:-keep]:
        old.unlink(missing_ok=True)
        removed.append(str(old))
    return removed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="task_engine SQLite checkpoint / backup"
    )
    parser.add_argument("--job-db", default="task_io_logs/jobs.db")
    parser.add_argument("--history-db", default="task_io_logs/run_history.db")
    parser.add_argument(
        "--backup-dir", default="", help="备份目录；为空则只做 checkpoint"
    )
    parser.add_argument(
        "--keep", type=int, default=7, help="每种数据库保留的备份份数，默认 7"
    )
    parser.add_argument(
        "--checkpoint-mode", default="PASSIVE", choices=sorted(_CHECKPOINT_MODES)
    )
    args = parser.parse_args(argv)

    mode = args.checkpoint_mode.upper()
    report: dict = {"checkpoint": [], "backup": [], "skipped": [], "errors": []}
    backup_dir = (
        Path(args.backup_dir).expanduser().resolve() if args.backup_dir else None
    )

    for label, raw in (("jobs", args.job_db), ("history", args.history_db)):
        if not _enabled(raw):
            report["skipped"].append({"db": label, "reason": "disabled"})
            continue
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            report["errors"].append(
                {"db": label, "path": str(path), "error": "not found"}
            )
            continue
        try:
            report["checkpoint"].append(checkpoint(path, mode))
            if backup_dir is not None:
                target = backup(path, backup_dir)
                removed = prune(backup_dir, path.stem, args.keep)
                report["backup"].append(
                    {
                        "db": label,
                        "file": str(target),
                        "pruned": removed,
                    }
                )
        except sqlite3.Error as exc:
            report["errors"].append({"db": label, "path": str(path), "error": str(exc)})

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
