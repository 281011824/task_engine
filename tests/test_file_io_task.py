from __future__ import annotations

import json
from pathlib import Path

import pytest
from task_engine.tasks.file_io_task import FileIOTask


def test_file_io_task_rotates_and_writes_utc_timestamp(tmp_path: Path) -> None:
    task = FileIOTask(log_dir=str(tmp_path), max_bytes=10)
    try:
        task.run_once()
        task.run_once()
        log_file = tmp_path / "events.jsonl"
        rotated = tmp_path / "events.log.1"
        assert log_file.exists()
        assert rotated.exists()
        lines = log_file.read_text(encoding="utf-8").splitlines()
        record = json.loads(lines[-1])
        assert record["seq"] == 2
        assert record["timestamp"].endswith("Z")
        assert task.last_result["seq"] == 2
    finally:
        task.stop()


@pytest.mark.parametrize("bad", [0, -1, True, "10"])
def test_file_io_task_rejects_invalid_max_bytes(tmp_path: Path, bad: object) -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        FileIOTask(log_dir=str(tmp_path), max_bytes=bad)  # type: ignore[arg-type]
