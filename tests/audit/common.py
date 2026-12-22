"""审计测量公共工具：分位数、统计汇总、HTTP 轮询、临时目录。

约束：
  - 只依赖标准库，便于在任意解释器下被单测导入；
  - 所有函数确定性（不遍历 set 输出、不使用随机数）；
  - 延迟统一以毫秒传入 `stat_summary`，吞吐以「样本数 / 墙钟秒」计算。
"""

from __future__ import annotations

import json
import os
import socket
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path
from typing import Any

# 含 task_engine/ 的目录（复制到别处仍成立），供子进程 import 使用。
PKG_ROOT = Path(__file__).resolve().parents[3]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

JSONValue = dict[str, Any]


def percentile(values: Sequence[float], p: float) -> float:
    """线性插值之外的最近秩分位数（与审计脚本同口径，便于历史对比）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, round((p / 100.0) * (len(ordered) - 1))))
    return ordered[idx]


def stat_summary(
    name: str,
    lat_ms: Sequence[float],
    elapsed_s: float | None = None,
    *,
    digits: int = 4,
) -> JSONValue:
    """把一组毫秒延迟汇总为可直接写入 slo 对比表的字典。"""
    count = len(lat_ms)
    out: JSONValue = {
        "name": name,
        "n": count,
        "p50_ms": round(percentile(lat_ms, 50), digits),
        "p95_ms": round(percentile(lat_ms, 95), digits),
        "p99_ms": round(percentile(lat_ms, 99), digits),
        "p999_ms": round(percentile(lat_ms, 99.9), digits),
        "max_ms": round(max(lat_ms), digits) if count else 0.0,
        "mean_ms": round(statistics.fmean(lat_ms), digits) if count else 0.0,
    }
    if elapsed_s is not None and elapsed_s > 0:
        out["ops_per_s"] = round(count / elapsed_s, 1)
    return out


def env_info() -> JSONValue:
    """记录测量环境，避免不同机型数字被直接对比。"""
    return {
        "python": sys.version.split()[0],
        "cpu": os.cpu_count(),
        "platform": sys.platform,
    }


def free_port() -> int:
    """让 OS 分配一个当前空闲的回环端口。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def http_request(
    method: str,
    url: str,
    body: JSONValue | None = None,
    *,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    """发一个 JSON 请求，返回 (status, parsed_body)。

    HTTP 4xx/5xx 视为有效响应（保留状态码供饱和测试统计）；
    连接层失败抛 RuntimeError，绝不返回伪造数据。
    """
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            parsed = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            parsed = raw
        return exc.code, parsed
    except urllib.error.URLError as exc:
        raise RuntimeError(f"{method} {url} 连接失败: {exc.reason}") from exc


def poll_run(
    base: str,
    class_path: str,
    kwargs: JSONValue | None = None,
    *,
    poll_s: float = 0.0005,
    timeout_s: float = 60.0,
) -> tuple[float, float, str]:
    """提交一次性任务并轮询到终态，返回 (提交耗时ms, 端到端耗时ms, 状态)。"""
    started = time.perf_counter()
    status, body = http_request(
        "POST",
        f"{base}/api/v1/run",
        {"class": class_path, "kwargs": kwargs or {}},
    )
    submit_ms = (time.perf_counter() - started) * 1000.0
    if status not in (200, 202) or not isinstance(body, dict):
        return submit_ms, submit_ms, f"http{status}"
    task_id = body.get("task_id")
    if not task_id:
        raise RuntimeError(f"POST /api/v1/run 缺少 task_id: {body!r}")
    deadline = time.perf_counter() + timeout_s
    while True:
        _, data = http_request("GET", f"{base}/api/v1/run/{task_id}")
        state = data.get("status") if isinstance(data, dict) else None
        if state in ("done", "error"):
            return submit_ms, (time.perf_counter() - started) * 1000.0, str(state)
        if time.perf_counter() > deadline:
            raise TimeoutError(f"任务 {task_id} 超过 {timeout_s}s 未到终态")
        time.sleep(poll_s)


def temp_dir(prefix: str) -> str:
    """创建一次性临时目录（调用方无需清理，位于系统临时区）。"""
    return tempfile.mkdtemp(prefix=prefix)


def write_json(path: str | Path, data: Any) -> None:
    """按固定键序写 JSON，保证重复运行产出可比对。"""
    Path(path).write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def read_json(path: str | Path) -> Any:
    """读取 JSON；文件缺失或损坏直接抛出，不做空值兜底。"""
    return json.loads(Path(path).read_text(encoding="utf-8"))


def rss_mb() -> float:
    """读取 /proc/self/status 的 VmRSS；非 Linux 平台返回 0.0 并标注。"""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except OSError:
        return -1.0
    return -1.0
