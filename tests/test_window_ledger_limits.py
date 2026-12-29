from __future__ import annotations

from pathlib import Path

import pytest
from task_engine.core.scheduling import WindowLedger


@pytest.mark.parametrize("bad_limit", [-1, 0, True, "10", 1001])
def test_window_ledger_query_limits_fail_loud(
    tmp_path: Path, bad_limit: object
) -> None:
    ledger = WindowLedger(tmp_path / "windows.db")
    try:
        with pytest.raises(ValueError, match="limit must be an int"):
            ledger.pending_windows("task", limit=bad_limit)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="limit must be an int"):
            ledger.applied_windows("task", limit=bad_limit)  # type: ignore[arg-type]
    finally:
        ledger.close()


def test_window_ledger_static_applied_queries_filter_ranges(tmp_path: Path) -> None:
    ledger = WindowLedger(tmp_path / "windows2.db")
    try:
        assert ledger.pending_windows("task", limit=10) == []
        assert (
            ledger.applied_windows(
                "task", since="2026-01-01", until="2026-01-02", limit=10
            )
            == []
        )
        assert ledger.applied_windows("task", since="2026-01-01", limit=10) == []
        assert ledger.applied_windows("task", until="2026-01-02", limit=10) == []
        assert ledger.applied_windows("task", limit=10) == []
        assert ledger.prune_applied("2026-01-01", "task") == 0
    finally:
        ledger.close()
