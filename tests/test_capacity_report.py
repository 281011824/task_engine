"""容量/演练汇总报告 scripts/capacity_report.py 的确定性、fail-loud 测试。"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.capacity_report import build_report, main, render_markdown


def _write(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_valid_set(root: Path, *, full_4h: bool = True) -> None:
    _write(
        root / "release" / "jobqueue_soak_smoke.json",
        {
            "profile": "4h" if full_4h else "smoke",
            "full_4h_soak_executed": full_4h,
            "executed_duration_seconds": 14400.0 if full_4h else 5.0,
            "all_passed": True,
            "growth_ok": True,
            "local_only": not full_4h,
        },
    )
    _write(
        root / "release" / "redis_catchup_smoke.json",
        {
            "all_passed": True,
            "pending_after": 0,
            "lag_after": 0,
            "local_only": True,
        },
    )
    _write(
        root / "release" / "job_retention_capacity_smoke.json",
        {"local_only": True, "dry_run": True, "applied": False},
    )
    _write(
        root / "drill" / "http_peak_slo.json",
        {
            "all_passed": True,
            "evidence_level": "real-http-sockets-client-subprocess",
            "checks": [{"name": "peak_p99", "passed": True}],
        },
    )
    _write(
        root / "drill" / "capacity.json",
        {
            "scenarios": {
                "message_throughput": {"throughput_msg_per_s": 296.5},
                "window_ledger_write": {"p95_ms": 6.1},
            }
        },
    )


def test_full_4h_valid_report_passes_and_is_deterministic(tmp_path: Path) -> None:
    _write_valid_set(tmp_path, full_4h=True)
    first = build_report(tmp_path)
    second = build_report(tmp_path)
    assert first == second
    assert first["ok"] is True
    assert first["errors"] == []
    assert first["real_cluster_validation"] == "not_performed"
    soak = next(item for item in first["sources"] if item["kind"] == "soak")
    assert soak["label"] == "4h"
    assert soak["is_full_4h"] is True
    serialized = json.dumps(first, ensure_ascii=False, indent=2, sort_keys=True)
    assert serialized == json.dumps(
        second, ensure_ascii=False, indent=2, sort_keys=True
    )


def test_smoke_soak_is_labelled_smoke_and_fails_validation(tmp_path: Path) -> None:
    _write_valid_set(tmp_path, full_4h=False)
    report = build_report(tmp_path)
    assert report["ok"] is False
    soak = next(item for item in report["sources"] if item["kind"] == "soak")
    assert soak["label"] == "smoke（非 4h）"
    assert soak["is_full_4h"] is False
    assert any("只能标注为 smoke" in error for error in report["errors"])
    assert "soak:not_full_4h" in report["gaps"]
    markdown = render_markdown(report)
    assert "smoke（非 4h）" in markdown
    assert "4h |" not in markdown


def test_missing_file_is_explicit_error(tmp_path: Path) -> None:
    _write_valid_set(tmp_path)
    (tmp_path / "drill" / "capacity.json").unlink()
    report = build_report(tmp_path)
    assert report["ok"] is False
    assert "缺少证据文件：drill/capacity.json" in report["errors"]
    assert "capacity_baseline:missing" in report["gaps"]


def test_malformed_json_is_explicit_error(tmp_path: Path) -> None:
    _write_valid_set(tmp_path)
    (tmp_path / "drill" / "capacity.json").write_text("{bad json", encoding="utf-8")
    report = build_report(tmp_path)
    assert report["ok"] is False
    assert any("读取/解析失败" in error for error in report["errors"])


def test_wrong_field_types_are_explicit_errors(tmp_path: Path) -> None:
    _write_valid_set(tmp_path)
    _write(
        tmp_path / "release" / "jobqueue_soak_smoke.json",
        {
            "profile": "4h",
            "full_4h_soak_executed": "yes",
            "executed_duration_seconds": 14400.0,
            "all_passed": True,
        },
    )
    report = build_report(tmp_path)
    assert report["ok"] is False
    assert any(
        "full_4h_soak_executed 必须是 bool" in error for error in report["errors"]
    )


def test_contradictory_full_4h_profile_and_failed_http_checks(tmp_path: Path) -> None:
    _write_valid_set(tmp_path, full_4h=True)
    _write(
        tmp_path / "release" / "jobqueue_soak_smoke.json",
        {
            "profile": "smoke",
            "full_4h_soak_executed": True,
            "executed_duration_seconds": 14400.0,
            "all_passed": True,
        },
    )
    _write(
        tmp_path / "drill" / "http_peak_slo.json",
        {
            "all_passed": True,
            "evidence_level": "real-http-sockets-client-subprocess",
            "checks": [{"name": "peak_p99", "passed": False}],
        },
    )
    report = build_report(tmp_path)
    assert report["ok"] is False
    assert any(
        "与 full_4h_soak_executed=true 矛盾" in error for error in report["errors"]
    )
    assert any("checks 存在失败项" in error for error in report["errors"])


def test_cli_writes_output_and_returns_nonzero_on_gap(tmp_path: Path) -> None:
    _write_valid_set(tmp_path, full_4h=False)
    output = tmp_path / "out" / "capacity_report.json"
    markdown = tmp_path / "out" / "capacity_report.md"
    code = main(
        [
            "--input-dir",
            str(tmp_path),
            "--output",
            str(output),
            "--markdown",
            str(markdown),
        ]
    )
    assert code == 1
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["schema"] == "task_engine.capacity_report.v1"
    assert payload["ok"] is False
    assert "smoke" in markdown.read_text(encoding="utf-8")
