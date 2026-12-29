from __future__ import annotations

import logging
import threading

import pytest
import task_engine.common.logging_utils as logging_utils


def test_install_log_context_factory_is_thread_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    monkeypatch.setattr(logging_utils, "_FACTORY_INSTALLED", False)
    monkeypatch.setattr(
        logging_utils.logging,
        "setLogRecordFactory",
        lambda factory: calls.append(factory),
    )
    barrier = threading.Barrier(8)
    workers = [
        threading.Thread(
            target=lambda: (barrier.wait(), logging_utils.install_log_context_factory())
        )
        for _ in range(8)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert len(calls) == 1
    assert logging.getLogRecordFactory() is not None
