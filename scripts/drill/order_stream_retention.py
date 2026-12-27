#!/usr/bin/env python3
"""订单流保留/归档/容量演练（BATCH-31 / M-P1-04，真实 Redis）。

模拟真实订单流：生产 N 条订单 → 消费组读取并逐批 ACK → 按安全边界归档并
裁剪 → 校验归档条数/剩余长度/PENDING/容量快照，最后清理演练专用键。

安全约束：只允许在**不存在**的 Stream 上运行，避免误对实盘订单流执行演练。

用法：
    python scripts/drill/order_stream_retention.py \
        --entries 2000 --batch 200 \
        --output task_io_logs/drill/order_stream_retention.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.business.trading.order_stream import (  # noqa: E402
    OrderStreamPolicy,
    OrderStreamRetention,
    render_order_stream_metrics,
)


def _redact_redis_url(url: str) -> str:
    """报告脱敏：保留主机/库号，隐藏密码。"""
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


def run_drill(
    *,
    redis_url: str,
    stream: str,
    entries: int = 2000,
    batch: int = 200,
    archive_maxlen: int | None = None,
) -> dict[str, Any]:
    import redis

    if entries < 1:
        raise ValueError("entries must be >= 1")
    if batch < 1:
        raise ValueError("batch must be >= 1")
    client = redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=10.0,
    )
    archive = f"{stream}:archive"
    group = "drill-broker"
    if client.exists(stream) or client.exists(archive):
        client.close()
        raise RuntimeError(
            f"refusing to run drill on existing stream/archive: {stream}"
        )
    policy = OrderStreamPolicy(
        stream=stream,
        archive_maxlen=archive_maxlen,
        max_entries_per_run=max(10_000, batch),
        probe_timeout_seconds=2.0,
    )
    retention = OrderStreamRetention(policy, client=client)
    started = time.perf_counter()
    result: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "redis_url": _redact_redis_url(redis_url),
        "stream": stream,
        "archive_stream": archive,
        "entries_requested": entries,
        "batch": batch,
        "redis_version": str(client.info("server").get("redis_version", "")),
    }
    try:
        client.xgroup_create(stream, group, id="0-0", mkstream=True)

        produce_started = time.perf_counter()
        pipeline = client.pipeline(transaction=False)
        pending_in_pipeline = 0
        for seq in range(entries):
            pipeline.xadd(
                stream,
                {
                    "payload": json.dumps(
                        {"seq": seq, "ts": time.time()}, ensure_ascii=False
                    )
                },
            )
            pending_in_pipeline += 1
            if pending_in_pipeline >= batch:
                pipeline.execute()
                pipeline = client.pipeline(transaction=False)
                pending_in_pipeline = 0
        if pending_in_pipeline:
            pipeline.execute()
        produce_seconds = time.perf_counter() - produce_started
        produced = int(client.xlen(stream))

        consume_started = time.perf_counter()
        acked = 0
        while acked < entries:
            rows: Any = (
                client.xreadgroup(group, "drill-consumer", {stream: ">"}, count=batch)
                or []
            )
            if not rows:
                break
            entries_rows: Any = rows[0][1]
            ack_ids = [str(entry[0]) for entry in entries_rows]
            acked += int(client.xack(stream, group, *ack_ids))
        consume_seconds = time.perf_counter() - consume_started
        if acked != produced:
            raise RuntimeError(f"drill ack mismatch: produced={produced} acked={acked}")

        prune_started = time.perf_counter()
        total_archived = 0
        total_pruned = 0
        prune_runs = 0
        while True:
            prune_runs += 1
            step = retention.prune()
            total_archived += int(step["archived"])
            total_pruned += int(step["pruned"])
            if step["truncated"]:
                continue
            if step["skipped_reason"] == "no entries older than safe boundary":
                break
            if step["skipped_reason"] is not None:
                raise RuntimeError(f"drill prune skipped: {step['skipped_reason']}")
            if step["pruned"] == 0 and step["archived"] == 0:
                break
        prune_seconds = time.perf_counter() - prune_started

        expected_archived = max(0, entries - 1)
        if total_archived != expected_archived or total_pruned != expected_archived:
            raise RuntimeError(
                "drill archive/prune mismatch: "
                f"expected={expected_archived} archived={total_archived} "
                f"pruned={total_pruned}"
            )
        remaining = int(client.xlen(stream))
        if remaining != entries - expected_archived:
            raise RuntimeError(
                f"drill remaining mismatch: remaining={remaining} "
                f"entries={entries} archived={total_archived}"
            )
        snapshot = retention.inspect()
        if int(snapshot.get("archive_length") or 0) != expected_archived:
            raise RuntimeError(
                f"drill archive length mismatch: {snapshot.get('archive_length')} "
                f"!= {expected_archived}"
            )
        if int(snapshot.get("total_pending") or 0) != 0:
            raise RuntimeError(
                f"drill pending mismatch: {snapshot.get('total_pending')}"
            )
        metrics = render_order_stream_metrics(snapshot)
        total_seconds = time.perf_counter() - started
        result.update(
            {
                "produced": produced,
                "acked": acked,
                "archived": total_archived,
                "pruned": total_pruned,
                "expected_archived": expected_archived,
                "remaining_length": remaining,
                "pending": snapshot["total_pending"],
                "prune_runs": prune_runs,
                "produce_seconds": round(produce_seconds, 4),
                "consume_ack_seconds": round(consume_seconds, 4),
                "prune_seconds": round(prune_seconds, 4),
                "total_seconds": round(total_seconds, 4),
                "produce_per_second": round(produced / max(produce_seconds, 1e-9), 1),
                "consume_ack_per_second": round(acked / max(consume_seconds, 1e-9), 1),
                "snapshot_after": snapshot,
                "metrics_lines": len(metrics.splitlines()),
                "checks": {
                    "all_acked": acked == produced,
                    "only_acked_archived": total_archived == expected_archived,
                    "pending_zero": snapshot["total_pending"] == 0,
                    "anchor_retained": remaining == 1 or entries == 1,
                    "metrics_available": "task_trading_order_stream_up" in metrics,
                },
            }
        )
        return result
    finally:
        try:
            client.delete(stream, archive)
        finally:
            retention.close()
            client.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="订单流保留/归档/容量演练")
    parser.add_argument("--redis-url", default=None)
    parser.add_argument("--stream", default=None)
    parser.add_argument("--entries", type=int, default=2000)
    parser.add_argument("--batch", type=int, default=200)
    parser.add_argument("--archive-maxlen", type=int, default=0)
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)

    redis_url = args.redis_url or _default_redis_url()
    if not redis_url:
        print(
            "未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
            file=sys.stderr,
        )
        return 2
    stream = args.stream or f"task_engine:drill:orders:{int(time.time() * 1000)}"
    archive_maxlen = args.archive_maxlen if args.archive_maxlen > 0 else None
    try:
        report = run_drill(
            redis_url=redis_url,
            stream=stream,
            entries=args.entries,
            batch=args.batch,
            archive_maxlen=archive_maxlen,
        )
    except Exception as exc:
        print(f"订单流演练失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    if args.output:
        output = Path(args.output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    print(
        json.dumps(
            {k: v for k, v in report.items() if k != "snapshot_after"},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
