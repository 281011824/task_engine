"""BATCH-37 B1：P-03/P-04 容量基线、soak 与 Redis 追峰回归。

覆盖：
- 基线配置缺失/错类型/非法阈值 fail-loud（退出码 1，不用默认值掩盖）；
- JobQueue FULL 容量基准短跑通过、证据字段稳定、可参数化时间戳、阈值失败退出 1；
- soak 短跑（真实 JobQueue + 真实 Redis）采样 RSS/fd/DB/WAL/延迟/错误数、
  首尾与斜率增长判定、短跑明确 full_4h_soak_executed=false、阈值超限失败；
- Redis backlog drain 追峰真实短跑、唯一前缀清理、PENDING/lag 归零、阈值通过/
  失败判定、错误信息不泄露密码。

Redis 使用真实连接（优先 TASK_ENGINE_TEST_REDIS_URL，回退 ~/.rediscli / db2）；
不可用直接失败而不是 skip。
"""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

_ENGINE_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ENGINE_ROOT / "scripts" / "drill" / "jobqueue_soak.py"


def _load_drill() -> Any:
    spec = importlib.util.spec_from_file_location("jobqueue_soak_under_test", _SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


drill = _load_drill()


def _write_config(
    tmp_path: Path, mutate: Any, name: str = "capacity_baseline.json"
) -> Path:
    data = copy.deepcopy(drill.load_config())
    mutate(data)
    path = tmp_path / name
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return path


def _redis_url() -> str:
    url = drill._resolve_redis_url(None)  # noqa: SLF001
    assert url, "真实 Redis 不可用：未配置 TASK_ENGINE_TEST_REDIS_URL 或 ~/.rediscli"
    return str(url)


def _redis_client() -> Any:
    import redis

    url = _redis_url()
    client = redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=5.0,
    )
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001 - 测试必须失败而不是 skip
        client.close()
        raise AssertionError(f"真实 Redis 不可用: {exc}") from exc
    return client


def _password() -> str:
    return drill._password_from_url(_redis_url())  # noqa: SLF001


def _prefix_keys(client: Any, prefix: str) -> list[str]:
    return [str(key) for key in client.scan_iter(match=f"{prefix}:*", count=200)]


# ---------------------------------------------------------------- 配置严格校验
def test_default_config_loads_and_documents_required_thresholds() -> None:
    config = drill.load_config()
    assert config["schema"] == "task_engine.capacity_baseline"
    assert config["version"] == 1
    assert config["local_only"] is True
    assert config["jobqueue"]["database"]["journal_mode"] == "WAL"
    assert config["jobqueue"]["database"]["synchronous"] == "FULL"
    for scenario in drill.BASELINE_SCENARIOS:
        block = config["jobqueue"][scenario]
        assert block["ops"] >= 1
        assert block["min_throughput_ops_per_second"] > 0
        assert block["max_p99_latency_ms"] > 0
    soak = config["soak"]
    assert soak["full_duration_seconds"] == 14400
    assert soak["full_4h_seconds"] == 14400
    profiles = soak["profiles"]
    assert set(profiles) == {"smoke", "soak"}
    assert (
        profiles["smoke"]["sample_interval_seconds"]
        < profiles["soak"]["sample_interval_seconds"]
    )
    assert (
        profiles["smoke"]["rss_max_slope_mb_per_minute"]
        > profiles["soak"]["rss_max_slope_mb_per_minute"]
    )
    catchup = config["redis_catchup"]
    assert catchup["messages"] >= catchup["batch_size"] >= 1
    assert catchup["min_drain_throughput_msg_per_second"] > 0
    assert catchup["max_pending_after"] == 0
    assert catchup["max_lag_after"] == 0


@pytest.mark.parametrize(
    "mutator",
    [
        lambda c: c.pop("soak"),
        lambda c: c.__setitem__("schema", "wrong"),
        lambda c: c.__setitem__("version", 2),
        lambda c: c["jobqueue"].__setitem__("max_errors", True),
        lambda c: c["jobqueue"]["enqueue_single"].__setitem__(
            "min_throughput_ops_per_second", 0
        ),
        lambda c: c["jobqueue"]["claim"].__setitem__("max_p99_latency_ms", -1.0),
        lambda c: c["jobqueue"]["database"].__setitem__("synchronous", "NORMAL"),
        lambda c: c["jobqueue"]["enqueue_single"].__setitem__(
            "min_throughput_ops_per_second", "fast"
        ),
        lambda c: c["soak"].__setitem__("full_duration_seconds", 60),
        lambda c: c["soak"]["profiles"]["smoke"].__setitem__("rss_max_delta_mb", -5.0),
        lambda c: c["soak"]["profiles"]["smoke"]["tick_load"].__setitem__("jobs", 0),
        lambda c: c["redis_catchup"].__setitem__("batch_size", 999999),
        lambda c: c["redis_catchup"].__setitem__("max_drain_seconds", 0),
        lambda c: c.__setitem__("unexpected", 1),
    ],
)
def test_invalid_config_raises_fail_loud(mutator: Any) -> None:
    config = copy.deepcopy(drill.load_config())
    mutator(config)
    with pytest.raises(drill.ConfigError):
        drill.validate_config(config)


def test_config_error_cli_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = _write_config(tmp_path, lambda c: c.pop("soak"))
    output = tmp_path / "never.json"
    code = drill.main(["baseline", "--config", str(bad), "--output", str(output)])
    assert code == 1
    assert "配置错误" in capsys.readouterr().err
    assert not output.exists()
    missing = tmp_path / "missing.json"
    assert (
        drill.main(["baseline", "--config", str(missing), "--output", str(output)]) == 1
    )


# ---------------------------------------------------------------- JobQueue 基线
def test_jobqueue_baseline_quick_passes_and_is_deterministic(
    tmp_path: Path,
) -> None:
    config = drill.load_config()
    timestamp = "2026-01-01T00:00:00+00:00"
    first = drill.run_jobqueue_baseline(config, quick=True, timestamp=timestamp)
    second = drill.run_jobqueue_baseline(config, quick=True, timestamp=timestamp)
    assert first["all_passed"] is True
    assert first["timestamp"] == timestamp
    assert first["local_only"] is True
    assert first["real_cluster_validation"] == "not_performed"
    assert first["durability_verified"] == "sqlite-wal-synchronous=FULL"
    assert set(first["scenarios"]) == set(drill.BASELINE_SCENARIOS)
    for name in drill.BASELINE_SCENARIOS:
        scenario = first["scenarios"][name]
        assert scenario["ops"] >= 1
        assert scenario["throughput_ops_per_second"] > 0
        assert scenario["p99_ms"] >= scenario["p50_ms"] >= 0
        assert scenario["db_size_bytes"] > 0
        assert scenario["wal_size_bytes"] >= 0
        assert scenario["invariants_ok"] is True
        assert scenario["errors"] == 0
        assert set(scenario) == set(second["scenarios"][name])
    assert first["resources"]["peak_rss_mb"] > 0
    assert set(first) == set(second)
    # 不写随机临时路径 / job id；固定时间戳下稳定字段一致
    text = json.dumps(first, ensure_ascii=False, sort_keys=True)
    assert "te-capacity-baseline-" not in text
    assert first["quick"] is True
    assert first["iterations_override"] is None

    output = tmp_path / "baseline.json"
    code = drill.main(
        [
            "baseline",
            "--quick",
            "--iterations",
            "6",
            "--timestamp",
            timestamp,
            "--output",
            str(output),
        ]
    )
    assert code == 0
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["all_passed"] is True
    assert evidence["iterations_override"] == 6
    for name in drill.BASELINE_SCENARIOS:
        assert evidence["scenarios"][name]["ops"] == 6


def test_jobqueue_baseline_threshold_failure_exits_1(tmp_path: Path) -> None:
    bad_config = _write_config(
        tmp_path,
        lambda c: c["jobqueue"]["enqueue_single"].__setitem__(
            "min_throughput_ops_per_second", 1e12
        ),
    )
    output = tmp_path / "baseline_fail.json"
    code = drill.main(
        [
            "baseline",
            "--quick",
            "--config",
            str(bad_config),
            "--output",
            str(output),
        ]
    )
    assert code == 1
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["all_passed"] is False
    failed = {item["name"] for item in evidence["checks"] if not item["passed"]}
    assert "enqueue_single_throughput" in failed
    assert drill.main(["baseline", "--iterations", "0", "--output", str(output)]) == 1


# ---------------------------------------------------------------- soak
def _synthetic_samples(
    *,
    rss: list[float] | None = None,
    fd: list[int] | None = None,
    db: list[int] | None = None,
    wal: list[int] | None = None,
    p99: list[float] | None = None,
    errors: int = 0,
) -> list[dict[str, Any]]:
    count = 3
    return [
        {
            "elapsed_seconds": index * 60.0,
            "rss_mb": (rss or [40.0, 40.1, 40.2])[index],
            "peak_rss_mb": (rss or [40.0, 40.1, 40.2])[index],
            "fd_count": (fd or [16, 16, 16])[index],
            "db_size_bytes": (db or [4096, 4096, 4096])[index],
            "wal_size_bytes": (wal or [0, 0, 0])[index],
            "p50_ms": (p99 or [1.0, 1.0, 1.0])[index] / 2,
            "p99_ms": (p99 or [1.0, 1.0, 1.0])[index],
            "error_count": errors if index == count - 1 else 0,
        }
        for index in range(count)
    ]


def test_soak_growth_evaluation_pass_and_failures() -> None:
    profile = drill.load_config()["soak"]["profiles"]["soak"]
    metrics, checks = drill.evaluate_soak_growth(_synthetic_samples(), profile)
    assert all(item["passed"] for item in checks), checks
    assert metrics["rss_mb"]["delta"] > 0
    assert metrics["rss_mb"]["slope_per_minute"] >= 0

    cases: list[tuple[dict[str, Any], str]] = [
        ({"rss": [10.0, 60.0, 120.0]}, "rss_delta_mb"),
        ({"fd": [10, 11, 20]}, "fd_delta"),
        ({"db": [1, 2, 10**9]}, "db_max_bytes"),
        ({"wal": [0, 50_000_000, 60_000_000]}, "wal_max_bytes"),
        ({"errors": 2}, "errors"),
        ({"p99": [1.0, 2.0, 10_000.0]}, "p99_max_ms"),
    ]
    for kwargs, expected_check in cases:
        _metrics, failed_checks = drill.evaluate_soak_growth(
            _synthetic_samples(**kwargs), profile
        )
        by_name = {item["name"]: item for item in failed_checks}
        assert by_name[expected_check]["passed"] is False, expected_check
        assert not all(item["passed"] for item in failed_checks)


def test_soak_smoke_real_short_run_reports_honest_boundaries(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = f"pytest-soak-{uuid.uuid4().hex[:8]}"
    output = tmp_path / "soak_smoke.json"
    timestamp = "2026-01-01T00:00:00+00:00"
    client = _redis_client()
    try:
        code = drill.main(
            [
                "soak",
                "--smoke-seconds",
                "0.8",
                "--run-id",
                run_id,
                "--timestamp",
                timestamp,
                "--output",
                str(output),
            ]
        )
        assert code == 0, capsys.readouterr().err
        evidence = json.loads(output.read_text(encoding="utf-8"))
        assert evidence["profile"] == "smoke"
        assert evidence["requested_duration_seconds"] == 0.8
        assert evidence["executed_duration_seconds"] >= 0.8
        assert evidence["full_4h_soak_executed"] is False
        assert evidence["local_only"] is True
        assert evidence["real_cluster_validation"] == "not_performed"
        assert evidence["growth_ok"] is True
        assert evidence["all_passed"] is True
        assert evidence["sample_count_total"] >= 2
        assert len(evidence["samples"]) >= 2
        required = {
            "elapsed_seconds",
            "rss_mb",
            "peak_rss_mb",
            "fd_count",
            "db_size_bytes",
            "wal_size_bytes",
            "p99_ms",
            "error_count",
        }
        for sample in evidence["samples"]:
            assert required <= set(sample)
            assert sample["rss_mb"] > 0
            assert sample["fd_count"] > 0
            assert sample["db_size_bytes"] > 0
            assert sample["wal_size_bytes"] >= 0
        for key in ("rss_mb", "fd_count", "db_size_bytes", "wal_size_bytes", "p99_ms"):
            assert {"first", "last", "min", "max", "delta", "slope_per_minute"} <= set(
                evidence["metrics"][key]
            )
        assert evidence["redis_final"]["cleanup_remaining_keys"] == 0
        prefix = f"te:drill:soak:{run_id}"
        assert _prefix_keys(client, prefix) == []
        assert evidence["redis"]["redis_restart_simulated"] is False
        text = output.read_text(encoding="utf-8")
        password = _password()
        if password:
            assert password not in text
    finally:
        client.close()


def test_soak_threshold_failure_and_cli_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_config = _write_config(
        tmp_path,
        lambda c: c["soak"]["profiles"]["smoke"].__setitem__("p99_max_ms", 0.000001),
    )
    run_id = f"pytest-soak-fail-{uuid.uuid4().hex[:8]}"
    output = tmp_path / "soak_fail.json"
    code = drill.main(
        [
            "soak",
            "--smoke-seconds",
            "0.6",
            "--config",
            str(bad_config),
            "--run-id",
            run_id,
            "--output",
            str(output),
        ]
    )
    assert code == 1
    evidence = json.loads(output.read_text(encoding="utf-8"))
    assert evidence["all_passed"] is False
    assert evidence["growth_ok"] is False
    assert evidence["full_4h_soak_executed"] is False
    failed = {item["name"] for item in evidence["checks"] if not item["passed"]}
    assert "p99_max_ms" in failed
    assert evidence["redis_final"]["cleanup_remaining_keys"] == 0
    # 参数冲突/越界必须显式失败
    assert (
        drill.main(
            [
                "soak",
                "--smoke-seconds",
                "1",
                "--duration-seconds",
                "1",
                "--output",
                str(tmp_path / "x.json"),
            ]
        )
        == 1
    )
    assert (
        drill.main(
            [
                "soak",
                "--smoke-seconds",
                "14400",
                "--output",
                str(tmp_path / "x.json"),
            ]
        )
        == 1
    )
    assert "配置错误" in capsys.readouterr().err


# ---------------------------------------------------------------- Redis 追峰
def test_redis_catchup_real_backlog_drain_passes_and_cleans_up(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id = f"pytest-catchup-{uuid.uuid4().hex[:8]}"
    prefix = f"te:drill:catchup:{run_id}"
    client = _redis_client()
    canary = f"te:test:capacity_soak:canary:{uuid.uuid4().hex}"
    client.set(canary, "keep")
    output = tmp_path / "catchup.json"
    try:
        code = drill.main(
            [
                "redis-catchup",
                "--messages",
                "80",
                "--batch-size",
                "10",
                "--run-id",
                run_id,
                "--timestamp",
                "2026-01-01T00:00:00+00:00",
                "--output",
                str(output),
            ]
        )
        captured = capsys.readouterr()
        assert code == 0, captured.err
        evidence = json.loads(output.read_text(encoding="utf-8"))
        assert evidence["scenario"] == "backlog_drain"
        assert evidence["redis_restart_simulated"] is False
        assert evidence["outage_simulation"] == "consumer_paused_backlog_only"
        assert evidence["local_only"] is True
        assert evidence["real_cluster_validation"] == "not_performed"
        assert evidence["messages_expected"] == 80
        assert evidence["xlen_before"] == 80
        assert evidence["lag_before"] == 80
        assert evidence["pending_before"] == 0
        assert evidence["consumed"] == 80
        assert evidence["pending_after"] == 0
        assert evidence["lag_after"] == 0
        assert evidence["errors_total"] == 0
        assert evidence["throughput_msg_per_second"] > 0
        assert evidence["drain_p99_ms"] > 0
        assert evidence["cleanup_remaining_keys"] == 0
        assert evidence["cleanup_removed_keys"] >= 1
        assert evidence["all_passed"] is True
        assert all(item["passed"] for item in evidence["checks"])
        assert _prefix_keys(client, prefix) == []
        assert client.get(canary) == "keep"
        assert "***" in str(evidence["redis_url"])
        text = output.read_text(encoding="utf-8")
        password = _password()
        if password:
            assert password not in text
            assert password not in captured.out + captured.err
    finally:
        client.delete(canary)
        for key in _prefix_keys(client, prefix):
            client.delete(key)
        client.close()


def test_redis_catchup_threshold_failure_exits_1_and_cleans(
    tmp_path: Path,
) -> None:
    bad_config = _write_config(
        tmp_path,
        lambda c: c["redis_catchup"].__setitem__("max_drain_seconds", 0.000001),
    )
    run_id = f"pytest-catchup-fail-{uuid.uuid4().hex[:8]}"
    prefix = f"te:drill:catchup:{run_id}"
    output = tmp_path / "catchup_fail.json"
    client = _redis_client()
    try:
        code = drill.main(
            [
                "redis-catchup",
                "--messages",
                "40",
                "--batch-size",
                "10",
                "--config",
                str(bad_config),
                "--run-id",
                run_id,
                "--output",
                str(output),
            ]
        )
        assert code == 1
        evidence = json.loads(output.read_text(encoding="utf-8"))
        assert evidence["all_passed"] is False
        failed = {item["name"] for item in evidence["checks"] if not item["passed"]}
        assert "drain_seconds" in failed
        assert evidence["cleanup_remaining_keys"] == 0
        assert _prefix_keys(client, prefix) == []
    finally:
        for key in _prefix_keys(client, prefix):
            client.delete(key)
        client.close()

    # 纯函数阈值判定：PENDING/lag/吞吐/错误数超限都必须失败
    cfg = drill.load_config()["redis_catchup"]
    good = {
        "scenario": "backlog_drain",
        "redis_restart_simulated": False,
        "redis_available": True,
        "messages_expected": 100,
        "xlen_before": 100,
        "lag_before": 100,
        "pending_before": 0,
        "errors_total": 0,
        "consumed": 100,
        "drain_seconds": 0.2,
        "throughput_msg_per_second": 500.0,
        "drain_p99_ms": 1.0,
        "pending_after": 0,
        "lag_after": 0,
        "cleanup_remaining_keys": 0,
    }
    assert all(item["passed"] for item in drill.evaluate_redis_catchup(good, cfg))
    bad = dict(good)
    bad.update(
        {
            "pending_after": 1,
            "lag_after": 2,
            "throughput_msg_per_second": 1.0,
            "errors_total": 1,
            "redis_restart_simulated": True,
        }
    )
    failed_names = {
        item["name"]
        for item in drill.evaluate_redis_catchup(bad, cfg)
        if not item["passed"]
    }
    assert {
        "pending_after",
        "lag_after",
        "drain_throughput_msg_per_second",
        "errors",
        "backlog_drain_scenario",
    } <= failed_names


def test_redis_unavailable_fails_loud_without_leaking_password(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = "pytest-redis-secret-do-not-leak"
    bad_url = f"redis://:{secret}@127.0.0.1:1/2"
    catchup_out = tmp_path / "catchup_unavailable.json"
    code = drill.main(
        [
            "redis-catchup",
            "--redis-url",
            bad_url,
            "--messages",
            "5",
            "--output",
            str(catchup_out),
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    evidence = json.loads(catchup_out.read_text(encoding="utf-8"))
    assert evidence["redis_available"] is False
    assert evidence["all_passed"] is False
    assert evidence["scenario"] == "backlog_drain"
    assert evidence["redis_restart_simulated"] is False
    blob = catchup_out.read_text(encoding="utf-8") + captured.out + captured.err
    assert secret not in blob

    soak_out = tmp_path / "soak_unavailable.json"
    code = drill.main(
        [
            "soak",
            "--smoke-seconds",
            "0.5",
            "--redis-url",
            bad_url,
            "--output",
            str(soak_out),
        ]
    )
    captured = capsys.readouterr()
    assert code == 1
    soak_evidence = json.loads(soak_out.read_text(encoding="utf-8"))
    assert soak_evidence["full_4h_soak_executed"] is False
    assert soak_evidence["all_passed"] is False
    assert soak_evidence["local_only"] is True
    assert soak_evidence["real_cluster_validation"] == "not_performed"
    blob = soak_out.read_text(encoding="utf-8") + captured.out + captured.err
    assert secret not in blob
