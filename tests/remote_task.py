"""远程任务客户端 — 从内网另一台电脑验证 10.66.0.2 的 HTTP + NNG 链路。

当前 task_engine 的远程链路（不再是旧版 stock_services/runner_new.py）：

  HTTP  http://10.66.0.2/            nginx 网关 -> 127.0.0.1:8766/8765
  NNG   Push0 -> 10.66.0.2:16400     引擎 --nng-bind
        Sub0  <- 10.66.0.2:16401     引擎 --nng-result-pub（结果广播）

服务端启动（在 10.66.0.2 上）::

    python cli.py run --daemon \\
      --nng-bind tcp://*:16400 --nng-result-pub tcp://*:16401

客户端（在 10.66.0.4 上）::

    python3 remote_task.py
    python3 remote_task.py --host 10.66.0.2 --skip-nng   # 只测 HTTP

环境变量: REMOTE_HOST / REMOTE_HTTP_URL / REMOTE_NNG_PULL / REMOTE_NNG_PUB /
          REMOTE_AUTH_TOKEN

退出码: 0=全部通过；1=有失败项；2=参数/依赖错误。
"""

from __future__ import annotations

import argparse
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

DEFAULT_CLASS = "task_engine.tasks.hello_world.HelloWorldTask"


def _http(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    token: str = "",
    timeout: float = 5.0,
) -> tuple[int, bytes]:
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{url} 不可达: {exc.reason}") from exc


def _json(body: bytes) -> Any:
    try:
        return json.loads(body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"响应不是合法 JSON: {body[:200]!r}") from exc


def case_http_observability(base: str, token: str, timeout: float) -> None:
    code, body = _http("GET", f"{base}/health", token=token, timeout=timeout)
    if code != 200:
        raise RuntimeError(f"GET /health -> {code}: {body[:200]!r}")
    health = _json(body)
    if health.get("status") != "ok":
        raise RuntimeError(f"/health 非 ok: {health}")
    print(f"  PASS  GET /health -> status={health['status']}")

    code, body = _http("GET", f"{base}/ready", token=token, timeout=timeout)
    if code != 200:
        raise RuntimeError(f"GET /ready -> {code}: {body[:200]!r}")
    ready = _json(body)
    print(f"  PASS  GET /ready -> ready={ready.get('ready')}")

    code, body = _http("GET", f"{base}/metrics", token=token, timeout=timeout)
    if code != 200 or b"# HELP" not in body:
        raise RuntimeError(f"GET /metrics -> {code}, 非 Prometheus 文本")
    print(f"  PASS  GET /metrics -> {len(body)} bytes")


def case_http_services(base: str, token: str, timeout: float) -> int:
    code, body = _http("GET", f"{base}/api/v1/services", token=token, timeout=timeout)
    if code != 200:
        raise RuntimeError(f"GET /api/v1/services -> {code}: {body[:200]!r}")
    services = _json(body).get("services", [])
    print(f"  PASS  GET /api/v1/services -> {len(services)} 个服务")
    return len(services)


def case_http_run(base: str, token: str, timeout: float) -> None:
    code, body = _http(
        "POST",
        f"{base}/api/v1/run",
        {"class": DEFAULT_CLASS},
        token=token,
        timeout=timeout,
    )
    if code not in (200, 202):
        raise RuntimeError(f"POST /api/v1/run -> {code}: {body[:200]!r}")
    created = _json(body)
    task_id = created.get("task_id")
    if not task_id:
        raise RuntimeError(f"响应缺少 task_id: {created}")

    deadline = time.monotonic() + timeout
    status = "pending"
    result: Any = None
    while time.monotonic() < deadline:
        code, body = _http(
            "GET", f"{base}/api/v1/run/{task_id}", token=token, timeout=timeout
        )
        if code != 200:
            raise RuntimeError(f"GET /api/v1/run/{task_id} -> {code}: {body[:200]!r}")
        data = _json(body)
        status = data.get("status", "?")
        result = data.get("result")
        if status in ("done", "error"):
            break
        time.sleep(0.05)
    if status != "done":
        raise RuntimeError(f"任务终态 {status}: {result}")
    print(f"  PASS  POST /api/v1/run -> {task_id} status=done result={result}")


def case_nng(
    host: str, pull_port: int, pub_port: int, timeout: float, warmup: float
) -> None:
    try:
        import pynng
    except ImportError as exc:
        raise RuntimeError("缺少依赖：pip install pynng（或加 --skip-nng）") from exc

    push = pynng.Push0()
    sub = pynng.Sub0()
    timeout_exc = getattr(pynng, "Timeout", TimeoutError)
    try:
        sub.subscribe("")
        # block=False：对端没起时异步重连，避免 pynng 同步 dial 打印异常栈
        sub.dial(f"tcp://{host}:{pub_port}", block=False)
        push.dial(f"tcp://{host}:{pull_port}", block=False)
        push.send_timeout = 3000

        time.sleep(max(0.0, warmup))  # PUB/SUB slow-joiner 保护
        request_id = f"remote-{uuid.uuid4().hex[:10]}"
        payload = {
            "class": DEFAULT_CLASS,
            "kwargs": {"say_hello": "from-remote"},
            "request_id": request_id,
        }
        try:
            push.send(json.dumps(payload).encode())
        except timeout_exc as exc:
            raise RuntimeError(
                f"{host}:{pull_port} 没有 NNG 消费者；"
                "服务端需加 --nng-bind tcp://*:16400"
            ) from exc

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            # 最多阻塞 500ms：保证 Ctrl+C 能被及时处理，不会卡在 nng C 调用里
            sub.recv_timeout = min(500, remaining_ms)
            try:
                record = json.loads(sub.recv().decode())
            except timeout_exc:
                break
            if record.get("request_id") != request_id:
                continue
            if record.get("status") != "done":
                raise RuntimeError(f"NNG 任务失败: {record}")
            print(
                f"  PASS  NNG {host}:{pull_port} -> {request_id} "
                f"status=done result={record.get('result')}"
            )
            return
        raise RuntimeError("NNG 结果超时；服务端需加 --nng-result-pub tcp://*:16401")
    finally:
        push.close()
        sub.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="task_engine 远程链路冒烟客户端")
    parser.add_argument("--host", default=os.getenv("REMOTE_HOST", "10.66.0.2"))
    parser.add_argument(
        "--http-url",
        default=os.getenv("REMOTE_HTTP_URL", ""),
        help="默认 http://<host>（走 nginx 80）；可改成 http://host:8766",
    )
    parser.add_argument(
        "--nng-pull-port", type=int, default=int(os.getenv("REMOTE_NNG_PULL", "16400"))
    )
    parser.add_argument(
        "--nng-pub-port", type=int, default=int(os.getenv("REMOTE_NNG_PUB", "16401"))
    )
    parser.add_argument("--auth-token", default=os.getenv("REMOTE_AUTH_TOKEN", ""))
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument(
        "--warmup",
        type=float,
        default=1.0,
        help="NNG PUB/SUB 订阅预热秒数（按网络质量调整）",
    )
    parser.add_argument("--skip-nng", action="store_true", help="只测 HTTP 链路")
    args = parser.parse_args(argv)

    base = (args.http_url or f"http://{args.host}").rstrip("/")
    print("=" * 64)
    print("  task_engine 远程链路冒烟")
    print(f"  HTTP: {base}")
    print(
        f"  NNG : {args.host}:{args.nng_pull_port} -> "
        f"{args.host}:{args.nng_pub_port}" + ("（已跳过）" if args.skip_nng else "")
    )
    print(f"  auth_token: {'已配置' if args.auth_token else '未配置'}")
    print("=" * 64)

    failures = 0
    try:
        case_http_observability(base, args.auth_token, args.timeout)
        case_http_services(base, args.auth_token, args.timeout)
        case_http_run(base, args.auth_token, args.timeout)
    except RuntimeError as exc:
        print(f"  FAIL  HTTP 链路: {exc}")
        print(
            "        检查：10.66.0.2 的 nginx 容器是否 healthy；"
            "curl http://10.66.0.2/health"
        )
        failures += 1

    if not args.skip_nng:
        try:
            case_nng(
                args.host,
                args.nng_pull_port,
                args.nng_pub_port,
                args.timeout,
                args.warmup,
            )
        except RuntimeError as exc:
            print(f"  FAIL  NNG 链路: {exc}")
            failures += 1

    print("\n" + "=" * 64)
    if failures == 0:
        print("  RESULT: PASS（远程 HTTP + NNG 链路正常）")
        return 0
    print(f"  RESULT: FAIL（{failures} 项）")
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        print("\n  已中断（Ctrl+C），socket 已关闭")
        raise SystemExit(130) from None
