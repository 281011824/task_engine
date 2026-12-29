"""外部定义、内部引用：把 ``video_samples`` 里定义的任务拉进引擎默认任务包。

分工很明确：

* **业务定义在引擎之外** —— ``video_samples/tasks/*.py`` 是独立子项目，
  采集、灰度、分发、健康判定都在它自己的包里，可单独 ``python -m video_samples`` 运行；
* **引擎只做引用** —— 本模块薄薄继承一层，让 ``discover_services("task_engine.tasks")``
  能按本模块发现它们；``name`` / ``params_schema`` / ``execution`` 全部继承，
  **一行业务逻辑都不复制**。

为什么不能直接 ``from ... import CameraTask`` 了事：引擎按
``obj.__module__ == 模块名`` 判定任务归属（防止 ``__init__.py`` 误 import 造成漏发现），
原样导入的类 ``__module__`` 仍指向 ``video_samples.tasks.camera_task``，不会被发现。
继承一层既保留了「定义在外部」，又让归属落到本模块。

启用方式：

* 默认**不加载**这 4 个样例任务，避免生产进程默认引入演示负载；
* 需要时显式设置 ``TASK_ENGINE_ENABLE_VIDEO_SAMPLES=1``（或继续直接
  ``from task_engine.tasks import video_samples`` 使用桥接类）；
* 需要 ``/video/*`` 页面与 ``--video-*`` 参数时，追加
  ``--extension video_samples.tasks.extension``；
* 不想加载时无需额外配置；也可用 ``--only`` 过滤。
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)

try:
    from video_samples.tasks.camera_task import CameraTask as _ExternalCameraTask
    from video_samples.tasks.display_task import DisplayTask as _ExternalDisplayTask
    from video_samples.tasks.grayscale_task import (
        GrayscaleTask as _ExternalGrayscaleTask,
    )
    from video_samples.tasks.reporter_task import (
        PipelineReporterTask as _ExternalReporterTask,
    )
except ImportError as exc:  # pragma: no cover - 依赖外部子项目是否在 sys.path 上
    # 先写一条 ERROR 再抛：引擎的发现器会跳过导入失败的模块，
    # 但启动日志里必须留下「为什么少了这组任务」的明确原因。
    log.error("引用外部任务包 video_samples 失败，这组任务不会加载：%s", exc)
    raise


class CameraTask(_ExternalCameraTask):
    """引用 ``video_samples.tasks.camera_task.CameraTask``（采集 → video.raw）。"""


class GrayscaleTask(_ExternalGrayscaleTask):
    """引用 ``video_samples.tasks.grayscale_task.GrayscaleTask``（raw → gray）。"""


class DisplayTask(_ExternalDisplayTask):
    """引用 ``video_samples.tasks.display_task.DisplayTask``（两路帧 → 分发中心）。"""


class PipelineReporterTask(_ExternalReporterTask):
    """引用 ``video_samples.tasks.reporter_task.PipelineReporterTask``（健康观察者）。"""


_REFERENCED = (CameraTask, GrayscaleTask, DisplayTask, PipelineReporterTask)
# DEBUG 级别：热注册表会用别名模块再执行一次本文件，INFO 会重复刷屏；
# 「引用是否生效」看引擎启动日志里的 Discovered N services 就够了。
log.debug(
    "已引用外部任务定义 video_samples：%s",
    ", ".join(f"{cls.name}({cls.execution})" for cls in _REFERENCED),
)
