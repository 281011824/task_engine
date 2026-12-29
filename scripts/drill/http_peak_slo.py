#!/usr/bin/env python3
"""HTTP 控制面峰值/慢连接/限速/恢复追峰 SLO 演练（BATCH-32 / PERF-P1-01）。

在进程内启动真实 ``APIServer``（回环端口、真实 socket、真实线程），并用独立
子进程客户端施加并发负载，避免客户端线程与服务器共享 GIL 干扰延迟观测：

1. ``concurrency_20`` / ``concurrency_100``：认证 GET 并发 20/100，记录
   p50/p95/p99、吞吐、状态分布、503 拒绝率、服务端并发处理线程峰值；
2. ``slow_connections``：用超过并发预算的慢连接占满槽位，验证过载返回
   503 + Retry-After、读超时后连接被关闭且预算恢复；
3. ``auth_failure_429``：连续错误 token 触发 429 + Retry-After，锁定期结束
   后正确 token 恢复 200；
4. ``peak_recovery``：过载/慢连接结束后追峰请求 100% 成功。

SLO 阈值是可配置的**草案**，必须经业务/技术签字并回写台账后才可作为承诺；
未达标时脚本非零退出，禁止通过临时调松阈值消除失败。

用法：
    python scripts/drill/http_peak_slo.py \
        --output task_io_logs/drill/http_peak_slo.json
"""

from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import platform
import socket
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

import contextlib

from task_engine.network.http.api_server import APIServer  # noqa: E402

DEFAULT_TOKEN = "drill-http-peak-token"
DRILL_PATH = "/api/v1/services"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 3)
    rank = (len(ordered) - 1) * (pct / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        value = ordered[lower]
    else:
        weight = rank - lower
        value = ordered[lower] * (1.0 - weight) + ordered[upper] * weight
    return round(float(value), 3)


def _request_once(
    host: str,
    port: int,
    path: str,
    token: str,
    *,
    timeout: float = 5.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    status = 0
    retry_after = ""
    error = ""
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"X-API-Token": token} if token else {}
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        status = int(response.status)
        retry_after = response.getheader("Retry-After") or ""
        response.read()
    except (OSError, http.client.HTTPException) as exc:
        error = type(exc).__name__
    finally:
        conn.close()
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    return {
        "status": status,
        "retry_after": retry_after,
        "error": error,
        "elapsed_ms": round(elapsed_ms, 3),
    }


def _summarize(
    results: list[dict[str, Any]],
    elapsed_s: float,
    concurrency: int,
) -> dict[str, Any]:
    statuses = Counter(str(item["status"]) for item in results)
    errors = Counter(str(item["error"]) for item in results if str(item["error"]))
    ok_latencies = [
        float(item["elapsed_ms"]) for item in results if item["status"] == 200
    ]
    all_latencies = [float(item["elapsed_ms"]) for item in results]
    total = len(results)
    success = statuses.get("200", 0)
    rejected = statuses.get("503", 0)
    throttled = statuses.get("429", 0)
    missing_retry_after = sum(
        1
        for item in results
        if item["status"] in (429, 503) and not item["retry_after"]
    )
    return {
        "concurrency": concurrency,
        "requests": total,
        "elapsed_s": round(elapsed_s, 4),
        "throughput_rps": round(total / elapsed_s, 2) if elapsed_s > 0 else 0.0,
        "success": success,
        "success_rate": round(success / total, 4) if total else 0.0,
        "rejected_503": rejected,
        "rejection_rate": round(rejected / total, 4) if total else 0.0,
        "throttled_429": throttled,
        "unexpected_responses": total - success - rejected - throttled,
        "errors": dict(sorted(errors.items())),
        "error_count": sum(errors.values()),
        "missing_retry_after": missing_retry_after,
        "statuses": dict(sorted(statuses.items())),
        "p50_ms": _percentile(ok_latencies or all_latencies, 50.0),
        "p95_ms": _percentile(ok_latencies or all_latencies, 95.0),
        "p99_ms": _percentile(ok_latencies or all_latencies, 99.0),
        "max_ms": round(max(all_latencies), 3) if all_latencies else 0.0,
        "p50_all_ms": _percentile(all_latencies, 50.0),
        "p99_all_ms": _percentile(all_latencies, 99.0),
    }


def _client_load(
    host: str,
    port: int,
    token: str,
    concurrency: int,
    requests: int,
    timeout: float,
) -> dict[str, Any]:
    if concurrency < 1 or requests < 1:
        raise ValueError("concurrency and requests must be >= 1")
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [
            pool.submit(_request_once, host, port, DRILL_PATH, token, timeout=timeout)
            for _ in range(requests)
        ]
        results = [future.result() for future in futures]
    elapsed_s = time.perf_counter() - started
    return _summarize(results, elapsed_s, concurrency)


def _run_load_in_subprocess(
    host: str,
    port: int,
    token: str,
    concurrency: int,
    requests: int,
    timeout: float,
) -> dict[str, Any]:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--client-mode",
        "--host",
        host,
        "--port",
        str(port),
        "--concurrency",
        str(concurrency),
        "--requests",
        str(requests),
        "--timeout",
        str(timeout),
    ]
    env = dict(os.environ)
    env["DRILL_HTTP_TOKEN"] = token
    proc = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=max(30.0, timeout * 4.0 + 30.0),
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"load client failed (exit={proc.returncode}): {proc.stderr[-2000:]}"
        )
    try:
        payload = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"load client output invalid: {proc.stdout[-500:]}") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("load client returned non-object payload")
    return payload


def _wait_server_ready(host: str, port: int, token: str, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _request_once(host, port, DRILL_PATH, token, timeout=1.0)
        if result["status"] == 200:
            return True
        time.sleep(0.02)
    return False


def _wait_active_zero(server: APIServer, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server.budget_stats()["active_requests"] == 0:
            return True
        time.sleep(0.02)
    return server.budget_stats()["active_requests"] == 0


def _stats_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, int]:
    return {
        "accepted_delta": after["accepted_requests"] - before["accepted_requests"],
        "rejected_delta": after["rejected_requests"] - before["rejected_requests"],
        "max_active_requests": after["max_active_requests"],
        "active_after": after["active_requests"],
    }


def _slow_connection_scenario(
    server: APIServer,
    host: str,
    port: int,
    token: str,
    *,
    read_timeout: float,
    extra_connections: int,
) -> dict[str, Any]:
    budget = server.budget_stats()["max_concurrent_requests"]
    before = server.budget_stats()
    slow_count = budget + extra_connections
    sockets: list[socket.socket] = []
    try:
        for _ in range(slow_count):
            sock = socket.create_connection((host, port), timeout=read_timeout + 5.0)
            sock.settimeout(read_timeout + 5.0)
            sock.sendall(
                f"GET {DRILL_PATH} HTTP/1.1\r\nHost: {host}\r\n".encode("ascii")
            )
            sockets.append(sock)
        wait_budget = max(0.05, read_timeout * 0.5)
        saturation_deadline = time.monotonic() + wait_budget
        while time.monotonic() < saturation_deadline:
            if server.budget_stats()["active_requests"] >= budget:
                break
            time.sleep(0.01)
        active_at_probe = server.budget_stats()["active_requests"]
        probe = _request_once(host, port, DRILL_PATH, token, timeout=3.0)

        started = time.monotonic()
        closed = 0
        for sock in sockets:
            try:
                sock.settimeout(read_timeout + 2.0)
                deadline = time.monotonic() + read_timeout + 3.0
                while time.monotonic() < deadline:
                    try:
                        chunk = sock.recv(4096)
                    except TimeoutError:
                        break
                    if not chunk:
                        closed += 1
                        break
            except OSError:
                pass
            finally:
                sock.close()
        wait_for_close_s = round(time.monotonic() - started, 3)
    finally:
        for sock in sockets:
            with contextlib.suppress(OSError):
                sock.close()

    settled = _wait_active_zero(server, timeout=read_timeout + 3.0)
    after = server.budget_stats()
    recovery = _request_once(host, port, DRILL_PATH, token, timeout=3.0)
    return {
        "configured_budget": budget,
        "slow_connections_opened": slow_count,
        "active_requests_at_probe": active_at_probe,
        "saturation_probe": {
            "status": probe["status"],
            "retry_after": probe["retry_after"],
            "error": probe["error"],
        },
        "sockets_closed_by_server": closed,
        "wait_for_close_s": wait_for_close_s,
        "settled_to_zero": settled,
        "active_after": after["active_requests"],
        "max_active_requests": after["max_active_requests"],
        "rejected_delta": after["rejected_requests"] - before["rejected_requests"],
        "accepted_delta": after["accepted_requests"] - before["accepted_requests"],
        "recovery_probe": {
            "status": recovery["status"],
            "error": recovery["error"],
        },
    }


def _auth_429_scenario(
    host: str,
    token: str,
    *,
    max_concurrent: int,
    read_timeout: float,
    failure_limit: int,
    lockout_seconds: float,
) -> dict[str, Any]:
    port = _free_port()
    server = APIServer(
        services=[],
        host=host,
        port=port,
        auth_token=token,
        max_concurrent_requests=max_concurrent,
        read_timeout_seconds=read_timeout,
        auth_failure_limit=failure_limit,
        auth_failure_window_seconds=60.0,
        auth_lockout_seconds=lockout_seconds,
    )
    server.start()
    try:
        if not _wait_server_ready(host, port, token):
            raise RuntimeError("auth scenario server not ready")
        attempts = failure_limit + 2
        responses = [
            _request_once(host, port, DRILL_PATH, "wrong-token", timeout=3.0)
            for _ in range(attempts)
        ]
        during = _request_once(host, port, DRILL_PATH, token, timeout=3.0)
        time.sleep(lockout_seconds + 0.2)
        recovered = _request_once(host, port, DRILL_PATH, token, timeout=3.0)
        stats = server.budget_stats()
        return {
            "attempts": attempts,
            "failure_limit": failure_limit,
            "lockout_seconds": lockout_seconds,
            "statuses": [int(item["status"]) for item in responses],
            "retry_after_missing": sum(
                1
                for item in responses
                if item["status"] == 429 and not item["retry_after"]
            ),
            "valid_token_during_lockout_status": during["status"],
            "valid_token_after_lockout_status": recovered["status"],
            "auth_throttled_requests": stats["auth_throttled_requests"],
        }
    finally:
        server.stop()


def _parse_levels(raw: str) -> list[int]:
    levels: list[int] = []
    for part in raw.split(","):
        text = part.strip()
        if not text:
            continue
        value = int(text)
        if value < 1:
            raise ValueError("concurrency levels must be >= 1")
        levels.append(value)
    if not levels:
        raise ValueError("at least one concurrency level is required")
    return levels


def evaluate_slo(
    scenarios: dict[str, Any],
    thresholds: dict[str, Any],
) -> list[dict[str, Any]]:
    """按阈值评估演练结果，返回逐项检查（纯函数，便于单测）。"""
    checks: list[dict[str, Any]] = []
    max_concurrent = int(thresholds["max_concurrent_requests"])
    p99_limit = float(thresholds["concurrency_p99_ms"])
    peak_success = float(thresholds["peak_min_success_rate"])

    for name, scenario in scenarios.items():
        if not name.startswith("concurrency_"):
            continue
        concurrency = int(scenario["concurrency"])
        required_success = 1.0 if concurrency <= max_concurrent else peak_success
        checks.append(
            {
                "name": f"{name}_response_contract",
                "passed": (
                    scenario["unexpected_responses"] == 0
                    and scenario["error_count"] == 0
                    and scenario["throttled_429"] == 0
                    and scenario["missing_retry_after"] == 0
                ),
                "actual": {
                    "unexpected_responses": scenario["unexpected_responses"],
                    "error_count": scenario["error_count"],
                    "throttled_429": scenario["throttled_429"],
                    "missing_retry_after": scenario["missing_retry_after"],
                    "statuses": scenario["statuses"],
                },
                "threshold": "only 200/503, 503 must carry Retry-After, 0 errors/429",
            }
        )
        checks.append(
            {
                "name": f"{name}_success_rate",
                "passed": float(scenario["success_rate"]) >= required_success,
                "actual": scenario["success_rate"],
                "threshold": f">= {required_success}",
            }
        )
        checks.append(
            {
                "name": f"{name}_p99_ms",
                "passed": float(scenario["p99_ms"]) <= p99_limit,
                "actual": scenario["p99_ms"],
                "threshold": f"<= {p99_limit} ms",
            }
        )
        server_stats = scenario.get("server_stats", {})
        thread_peak = int(server_stats.get("max_active_requests", 0))
        checks.append(
            {
                "name": f"{name}_thread_peak",
                "passed": thread_peak <= max_concurrent,
                "actual": thread_peak,
                "threshold": f"<= {max_concurrent}",
            }
        )

    slow = scenarios.get("slow_connections")
    if isinstance(slow, dict):
        slow_margin = float(thresholds["slow_close_margin_s"])
        read_timeout = float(thresholds["read_timeout_seconds"])
        checks.extend(
            [
                {
                    "name": "slow_saturation_503",
                    "passed": (
                        slow["saturation_probe"]["status"] == 503
                        and bool(slow["saturation_probe"]["retry_after"])
                        and not slow["saturation_probe"]["error"]
                    ),
                    "actual": slow["saturation_probe"],
                    "threshold": "503 + Retry-After when budget exhausted",
                },
                {
                    "name": "slow_sockets_closed_by_timeout",
                    "passed": (
                        slow["sockets_closed_by_server"]
                        == slow["slow_connections_opened"]
                    ),
                    "actual": slow["sockets_closed_by_server"],
                    "threshold": slow["slow_connections_opened"],
                },
                {
                    "name": "slow_close_wait_s",
                    "passed": float(slow["wait_for_close_s"])
                    <= read_timeout + slow_margin,
                    "actual": slow["wait_for_close_s"],
                    "threshold": f"<= {round(read_timeout + slow_margin, 3)} s",
                },
                {
                    "name": "slow_budget_released",
                    "passed": (
                        bool(slow["settled_to_zero"])
                        and int(slow["active_after"]) == 0
                        and slow["recovery_probe"]["status"] == 200
                        and int(slow["max_active_requests"]) <= max_concurrent
                    ),
                    "actual": {
                        "settled_to_zero": slow["settled_to_zero"],
                        "active_after": slow["active_after"],
                        "recovery_status": slow["recovery_probe"]["status"],
                        "max_active_requests": slow["max_active_requests"],
                    },
                    "threshold": "active=0, recovery 200, peak <= budget",
                },
            ]
        )

    auth = scenarios.get("auth_failure_429")
    if isinstance(auth, dict):
        limit = int(auth["failure_limit"])
        statuses = [int(code) for code in auth["statuses"]]
        checks.append(
            {
                "name": "auth_429_contract",
                "passed": (
                    statuses[:limit] == [401] * limit
                    and statuses[limit:] == [429] * (len(statuses) - limit)
                    and int(auth["retry_after_missing"]) == 0
                    and int(auth["valid_token_during_lockout_status"]) == 429
                    and int(auth["valid_token_after_lockout_status"]) == 200
                    and int(auth["auth_throttled_requests"]) >= len(statuses) - limit
                ),
                "actual": {
                    "statuses": statuses,
                    "retry_after_missing": auth["retry_after_missing"],
                    "valid_during_lockout": auth["valid_token_during_lockout_status"],
                    "valid_after_lockout": auth["valid_token_after_lockout_status"],
                    "auth_throttled_requests": auth["auth_throttled_requests"],
                },
                "threshold": "401 x limit -> 429 + Retry-After; lockout then 200",
            }
        )

    recovery = scenarios.get("peak_recovery")
    if isinstance(recovery, dict):
        checks.append(
            {
                "name": "peak_recovery_full_success",
                "passed": (
                    float(recovery["success_rate"]) == 1.0
                    and int(recovery["rejected_503"]) == 0
                    and int(recovery["error_count"]) == 0
                ),
                "actual": {
                    "success_rate": recovery["success_rate"],
                    "rejected_503": recovery["rejected_503"],
                    "error_count": recovery["error_count"],
                    "p99_ms": recovery["p99_ms"],
                },
                "threshold": "success_rate == 1.0, 0 rejection/error",
            }
        )
    return checks


def run_drill(args: argparse.Namespace) -> dict[str, Any]:
    levels = _parse_levels(args.concurrency_levels)
    host = args.host
    port = _free_port()
    token = DEFAULT_TOKEN
    server = APIServer(
        services=[],
        host=host,
        port=port,
        auth_token=token,
        max_concurrent_requests=args.max_concurrent,
        read_timeout_seconds=args.read_timeout,
    )
    server.start()
    scenarios: dict[str, Any] = {}
    try:
        if not _wait_server_ready(host, port, token):
            raise RuntimeError("peak SLO drill server not ready")
        for level in levels:
            requests = args.requests if args.requests > 0 else max(200, level * 4)
            before = server.budget_stats()
            load = _run_load_in_subprocess(
                host,
                port,
                token,
                level,
                requests,
                args.request_timeout,
            )
            if not _wait_active_zero(server, timeout=3.0):
                raise RuntimeError(
                    f"active requests did not return to zero after {level} concurrency"
                )
            after = server.budget_stats()
            load["server_stats"] = _stats_delta(before, after)
            scenarios[f"concurrency_{level}"] = load

        scenarios["slow_connections"] = _slow_connection_scenario(
            server,
            host,
            port,
            token,
            read_timeout=args.read_timeout,
            extra_connections=args.slow_extra,
        )

        _wait_active_zero(server, timeout=args.read_timeout + 3.0)
        recovery_concurrency = min(20, max(1, levels[-1]))
        recovery_requests = max(20, recovery_concurrency * 2)
        recovery = _run_load_in_subprocess(
            host,
            port,
            token,
            recovery_concurrency,
            recovery_requests,
            args.request_timeout,
        )
        recovery["server_stats"] = {
            "active_after": server.budget_stats()["active_requests"],
        }
        scenarios["peak_recovery"] = recovery
        final_budget = server.budget_stats()
    finally:
        server.stop()

    scenarios["auth_failure_429"] = _auth_429_scenario(
        host,
        token,
        max_concurrent=args.max_concurrent,
        read_timeout=args.read_timeout,
        failure_limit=args.auth_failure_limit,
        lockout_seconds=args.auth_lockout,
    )
    thresholds: dict[str, Any] = {
        "status": "draft-pending-business-tech-signoff",
        "max_concurrent_requests": args.max_concurrent,
        "read_timeout_seconds": args.read_timeout,
        "concurrency_p99_ms": args.slo_p99_ms,
        "peak_min_success_rate": args.slo_min_success_rate,
        "slow_close_margin_s": args.slo_slow_margin,
        "unexpected_responses": 0,
        "missing_retry_after": 0,
        "recovery_success_rate": 1.0,
    }
    checks = evaluate_slo(scenarios, thresholds)
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "evidence_level": "real-http-sockets-client-subprocess",
        "runtime": {
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        "parameters": {
            "host": host,
            "max_concurrent_requests": args.max_concurrent,
            "read_timeout_seconds": args.read_timeout,
            "concurrency_levels": levels,
            "requests_per_level": args.requests
            if args.requests > 0
            else "auto=max(200, concurrency*4)",
            "slow_connections_extra": args.slow_extra,
            "auth_failure_limit": args.auth_failure_limit,
            "auth_lockout_seconds": args.auth_lockout,
            "auth_token": "<redacted>",
        },
        "thresholds": thresholds,
        "server_budget_final": final_budget,
        "scenarios": scenarios,
        "checks": checks,
        "all_passed": all(bool(item["passed"]) for item in checks),
        "boundaries": [
            "loopback real HTTP sockets; load client runs in a separate subprocess to avoid GIL sharing with the server",
            "single-process APIServer without business extensions or Redis workload; measured latency is control-plane baseline",
            "SLO thresholds are drafts and require business/technical signoff before being treated as commitments",
            "slow connection close is proven at per-read handler timeout; sub-timeout trickle requests are only bounded by the concurrency budget",
        ],
    }


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HTTP 控制面峰值/恢复 SLO 演练")
    parser.add_argument("--output", default="task_io_logs/drill/http_peak_slo.json")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--max-concurrent", type=int, default=64)
    parser.add_argument("--read-timeout", type=float, default=5.0)
    parser.add_argument("--concurrency-levels", default="20,100")
    parser.add_argument(
        "--requests", type=int, default=0, help="每档并发请求数；0=auto"
    )
    parser.add_argument("--request-timeout", type=float, default=10.0)
    parser.add_argument("--slow-extra", type=int, default=8)
    parser.add_argument("--auth-failure-limit", type=int, default=5)
    parser.add_argument("--auth-lockout", type=float, default=1.0)
    parser.add_argument("--slo-p99-ms", type=float, default=1000.0)
    parser.add_argument("--slo-min-success-rate", type=float, default=0.85)
    parser.add_argument("--slo-slow-margin", type=float, default=1.5)
    parser.add_argument("--client-mode", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=10.0)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.client_mode:
        if args.port < 1:
            print("--port is required in client mode", file=sys.stderr)
            return 2
        token = os.environ.get("DRILL_HTTP_TOKEN", "")
        payload = _client_load(
            args.host,
            args.port,
            token,
            args.concurrency,
            args.requests,
            args.timeout,
        )
        print(json.dumps(payload, sort_keys=True))
        return 0

    output = run_drill(args)
    text = json.dumps(output, indent=2, ensure_ascii=False)
    if DEFAULT_TOKEN in text:
        print("drill evidence contains auth token; refusing to write", file=sys.stderr)
        return 2
    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(text, encoding="utf-8")

    failed = [item for item in output["checks"] if not item["passed"]]
    for item in failed:
        print(
            f"FAIL {item['name']}: actual={item['actual']} threshold={item['threshold']}"
        )
    print(
        f"HTTP peak SLO drill: {len(output['checks']) - len(failed)}/{len(output['checks'])} checks passed; "
        f"all_passed={output['all_passed']}; evidence={output_path}"
    )
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
