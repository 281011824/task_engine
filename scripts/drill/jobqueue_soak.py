#!/usr/bin/env python3
"""P-03/P-04 JobQueue 容量基线、4h soak 与 Redis 追峰演练。

三个子命令共用 ``config/capacity_baseline.json``（严格 schema 校验，缺键/错类型/
非法阈值立即非零退出，禁止静默回退默认值）：

1. ``baseline``：真实 ``JobQueueStore``（SQLite WAL + synchronous=FULL）在临时
   目录跑 enqueue（单条/批量）、claim（并发）、complete（终态）、recover（租约
   过期与重启后恢复重投），按基线阈值判定 pass/fail；
2. ``soak``：真实 JobQueue + 真实 Redis Stream 消费的混合负载持续 soak，采样
   RSS/fd/DB/WAL/延迟/错误数，按首尾与斜率判定资源增长；``--duration-seconds``
   默认 14400（4h），``--smoke-seconds`` 或 ``--duration-seconds 5`` 用于短跑；
   只有真实跑满 14400s 才写 ``full_4h_soak_executed=true``，绝不伪造 4h 证据；
3. ``redis-catchup``：真实本地 Redis 的 backlog drain 追峰演练（先暂停消费写入
   N 条 backlog，再启动消费者追平），只操作唯一前缀的临时 stream/group，不使用
   FLUSHDB、不删除其他 key、不重启共享 Redis；证据明确
   ``scenario="backlog_drain"``、``redis_restart_simulated=false``。

证据默认写入 ``task_io_logs/release/``，均标注 ``local_only=true``、
``real_cluster_validation="not_performed"``。Redis 不可用一律失败退出，不 skip。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import platform
import re
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

_WORKSPACE_ROOT = Path(__file__).resolve().parent.parent.parent.parent
if str(_WORKSPACE_ROOT) not in sys.path:
    sys.path.insert(0, str(_WORKSPACE_ROOT))

from task_engine.core.job_queue import JobQueueStore  # noqa: E402

DEFAULT_CONFIG_PATH: Final = (
    Path(__file__).resolve().parent.parent.parent / "config" / "capacity_baseline.json"
)
DEFAULT_BASELINE_OUTPUT: Final = Path(
    "task_io_logs/release/jobqueue_capacity_baseline.json"
)
DEFAULT_SOAK_OUTPUT: Final = Path("task_io_logs/release/jobqueue_soak.json")
DEFAULT_CATCHUP_OUTPUT: Final = Path("task_io_logs/release/redis_catchup.json")
FULL_4H_SECONDS: Final = 14400.0
SCHEMA_NAME: Final = "task_engine.capacity_baseline"
SCHEMA_VERSION: Final = 1
JOB_CLASS: Final = "task_engine.tasks.counter_task.CounterTask"
BASELINE_SCENARIOS: Final = (
    "enqueue_single",
    "enqueue_batch",
    "claim",
    "complete",
    "recover_lease_expiry",
    "recover_restart",
)
_REDIS_URL_RE = re.compile(r"(rediss?://[^:@/\s]+):([^@/\s]+)@")


class ConfigError(ValueError):
    """容量基线配置非法：必须显式失败，禁止用默认值掩盖。"""


class DrillError(RuntimeError):
    """演练前置/执行失败：必须显式失败，不得输出伪造通过证据。"""


# ---------------------------------------------------------------- 配置严格校验
def _exact_keys(obj: Any, keys: set[str], path: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ConfigError(f"{path} must be an object, got {type(obj).__name__}")
    actual = set(obj)
    missing = sorted(keys - actual)
    extra = sorted(actual - keys)
    if missing:
        raise ConfigError(f"{path} missing keys: {', '.join(missing)}")
    if extra:
        raise ConfigError(f"{path} unexpected keys: {', '.join(extra)}")
    return obj


def _str(obj: dict[str, Any], key: str, path: str) -> str:
    value = obj[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path}.{key} must be a non-empty string")
    return value


def _bool_true(obj: dict[str, Any], key: str, path: str) -> bool:
    value = obj[key]
    if not isinstance(value, bool) or value is not True:
        raise ConfigError(f"{path}.{key} must be true")
    return value


def _int(
    obj: dict[str, Any],
    key: str,
    path: str,
    *,
    minimum: int = 1,
    maximum: int = 10_000_000,
) -> int:
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{path}.{key} must be an int, got {value!r}")
    if value < minimum or value > maximum:
        raise ConfigError(
            f"{path}.{key} must be in [{minimum}, {maximum}], got {value}"
        )
    return value


def _number(
    obj: dict[str, Any],
    key: str,
    path: str,
    *,
    minimum: float = 0.0,
    exclusive: bool = True,
    maximum: float = 1e12,
) -> float:
    value = obj[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{path}.{key} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ConfigError(f"{path}.{key} must be finite, got {value!r}")
    too_small = number <= minimum if exclusive else number < minimum
    if too_small or number > maximum:
        comparator = ">" if exclusive else ">="
        raise ConfigError(
            f"{path}.{key} must be {comparator} {minimum} and <= {maximum}, "
            f"got {value!r}"
        )
    return number


def _threshold_block(
    obj: Any,
    path: str,
    *,
    with_batch: bool = False,
    with_concurrency: bool = False,
    with_lease: bool = False,
) -> None:
    keys = {
        "ops",
        "min_throughput_ops_per_second",
        "max_p99_latency_ms",
    }
    if with_batch:
        keys.add("batch_size")
    if with_concurrency:
        keys.add("concurrency")
    if with_lease:
        keys.add("lease_seconds")
    block = _exact_keys(obj, keys, path)
    _int(block, "ops", path, minimum=1, maximum=1_000_000)
    _number(block, "min_throughput_ops_per_second", path)
    _number(block, "max_p99_latency_ms", path)
    if with_batch:
        _int(block, "batch_size", path, minimum=1, maximum=1_000_000)
    if with_concurrency:
        _int(block, "concurrency", path, minimum=1, maximum=256)
    if with_lease:
        _number(block, "lease_seconds", path, minimum=0.0, maximum=3600.0)


def _validate_soak_profile(obj: Any, path: str) -> None:
    keys = {
        "sample_interval_seconds",
        "max_errors",
        "max_rss_mb",
        "rss_max_delta_mb",
        "rss_max_slope_mb_per_minute",
        "fd_max_delta",
        "fd_max_slope_per_minute",
        "db_max_bytes",
        "db_max_delta_bytes",
        "db_max_slope_bytes_per_minute",
        "wal_max_bytes",
        "wal_max_delta_bytes",
        "wal_max_slope_bytes_per_minute",
        "p99_max_ms",
        "p99_max_increase_ms",
        "max_evidence_samples",
        "tick_load",
    }
    block = _exact_keys(obj, keys, path)
    _number(block, "sample_interval_seconds", path, minimum=0.0, maximum=60.0)
    _int(block, "max_errors", path, minimum=0, maximum=1_000_000)
    _number(block, "max_rss_mb", path, maximum=1_000_000.0)
    _number(block, "rss_max_delta_mb", path, minimum=0.0, exclusive=False)
    _number(block, "rss_max_slope_mb_per_minute", path, minimum=0.0, exclusive=False)
    _int(block, "fd_max_delta", path, minimum=0, maximum=1_000_000)
    _number(block, "fd_max_slope_per_minute", path, minimum=0.0, exclusive=False)
    _int(block, "db_max_bytes", path, minimum=1, maximum=10**12)
    _int(block, "db_max_delta_bytes", path, minimum=0, maximum=10**12)
    _int(block, "db_max_slope_bytes_per_minute", path, minimum=0, maximum=10**12)
    _int(block, "wal_max_bytes", path, minimum=1, maximum=10**12)
    _int(block, "wal_max_delta_bytes", path, minimum=0, maximum=10**12)
    _int(block, "wal_max_slope_bytes_per_minute", path, minimum=0, maximum=10**12)
    _number(block, "p99_max_ms", path, maximum=600_000.0)
    _number(block, "p99_max_increase_ms", path, minimum=0.0, exclusive=False)
    _int(block, "max_evidence_samples", path, minimum=1, maximum=10_000)
    load = _exact_keys(
        block["tick_load"],
        {"jobs", "recover", "redis_messages", "redis_batch_size"},
        f"{path}.tick_load",
    )
    for key in ("jobs", "recover", "redis_messages", "redis_batch_size"):
        _int(load, key, f"{path}.tick_load", minimum=1, maximum=100_000)


def validate_config(data: Any) -> None:
    root = _exact_keys(
        data,
        {
            "schema",
            "version",
            "description",
            "thresholds_status",
            "local_only",
            "jobqueue",
            "soak",
            "redis_catchup",
        },
        "config",
    )
    if root["schema"] != SCHEMA_NAME:
        raise ConfigError(
            f"config.schema must be {SCHEMA_NAME!r}, got {root['schema']!r}"
        )
    version = root["version"]
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ConfigError(f"config.version must be {SCHEMA_VERSION}, got {version!r}")
    _str(root, "description", "config")
    _str(root, "thresholds_status", "config")
    _bool_true(root, "local_only", "config")

    jobqueue = _exact_keys(
        root["jobqueue"],
        {"database", "max_errors", *BASELINE_SCENARIOS},
        "config.jobqueue",
    )
    database = _exact_keys(
        jobqueue["database"],
        {"journal_mode", "synchronous", "busy_timeout_ms", "payload_pad_bytes"},
        "config.jobqueue.database",
    )
    if database["journal_mode"] != "WAL":
        raise ConfigError("config.jobqueue.database.journal_mode must be 'WAL'")
    if database["synchronous"] != "FULL":
        raise ConfigError("config.jobqueue.database.synchronous must be 'FULL'")
    _int(
        database,
        "busy_timeout_ms",
        "config.jobqueue.database",
        minimum=1,
        maximum=60_000,
    )
    _int(
        database,
        "payload_pad_bytes",
        "config.jobqueue.database",
        minimum=0,
        maximum=4096,
    )
    _int(jobqueue, "max_errors", "config.jobqueue", minimum=0, maximum=1_000_000)
    _threshold_block(jobqueue["enqueue_single"], "config.jobqueue.enqueue_single")
    _threshold_block(
        jobqueue["enqueue_batch"],
        "config.jobqueue.enqueue_batch",
        with_batch=True,
    )
    _threshold_block(
        jobqueue["claim"],
        "config.jobqueue.claim",
        with_concurrency=True,
    )
    _threshold_block(jobqueue["complete"], "config.jobqueue.complete")
    _threshold_block(
        jobqueue["recover_lease_expiry"],
        "config.jobqueue.recover_lease_expiry",
        with_batch=True,
        with_lease=True,
    )
    _threshold_block(
        jobqueue["recover_restart"],
        "config.jobqueue.recover_restart",
        with_batch=True,
        with_lease=True,
    )

    soak = _exact_keys(
        root["soak"],
        {
            "full_duration_seconds",
            "full_4h_seconds",
            "smoke_duration_seconds",
            "profiles",
        },
        "config.soak",
    )
    full_duration = _number(
        soak,
        "full_duration_seconds",
        "config.soak",
        maximum=86_400.0,
    )
    full_4h = _number(soak, "full_4h_seconds", "config.soak", maximum=86_400.0)
    if full_duration != FULL_4H_SECONDS or full_4h != FULL_4H_SECONDS:
        raise ConfigError(
            "config.soak.full_duration_seconds/full_4h_seconds must both be 14400"
        )
    smoke_duration = _number(
        soak, "smoke_duration_seconds", "config.soak", maximum=FULL_4H_SECONDS
    )
    if smoke_duration >= FULL_4H_SECONDS:
        raise ConfigError("config.soak.smoke_duration_seconds must be < 14400")
    profiles = _exact_keys(soak["profiles"], {"smoke", "soak"}, "config.soak.profiles")
    _validate_soak_profile(profiles["smoke"], "config.soak.profiles.smoke")
    _validate_soak_profile(profiles["soak"], "config.soak.profiles.soak")

    catchup = _exact_keys(
        root["redis_catchup"],
        {
            "messages",
            "batch_size",
            "min_drain_throughput_msg_per_second",
            "max_drain_seconds",
            "max_p99_ms",
            "max_errors",
            "max_pending_after",
            "max_lag_after",
        },
        "config.redis_catchup",
    )
    messages = _int(
        catchup, "messages", "config.redis_catchup", minimum=1, maximum=1_000_000
    )
    batch_size = _int(
        catchup,
        "batch_size",
        "config.redis_catchup",
        minimum=1,
        maximum=1_000_000,
    )
    if batch_size > messages:
        raise ConfigError("config.redis_catchup.batch_size must be <= messages")
    _number(catchup, "min_drain_throughput_msg_per_second", "config.redis_catchup")
    _number(catchup, "max_drain_seconds", "config.redis_catchup")
    _number(catchup, "max_p99_ms", "config.redis_catchup")
    _int(catchup, "max_errors", "config.redis_catchup", minimum=0)
    _int(catchup, "max_pending_after", "config.redis_catchup", minimum=0)
    _int(catchup, "max_lag_after", "config.redis_catchup", minimum=0)


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    config_path = Path(path) if path is not None else DEFAULT_CONFIG_PATH
    if not config_path.is_file():
        raise ConfigError(f"config file not found: {config_path}")
    try:
        raw = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"cannot read config {config_path}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"invalid JSON in {config_path}: {exc}") from exc
    validate_config(data)
    assert isinstance(data, dict)
    return data


# ---------------------------------------------------------------- 通用工具
def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (len(ordered) - 1) * (pct / 100.0)
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return float(ordered[lower])
    weight = rank - lower
    return float(ordered[lower] * (1.0 - weight) + ordered[upper] * weight)


def _slope_per_minute(
    points: list[tuple[float, float]],
) -> float:
    """最小二乘斜率：x=分钟，返回每分钟变化量；样本不足或零跨度返回 0。"""
    if len(points) < 2:
        return 0.0
    xs = [item[0] for item in points]
    ys = [item[1] for item in points]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    denom = sum((x - mean_x) ** 2 for x in xs)
    if denom <= 1e-12:
        return 0.0
    numer = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys, strict=True))
    return numer / denom


def _proc_stats() -> tuple[float, float]:
    """读取本进程 VmRSS/VmHWM（MB）；/proc 缺失必须显式失败。"""
    status = Path("/proc/self/status")
    try:
        lines = status.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise DrillError(f"cannot read {status}: {exc}") from exc
    values: dict[str, float] = {}
    for line in lines:
        if line.startswith(("VmRSS:", "VmHWM:")):
            key, raw = line.split(":", 1)
            values[key] = round(float(raw.strip().split()[0]) / 1024.0, 3)
    if "VmRSS" not in values or "VmHWM" not in values:
        raise DrillError("/proc/self/status missing VmRSS/VmHWM")
    return values["VmRSS"], values["VmHWM"]


def _fd_count() -> int:
    fd_dir = Path("/proc/self/fd")
    try:
        return len(list(fd_dir.iterdir()))
    except OSError as exc:
        raise DrillError(f"cannot list {fd_dir}: {exc}") from exc


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        raise DrillError(f"cannot stat {path}: {exc}") from exc


def _db_wal_sizes(db_path: Path) -> tuple[int, int]:
    return _file_size(db_path), _file_size(Path(f"{db_path}-wal"))


def _redact_redis_url(url: str) -> str:
    try:
        from urllib.parse import urlsplit, urlunsplit
    except ImportError:  # pragma: no cover - stdlib 必然存在
        return "<redacted>"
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


def _password_from_url(url: str | None) -> str:
    if not url:
        return ""
    try:
        from urllib.parse import urlsplit

        return urlsplit(url).password or ""
    except ValueError:
        return ""


def _sanitize_error(exc: BaseException | str, redis_url: str | None) -> str:
    text = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    text = _REDIS_URL_RE.sub(r"\1:***@", text)
    password = _password_from_url(redis_url)
    if password:
        text = text.replace(password, "***")
    return text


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


def _resolve_redis_url(explicit: str | None) -> str | None:
    return explicit or _default_redis_url()


def _connect_redis(redis_url: str) -> Any:
    import redis

    client = redis.Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=10.0,
    )
    client.ping()
    return client


def _parse_stream_id(raw: str) -> tuple[int, int]:
    ms_text, _, seq_text = str(raw).partition("-")
    try:
        return int(ms_text or 0), int(seq_text or 0)
    except ValueError as exc:
        raise DrillError(f"invalid stream id: {raw!r}") from exc


def _group_lag(client: Any, stream: str, group: str) -> int:
    """消费滞后：优先读 XINFO GROUPS 的 lag，Redis 6.0 回退按 last-delivered-id 计算。"""
    groups = client.xinfo_groups(stream) or []
    entry: dict[str, Any] | None = None
    for item in groups:
        if item.get("name") == group:
            entry = item
            break
    if entry is None:
        raise DrillError(f"consumer group not found: {group}")
    if entry.get("lag") is not None:
        return int(entry["lag"])
    last_raw = entry.get("last-delivered-id") or entry.get("last_delivered_id") or "0"
    last_id = _parse_stream_id(str(last_raw))
    lag = 0
    for entry in client.xrange(stream, "-", "+"):
        if _parse_stream_id(str(entry[0])) > last_id:
            lag += 1
    return lag


def _pending_count(client: Any, stream: str, group: str) -> int:
    pending = client.xpending(stream, group)
    if not isinstance(pending, dict):
        raise DrillError(f"unexpected XPENDING response: {pending!r}")
    return int(pending.get("pending", 0))


def _cleanup_prefix(client: Any, prefix: str) -> tuple[int, int]:
    keys = list(client.scan_iter(match=f"{prefix}:*", count=200))
    removed = 0
    for key in keys:
        removed += int(client.delete(key))
    remaining = len(list(client.scan_iter(match=f"{prefix}:*", count=200)))
    return removed, remaining


def _write_evidence(path: str | Path, evidence: dict[str, Any]) -> Path:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return output


# ---------------------------------------------------------------- JobQueue 容量基线
def _effective_params(
    config: dict[str, Any], quick: bool, iterations: int | None
) -> dict[str, dict[str, Any]]:
    jq = config["jobqueue"]
    params: dict[str, dict[str, Any]] = {}
    for name in BASELINE_SCENARIOS:
        block = dict(jq[name])
        if quick:
            if name in ("recover_lease_expiry", "recover_restart"):
                block["ops"] = min(int(block["ops"]), 10)
                block["batch_size"] = min(int(block["batch_size"]), 5)
                if name == "recover_lease_expiry":
                    block["lease_seconds"] = min(float(block["lease_seconds"]), 0.01)
            else:
                block["ops"] = min(int(block["ops"]), 20)
                if "batch_size" in block:
                    block["batch_size"] = min(int(block["batch_size"]), 8)
                if "concurrency" in block:
                    block["concurrency"] = min(int(block["concurrency"]), 2)
        if iterations is not None:
            block["ops"] = int(iterations)
            if "batch_size" in block:
                block["batch_size"] = min(int(block["batch_size"]), block["ops"])
            if "concurrency" in block:
                block["concurrency"] = min(int(block["concurrency"]), block["ops"])
        if "batch_size" in block:
            block["batch_size"] = max(1, min(int(block["batch_size"]), block["ops"]))
        if "concurrency" in block:
            block["concurrency"] = max(1, min(int(block["concurrency"]), block["ops"]))
        params[name] = block
    return params


def _payload_kwargs(seq: int, pad_bytes: int) -> dict[str, Any]:
    return {"counter_name": "capacity", "seq": seq, "pad": "x" * pad_bytes}


def _new_store(db_path: Path) -> JobQueueStore:
    store = JobQueueStore(db_path)
    durability = store.durability
    if durability != "sqlite-wal-synchronous=FULL":
        store.close()
        raise DrillError(f"JobQueue durability mismatch: {durability!r}")
    return store


def _scenario_enqueue(
    root: Path,
    block: dict[str, Any],
    pad_bytes: int,
    *,
    batch_size: int = 1,
    label: str,
) -> dict[str, Any]:
    db_path = root / f"{label}.db"
    store = _new_store(db_path)
    latencies: list[float] = []
    ops = int(block["ops"])
    try:
        started = time.perf_counter()
        batches = 0
        seq = 0
        while seq < ops:
            for _ in range(min(batch_size, ops - seq)):
                op_start = time.perf_counter()
                store.enqueue(
                    class_path=JOB_CLASS,
                    kwargs=_payload_kwargs(seq, pad_bytes),
                    label=f"{label}-{seq}",
                )
                latencies.append((time.perf_counter() - op_start) * 1000.0)
                seq += 1
            batches += 1
        elapsed = time.perf_counter() - started
        db_size, wal_size = _db_wal_sizes(db_path)
        result: dict[str, Any] = {
            "ops": ops,
            "elapsed_seconds": round(elapsed, 6),
            "throughput_ops_per_second": round(ops / elapsed, 3)
            if elapsed > 0
            else 0.0,
            "p50_ms": round(_percentile(latencies, 50), 4),
            "p99_ms": round(_percentile(latencies, 99), 4),
            "latency_samples": len(latencies),
            "batch_size": batch_size,
            "batches": batches,
            "errors": 0,
            "invariants_ok": True,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latency_scope": "per JobQueueStore.enqueue call (SQLite WAL+FULL)",
        }
        return result
    finally:
        store.close()


def _scenario_claim(
    root: Path, block: dict[str, Any], pad_bytes: int, label: str
) -> dict[str, Any]:
    db_path = root / f"{label}.db"
    store = _new_store(db_path)
    ops = int(block["ops"])
    concurrency = int(block["concurrency"])
    try:
        for seq in range(ops):
            store.enqueue(
                class_path=JOB_CLASS,
                kwargs=_payload_kwargs(seq, pad_bytes),
                label=f"{label}-{seq}",
            )
        latencies: list[float] = []
        claimed: list[str] = []
        errors: list[str] = []
        lock = threading.Lock()
        base, remainder = divmod(ops, concurrency)
        quotas = [base + (1 if i < remainder else 0) for i in range(concurrency)]

        def worker(quota: int) -> None:
            local_lat: list[float] = []
            local_ids: list[str] = []
            local_errors: list[str] = []
            for _ in range(quota):
                op_start = time.perf_counter()
                job = store.claim("baseline-worker", 300.0)
                local_lat.append((time.perf_counter() - op_start) * 1000.0)
                if job is None:
                    local_errors.append("claim returned None before quota exhausted")
                    break
                local_ids.append(str(job["id"]))
            with lock:
                latencies.extend(local_lat)
                claimed.extend(local_ids)
                errors.extend(local_errors)

        threads = [
            threading.Thread(target=worker, args=(quota,), daemon=True)
            for quota in quotas
            if quota > 0
        ]
        started = time.perf_counter()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        elapsed = time.perf_counter() - started
        db_size, wal_size = _db_wal_sizes(db_path)
        invariants_ok = len(claimed) == ops and not errors and len(set(claimed)) == ops
        result: dict[str, Any] = {
            "ops": ops,
            "elapsed_seconds": round(elapsed, 6),
            "throughput_ops_per_second": round(len(claimed) / elapsed, 3)
            if elapsed > 0
            else 0.0,
            "p50_ms": round(_percentile(latencies, 50), 4),
            "p99_ms": round(_percentile(latencies, 99), 4),
            "latency_samples": len(latencies),
            "concurrency": concurrency,
            "claimed": len(claimed),
            "errors": len(errors),
            "invariants_ok": invariants_ok,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latency_scope": "per JobQueueStore.claim call, concurrent threads",
        }
        return result
    finally:
        store.close()


def _scenario_complete(
    root: Path, block: dict[str, Any], pad_bytes: int, label: str
) -> dict[str, Any]:
    db_path = root / f"{label}.db"
    store = _new_store(db_path)
    ops = int(block["ops"])
    try:
        for seq in range(ops):
            store.enqueue(
                class_path=JOB_CLASS,
                kwargs=_payload_kwargs(seq, pad_bytes),
                label=f"{label}-{seq}",
            )
        jobs: list[dict[str, Any]] = []
        for _ in range(ops):
            job = store.claim("baseline-worker", 300.0)
            if job is None:
                raise DrillError("complete scenario claim setup returned None")
            jobs.append(job)
        latencies: list[float] = []
        errors = 0
        started = time.perf_counter()
        for job in jobs:
            op_start = time.perf_counter()
            ok = store.succeed(str(job["id"]), str(job["lease_token"]), {"ok": True})
            latencies.append((time.perf_counter() - op_start) * 1000.0)
            if not ok:
                errors += 1
        elapsed = time.perf_counter() - started
        counts = store.counts()
        db_size, wal_size = _db_wal_sizes(db_path)
        result: dict[str, Any] = {
            "ops": ops,
            "elapsed_seconds": round(elapsed, 6),
            "throughput_ops_per_second": round(ops / elapsed, 3)
            if elapsed > 0
            else 0.0,
            "p50_ms": round(_percentile(latencies, 50), 4),
            "p99_ms": round(_percentile(latencies, 99), 4),
            "latency_samples": len(latencies),
            "terminal_succeeded": int(counts.get("succeeded", 0)),
            "errors": errors,
            "invariants_ok": errors == 0 and int(counts.get("succeeded", 0)) == ops,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latency_scope": "per JobQueueStore.succeed terminal write",
        }
        return result
    finally:
        store.close()


def _scenario_recover_lease_expiry(
    root: Path, block: dict[str, Any], pad_bytes: int, label: str
) -> dict[str, Any]:
    db_path = root / f"{label}.db"
    store = _new_store(db_path)
    ops = int(block["ops"])
    batch_size = int(block["batch_size"])
    lease_seconds = float(block["lease_seconds"])
    try:
        latencies: list[float] = []
        recovered_total = 0
        cycles = 0
        seq = 0
        while seq < ops:
            chunk = min(batch_size, ops - seq)
            for _ in range(chunk):
                store.enqueue(
                    class_path=JOB_CLASS,
                    kwargs=_payload_kwargs(seq, pad_bytes),
                    label=f"{label}-{seq}",
                )
                seq += 1
            for _ in range(chunk):
                if store.claim("expired-worker", lease_seconds) is None:
                    raise DrillError("recover_lease_expiry setup claim returned None")
            time.sleep(lease_seconds + 0.005)
            op_start = time.perf_counter()
            recovered = store.recover_expired()
            latencies.append((time.perf_counter() - op_start) * 1000.0)
            if len(recovered) != chunk:
                raise DrillError(
                    f"recover_lease_expiry expected {chunk} recovered, got {len(recovered)}"
                )
            recovered_total += len(recovered)
            # 验证恢复后确实可重新 claim（重投），再完成为终态避免堆积
            for _ in range(chunk):
                job = store.claim("recovered-worker", 300.0)
                if job is None:
                    raise DrillError("recovered job not claimable after recovery")
                if not store.succeed(
                    str(job["id"]), str(job["lease_token"]), {"ok": True}
                ):
                    raise DrillError("recovered job succeed returned False")
            cycles += 1
        elapsed = sum(latencies) / 1000.0
        db_size, wal_size = _db_wal_sizes(db_path)
        result: dict[str, Any] = {
            "ops": ops,
            "elapsed_seconds": round(elapsed, 6),
            "throughput_ops_per_second": round(recovered_total / elapsed, 3)
            if elapsed > 0
            else 0.0,
            "p50_ms": round(_percentile(latencies, 50), 4),
            "p99_ms": round(_percentile(latencies, 99), 4),
            "latency_samples": len(latencies),
            "batch_size": batch_size,
            "cycles": cycles,
            "lease_seconds": lease_seconds,
            "recovered": recovered_total,
            "errors": 0,
            "invariants_ok": recovered_total == ops,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latency_scope": "per recover_expired() call (batch lease expiry)",
        }
        return result
    finally:
        store.close()


def _scenario_recover_restart(
    root: Path, block: dict[str, Any], pad_bytes: int, label: str
) -> dict[str, Any]:
    db_path = root / f"{label}.db"
    ops = int(block["ops"])
    batch_size = int(block["batch_size"])
    lease_seconds = float(block["lease_seconds"])
    latencies: list[float] = []
    recovered_total = 0
    cycles = 0
    reopen_count = 0
    seq = 0
    store = _new_store(db_path)
    try:
        while seq < ops:
            chunk = min(batch_size, ops - seq)
            for _ in range(chunk):
                store.enqueue(
                    class_path=JOB_CLASS,
                    kwargs=_payload_kwargs(seq, pad_bytes),
                    label=f"{label}-{seq}",
                )
                seq += 1
            for _ in range(chunk):
                if store.claim("pre-restart-worker", lease_seconds) is None:
                    raise DrillError("recover_restart setup claim returned None")
            store.close()
            store = _new_store(db_path)
            reopen_count += 1
            op_start = time.perf_counter()
            expired = store.expire_all_running()
            recovered = store.recover_expired()
            latencies.append((time.perf_counter() - op_start) * 1000.0)
            if expired != chunk or len(recovered) != chunk:
                raise DrillError(
                    "recover_restart mismatch: "
                    f"expired={expired} recovered={len(recovered)} expected={chunk}"
                )
            recovered_total += len(recovered)
            for _ in range(chunk):
                job = store.claim("post-restart-worker", 300.0)
                if job is None:
                    raise DrillError("job not claimable after restart recovery")
                if not store.succeed(
                    str(job["id"]), str(job["lease_token"]), {"ok": True}
                ):
                    raise DrillError("post-restart succeed returned False")
            cycles += 1
        elapsed = sum(latencies) / 1000.0
        db_size, wal_size = _db_wal_sizes(db_path)
        result: dict[str, Any] = {
            "ops": ops,
            "elapsed_seconds": round(elapsed, 6),
            "throughput_ops_per_second": round(recovered_total / elapsed, 3)
            if elapsed > 0
            else 0.0,
            "p50_ms": round(_percentile(latencies, 50), 4),
            "p99_ms": round(_percentile(latencies, 99), 4),
            "latency_samples": len(latencies),
            "batch_size": batch_size,
            "cycles": cycles,
            "reopen_count": reopen_count,
            "lease_seconds": lease_seconds,
            "recovered": recovered_total,
            "errors": 0,
            "invariants_ok": recovered_total == ops,
            "db_size_bytes": db_size,
            "wal_size_bytes": wal_size,
            "latency_scope": "per expire_all_running()+recover_expired() call after reopen",
        }
        return result
    finally:
        store.close()


def run_jobqueue_baseline(
    config: dict[str, Any],
    *,
    quick: bool = False,
    iterations: int | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    if iterations is not None and iterations < 1:
        raise ConfigError("iterations must be >= 1")
    jq = config["jobqueue"]
    pad_bytes = int(jq["database"]["payload_pad_bytes"])
    max_errors = int(jq["max_errors"])
    params = _effective_params(config, quick, iterations)
    scenarios: dict[str, Any] = {}
    rss_before, _peak_before = _proc_stats()
    with tempfile.TemporaryDirectory(prefix="te-capacity-baseline-") as tmpdir:
        root = Path(tmpdir)
        scenarios["enqueue_single"] = _scenario_enqueue(
            root,
            params["enqueue_single"],
            pad_bytes,
            batch_size=1,
            label="enqueue_single",
        )
        scenarios["enqueue_batch"] = _scenario_enqueue(
            root,
            params["enqueue_batch"],
            pad_bytes,
            batch_size=int(params["enqueue_batch"]["batch_size"]),
            label="enqueue_batch",
        )
        scenarios["claim"] = _scenario_claim(root, params["claim"], pad_bytes, "claim")
        scenarios["complete"] = _scenario_complete(
            root, params["complete"], pad_bytes, "complete"
        )
        scenarios["recover_lease_expiry"] = _scenario_recover_lease_expiry(
            root,
            params["recover_lease_expiry"],
            pad_bytes,
            "recover_lease_expiry",
        )
        scenarios["recover_restart"] = _scenario_recover_restart(
            root, params["recover_restart"], pad_bytes, "recover_restart"
        )
    rss_after, peak_rss = _proc_stats()
    fd_after = _fd_count()
    checks: list[dict[str, Any]] = []
    for name in BASELINE_SCENARIOS:
        block = jq[name]
        data = scenarios[name]
        min_tp = float(block["min_throughput_ops_per_second"])
        max_p99 = float(block["max_p99_latency_ms"])
        checks.append(
            {
                "name": f"{name}_throughput",
                "passed": float(data["throughput_ops_per_second"]) >= min_tp,
                "actual": data["throughput_ops_per_second"],
                "threshold": f">= {min_tp} ops/s",
            }
        )
        checks.append(
            {
                "name": f"{name}_p99_ms",
                "passed": float(data["p99_ms"]) <= max_p99,
                "actual": data["p99_ms"],
                "threshold": f"<= {max_p99} ms",
            }
        )
        checks.append(
            {
                "name": f"{name}_errors",
                "passed": int(data["errors"]) <= max_errors,
                "actual": data["errors"],
                "threshold": f"<= {max_errors}",
            }
        )
        checks.append(
            {
                "name": f"{name}_invariants",
                "passed": bool(data["invariants_ok"]),
                "actual": data["invariants_ok"],
                "threshold": "true",
            }
        )
    return {
        "schema": f"{SCHEMA_NAME}.jobqueue_baseline",
        "version": SCHEMA_VERSION,
        "profile": "capacity_baseline",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "local_only": True,
        "real_cluster_validation": "not_performed",
        "quick": bool(quick),
        "iterations_override": iterations,
        "thresholds_status": config["thresholds_status"],
        "database_parameters": dict(jq["database"]),
        "durability_verified": "sqlite-wal-synchronous=FULL",
        "scenarios": scenarios,
        "resources": {
            "rss_before_mb": rss_before,
            "rss_after_mb": rss_after,
            "peak_rss_mb": peak_rss,
            "fd_after": fd_after,
        },
        "checks": checks,
        "all_passed": all(bool(item["passed"]) for item in checks),
        "boundaries": [
            "real local SQLite JobQueueStore with WAL + synchronous=FULL in a temporary directory",
            "temp paths and random job ids are not recorded; timestamp is parameterizable",
            "single-node local measurement; not multi-instance or real cluster validation",
            "thresholds are baseline drafts pending performance/technical signoff",
        ],
    }


# ---------------------------------------------------------------- soak（真实 JobQueue + Redis）
def _series_metrics(samples: list[dict[str, Any]], key: str) -> dict[str, Any]:
    values = [float(sample[key]) for sample in samples]
    if not values:
        return {
            "first": 0.0,
            "last": 0.0,
            "min": 0.0,
            "max": 0.0,
            "delta": 0.0,
            "slope_per_minute": 0.0,
        }
    points = [
        (float(sample["elapsed_seconds"]) / 60.0, float(sample[key]))
        for sample in samples
    ]
    first = values[0]
    last = values[-1]
    return {
        "first": round(first, 4),
        "last": round(last, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "delta": round(last - first, 4),
        "slope_per_minute": round(_slope_per_minute(points), 4),
    }


def evaluate_soak_growth(
    samples: list[dict[str, Any]], profile_cfg: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """按 profile 阈值评估 soak 采样（纯函数，便于单测注入样本/阈值）。"""
    if not samples:
        raise DrillError("soak evaluation requires at least one sample")
    metrics: dict[str, Any] = {
        "rss_mb": _series_metrics(samples, "rss_mb"),
        "peak_rss_mb": _series_metrics(samples, "peak_rss_mb"),
        "fd_count": _series_metrics(samples, "fd_count"),
        "db_size_bytes": _series_metrics(samples, "db_size_bytes"),
        "wal_size_bytes": _series_metrics(samples, "wal_size_bytes"),
        "p99_ms": _series_metrics(samples, "p99_ms"),
        "p50_ms": _series_metrics(samples, "p50_ms"),
    }
    errors_total = int(samples[-1]["error_count"])
    checks: list[dict[str, Any]] = []

    def add(name: str, actual: Any, threshold: str, passed: bool) -> None:
        checks.append(
            {
                "name": name,
                "passed": bool(passed),
                "actual": actual,
                "threshold": threshold,
            }
        )

    max_errors = int(profile_cfg["max_errors"])
    add("errors", errors_total, f"<= {max_errors}", errors_total <= max_errors)
    rss = metrics["rss_mb"]
    add(
        "rss_max_mb",
        rss["max"],
        f"<= {profile_cfg['max_rss_mb']} MB",
        rss["max"] <= float(profile_cfg["max_rss_mb"]),
    )
    add(
        "rss_delta_mb",
        rss["delta"],
        f"<= {profile_cfg['rss_max_delta_mb']} MB",
        rss["delta"] <= float(profile_cfg["rss_max_delta_mb"]),
    )
    add(
        "rss_slope_mb_per_minute",
        rss["slope_per_minute"],
        f"<= {profile_cfg['rss_max_slope_mb_per_minute']} MB/min",
        rss["slope_per_minute"] <= float(profile_cfg["rss_max_slope_mb_per_minute"]),
    )
    fd = metrics["fd_count"]
    add(
        "fd_delta",
        fd["delta"],
        f"<= {profile_cfg['fd_max_delta']}",
        fd["delta"] <= float(profile_cfg["fd_max_delta"]),
    )
    add(
        "fd_slope_per_minute",
        fd["slope_per_minute"],
        f"<= {profile_cfg['fd_max_slope_per_minute']} /min",
        fd["slope_per_minute"] <= float(profile_cfg["fd_max_slope_per_minute"]),
    )
    db = metrics["db_size_bytes"]
    add(
        "db_max_bytes",
        db["max"],
        f"<= {profile_cfg['db_max_bytes']}",
        db["max"] <= float(profile_cfg["db_max_bytes"]),
    )
    add(
        "db_delta_bytes",
        db["delta"],
        f"<= {profile_cfg['db_max_delta_bytes']}",
        db["delta"] <= float(profile_cfg["db_max_delta_bytes"]),
    )
    add(
        "db_slope_bytes_per_minute",
        db["slope_per_minute"],
        f"<= {profile_cfg['db_max_slope_bytes_per_minute']}",
        db["slope_per_minute"] <= float(profile_cfg["db_max_slope_bytes_per_minute"]),
    )
    wal = metrics["wal_size_bytes"]
    add(
        "wal_max_bytes",
        wal["max"],
        f"<= {profile_cfg['wal_max_bytes']}",
        wal["max"] <= float(profile_cfg["wal_max_bytes"]),
    )
    add(
        "wal_delta_bytes",
        wal["delta"],
        f"<= {profile_cfg['wal_max_delta_bytes']}",
        wal["delta"] <= float(profile_cfg["wal_max_delta_bytes"]),
    )
    add(
        "wal_slope_bytes_per_minute",
        wal["slope_per_minute"],
        f"<= {profile_cfg['wal_max_slope_bytes_per_minute']}",
        wal["slope_per_minute"] <= float(profile_cfg["wal_max_slope_bytes_per_minute"]),
    )
    p99 = metrics["p99_ms"]
    add(
        "p99_max_ms",
        p99["max"],
        f"<= {profile_cfg['p99_max_ms']} ms",
        p99["max"] <= float(profile_cfg["p99_max_ms"]),
    )
    p99_increase = round(float(samples[-1]["p99_ms"]) - float(samples[0]["p99_ms"]), 4)
    add(
        "p99_increase_ms",
        p99_increase,
        f"<= {profile_cfg['p99_max_increase_ms']} ms",
        p99_increase <= float(profile_cfg["p99_max_increase_ms"]),
    )
    metrics["errors_total"] = errors_total
    return metrics, checks


def _downsample(samples: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if len(samples) <= limit:
        return list(samples)
    if limit == 1:
        return [samples[-1]]
    step = (len(samples) - 1) / (limit - 1)
    indices = sorted({round(i * step) for i in range(limit)})
    return [samples[index] for index in indices]


def _soak_tick(
    store: JobQueueStore,
    client: Any,
    stream: str,
    group: str,
    consumer: str,
    load: dict[str, int],
    pad_bytes: int,
    job_seq: int,
    redis_seq: int,
    latencies: list[float],
    counters: dict[str, int],
) -> tuple[int, int]:
    jobs = int(load["jobs"])
    recover = int(load["recover"])
    redis_messages = int(load["redis_messages"])
    redis_batch = int(load["redis_batch_size"])

    job_ids: list[str] = []
    for index in range(jobs):
        seq = job_seq + index
        start = time.perf_counter()
        job_ids.append(
            store.enqueue(
                class_path=JOB_CLASS,
                kwargs=_payload_kwargs(seq, pad_bytes),
                label=f"soak-{seq}",
            )
        )
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["enqueue"] += 1
    claimed: list[dict[str, Any]] = []
    for _ in job_ids:
        start = time.perf_counter()
        job = store.claim("soak-worker", 300.0)
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["claim"] += 1
        if job is None:
            raise DrillError("soak claim returned None with pending jobs")
        claimed.append(job)
    for job in claimed:
        start = time.perf_counter()
        ok = store.succeed(str(job["id"]), str(job["lease_token"]), {"ok": True})
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["complete"] += 1
        if not ok:
            raise DrillError("soak succeed returned False")
    job_seq += jobs

    recover_ids: list[str] = []
    for index in range(recover):
        seq = job_seq + index
        start = time.perf_counter()
        recover_ids.append(
            store.enqueue(
                class_path=JOB_CLASS,
                kwargs=_payload_kwargs(seq, pad_bytes),
                label=f"soak-recover-{seq}",
            )
        )
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["enqueue"] += 1
    for _ in recover_ids:
        start = time.perf_counter()
        job = store.claim("soak-pre-expire", 300.0)
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["claim"] += 1
        if job is None:
            raise DrillError("soak recover setup claim returned None")
    start = time.perf_counter()
    expired = store.expire_all_running()
    recovered = store.recover_expired()
    latencies.append((time.perf_counter() - start) * 1000.0)
    counters["recover"] += 1
    if expired != recover or len(recovered) != recover:
        raise DrillError(
            f"soak recover mismatch: expired={expired} recovered={len(recovered)}"
        )
    for _ in recovered:
        start = time.perf_counter()
        job = store.claim("soak-recovered", 300.0)
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["claim"] += 1
        if job is None:
            raise DrillError("soak recovered job not claimable")
        start = time.perf_counter()
        ok = store.succeed(str(job["id"]), str(job["lease_token"]), {"ok": True})
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["complete"] += 1
        if not ok:
            raise DrillError("soak recovered succeed returned False")
    job_seq += recover

    for index in range(redis_messages):
        seq = redis_seq + index
        payload = json.dumps({"seq": seq, "pad": "x" * pad_bytes}, ensure_ascii=False)
        start = time.perf_counter()
        client.xadd(stream, {"json": payload})
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["redis_publish"] += 1
    remaining = redis_messages
    while remaining > 0:
        start = time.perf_counter()
        rows = client.xreadgroup(
            group,
            consumer,
            {stream: ">"},
            count=min(redis_batch, remaining),
            block=100,
        )
        if not rows:
            raise DrillError("soak redis consumer returned no messages for backlog")
        entries = rows[0][1]
        if not entries:
            continue
        for entry in entries:
            json.loads(entry[1].get("json") or "{}")
        ids = [str(entry[0]) for entry in entries]
        client.xack(stream, group, *ids)
        latencies.append((time.perf_counter() - start) * 1000.0)
        counters["redis_consume"] += len(entries)
        remaining -= len(entries)
    redis_seq += redis_messages
    return job_seq, redis_seq


def run_soak(
    config: dict[str, Any],
    *,
    requested_duration_seconds: float,
    profile_name: str,
    redis_url: str | None,
    run_id: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    soak_cfg = config["soak"]
    profiles = soak_cfg["profiles"]
    if profile_name not in profiles:
        raise ConfigError(f"unknown soak profile: {profile_name}")
    profile_cfg = profiles[profile_name]
    requested = float(requested_duration_seconds)
    if not math.isfinite(requested) or requested <= 0:
        raise ConfigError(
            f"requested duration must be > 0, got {requested_duration_seconds!r}"
        )
    base_evidence: dict[str, Any] = {
        "schema": f"{SCHEMA_NAME}.soak",
        "version": SCHEMA_VERSION,
        "profile": profile_name,
        "requested_duration_seconds": round(requested, 3),
        "executed_duration_seconds": 0.0,
        "sample_interval_seconds": float(profile_cfg["sample_interval_seconds"]),
        "full_4h_soak_executed": False,
        "local_only": True,
        "real_cluster_validation": "not_performed",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "thresholds_status": config["thresholds_status"],
        "run_id": run_id,
        "workload": {
            "jobqueue": "JobQueueStore (SQLite WAL + synchronous=FULL)",
            "redis": "real Redis Stream group consume (XADD/XREADGROUP/XACK)",
            "tick_load": dict(profile_cfg["tick_load"]),
        },
        "samples": [],
        "sample_count_total": 0,
        "metrics": {},
        "checks": [],
        "growth_ok": False,
        "all_passed": False,
    }
    if not redis_url:
        base_evidence["error"] = "Redis URL not configured; soak requires real Redis"
        base_evidence["checks"] = [
            {
                "name": "redis_configured",
                "passed": False,
                "actual": False,
                "threshold": "true",
            }
        ]
        return base_evidence
    prefix = f"te:drill:soak:{run_id}"
    stream = f"{prefix}:requests"
    group = "soak-group"
    consumer = "soak-consumer"
    base_evidence["redis"] = {
        "backend": "real-redis",
        "redis_url": _redact_redis_url(redis_url),
        "redis_restart_simulated": False,
        "prefix": prefix,
        "stream": stream,
        "group": group,
        "consumer": consumer,
    }
    client: Any = None
    store: JobQueueStore | None = None
    samples: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    cleanup_removed = 0
    cleanup_remaining = 0
    last_error = ""
    tick_latencies: list[float] = []
    counters: dict[str, int] = {
        "enqueue": 0,
        "claim": 0,
        "complete": 0,
        "recover": 0,
        "redis_publish": 0,
        "redis_consume": 0,
    }
    start = time.monotonic()
    executed = 0.0
    total_errors = 0
    job_seq = 0
    redis_seq = 0
    created_stream = False
    tmpdir = tempfile.TemporaryDirectory(prefix="te-soak-")
    try:
        try:
            client = _connect_redis(redis_url)
            redis_version = str(client.info("server").get("redis_version", "unknown"))
            redis_info = base_evidence["redis"]
            if isinstance(redis_info, dict):
                redis_info["redis_version"] = redis_version
            if client.exists(stream):
                raise DrillError(f"soak stream already exists: {stream}")
            client.xgroup_create(stream, group, id="0", mkstream=True)
            created_stream = True
            db_path = Path(tmpdir.name) / "soak.db"
            store = _new_store(db_path)
        except Exception as exc:  # noqa: BLE001 - 失败必须显式落证据并退出 1
            last_error = _sanitize_error(exc, redis_url)
            checks.append(
                {
                    "name": "runtime_setup",
                    "passed": False,
                    "actual": last_error,
                    "threshold": "real Redis + JobQueueStore available",
                }
            )
            if store is not None:
                store.close()
            if client is not None:
                if created_stream:
                    try:
                        cleanup_removed, cleanup_remaining = _cleanup_prefix(
                            client, prefix
                        )
                    except Exception:  # noqa: BLE001 - 清理失败保留原始错误
                        cleanup_remaining = -1
                try:
                    client.close()
                except Exception:  # noqa: BLE001
                    pass
            metrics = {}
            executed = time.monotonic() - start
            base_evidence.update(
                {
                    "executed_duration_seconds": round(executed, 3),
                    "samples": [],
                    "sample_count_total": 0,
                    "metrics": metrics,
                    "redis_final": {
                        "cleanup_removed_keys": cleanup_removed,
                        "cleanup_remaining_keys": cleanup_remaining,
                    },
                    "checks": checks,
                    "error": last_error,
                    "growth_ok": False,
                    "all_passed": False,
                }
            )
            return base_evidence

        interval = float(profile_cfg["sample_interval_seconds"])
        deadline = start + requested
        pad_bytes = int(config["jobqueue"]["database"]["payload_pad_bytes"])
        sample_index = 0

        def capture_sample() -> dict[str, Any]:
            rss_mb, peak_rss_mb = _proc_stats()
            fd_count = _fd_count()
            db_size, wal_size = _db_wal_sizes(db_path)
            sample = {
                "elapsed_seconds": round(time.monotonic() - start, 4),
                "rss_mb": round(rss_mb, 3),
                "peak_rss_mb": round(peak_rss_mb, 3),
                "fd_count": fd_count,
                "db_size_bytes": db_size,
                "wal_size_bytes": wal_size,
                "p50_ms": round(_percentile(tick_latencies, 50), 4),
                "p99_ms": round(_percentile(tick_latencies, 99), 4),
                "error_count": total_errors,
                "operations": dict(counters),
            }
            samples.append(sample)
            return sample

        try:
            while time.monotonic() < deadline:
                tick_latencies = []
                try:
                    job_seq, redis_seq = _soak_tick(
                        store,
                        client,
                        stream,
                        group,
                        consumer,
                        {
                            "jobs": int(profile_cfg["tick_load"]["jobs"]),
                            "recover": int(profile_cfg["tick_load"]["recover"]),
                            "redis_messages": int(
                                profile_cfg["tick_load"]["redis_messages"]
                            ),
                            "redis_batch_size": int(
                                profile_cfg["tick_load"]["redis_batch_size"]
                            ),
                        },
                        pad_bytes,
                        job_seq,
                        redis_seq,
                        tick_latencies,
                        counters,
                    )
                except Exception as exc:  # noqa: BLE001 - 错误计入阈值并 fail-loud
                    total_errors += 1
                    last_error = _sanitize_error(exc, redis_url)
                    capture_sample()
                    break
                capture_sample()
                sample_index += 1
                next_at = start + sample_index * interval
                sleep_for = min(next_at, deadline) - time.monotonic()
                if sleep_for > 0:
                    time.sleep(sleep_for)
            executed = time.monotonic() - start
            # Redis 终态校验：PENDING / lag / 消息总量
            try:
                pending = _pending_count(client, stream, group)
                lag = _group_lag(client, stream, group)
                stream_len = int(client.xlen(stream))
                all_consumed = (
                    counters["redis_consume"] == counters["redis_publish"]
                    and stream_len == counters["redis_publish"]
                )
                checks.extend(
                    [
                        {
                            "name": "duration_completed",
                            "passed": executed + 0.05 >= requested,
                            "actual": round(executed, 3),
                            "threshold": f">= {requested} s",
                        },
                        {
                            "name": "redis_consumed_all",
                            "passed": all_consumed,
                            "actual": {
                                "published": counters["redis_publish"],
                                "consumed": counters["redis_consume"],
                                "stream_len": stream_len,
                            },
                            "threshold": "published == consumed == stream length",
                        },
                        {
                            "name": "redis_pending_zero",
                            "passed": pending == 0,
                            "actual": pending,
                            "threshold": "== 0",
                        },
                        {
                            "name": "redis_lag_zero",
                            "passed": lag == 0,
                            "actual": lag,
                            "threshold": "== 0",
                        },
                    ]
                )
            except Exception as exc:  # noqa: BLE001
                total_errors += 1
                last_error = _sanitize_error(exc, redis_url)
                checks.append(
                    {
                        "name": "redis_final_state",
                        "passed": False,
                        "actual": last_error,
                        "threshold": "pending=0, lag=0",
                    }
                )
        finally:
            try:
                cleanup_removed, cleanup_remaining = _cleanup_prefix(client, prefix)
            except Exception as exc:  # noqa: BLE001
                last_error = last_error or _sanitize_error(exc, redis_url)
                cleanup_remaining = -1
            if store is not None:
                store.close()
            if client is not None:
                try:
                    client.close()
                except Exception:  # noqa: BLE001 - 关闭失败不覆盖主结果
                    pass
    finally:
        tmpdir.cleanup()
    if samples:
        metrics, growth_checks = evaluate_soak_growth(samples, profile_cfg)
        checks.extend(growth_checks)
        growth_ok = all(bool(item["passed"]) for item in growth_checks)
    else:
        growth_ok = False
    checks.append(
        {
            "name": "redis_cleanup",
            "passed": cleanup_remaining == 0,
            "actual": {
                "removed_keys": cleanup_removed,
                "remaining_keys": cleanup_remaining,
            },
            "threshold": "remaining_keys == 0",
        }
    )
    full_4h = (
        profile_name == "soak"
        and requested >= FULL_4H_SECONDS
        and executed + 0.05 >= requested
    )
    if profile_name == "soak" and not full_4h:
        checks.append(
            {
                "name": "full_4h_soak_executed",
                "passed": False,
                "actual": round(executed, 3),
                "threshold": f">= {FULL_4H_SECONDS} s executed",
            }
        )
    all_passed = bool(samples) and all(bool(item["passed"]) for item in checks)
    base_evidence.update(
        {
            "executed_duration_seconds": round(executed, 3),
            "full_4h_soak_executed": bool(full_4h),
            "samples": _downsample(samples, int(profile_cfg["max_evidence_samples"])),
            "sample_count_total": len(samples),
            "metrics": metrics,
            "operations_total": dict(counters),
            "redis_final": {
                "cleanup_removed_keys": cleanup_removed,
                "cleanup_remaining_keys": cleanup_remaining,
            },
            "checks": checks,
            "growth_ok": bool(growth_ok),
            "all_passed": bool(all_passed),
        }
    )
    if last_error:
        base_evidence["error"] = last_error
    return base_evidence


# ---------------------------------------------------------------- Redis 追峰
def evaluate_redis_catchup(
    result: dict[str, Any], catchup_cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(name: str, actual: Any, threshold: str, passed: bool) -> None:
        checks.append(
            {
                "name": name,
                "passed": bool(passed),
                "actual": actual,
                "threshold": threshold,
            }
        )

    add(
        "redis_available",
        bool(result.get("redis_available", False)),
        "true",
        bool(result.get("redis_available", False)),
    )
    messages_expected = int(result.get("messages_expected", 0))
    add(
        "backlog_drain_scenario",
        {
            "scenario": result.get("scenario"),
            "redis_restart_simulated": result.get("redis_restart_simulated"),
        },
        "scenario=backlog_drain, redis_restart_simulated=false",
        result.get("scenario") == "backlog_drain"
        and result.get("redis_restart_simulated") is False,
    )
    add(
        "backlog_created",
        {
            "xlen_before": result.get("xlen_before", 0),
            "lag_before": result.get("lag_before", 0),
            "pending_before": result.get("pending_before", 0),
        },
        f"xlen==lag=={messages_expected}, pending==0",
        int(result.get("xlen_before", 0)) == messages_expected
        and int(result.get("lag_before", 0)) == messages_expected
        and int(result.get("pending_before", 0)) == 0,
    )
    errors_total = int(result.get("errors_total", 0))
    max_errors = int(catchup_cfg["max_errors"])
    add("errors", errors_total, f"<= {max_errors}", errors_total <= max_errors)
    add(
        "all_consumed",
        int(result.get("consumed", 0)),
        f"== {messages_expected}",
        int(result.get("consumed", 0)) == messages_expected,
    )
    drain_seconds = float(result.get("drain_seconds", 0.0))
    max_seconds = float(catchup_cfg["max_drain_seconds"])
    add(
        "drain_seconds",
        round(drain_seconds, 6),
        f"<= {max_seconds} s",
        drain_seconds <= max_seconds,
    )
    throughput = float(result.get("throughput_msg_per_second", 0.0))
    min_tp = float(catchup_cfg["min_drain_throughput_msg_per_second"])
    add(
        "drain_throughput_msg_per_second",
        throughput,
        f">= {min_tp} msg/s",
        throughput >= min_tp,
    )
    p99_ms = float(result.get("drain_p99_ms", 0.0))
    max_p99 = float(catchup_cfg["max_p99_ms"])
    add(
        "drain_p99_ms",
        p99_ms,
        f"<= {max_p99} ms",
        p99_ms <= max_p99,
    )
    pending_after = int(result.get("pending_after", 0))
    max_pending = int(catchup_cfg["max_pending_after"])
    add(
        "pending_after",
        pending_after,
        f"<= {max_pending}",
        pending_after <= max_pending,
    )
    lag_after = int(result.get("lag_after", 0))
    max_lag = int(catchup_cfg["max_lag_after"])
    add("lag_after", lag_after, f"<= {max_lag}", lag_after <= max_lag)
    remaining = int(result.get("cleanup_remaining_keys", 0))
    add(
        "cleanup_remaining_keys",
        remaining,
        "== 0",
        remaining == 0,
    )
    return checks


def run_redis_catchup(
    config: dict[str, Any],
    *,
    redis_url: str | None,
    messages: int | None = None,
    batch_size: int | None = None,
    run_id: str | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    catchup_cfg = config["redis_catchup"]
    message_count = int(catchup_cfg["messages"] if messages is None else messages)
    batch = int(catchup_cfg["batch_size"] if batch_size is None else batch_size)
    if message_count < 1:
        raise ConfigError("messages must be >= 1")
    if batch < 1:
        raise ConfigError("batch_size must be >= 1")
    effective_batch = min(batch, message_count)
    effective_run_id = run_id or f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    prefix = f"te:drill:catchup:{effective_run_id}"
    stream = f"{prefix}:requests"
    group = "catchup-group"
    consumer = "catchup-consumer"
    result: dict[str, Any] = {
        "schema": f"{SCHEMA_NAME}.redis_catchup",
        "version": SCHEMA_VERSION,
        "scenario": "backlog_drain",
        "redis_restart_simulated": False,
        "outage_simulation": "consumer_paused_backlog_only",
        "local_only": True,
        "real_cluster_validation": "not_performed",
        "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
        "python": platform.python_version(),
        "thresholds_status": config["thresholds_status"],
        "run_id": effective_run_id,
        "prefix": prefix,
        "stream": stream,
        "group": group,
        "redis_url": _redact_redis_url(redis_url) if redis_url else None,
        "redis_available": False,
        "redis_version": "",
        "messages_expected": message_count,
        "batch_size": effective_batch,
        "xlen_before": 0,
        "pending_before": 0,
        "lag_before": 0,
        "produce_seconds": 0.0,
        "consumed": 0,
        "errors_total": 0,
        "drain_seconds": 0.0,
        "throughput_msg_per_second": 0.0,
        "drain_p50_ms": 0.0,
        "drain_p99_ms": 0.0,
        "latency_scope": "per XREADGROUP+XACK batch (includes JSON parse)",
        "drain_samples": 0,
        "pending_after": 0,
        "lag_after": 0,
        "cleanup_removed_keys": 0,
        "cleanup_remaining_keys": 0,
        "xlen_after_cleanup": 0,
        "checks": [],
        "all_passed": False,
        "boundaries": [
            "real local Redis Streams backlog drain; no server restart",
            "consumer is paused while backlog is produced, not a real Redis outage",
            "unique prefix keys only; no FLUSHDB and no deletion of other keys",
            "single-node local drill; not real cluster validation",
        ],
    }
    if not redis_url:
        result["error"] = "Redis URL not configured"
        result["checks"] = evaluate_redis_catchup(result, catchup_cfg)
        return result
    client: Any = None
    removed = 0
    remaining = 0
    last_error = ""
    latencies: list[float] = []
    consumed = 0
    errors_total = 0
    try:
        try:
            client = _connect_redis(redis_url)
            result["redis_available"] = True
            result["redis_version"] = str(
                client.info("server").get("redis_version", "unknown")
            )
            if client.exists(stream):
                raise DrillError(f"drill stream already exists: {stream}")
            client.xgroup_create(stream, group, id="0", mkstream=True)
            produce_start = time.perf_counter()
            for seq in range(message_count):
                client.xadd(
                    stream,
                    {
                        "payload": json.dumps(
                            {"seq": seq, "pad": "x" * 64}, ensure_ascii=False
                        )
                    },
                )
            result["produce_seconds"] = round(time.perf_counter() - produce_start, 6)
            result["xlen_before"] = int(client.xlen(stream))
            result["pending_before"] = _pending_count(client, stream, group)
            result["lag_before"] = _group_lag(client, stream, group)

            timeout_seconds = max(float(catchup_cfg["max_drain_seconds"]) * 2.0, 5.0)
            drain_start = time.perf_counter()
            drain_deadline = drain_start + timeout_seconds
            while consumed < message_count:
                if time.perf_counter() > drain_deadline:
                    errors_total += 1
                    last_error = "backlog drain timeout"
                    break
                batch_start = time.perf_counter()
                rows = client.xreadgroup(
                    group,
                    consumer,
                    {stream: ">"},
                    count=min(effective_batch, message_count - consumed),
                    block=100,
                )
                if not rows or not rows[0][1]:
                    errors_total += 1
                    last_error = "backlog drain: no messages returned"
                    break
                entries = rows[0][1]
                for entry in entries:
                    payload = entry[1].get("payload") or entry[1].get("json") or "{}"
                    json.loads(payload)
                ids = [str(entry[0]) for entry in entries]
                client.xack(stream, group, *ids)
                latencies.append((time.perf_counter() - batch_start) * 1000.0)
                consumed += len(entries)
            drain_seconds = time.perf_counter() - drain_start
            result["drain_seconds"] = round(drain_seconds, 6)
            result["consumed"] = consumed
            result["errors_total"] = errors_total
            result["drain_samples"] = len(latencies)
            result["drain_p50_ms"] = round(_percentile(latencies, 50), 4)
            result["drain_p99_ms"] = round(_percentile(latencies, 99), 4)
            result["throughput_msg_per_second"] = (
                round(consumed / drain_seconds, 3) if drain_seconds > 0 else 0.0
            )
            result["pending_after"] = _pending_count(client, stream, group)
            result["lag_after"] = _group_lag(client, stream, group)
        except Exception as exc:  # noqa: BLE001 - 失败必须显式落证据并退出 1
            errors_total += 1
            last_error = _sanitize_error(exc, redis_url)
            if client is not None:
                try:
                    result["pending_after"] = _pending_count(client, stream, group)
                    result["lag_after"] = _group_lag(client, stream, group)
                except Exception:  # noqa: BLE001 - 状态探测失败不覆盖原始错误
                    pass
        result["errors_total"] = errors_total
        if last_error:
            result["error"] = last_error
    finally:
        if client is not None:
            try:
                removed, remaining = _cleanup_prefix(client, prefix)
                result["xlen_after_cleanup"] = int(client.xlen(stream))
            except Exception as exc:  # noqa: BLE001
                last_error = last_error or _sanitize_error(exc, redis_url)
                result["error"] = last_error
                remaining = -1
            try:
                client.close()
            except Exception:  # noqa: BLE001 - 关闭失败不覆盖主结果
                pass
    result["cleanup_removed_keys"] = removed
    result["cleanup_remaining_keys"] = remaining
    result["checks"] = evaluate_redis_catchup(result, catchup_cfg)
    result["all_passed"] = all(bool(item["passed"]) for item in result["checks"])
    return result


# ---------------------------------------------------------------- CLI
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="P-03/P-04 JobQueue 基线/soak/Redis 追峰"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(target: argparse.ArgumentParser) -> None:
        target.add_argument(
            "--config",
            default=str(DEFAULT_CONFIG_PATH),
            help="容量基线配置（严格 schema 校验）",
        )
        target.add_argument("--output", default=None)
        target.add_argument(
            "--timestamp",
            default=None,
            help="可固定证据时间戳（默认当前 UTC ISO 时间）",
        )

    baseline = sub.add_parser("baseline", help="JobQueue FULL 容量基准")
    add_common(baseline)
    baseline.add_argument("--quick", action="store_true", help="小规模快速验证")
    baseline.add_argument(
        "--iterations",
        type=int,
        default=None,
        help="覆盖每个场景的操作数（需 >=1）",
    )

    soak = sub.add_parser("soak", help="JobQueue + Redis 混合负载 soak")
    add_common(soak)
    soak.add_argument(
        "--duration-seconds",
        type=float,
        default=None,
        help="soak 持续时间；默认 14400（4h），<14400 按 smoke profile 执行",
    )
    soak.add_argument(
        "--smoke-seconds",
        type=float,
        default=None,
        help="短跑 smoke 秒数（必须 <14400），显式使用 smoke profile",
    )
    soak.add_argument("--run-id", default=None)
    soak.add_argument("--redis-url", default=None)

    catchup = sub.add_parser("redis-catchup", help="Redis backlog 追峰演练")
    add_common(catchup)
    catchup.add_argument("--redis-url", default=None)
    catchup.add_argument("--messages", type=int, default=None)
    catchup.add_argument("--batch-size", type=int, default=None)
    catchup.add_argument("--run-id", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"配置错误: {exc}", file=sys.stderr)
        return 1

    if args.command == "baseline":
        iterations = args.__dict__.get("iterations")
        if iterations is not None and iterations < 1:
            print("配置错误: --iterations must be >= 1", file=sys.stderr)
            return 1
        try:
            evidence = run_jobqueue_baseline(
                config,
                quick=bool(args.quick),
                iterations=iterations,
                timestamp=args.timestamp,
            )
        except Exception as exc:  # noqa: BLE001
            print(f"容量基线失败: {_sanitize_error(exc, None)}", file=sys.stderr)
            return 1
        output_path = _write_evidence(
            args.output or str(DEFAULT_BASELINE_OUTPUT), evidence
        )
        failed = [c for c in evidence["checks"] if not c["passed"]]
        for item in failed:
            print(
                f"FAIL {item['name']}: actual={item['actual']} "
                f"threshold={item['threshold']}"
            )
        print(
            f"JobQueue capacity baseline: {len(evidence['checks']) - len(failed)}/"
            f"{len(evidence['checks'])} checks passed; "
            f"all_passed={evidence['all_passed']}; evidence={output_path}"
        )
        return 0 if evidence["all_passed"] else 1

    if args.command == "soak":
        full = float(config["soak"]["full_duration_seconds"])
        duration = args.duration_seconds
        smoke = args.__dict__.get("smoke_seconds")
        if duration is not None and smoke is not None:
            print(
                "配置错误: --duration-seconds 与 --smoke-seconds 不能同时使用",
                file=sys.stderr,
            )
            return 1
        if smoke is not None:
            if not math.isfinite(float(smoke)) or float(smoke) <= 0:
                print("配置错误: --smoke-seconds must be > 0", file=sys.stderr)
                return 1
            if float(smoke) >= full:
                print(
                    "配置错误: --smoke-seconds must be < 14400; "
                    "use --duration-seconds for full soak",
                    file=sys.stderr,
                )
                return 1
            requested = float(smoke)
            profile = "smoke"
        elif duration is not None:
            if not math.isfinite(float(duration)) or float(duration) <= 0:
                print("配置错误: --duration-seconds must be > 0", file=sys.stderr)
                return 1
            requested = float(duration)
            profile = "soak" if requested >= full else "smoke"
        else:
            requested = full
            profile = "soak"
        redis_url = _resolve_redis_url(args.redis_url)
        if not redis_url:
            print(
                "配置错误: 未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
                file=sys.stderr,
            )
            return 1
        run_id = args.run_id or f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        evidence = run_soak(
            config,
            requested_duration_seconds=requested,
            profile_name=profile,
            redis_url=redis_url,
            run_id=run_id,
            timestamp=args.timestamp,
        )
        output_path = _write_evidence(args.output or str(DEFAULT_SOAK_OUTPUT), evidence)
        failed = [c for c in evidence["checks"] if not c["passed"]]
        for item in failed:
            print(
                f"FAIL {item['name']}: actual={item['actual']} "
                f"threshold={item['threshold']}"
            )
        print(
            f"Soak profile={evidence['profile']} requested={evidence['requested_duration_seconds']}s "
            f"executed={evidence['executed_duration_seconds']}s "
            f"full_4h_soak_executed={evidence['full_4h_soak_executed']} "
            f"growth_ok={evidence['growth_ok']} all_passed={evidence['all_passed']} "
            f"evidence={output_path}"
        )
        return 0 if evidence["all_passed"] else 1

    if args.command == "redis-catchup":
        redis_url = _resolve_redis_url(args.redis_url)
        if not redis_url:
            print(
                "配置错误: 未配置 Redis URL（--redis-url 或 TASK_ENGINE_TEST_REDIS_URL）",
                file=sys.stderr,
            )
            return 1
        try:
            evidence = run_redis_catchup(
                config,
                redis_url=redis_url,
                messages=args.messages,
                batch_size=args.batch_size,
                run_id=args.run_id,
                timestamp=args.timestamp,
            )
        except ConfigError as exc:
            print(f"配置错误: {exc}", file=sys.stderr)
            return 1
        output_path = _write_evidence(
            args.output or str(DEFAULT_CATCHUP_OUTPUT), evidence
        )
        failed = [c for c in evidence["checks"] if not c["passed"]]
        for item in failed:
            print(
                f"FAIL {item['name']}: actual={item['actual']} "
                f"threshold={item['threshold']}"
            )
        print(
            f"Redis catch-up scenario={evidence['scenario']} "
            f"redis_restart_simulated={evidence['redis_restart_simulated']} "
            f"consumed={evidence['consumed']}/{evidence['messages_expected']} "
            f"pending_after={evidence['pending_after']} lag_after={evidence['lag_after']} "
            f"all_passed={evidence['all_passed']} evidence={output_path}"
        )
        return 0 if evidence["all_passed"] else 1

    print(f"未知子命令: {args.command}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
