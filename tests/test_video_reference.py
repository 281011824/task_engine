"""外部定义、内部引用：引擎默认任务包能发现并使用 video_samples 的任务定义。

只验证「引用关系」与「载体声明」，不启动任务、不碰摄像头硬件。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR.parent.parent) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR.parent.parent))

# video_samples 是引擎之外的样例项目（不在本仓库）；缺失时跳过而不是失败。
pytest.importorskip("video_samples")

from task_engine import construct_service  # noqa: E402
from task_engine.core.execution import THREAD, resolve_execution  # noqa: E402
from task_engine.core.registry import discover_services  # noqa: E402
from task_engine.tasks import video_samples as bridge  # noqa: E402
from video_samples.tasks.camera_task import CameraTask as ExternalCameraTask  # noqa: E402

EXPECTED = {
    "video_camera",
    "video_grayscale",
    "video_display",
    "video_reporter",
}


@pytest.fixture(autouse=True)
def _enable_video_samples(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TASK_ENGINE_ENABLE_VIDEO_SAMPLES", "1")


def test_referenced_tasks_are_discovered_in_default_package() -> None:
    names = {item.name for item in discover_services("task_engine.tasks")}

    assert EXPECTED <= names


def test_bridge_exposes_subclasses_not_aliases() -> None:
    """必须是子类：原样 import 的类 __module__ 在外部包，引擎不会发现。"""
    assert issubclass(bridge.CameraTask, ExternalCameraTask)
    assert bridge.CameraTask is not ExternalCameraTask
    assert bridge.CameraTask.__module__ == "task_engine.tasks.video_samples"


def test_streaming_tasks_declare_thread_carrier() -> None:
    for cls in (bridge.CameraTask, bridge.GrayscaleTask, bridge.DisplayTask):
        assert resolve_execution(cls) == THREAD
    # 观察者是同步周期任务：auto 解析为 thread
    assert resolve_execution(bridge.PipelineReporterTask) == THREAD


def test_referenced_tasks_can_be_constructed_by_engine() -> None:
    """引擎按构造器签名注入参数：引用层不能引入额外必填参数。"""
    descriptors = {item.name: item for item in discover_services("task_engine.tasks")}

    for name in EXPECTED:
        service = construct_service(descriptors[name])
        assert service.name == name
