from __future__ import annotations

from pathlib import Path

import pytest
from task_engine.tasks.network_task import validate_fetch_url


@pytest.mark.parametrize(
    "url",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "ftp://example.com/file",
        "https://",
        "https://user:pass@example.com/",
        "http://user@example.com/",
    ],
)
def test_validate_fetch_url_rejects_unsafe_inputs(url: str) -> None:
    with pytest.raises(ValueError):
        validate_fetch_url(url)


def test_validate_fetch_url_accepts_http_and_https() -> None:
    assert (
        validate_fetch_url(" https://example.com/path ") == "https://example.com/path"
    )
    assert validate_fetch_url("http://127.0.0.1:8766/ready") == (
        "http://127.0.0.1:8766/ready"
    )


def test_monitor_rejects_non_http_base() -> None:
    from scripts.monitor import fetch

    assert "error" in fetch("/health", base="file:///tmp")


def test_db_maintenance_rejects_unknown_checkpoint_mode(tmp_path: Path) -> None:
    from scripts.db_maintenance import checkpoint

    with pytest.raises(ValueError, match="unsupported wal_checkpoint mode"):
        checkpoint(tmp_path / "missing.db", "drop table")
