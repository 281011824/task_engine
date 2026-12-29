from __future__ import annotations

import pytest
from task_engine.core.registry import optional_task_module_enabled


def test_video_samples_requires_explicit_env_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TASK_ENGINE_ENABLE_VIDEO_SAMPLES", raising=False)
    assert optional_task_module_enabled("video_samples") is False
    monkeypatch.setenv("TASK_ENGINE_ENABLE_VIDEO_SAMPLES", "1")
    assert optional_task_module_enabled("video_samples") is True
    assert optional_task_module_enabled("hello_world") is True
