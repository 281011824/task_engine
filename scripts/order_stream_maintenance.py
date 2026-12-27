#!/usr/bin/env python3
"""订单流运维检查与安全裁剪（BATCH-31 / M-P1-04）。

默认只读检查并输出容量快照；显式 ``--prune`` 才执行归档/裁剪，且仍受消费组
安全边界约束：无消费组、仍有更早 PENDING、归档失败都拒绝删除（fail-closed）。
不会自动创建消费组；消费组由交易网关/券商适配器自行维护。

用法：
    # 只读检查
    python scripts/order_stream_maintenance.py \
        --redis-url "redis://:PASS@127.0.0.1:6379/0" --stream trading:orders
    # 先干跑，再正式归档裁剪
    python scripts/order_stream_maintenance.py --stream trading:orders --prune --dry-run
    python scripts/order_stream_maintenance.py --stream trading:orders --prune
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from task_engine.business.trading.order_stream import (  # noqa: E402
    OrderStreamError,
    OrderStreamPolicy,
    OrderStreamRetention,
    render_order_stream_metrics,
)


def _default_redis_url() -> str | None:
    url = os.environ.get("TASK_ENGINE_TEST_REDIS_URL")
    if url:
        return url
    cred = Path.home() / ".rediscli"
    if cred.exists():
        for line in cred.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("-a "):
                return f"redis://:{line[3:].strip()}@127.0.0.1:6379/2"
    return None


def _redact_redis_url(url: str) -> str:
    try:
        parts = urlsplit(url)
        if parts.password is None:
            return url
        host = parts.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        netloc = f"{parts.username or ''}:***@{host}"
        if parts.port is not None:
            netloc += f":{parts.port}"
        return urlunsplit(
            (parts.scheme, netloc, parts.path, parts.query, parts.fragment)
        )
    except ValueError:
        return "<redacted>"


def _build_policy(args: argparse.Namespace) -> OrderStreamPolicy:
    return OrderStreamPolicy(
        stream=args.stream,
        archive_stream=args.archive_stream,
        archive_maxlen=args.archive_maxlen if args.archive_maxlen > 0 else None,
        warn_entries=args.warn_entries,
        critical_entries=args.critical_entries,
        warn_pending=args.warn_pending,
        critical_pending=args.critical_pending,
        warn_age_seconds=args.warn_age_seconds,
        critical_age_seconds=args.critical_age_seconds,
        warn_memory_bytes=int(args.warn_memory_mb * 1024 * 1024),
        critical_memory_bytes=int(args.critical_memory_mb * 1024 * 1024),
        max_entries_per_run=args.max_entries,
        probe_timeout_seconds=args.probe_timeout,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="订单流容量检查与安全归档裁剪")
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--stream", default="trading:orders")
    parser.add_argument("--archive-stream", default=None)
    parser.add_argument("--archive-maxlen", type=int, default=0)
    parser.add_argument("--warn-entries", type=int, default=100_000)
    parser.add_argument("--critical-entries", type=int, default=500_000)
    parser.add_argument("--warn-pending", type=int, default=1_000)
    parser.add_argument("--critical-pending", type=int, default=10_000)
    parser.add_argument("--warn-age-seconds", type=float, default=3600.0)
    parser.add_argument("--critical-age-seconds", type=float, default=21600.0)
    parser.add_argument("--warn-memory-mb", type=float, default=256.0)
    parser.add_argument("--critical-memory-mb", type=float, default=1024.0)
    parser.add_argument("--max-entries", type=int, default=10_000)
    parser.add_argument("--probe-timeout", type=float, default=2.0)
    parser.add_argument(
        "--prune",
        action="store_true",
        help="执行归档/裁剪；缺省只读检查",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="与 --prune 连用，只计算可裁剪条数不写入/删除",
    )
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    redis_url = args.redis_url or _default_redis_url()
    if not redis_url:
        print(
            "未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
            file=sys.stderr,
        )
        return 2
    try:
        policy = _build_policy(args)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2

    retention = OrderStreamRetention(policy, redis_url=redis_url)
    report: dict[str, Any] = {
        "redis_url": _redact_redis_url(redis_url),
        "stream": policy.stream,
        "archive_stream": policy.archive_name,
        "mode": "prune" if args.prune else "inspect",
    }
    try:
        snapshot = retention.inspect()
        report["snapshot"] = snapshot
        report["metrics"] = render_order_stream_metrics(snapshot).splitlines()
        if args.prune:
            report["prune"] = retention.prune(dry_run=args.dry_run)
            report["snapshot_after"] = retention.inspect()
    except OrderStreamError as exc:
        print(f"订单流操作失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        retention.close()

    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
