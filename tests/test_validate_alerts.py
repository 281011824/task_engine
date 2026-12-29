from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from scripts.validate_alerts import EXPECTED_ALERTS, validate_alerts_text


def test_alert_validator_accepts_repository_example() -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts/deploy/alerts.yml.example").read_text(encoding="utf-8")
    assert validate_alerts_text(text) == []


def test_alert_validator_rejects_tabs_missing_fields_dupes_unknown_metric() -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / "scripts/deploy/alerts.yml.example").read_text(encoding="utf-8")
    bad = "\t" + text.replace("TaskEngineDown", "TaskEngineDown", 1)
    errors = validate_alerts_text(bad)
    assert any("tab" in error for error in errors)

    broken = text.replace("runbook:", "runbook_missing:", 1)
    assert any(
        "missing field runbook:" in error for error in validate_alerts_text(broken)
    )

    duplicate = text.replace("TaskEngineNotReady", "TaskEngineDown")
    assert any("duplicate" in error for error in validate_alerts_text(duplicate))

    bad_metric = text.replace("up{", "foo_metric{", 1)
    assert any(
        "expr" in error or "unexpected" in error
        for error in validate_alerts_text(bad_metric)
    )
    assert len(EXPECTED_ALERTS) == 12


def test_alert_validator_cli_fails_on_structural_error(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    broken = tmp_path / "alerts.yml"
    text = (root / "scripts/deploy/alerts.yml.example").read_text(encoding="utf-8")
    broken.write_text(text.replace("TaskEngineDown", "Duplicate", 1), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(root / "scripts/validate_alerts.py"), str(broken)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 1
    assert "ERROR" in completed.stderr
