"""审计门禁的秒级单测：只验证统计/对比逻辑，不跑真实压测。

真实测量由 `make audit-gate` 触发；本文件保证门禁本身不会算错。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

AUDIT_DIR = Path(__file__).resolve().parent / "audit"
if str(AUDIT_DIR) not in sys.path:
    sys.path.insert(0, str(AUDIT_DIR))

# 脚本模块依赖上面的 sys.path 注入，必须晚于它导入
import run_gate  # noqa: E402
from audit_common import percentile, stat_summary  # noqa: E402

SLO_FIXTURE = {
    "schema_version": 1,
    "policy": {
        "mode": "report-only",
        "jitter_limit_pct": 30,
        "classes": {
            "must-encode": "关键指标",
            "environment-sensitive": "环境敏感",
            "env-gated": "需外部依赖",
        },
    },
    "metrics": [
        {
            "id": "t.low.p99",
            "suite": "low_latency",
            "path": "evaluate.p99_ms",
            "unit": "ms",
            "direction": "max",
            "baseline": 1.0,
            "threshold": 2.0,
            "class": "must-encode",
            "note": "fixture",
        },
        {
            "id": "t.normal.ops",
            "suite": "normal",
            "path": "durable_concurrent.ops_per_s",
            "unit": "ops/s",
            "direction": "min",
            "baseline": 100.0,
            "threshold": 50.0,
            "class": "must-encode",
            "note": "fixture",
        },
        {
            "id": "t.redis.p99",
            "suite": "redis",
            "path": "feed.latency.p99_ms",
            "unit": "ms",
            "direction": "max",
            "baseline": 1.0,
            "threshold": 5.0,
            "class": "env-gated",
            "note": "fixture",
        },
    ],
}


def _write(path: Path, payload: object) -> None:
    path.write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def measurement_dir(tmp_path: Path) -> Path:
    _write(tmp_path / "low_latency.json", {"evaluate": {"p99_ms": 1.5}})
    _write(tmp_path / "normal.json", {"durable_concurrent": {"ops_per_s": 80.0}})
    _write(
        tmp_path / "boundaries.json",
        {
            "stale_snapshot": {"decisions": 1, "note": "fixture 已知行为"},
        },
    )
    return tmp_path


@pytest.fixture
def slo_path(tmp_path: Path) -> Path:
    path = tmp_path / "slo.json"
    _write(path, SLO_FIXTURE)
    return path


# ------------------------------------------------------------------ 统计函数
def test_percentile_handles_empty_and_single() -> None:
    assert percentile([], 99) == 0.0
    assert percentile([7.0], 50) == 7.0
    assert percentile([7.0], 99.9) == 7.0


def test_percentile_is_order_independent() -> None:
    values = [5.0, 1.0, 3.0, 2.0, 4.0]
    assert percentile(values, 50) == percentile(sorted(values, reverse=True), 50)
    assert percentile(values, 99) == 5.0


def test_stat_summary_fields_and_throughput() -> None:
    summary = stat_summary("x", [1.0, 2.0, 3.0, 4.0, 5.0], elapsed_s=0.002)
    assert summary["n"] == 5
    assert summary["p50_ms"] == 3.0
    assert summary["max_ms"] == 5.0
    assert summary["ops_per_s"] == 2500.0
    assert "p999_ms" in summary


def test_stat_summary_without_elapsed_has_no_throughput() -> None:
    assert "ops_per_s" not in stat_summary("x", [1.0])


# ------------------------------------------------------------------ 路径解析
def test_resolve_path_nested() -> None:
    data = {"a": {"b": {"c": 1.25}}}
    assert run_gate.resolve_path(data, "a.b.c") == 1.25


def test_resolve_path_missing_raises() -> None:
    with pytest.raises(KeyError):
        run_gate.resolve_path({"a": {}}, "a.b")


def test_resolve_path_rejects_non_numeric() -> None:
    with pytest.raises(TypeError):
        run_gate.resolve_path({"a": "slow"}, "a")


# ------------------------------------------------------------------ slo 校验
def test_load_slo_accepts_fixture(slo_path: Path) -> None:
    slo = run_gate.load_slo(slo_path)
    assert len(slo["metrics"]) == 3


def test_load_slo_rejects_bad_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    _write(path, {"schema_version": 2, "metrics": [], "policy": {}})
    with pytest.raises(ValueError, match="schema_version"):
        run_gate.load_slo(path)


def test_load_slo_rejects_duplicate_id(slo_path: Path) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"].append(dict(data["metrics"][0]))
    _write(slo_path, data)
    with pytest.raises(ValueError, match="id 重复"):
        run_gate.load_slo(slo_path)


def test_load_slo_rejects_bad_direction(slo_path: Path) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"][0]["direction"] = "desc"
    _write(slo_path, data)
    with pytest.raises(ValueError, match="direction"):
        run_gate.load_slo(slo_path)


def test_real_slo_file_is_valid() -> None:
    slo = run_gate.load_slo()
    ids = [metric["id"] for metric in slo["metrics"]]
    assert len(ids) == len(set(ids))
    assert any(metric["class"] == "must-encode" for metric in slo["metrics"])


def test_load_slo_rejects_undeclared_class(slo_path: Path) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"][0]["class"] = "noise"
    _write(slo_path, data)
    with pytest.raises(ValueError, match="未在 policy.classes 声明"):
        run_gate.load_slo(slo_path)


def test_load_slo_rejects_unknown_profile(slo_path: Path) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"][0]["profiles"] = ["slow"]
    _write(slo_path, data)
    with pytest.raises(ValueError, match="未知档位"):
        run_gate.load_slo(slo_path)


def test_load_slo_rejects_negative_jitter_tolerance(slo_path: Path) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"][0]["jitter_abs_tolerance"] = -1
    _write(slo_path, data)
    with pytest.raises(ValueError, match="jitter_abs_tolerance"):
        run_gate.load_slo(slo_path)


# ------------------------------------------------------------------ 判定逻辑
def _repeats(low_p99: float, normal_ops: float) -> list[dict[str, dict[str, float]]]:
    return [
        {
            "low_latency": {"evaluate": {"p99_ms": low_p99}},
            "normal": {"durable_concurrent": {"ops_per_s": normal_ops}},
        }
    ]


def test_evaluate_metrics_pass_and_direction() -> None:
    results = run_gate.evaluate_metrics(SLO_FIXTURE, _repeats(1.5, 80.0), "full", 30.0)
    assert [item.status for item in results] == ["PASS", "PASS"]
    assert results[0].headroom == pytest.approx(1.33, abs=0.01)
    assert results[1].headroom == pytest.approx(1.6, abs=0.01)


def test_evaluate_metrics_detects_max_and_min_failures() -> None:
    results = run_gate.evaluate_metrics(SLO_FIXTURE, _repeats(3.0, 10.0), "full", 30.0)
    assert [item.status for item in results] == ["FAIL", "FAIL"]
    summary = run_gate.summarize(results)
    assert summary["strict_failures"] == ["t.low.p99", "t.normal.ops"]


def test_evaluate_metrics_skips_disabled_suite() -> None:
    results = run_gate.evaluate_metrics(SLO_FIXTURE, _repeats(1.5, 80.0), "full", 30.0)
    assert all(item.suite != "redis" for item in results)


def test_evaluate_metrics_marks_missing_path_as_failure() -> None:
    slo = json.loads(json.dumps(SLO_FIXTURE))
    slo["metrics"][0]["path"] = "evaluate.nope"
    results = run_gate.evaluate_metrics(slo, _repeats(1.5, 80.0), "full", 30.0)
    assert results[0].status == "FAIL"
    assert "指标缺失" in results[0].detail


def test_evaluate_metrics_skips_explicitly_skipped_suite() -> None:
    slo = json.loads(json.dumps(SLO_FIXTURE))
    slo["metrics"] = [slo["metrics"][2]]
    repeats = [{"redis": {"skipped": True, "reason": "no url"}}]
    results = run_gate.evaluate_metrics(slo, repeats, "full", 30.0)
    assert results[0].status == "SKIP"


def test_zero_measurement_for_max_direction_fails() -> None:
    results = run_gate.evaluate_metrics(SLO_FIXTURE, _repeats(0.0, 80.0), "full", 30.0)
    assert results[0].status == "FAIL"
    assert "未采到样本" in results[0].detail


def test_jitter_uses_deviation_from_median() -> None:
    repeats = [
        {"low_latency": {"evaluate": {"p99_ms": 1.0}}},
        {"low_latency": {"evaluate": {"p99_ms": 2.0}}},
    ]
    results = run_gate.evaluate_metrics(SLO_FIXTURE, repeats, "full", 30.0)
    assert results[0].value == 1.5
    assert results[0].jitter_pct == pytest.approx(33.3, abs=0.1)
    summary = run_gate.summarize(results)
    assert summary["strict_failures"] == []
    assert any("抖动" in item for item in summary["jitter_failures"])


def test_jitter_under_limit_passes() -> None:
    repeats = [
        {"low_latency": {"evaluate": {"p99_ms": 1.0}}},
        {"low_latency": {"evaluate": {"p99_ms": 1.2}}},
    ]
    results = run_gate.evaluate_metrics(SLO_FIXTURE, repeats, "full", 30.0)
    assert results[0].jitter_pct == pytest.approx(9.1, abs=0.1)
    assert run_gate.summarize(results)["strict_failures"] == []


def test_jitter_absolute_tolerance_suppresses_relative_noise() -> None:
    slo = json.loads(json.dumps(SLO_FIXTURE))
    slo["metrics"][0]["jitter_abs_tolerance"] = 0.0005
    repeats = [
        {"low_latency": {"evaluate": {"p99_ms": 0.0002}}},
        {"low_latency": {"evaluate": {"p99_ms": 0.0004}}},
    ]
    results = run_gate.evaluate_metrics(slo, repeats, "full", 30.0)
    assert results[0].jitter_pct == pytest.approx(33.3, abs=0.1)
    assert results[0].jitter_exceeded is False
    assert "噪声底" in results[0].detail
    assert run_gate.summarize(results)["jitter_failures"] == []


def test_jitter_failure_does_not_affect_threshold_status() -> None:
    repeats = [
        {"low_latency": {"evaluate": {"p99_ms": 1.0}}},
        {"low_latency": {"evaluate": {"p99_ms": 2.0}}},
    ]
    results = run_gate.evaluate_metrics(SLO_FIXTURE, repeats, "full", 30.0)
    summary = run_gate.summarize(results)
    assert summary["counts"]["FAIL"] == 0
    assert summary["strict_failures"] == []
    assert summary["jitter_failures"] != []


def test_boundary_errors_detected_but_known_behaviour_ignored() -> None:
    assert (
        run_gate.boundary_failures(
            {
                "stale_snapshot": {"decisions": 1, "note": "已知缺陷"},
            }
        )
        == []
    )
    assert run_gate.boundary_failures(
        {
            "queue_full": {"error": "RuntimeError: boom"},
        }
    ) == ["queue_full: RuntimeError: boom"]


# ------------------------------------------------------------------ 基线回填
def _gate_payload(values: dict[str, float | None]) -> dict[str, object]:
    return {
        "context": {"profile": "full", "repeat": 3},
        "env": {"python": "3.10"},
        "metrics": [
            {"metric_id": metric_id, "value": value}
            for metric_id, value in values.items()
        ],
    }


def test_write_baseline_updates_value_but_keeps_threshold(
    slo_path: Path,
) -> None:
    payload = _gate_payload(
        {"t.low.p99": 1.5, "t.normal.ops": 80.0, "t.redis.p99": 1.0}
    )
    slo = run_gate.load_slo(slo_path)
    changes = run_gate.write_baseline(slo, payload, slo_path)
    assert len(changes) == 3
    reloaded = run_gate.load_slo(slo_path)
    assert reloaded["metrics"][0]["baseline"] == 1.5
    assert reloaded["metrics"][0]["threshold"] == 2.0
    assert reloaded["baseline_protocol"] == {"profile": "full", "repeat": 3}
    assert reloaded["baseline_env"] == {"python": "3.10"}
    assert reloaded["baseline_measured_at"]


def test_write_baseline_refuses_null_value(slo_path: Path) -> None:
    payload = _gate_payload(
        {"t.low.p99": None, "t.normal.ops": 80.0, "t.redis.p99": 1.0}
    )
    slo = run_gate.load_slo(slo_path)
    with pytest.raises(ValueError, match="拒绝写入基线"):
        run_gate.write_baseline(slo, payload, slo_path)


def test_write_baseline_refuses_missing_metric(slo_path: Path) -> None:
    payload = _gate_payload({"t.low.p99": 1.5})
    slo = run_gate.load_slo(slo_path)
    with pytest.raises(ValueError, match="缺少指标"):
        run_gate.write_baseline(slo, payload, slo_path)


def test_write_baseline_refuses_unknown_metric(slo_path: Path) -> None:
    payload = _gate_payload({"t.unknown": 1.0})
    slo = run_gate.load_slo(slo_path)
    with pytest.raises(ValueError, match="未定义"):
        run_gate.write_baseline(slo, payload, slo_path)


# ------------------------------------------------------------------ 采样异常
def test_measurement_errors_collects_all_rounds() -> None:
    repeats = [
        {"low_latency": {"sse_errors": ["boom"], "interference_errors": []}},
        {"normal": {"load_errors": ["reset"]}},
    ]
    assert run_gate.measurement_errors(repeats) == [
        "round1 low_latency.sse_errors: boom",
        "round2 normal.load_errors: reset",
    ]


def test_private_api_contract_used_by_audit() -> None:
    """审计脚本依赖这些内部符号；生产代码改名时必须立即失败。"""
    pytest.importorskip("redis")
    from task_engine.business.trading.feed import RedisTickFeed
    from task_engine.core.extensions import RouteRegistry
    from task_engine.network.http.api_server import APIServer

    assert callable(getattr(RedisTickFeed, "_handle", None))
    assert callable(getattr(RedisTickFeed, "_recover_snapshots", None))
    assert hasattr(APIServer(services=[], port=0, auth_token=""), "_actual_port")
    assert hasattr(RouteRegistry(), "_routes")


# ------------------------------------------------------------------ 端到端
def test_cli_report_only_returns_zero(
    measurement_dir: Path, slo_path: Path, tmp_path: Path
) -> None:
    out = tmp_path / "gate.json"
    code = run_gate.main(
        [
            "--from",
            str(measurement_dir),
            "--slo",
            str(slo_path),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    payload = json.loads(out.read_text(encoding="utf-8"))
    assert payload["context"]["mode"] == "report-only"
    assert len(payload["metrics"]) == 2


def test_cli_strict_fails_on_threshold(measurement_dir: Path, slo_path: Path) -> None:
    _write(measurement_dir / "low_latency.json", {"evaluate": {"p99_ms": 9.0}})
    assert (
        run_gate.main(
            [
                "--from",
                str(measurement_dir),
                "--slo",
                str(slo_path),
            ]
        )
        == 0
    )
    assert (
        run_gate.main(
            [
                "--from",
                str(measurement_dir),
                "--slo",
                str(slo_path),
                "--strict",
            ]
        )
        == 1
    )


def test_cli_strict_fails_on_missing_metric(
    measurement_dir: Path, slo_path: Path
) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"][0]["path"] = "evaluate.nope"
    _write(slo_path, data)
    assert (
        run_gate.main(
            [
                "--from",
                str(measurement_dir),
                "--slo",
                str(slo_path),
                "--strict",
            ]
        )
        == 1
    )


def test_cli_returns_two_when_measurements_missing(
    tmp_path: Path, slo_path: Path
) -> None:
    assert (
        run_gate.main(
            [
                "--from",
                str(tmp_path),
                "--slo",
                str(slo_path),
            ]
        )
        == 2
    )


def test_cli_strict_jitter_is_noop_without_repeat(
    measurement_dir: Path, slo_path: Path
) -> None:
    # --from 只加载一轮，没有抖动可言，--strict-jitter 不应误判
    assert (
        run_gate.main(
            [
                "--from",
                str(measurement_dir),
                "--slo",
                str(slo_path),
                "--strict",
                "--strict-jitter",
            ]
        )
        == 0
    )


def test_cli_forbid_skip_rejects_unmeasured_financial_path(
    measurement_dir: Path, slo_path: Path
) -> None:
    _write(measurement_dir / "redis.json", {"skipped": True, "reason": "no url"})
    args = [
        "--from",
        str(measurement_dir),
        "--slo",
        str(slo_path),
        "--with-redis",
    ]
    assert run_gate.main(args) == 0
    assert run_gate.main([*args, "--forbid-skip"]) == 1


def test_cli_strict_blocks_enabled_env_gated_failure(
    measurement_dir: Path, slo_path: Path
) -> None:
    data = json.loads(slo_path.read_text(encoding="utf-8"))
    data["metrics"] = [data["metrics"][2]]
    _write(slo_path, data)
    _write(measurement_dir / "redis.json", {"feed": {"latency": {"p99_ms": 9.0}}})
    args = [
        "--from",
        str(measurement_dir),
        "--slo",
        str(slo_path),
        "--with-redis",
        "--strict",
    ]
    assert run_gate.main(args) == 1
