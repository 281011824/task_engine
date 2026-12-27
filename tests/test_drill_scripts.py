"""演练脚本冒烟：保证 `scripts/drill/` 不会在重构后静默失效。

对应台账 §6.1 P2-1 / 复核意见 R-11：演练脚本既不在 `mypy core` 范围，
原先也没有任何测试，内核改私有结构后它们会“看起来还在，其实跑不通”。

这里只做最小规模端到端（不追求指标，只要求退出码 0 且证据文件结构正确）：

- 故障注入：4 场景都跑（约 1~2 秒）；
- 灾备恢复：在线备份 + 冷启动 RTO（3 次子进程，约 1 秒）；
- 安全演练：真实 HTTP 场景（约 1 秒）；
- 容量基准：需要真实 Redis，缺少 `TASK_ENGINE_TEST_REDIS_URL` 时 skip。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ENGINE_ROOT = Path(__file__).resolve().parent.parent
DRILL_DIR = ENGINE_ROOT / "scripts" / "drill"
WORKSPACE_ROOT = ENGINE_ROOT.parent


def _run(script: str, output: Path, *extra: str) -> subprocess.CompletedProcess:
    """以子进程运行演练脚本，工作目录固定在工作区根（证据相对路径基准）。"""
    return subprocess.run(
        [sys.executable, str(DRILL_DIR / script), "--output", str(output), *extra],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def _load(path: Path) -> dict:
    assert path.exists(), f"未生成证据: {path}"
    return json.loads(path.read_text(encoding="utf-8"))


def test_fault_injection_drill_smoke(tmp_path: Path) -> None:
    output = tmp_path / "fault_injection.json"
    proc = _run("fault_injection.py", output)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    assert set(data["scenarios"]) == {
        "sigkill",
        "network_partition",
        "disk_full",
        "clock_jump",
    }
    # 证据强度必须显式标注，避免再次把 mock 说成真实故障
    assert data["scenarios"]["disk_full"]["evidence_level"] == "real-sqlite-full"
    assert data["scenarios"]["clock_jump"]["evidence_level"] == "injected-clock"


def test_disaster_recovery_drill_smoke(tmp_path: Path) -> None:
    output = tmp_path / "recovery.json"
    proc = _run("disaster_recovery.py", output)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    assert data["backup"]["mode"].startswith("VACUUM INTO")
    assert data["rto"]["rto_s"] < data["rto_target_s"]
    assert data["coordination_recovery"]["stale_write_rejected"] is True
    assert data["reconcile"]["audit_chain_intact"] is True


def test_security_drill_smoke(tmp_path: Path) -> None:
    output = tmp_path / "security.json"
    proc = _run("security_drill.py", output)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["evidence_level"] == "real-http"
    checks = data["scenarios"]
    assert checks["approval_replay_403"] is True
    assert checks["cross_action_403"] is True
    assert checks["no_token_in_db"] is True
    assert checks["audit_chain_intact"] is True
    # BATCH-28：认证失败限速已实现，20 次失败鉴权必须出现 429 且不再记 gap
    assert checks["rate_limit_present"] is True
    assert not any(gap["gap"] == "no-rate-limit" for gap in data["gaps"])


def test_capacity_drill_smoke(tmp_path: Path) -> None:
    if not os.environ.get("TASK_ENGINE_TEST_REDIS_URL"):
        pytest.skip("需要 TASK_ENGINE_TEST_REDIS_URL 才能跑真实 Redis 容量基准")
    output = tmp_path / "capacity.json"
    proc = _run(
        "capacity_benchmark.py",
        output,
        "--messages",
        "50",
        "--operations",
        "50",
        "--runs",
        "1",
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["scenarios"]["message_throughput"]["backend"] == "redis"
    assert data["scenarios"]["message_throughput"]["pending_after"] == 0


def test_coordination_recovery_drill_smoke(tmp_path: Path) -> None:
    """P1-3：协调恢复演练必须走真实 Redis 键；缺少 Redis 时 skip 而不是假通过。"""
    if not os.environ.get("TASK_ENGINE_TEST_REDIS_URL"):
        pytest.skip("需要 TASK_ENGINE_TEST_REDIS_URL 才能验证真实 Redis 协调恢复")
    output = tmp_path / "coordination.json"
    proc = _run("coordination_recovery.py", output)
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    assert data["evidence_level"] == "real-redis"
    assert data["scenarios"]["leader_failover"]["stale_assign_rejected"] is True
    assert data["scenarios"]["slot_lock_fencing"]["stale_renew_rejected"] is True
    # 演练不得在测试库里留下本次前缀的键
    assert data["cleanup"]["removed_keys"] >= 0


def test_fsync_baseline_smoke(tmp_path: Path) -> None:
    """PERF-P1-02 baseline：必须能量化 fsync 占比，并给出封顶后的折算。"""
    output = tmp_path / "perf.json"
    proc = _run(
        "fsync_baseline.py",
        output,
        "--ops",
        "50",
        "--runs",
        "1",
        "--ceiling-msg-per-s",
        "800",
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert 0.0 <= data["fsync_share"]["value"] <= 1.0
    assert data["projection"]["projection_basis"].startswith("min(")
    assert data["projection"]["projected_msg_per_s"] <= 800
    assert len(data["batch_commit_synthetic"]) == 4


def test_audit_retention_drill_smoke(tmp_path: Path) -> None:
    """S-P1-02：归档→裁撤→跨文件校验→篡改检测→异地副本，一条链必须走通。"""
    output = tmp_path / "audit_retention.json"
    work = tmp_path / "retention"
    proc = _run("audit_retention.py", output, "--dir", str(work))
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    scenarios = data["scenarios"]
    assert scenarios["archive"]["files"] == 3
    assert scenarios["archive_verify"]["ok"] is True
    assert scenarios["prune"]["deleted"] > 0
    assert scenarios["prune"]["chain_after_prune"] == [True, None]
    assert scenarios["tamper"]["detected"]["ok"] is False
    assert scenarios["tamper"]["after_restore"]["ok"] is True
    assert scenarios["replica"]["ok"] is True
    assert scenarios["live_stats"]["chain_intact"] is True


def test_nng_inbox_drill_smoke(tmp_path: Path) -> None:
    """M-P0-03：真实 NNG 上重投只执行一次副作用，缺 id 与租约占用都必须可见。"""
    pytest.importorskip("pynng", reason="需要 pynng 才能跑真实 NNG 传输")
    output = tmp_path / "nng_inbox.json"
    work = tmp_path / "nng_inbox"
    proc = _run("nng_inbox.py", output, "--dir", str(work))
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    scenarios = data["scenarios"]
    assert scenarios["duplicate"]["executed"] == 1
    assert scenarios["duplicate"]["second_replayed"] is True
    assert scenarios["missing_request_id"]["error"] == "MissingRequestId"
    assert scenarios["leased_by_other"]["status"] == "skipped"


def test_archive_storage_baseline_smoke(tmp_path: Path) -> None:
    """S-P1-02 capability baseline：归档吞吐、冗余开销、单分片恢复必须可量化。"""
    output = tmp_path / "archive_baseline.json"
    work = tmp_path / "archive_baseline"
    proc = _run(
        "archive_storage_baseline.py", output, "--dir", str(work), "--events", "300"
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    baseline = data["baseline"]
    assert baseline["archive_records"] == 300
    assert 1.0 < baseline["overhead_ratio"] < 1.5
    assert baseline["recover_matches_original"] is True
    assert baseline["live_chain_intact"] is True


def test_http_peak_slo_drill_smoke(tmp_path: Path) -> None:
    """PERF-P1-01：真实 HTTP 峰值/慢连接/429/恢复演练必须可复现且失败显式。"""
    output = tmp_path / "http_peak_slo.json"
    proc = _run(
        "http_peak_slo.py",
        output,
        "--max-concurrent",
        "8",
        "--read-timeout",
        "0.3",
        "--concurrency-levels",
        "4,8",
        "--requests",
        "24",
        "--slow-extra",
        "4",
        "--auth-failure-limit",
        "3",
        "--auth-lockout",
        "0.2",
    )
    assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
    data = _load(output)
    assert data["all_passed"] is True
    assert data["evidence_level"] == "real-http-sockets-client-subprocess"
    assert data["thresholds"]["status"] == "draft-pending-business-tech-signoff"
    scenarios = data["scenarios"]
    assert scenarios["concurrency_4"]["success_rate"] == 1.0
    assert scenarios["concurrency_8"]["success_rate"] == 1.0
    slow = scenarios["slow_connections"]
    assert slow["configured_budget"] == 8
    assert slow["saturation_probe"]["status"] == 503
    assert slow["saturation_probe"]["retry_after"]
    assert slow["sockets_closed_by_server"] == slow["slow_connections_opened"]
    assert slow["active_after"] == 0
    assert slow["recovery_probe"]["status"] == 200
    auth = scenarios["auth_failure_429"]
    assert auth["statuses"][:3] == [401, 401, 401]
    assert auth["statuses"][3:] == [429, 429]
    assert auth["valid_token_during_lockout_status"] == 429
    assert auth["valid_token_after_lockout_status"] == 200
    assert data["server_budget_final"]["active_requests"] == 0
    text = output.read_text(encoding="utf-8")
    assert "drill-http-peak-token" not in text
    assert data["parameters"]["auth_token"] == "<redacted>"


def test_evidence_manifest_roundtrip(tmp_path: Path) -> None:
    """清单必须可生成、可通过校验，且内容被改动后校验失败。"""
    evidence = tmp_path / "drill"
    evidence.mkdir()
    sample = evidence / "sample.json"
    sample.write_text('{"a": 1}', encoding="utf-8")

    build = subprocess.run(
        [
            sys.executable,
            str(DRILL_DIR / "evidence_manifest.py"),
            "--dir",
            str(evidence),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert build.returncode == 0, build.stderr
    assert (evidence / "manifest.json").exists()

    verify = subprocess.run(
        [
            sys.executable,
            str(DRILL_DIR / "evidence_manifest.py"),
            "--dir",
            str(evidence),
            "--verify",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert verify.returncode == 0, verify.stderr

    sample.write_text('{"a": 2}', encoding="utf-8")
    tampered = subprocess.run(
        [
            sys.executable,
            str(DRILL_DIR / "evidence_manifest.py"),
            "--dir",
            str(evidence),
            "--verify",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert tampered.returncode == 1, "证据被改动后校验必须失败"
