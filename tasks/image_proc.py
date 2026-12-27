"""任务 10 — 自定义子模块接入示例：调用 image_proc 图像处理流水线。

演示「自定义业务代码（image_proc）+ 引擎任务壳（本文件）」的分层方式：
业务逻辑不依赖 task_engine，任务壳只负责参数契约、周期调度与结果上报。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from image_proc import ensure_sample_image, run_pipeline

from task_engine import TaskParams, ThreadService


@dataclass(frozen=True)
class ImageProcParams(TaskParams):
    """image_proc 的可调参数；非法值在构造/注册阶段直接报错。"""

    input_path: str | None = None
    output_dir: str = "task_io_logs/image_proc"
    threshold: int | None = None
    min_area: int = 30
    interval: float = 15.0

    def __post_init__(self) -> None:
        if not self.output_dir:
            raise ValueError("output_dir must not be empty")
        if self.interval <= 0:
            raise ValueError(f"interval must be > 0, got {self.interval}")
        if self.min_area < 1:
            raise ValueError(f"min_area must be >= 1, got {self.min_area}")
        if self.threshold is not None and not 0 <= self.threshold <= 255:
            raise ValueError(f"threshold must be in [0, 255], got {self.threshold}")


class ImageProcTask(ThreadService):
    """周期性执行「灰度化 → 阈值化 → 连通域分割」，统计结果写入 last_result。"""

    name = "image_proc"
    # 允许通过 CLI / APIServer 按类路径动态注册与一次性执行
    remote_invocable = True
    # 构造参数按 dataclass 契约校验（未知参数 / 类型错误 → 400）
    params_schema = ImageProcParams

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        params = self.params
        if not isinstance(params, ImageProcParams):
            raise TypeError("image_proc requires params_schema=ImageProcParams")
        # 未指定输入时使用确定性示例图（首次运行自动生成）
        self._input = (
            Path(params.input_path) if params.input_path else ensure_sample_image()
        )
        self._output = Path(params.output_dir)
        self._threshold = params.threshold
        self._min_area = params.min_area
        self._interval = params.interval

    def run_once(self) -> dict[str, object]:
        result = run_pipeline(
            self._input,
            self._output,
            threshold=self._threshold,
            min_area=self._min_area,
        )
        payload: dict[str, object] = dict(result.to_dict())
        self.last_result = payload
        self.logger.info(
            "image_proc: %dx%d threshold=%d(%s) regions=%d (%.1fms)",
            result.width,
            result.height,
            result.threshold,
            result.threshold_method,
            result.region_count,
            result.elapsed_ms,
        )
        return payload

    def idle_seconds(self) -> float:
        return self._interval
