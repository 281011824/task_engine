"""外部任务子项目脚手架：一条命令生成可被 task_engine 直接加载的项目。

对外入口（推荐走引擎 CLI）::

    python cli.py new-project --init-config      # 写出带注释的配置模板
    python cli.py new-project --name demo        # 纯命令行参数
    python cli.py new-project --config project.cfg   # 配置文件 + 命令行覆盖

也可以直接::

    python -m task_engine.scaffold --name demo
"""

from __future__ import annotations

from .config_file import TEMPLATE, ConfigError, load_file, write_template
from .generator import GenerationResult, collect_files, generate
from .spec import MODE_STREAMING, MODE_TICK, MODES, ProjectSpec, ScaffoldError, validate

__all__ = [
    "MODE_STREAMING",
    "MODE_TICK",
    "MODES",
    "ConfigError",
    "GenerationResult",
    "ProjectSpec",
    "ScaffoldError",
    "TEMPLATE",
    "collect_files",
    "generate",
    "load_file",
    "validate",
    "write_template",
]
