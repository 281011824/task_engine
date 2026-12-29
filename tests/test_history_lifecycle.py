from __future__ import annotations

from pathlib import Path

import pytest
from task_engine.core.history import RunHistoryStore


def _record(store: RunHistoryStore) -> None:
    store.record(
        "svc",
        ok=True,
        started_at="2026-12-29T00:00:00Z",
        finished_at="2026-12-29T00:00:01Z",
        elapsed_ms=1000.0,
        result={"ok": True},
    )


def test_from_env_reopens_after_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "history.db"
    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", str(db))
    first = RunHistoryStore.from_env()
    assert first is not None
    _record(first)
    first.close()
    assert first.closed is True

    second = RunHistoryStore.from_env()
    assert second is not None
    assert second is not first
    assert second.closed is False
    assert second.stats("svc")["runs"] == 1
    second.close(evict=True)


def test_context_manager_evicts_closed_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "history_ctx.db"
    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", str(db))
    with RunHistoryStore.from_env() as store:
        assert store is not None
        _record(store)

    reopened = RunHistoryStore.from_env()
    assert reopened is not None
    assert reopened is not store
    assert reopened.stats("svc")["runs"] == 1
    reopened.close(evict=True)


def test_closed_store_rejects_operations(tmp_path: Path) -> None:
    store = RunHistoryStore(tmp_path / "closed.db")
    store.close()
    store.close()  # 幂等
    with pytest.raises(RuntimeError, match="closed"):
        store.stats()
    with pytest.raises(RuntimeError, match="closed"):
        store.recent()
    with pytest.raises(RuntimeError, match="closed"):
        store.last_result("svc")


def test_concurrent_from_env_returns_same_live_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    db = tmp_path / "history_threads.db"
    monkeypatch.setenv("TASK_ENGINE_HISTORY_DB", str(db))
    results: list[RunHistoryStore] = []
    lock = threading.Lock()

    def worker() -> None:
        store = RunHistoryStore.from_env()
        assert store is not None
        with lock:
            results.append(store)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    try:
        assert len({id(item) for item in results}) == 1
        assert results[0].closed is False
    finally:
        results[0].close(evict=True)
