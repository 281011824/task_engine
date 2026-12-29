"""统一质量门禁的退出码与 CI fail-closed 回归。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

_GATE = Path(__file__).resolve().parent.parent / "scripts" / "quality_gate.py"
_WORKFLOW = (
    Path(__file__).resolve().parent.parent / ".github" / "workflows" / "audit-gate.yml"
)


def _load_gate():
    spec = importlib.util.spec_from_file_location("quality_gate_under_test", _GATE)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_junit(path: Path, classname: str) -> None:
    path.write_text(
        "<testsuite><testcase classname="
        f"'{classname}' name='test_dependency'>"
        "<skipped message='dependency unavailable'/></testcase></testsuite>",
        encoding="utf-8",
    )


def test_financial_skip_is_a_gate_failure(tmp_path: Path) -> None:
    gate = _load_gate()
    report = tmp_path / "junit.xml"
    _write_junit(report, "tests.test_inbox_contract")

    skipped = gate.unexpected_skips(report)

    assert len(skipped) == 1
    assert "tests.test_inbox_contract" in skipped[0]


def test_only_external_example_skip_is_exempt(tmp_path: Path) -> None:
    gate = _load_gate()
    report = tmp_path / "junit.xml"
    _write_junit(report, "tests.test_video_reference")

    assert gate.unexpected_skips(report) == []


def test_quality_gate_aggregates_failed_checks(monkeypatch) -> None:
    gate = _load_gate()
    monkeypatch.setenv("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    monkeypatch.setenv("AUDIT_REDIS_URL", "redis://localhost:6379/2")
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> int:
        calls.append(command)
        return int("ruff" in command and "check" in command)

    monkeypatch.setattr(gate, "_run", fake_run)
    monkeypatch.setattr(gate, "_run_pytest", lambda **kwargs: 0)

    assert gate.main([]) == 1
    assert len(calls) == 5


def test_quality_gate_blocks_format_drift(monkeypatch) -> None:
    gate = _load_gate()
    monkeypatch.setenv("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> int:
        calls.append(command)
        return int("format" in command)

    monkeypatch.setattr(gate, "_run", fake_run)
    monkeypatch.setattr(gate, "_run_pytest", lambda **kwargs: 0)

    assert gate.main([]) == 1
    assert any("format" in command and "--check" in command for command in calls)


def test_quality_gate_blocks_production_type_debt(monkeypatch) -> None:
    gate = _load_gate()
    monkeypatch.setenv("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    calls: list[list[str]] = []

    def fake_run(command: list[str]) -> int:
        calls.append(command)
        return int("--production" in command)

    monkeypatch.setattr(gate, "_run", fake_run)
    monkeypatch.setattr(gate, "_run_pytest", lambda **kwargs: 0)

    assert gate.main([]) == 1
    assert any("--production" in command for command in calls)


def test_quality_gate_requires_real_redis_before_running(monkeypatch) -> None:
    gate = _load_gate()
    monkeypatch.delenv("TASK_ENGINE_TEST_REDIS_URL", raising=False)
    monkeypatch.delenv("AUDIT_REDIS_URL", raising=False)
    monkeypatch.setattr(
        gate, "_run", lambda command: (_ for _ in ()).throw(AssertionError(command))
    )

    assert gate.main([]) == 2


def test_ci_has_one_fail_closed_aggregate_gate() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")

    assert "continue-on-error" not in workflow
    assert "python scripts/quality_gate.py" in workflow
    assert "needs: [quality, windows_portable, gate_perf, supply_chain]" in workflow
    assert "if: always()" in workflow
    assert "needs.quality.result" in workflow
    assert "needs.windows_portable.result" in workflow
    assert "needs.gate_perf.result" in workflow
    assert "needs.supply_chain.result" in workflow
    assert "--strict --strict-jitter --with-redis --forbid-skip --repeat 3" in workflow
    assert (
        '[[ "$QUALITY_RESULT" == "success" && "$PERF_RESULT" == "success" '
        '&& "$SUPPLY_RESULT" == "success" && "$WINDOWS_RESULT" == "success" ]]'
        in workflow
    )


def test_skip_reasons_are_classified_and_summarized(tmp_path: Path) -> None:
    gate = _load_gate()
    report = tmp_path / "junit.xml"
    report.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite tests="5">
  <testcase classname="tests.test_drill_scripts" name="nng">
    <skipped message="需要 pynng 才能跑真实 NNG 传输"/></testcase>
  <testcase classname="tests.test_order_stream_retention" name="redis">
    <skipped message="需要 TASK_ENGINE_TEST_REDIS_URL 才能验证真实 Redis 订单流归档裁剪"/></testcase>
  <testcase classname="tests.test_pytest_core" name="unix">
    <skipped message="AF_UNIX 仅 Unix 支持"/></testcase>
  <testcase classname="tests.test_other" name="misc">
    <skipped message="dependency unavailable"/></testcase>
</testsuite></testsuites>
""",
        encoding="utf-8",
    )

    assert gate.classify_skip_reason("需要 pynng 才能跑真实 NNG 传输") == (
        "optional_dependency:pynng"
    )
    assert (
        gate.classify_skip_reason("redis-py 未安装") == "optional_dependency:redis-py"
    )
    assert gate.classify_skip_reason("dependency unavailable") == "other"
    assert gate.missing_dependency_summary(report) == {
        "missing_env:TASK_ENGINE_TEST_REDIS_URL": 1,
        "optional_dependency:pynng": 1,
        "other": 1,
        "platform:non_unix": 1,
    }

    strict = gate.unexpected_skips(report)
    assert len(strict) == 4
    reduced = gate.unexpected_skips(report, allow_optional_dependencies=True)
    assert len(reduced) == 3
    assert all("pynng" not in item for item in reduced)


def test_quality_gate_reduced_mode_is_explicit_only(monkeypatch) -> None:
    gate = _load_gate()
    monkeypatch.setenv("TASK_ENGINE_TEST_REDIS_URL", "redis://localhost:6379/2")
    seen: list[dict[str, object]] = []

    def fake_pytest(**kwargs: object) -> int:
        seen.append(dict(kwargs))
        return 0

    monkeypatch.setattr(gate, "_run", lambda command: 0)
    monkeypatch.setattr(gate, "_run_pytest", fake_pytest)

    assert gate.main([]) == 0
    assert seen[-1] == {"allow_optional_dependencies": False}
    assert gate.main(["--allow-optional-skips"]) == 0
    assert seen[-1] == {"allow_optional_dependencies": True}


def test_windows_job_runs_production_type_gate() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    assert "Run production type gate on Windows" in workflow
    assert 'PYTHONUTF8: "1"' in workflow
    assert "python scripts/type_gate.py --production" in workflow


def test_quality_job_checks_doctor() -> None:
    workflow = _WORKFLOW.read_text(encoding="utf-8")
    assert "python cli.py doctor --skip-ports --json" in workflow
