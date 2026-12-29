from __future__ import annotations

import pytest

from scripts.bench_jobqueue_sqlite import run_benchmark


def test_sqlite_benchmark_is_conditional_and_reproducible() -> None:
    result = run_benchmark(ops=8, retries=1)
    assert result["schema"] == "task_engine.sqlite_queue_benchmark"
    assert result["parameters"] == {
        "ops": 8,
        "runs": 1,
        "journal_mode": "WAL",
    }
    assert result["environment"]["sqlite"]
    assert result["environment"]["python"]
    assert result["runs"][0]["claimed"] == 8.0
    assert result["runs"][0]["enqueue_ops_per_second"] > 0
    assert "single-host" in result["conclusion_scope"]


@pytest.mark.parametrize("bad_ops", [0, -1, True])
def test_sqlite_benchmark_rejects_invalid_ops(bad_ops: int) -> None:
    with pytest.raises(ValueError, match="ops"):
        run_benchmark(ops=bad_ops, retries=0)
