"""资源脚手架：一条命令生成可被 task_engine 直接加载的 project / module / task。

对外入口（推荐走引擎 CLI）::

    python cli.py create project --name demo   # 独立进程运行
    python cli.py create module  --name demo   # 依附引擎现有进程
    python cli.py create task    --name demo   # 内置引擎，载体动态决策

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
