"""Redis Stream 远程提交 / 结果回传客户端（本地与跨机通用）。

链路::

    client --XADD--> run_requests --> RedisConsumerTask --dispatch--> 任务类
                                         |
    client <--XREAD-- results <--XADD----+

先决条件
--------
1. 对端引擎已启用 Redis 入口（本仓库 run.py）::

       python run.py --redis-stream-url redis://:PASSWORD@127.0.0.1:6379/0 \\
         --redis-stream smoke:run_requests --redis-group smoke-grp \\
         --redis-result-stream smoke:results

2. 客户端安装依赖::

       pip install redis

3. 任务类必须声明 ``remote_invocable = True``（默认使用 HelloWorldTask）。

用法::

    # 本机
    python examples/remote/redis_client.py --count 3

    # 另一台电脑（只要求能访问 Redis 端口）
    python examples/remote/redis_client.py \\
      --redis-url redis://:PASSWORD@192.168.1.10:6379/0 \\
      --stream smoke:run_requests --result-stream smoke:results --count 5

    # 验证错误回传（类不存在 → status=error）
    python examples/remote/redis_client.py --class no.such.Class --expect-status error

退出码: 0=全部符合预期；1=超时/状态不符；2=依赖缺失或连接失败。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import uuid
from typing import Any

DEFAULT_CLASS = "task_engine.tasks.hello_world.HelloWorldTask"


def _parse_kwargs(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise argparse.ArgumentTypeError(f"--kwargs 不是合法 JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise argparse.ArgumentTypeError("--kwargs 必须是 JSON 对象")
    return value


def _last_stream_id(redis_mod, client, stream: str) -> str:
    """提交前记录结果流尾游标，避免漏掉“提交后立刻完成”的结果。"""
    try:
        info = client.xinfo_stream(stream)
    except redis_mod.ResponseError as exc:
        if "no such key" in str(exc).lower():
            return "0-0"
        raise
    return str(info.get("last-generated-id") or "0-0")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Redis Stream 远程任务客户端")
    parser.add_argument("--redis-url", default="redis://127.0.0.1:6379/0")
    parser.add_argument(
        "--stream",
        default="task_engine:run_requests",
        help="任务 Stream（需与引擎 --redis-stream 一致）",
    )
    parser.add_argument(
        "--result-stream",
        default="task_engine:results",
        help="结果 Stream（需与引擎 --redis-result-stream 一致）",
    )
    parser.add_argument(
        "--class",
        dest="class_path",
        default=DEFAULT_CLASS,
        help=f"任务类路径（默认 {DEFAULT_CLASS}）",
    )
    parser.add_argument(
        "--kwargs",
        type=_parse_kwargs,
        default={"say_hello": "remote-smoke"},
        help='构造参数 JSON，如 \'{"say_hello":"hi"}\'',
    )
    parser.add_argument("--count", type=int, default=3, help="提交任务数（默认 3）")
    parser.add_argument("--timeout", type=float, default=30.0, help="等待结果总秒数")
    parser.add_argument(
        "--expect-status",
        choices=("done", "error"),
        default="done",
        help="期望的终态（默认 done）",
    )
    args = parser.parse_args(argv)

    if args.count < 1:
        print("❌ --count 必须 >= 1", file=sys.stderr)
        return 2

    try:
        import redis
    except ImportError:
        print("❌ 缺少依赖：pip install redis", file=sys.stderr)
        return 2

    try:
        client = redis.Redis.from_url(
            args.redis_url,
            decode_responses=True,
            socket_connect_timeout=5.0,
            socket_timeout=10.0,
        )
        client.ping()
    except Exception as exc:  # noqa: BLE001 — 启动期直接给出可读原因
        print(
            f"❌ 无法连接 Redis {args.redis_url}: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    try:
        cursor = _last_stream_id(redis, client, args.result_stream)
        pending: dict[str, float] = {}
        for _ in range(args.count):
            request_id = f"smoke-{uuid.uuid4().hex[:12]}"
            payload = {
                "class": args.class_path,
                "kwargs": args.kwargs,
                "request_id": request_id,
            }
            pending[request_id] = time.perf_counter()
            client.xadd(args.stream, {"json": json.dumps(payload, ensure_ascii=False)})

        print(
            f"→ 已提交 {args.count} 个任务到 {args.stream} "
            f"(class={args.class_path}, 期望={args.expect_status})"
        )

        results: dict[str, dict[str, Any]] = {}
        deadline = time.monotonic() + args.timeout
        while len(results) < len(pending) and time.monotonic() < deadline:
            block_ms = max(1, min(1000, int((deadline - time.monotonic()) * 1000)))
            response = client.xread(
                {args.result_stream: cursor}, block=block_ms, count=100
            )
            if not response:
                continue
            parsed_response: Any = response
            for _, entries in parsed_response:
                for msg_id, raw_fields in entries:
                    if not isinstance(raw_fields, dict):
                        continue
                    fields: dict[str, Any] = raw_fields
                    cursor = str(msg_id)
                    request_id = str(fields.get("request_id", ""))
                    if request_id in pending and request_id not in results:
                        latency_ms = (time.perf_counter() - pending[request_id]) * 1000
                        results[request_id] = {**fields, "_latency_ms": latency_ms}

        failures = 0
        for request_id in pending:
            record = results.get(request_id)
            if record is None:
                failures += 1
                print(f"❌ {request_id} 超时（>{args.timeout:.0f}s 未收到结果）")
                continue
            status = record.get("status", "")
            if status != args.expect_status:
                failures += 1
            mark = "✅" if status == args.expect_status else "❌"
            result_text = record.get("result") or record.get("error") or ""
            print(
                f"{mark} {request_id} status={status} "
                f"latency={record['_latency_ms']:.1f}ms result={result_text[:120]}"
            )

        ok = failures == 0
        print(
            f"\n{'✅ PASS' if ok else '❌ FAIL'}  "
            f"{len(results)}/{len(pending)} 收到结果, {failures} 个不符合预期"
        )
        return 0 if ok else 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
