from __future__ import annotations

from pathlib import Path

from scripts.quality_gate import junit_summary


def test_junit_summary_counts_results_and_skip_reasons(tmp_path: Path) -> None:
    report = tmp_path / "junit.xml"
    report.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuites><testsuite tests="4">
  <testcase classname="a" name="ok"/>
  <testcase classname="a" name="bad"><failure message="x"/></testcase>
  <testcase classname="a" name="err"><error message="y"/></testcase>
  <testcase classname="b" name="skip"><skipped message="missing redis"/></testcase>
</testsuite></testsuites>
""",
        encoding="utf-8",
    )
    summary = junit_summary(report)
    assert summary["total"] == 4
    assert summary["passed"] == 1
    assert summary["failed"] == 1
    assert summary["errors"] == 1
    assert summary["skipped"] == 1
    assert summary["skip_reasons"] == {"missing redis": 1}
    assert set(summary["environment"]) == {"redis", "audit_redis"}
