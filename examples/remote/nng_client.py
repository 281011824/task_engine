"""NNG 远程提交 / 结果回传客户端（本地与跨机通用）。

链路::

    client Push0 --tcp--> Pull0 NngConsumerTask --dispatch--> 任务类
                              |
    client Sub0  <--tcp-- Pub0 结果广播（按 request_id 关联）

先决条件
--------
1. 对端引擎已启用 NNG 入口（本仓库 run.py）::

       python run.py --nng-bind tcp://*:16400 --nng-result-pub tcp://*:16401

   注意：不传 ``--nng-result-pub`` 时任务会执行，但**不会回传结果**。

2. 客户端安装依赖::

       pip install pynng

3. 任务类必须声明 ``remote_invocable = True``（默认使用 HelloWorldTask）。

用法::

    # 本机
    python examples/remote/nng_client.py --count 3

    # 另一台电脑（需放通 16400/16401）
    python examples/remote/nng_client.py --host 192.168.1.10 --count 5

    # 验证错误回传
    python examples/remote/nng_client.py --class no.such.Class --expect-status error

安全边界
--------
NNG 任务通道没有鉴权/加密；只可在可信内网使用，跨公网请套 VPN / SSH 隧道。
PUSH/PULL 无持久化：引擎崩溃时在途消息会丢失；需要可靠投递请用 Redis Stream。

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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NNG 远程任务客户端")
    parser.add_argument("--host", default="127.0.0.1", help="引擎所在主机")
    parser.add_argument("--pull-port", type=int, default=16400, help="任务入口端口")
    parser.add_argument("--pub-port", type=int, default=16401, help="结果广播端口")
    parser.add_argument(
        "--class",
        dest="class_path",
        default=DEFAULT_CLASS,
        help=f"任务类路径（默认 {DEFAULT_CLASS}）",
    )
    parser.add_argument(
        "--kwargs",
        type=_parse_kwargs,
        default={"say_hello": "nng-smoke"},
        help='构造参数 JSON，如 \'{"say_hello":"hi"}\'',
    )
    parser.add_argument("--count", type=int, default=3, help="提交任务数（默认 3）")
    parser.add_argument("--timeout", type=float, default=30.0, help="等待结果总秒数")
    parser.add_argument(
        "--warmup",
        type=float,
        default=0.5,
        help="PUB/SUB 订阅预热秒数（默认 0.5，跨机可调大）",
    )
    parser.add_argument("--expect-status", choices=("done", "error"), default="done")
    args = parser.parse_args(argv)

    if args.count < 1:
        print("❌ --count 必须 >= 1", file=sys.stderr)
        return 2

    try:
        import pynng
    except ImportError:
        print("❌ 缺少依赖：pip install pynng", file=sys.stderr)
        return 2

    timeout_exc = getattr(pynng, "Timeout", TimeoutError)
    pull_url = f"tcp://{args.host}:{args.pull_port}"
    pub_url = f"tcp://{args.host}:{args.pub_port}"

    push = pynng.Push0()
    sub = pynng.Sub0()
    try:
        sub.subscribe("")
        # block=False：对端未起时异步重连，避免 pynng 同步 dial 打印异常栈
        sub.dial(pub_url, block=False)
        push.dial(pull_url, block=False)
        push.send_timeout = 3000  # ms：对端未启动时尽快失败，而不是无限阻塞
        time.sleep(max(0.0, args.warmup))  # PUB/SUB slow-joiner 保护

        pending: dict[str, float] = {}
        for _ in range(args.count):
            request_id = f"smoke-{uuid.uuid4().hex[:12]}"
            payload = {
                "class": args.class_path,
                "kwargs": args.kwargs,
                "request_id": request_id,
            }
            try:
                push.send(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            except timeout_exc as exc:
                print(
                    f"❌ 发送失败（{pull_url} 无消费者）: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                return 2
            pending[request_id] = time.perf_counter()

        print(
            f"→ 已提交 {args.count} 个任务到 {pull_url} "
            f"(class={args.class_path}, 期望={args.expect_status})"
        )

        results: dict[str, dict[str, Any]] = {}
        bad_payloads = 0
        deadline = time.monotonic() + args.timeout
        while len(results) < len(pending) and time.monotonic() < deadline:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            sub.recv_timeout = min(1000, remaining_ms)
            try:
                raw = sub.recv()
            except timeout_exc:
                continue
            try:
                record = json.loads(raw.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                bad_payloads += 1
                print(
                    f"⚠️  收到非法结果帧，已跳过: {type(exc).__name__}: {exc}",
                    file=sys.stderr,
                )
                continue
            request_id = record.get("request_id", "")
            if request_id in pending and request_id not in results:
                latency_ms = (time.perf_counter() - pending[request_id]) * 1000
                results[request_id] = {**record, "_latency_ms": latency_ms}

        failures = bad_payloads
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
                f"latency={record['_latency_ms']:.1f}ms result={result_text}"
            )

        ok = failures == 0
        print(
            f"\n{'✅ PASS' if ok else '❌ FAIL'}  "
            f"{len(results)}/{len(pending)} 收到结果, {failures} 个不符合预期"
        )
        return 0 if ok else 1
    finally:
        push.close()
        sub.close()


if __name__ == "__main__":
    raise SystemExit(main())
