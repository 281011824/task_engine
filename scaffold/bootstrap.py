"""``--init-config`` 写进待配置项目的就地生成入口。

目标：``cd`` 进空项目目录后直接 ``python3 scaffold.py`` 就能生成全部文件，
不用回到 task_engine 目录、也不用设 ``PYTHONPATH``。
"""

from __future__ import annotations

from pathlib import Path
from string import Template

BOOTSTRAP_NAME = "scaffold.py"

_TEMPLATE = Template(
    '''#!/usr/bin/env python3
"""就地生成项目脚手架：改好 project.cfg 后运行 ``python3 scaffold.py``。

多余参数原样透传给 new-project，例如：
    python3 scaffold.py --dry-run
    python3 scaffold.py --with-overwrite
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_NAME = "project.cfg"
# --init-config 时记录的 task_engine 目录；engine 挪过就用 TASK_ENGINE_HOME 覆盖
ENGINE_DIR = Path($engine_dir)


def _candidates():
    env = os.environ.get("TASK_ENGINE_HOME")
    if env:
        yield Path(env).expanduser()
    yield ENGINE_DIR
    for parent in (HERE, *HERE.parents):
        yield parent / "task_engine"


def _import_main():
    for root in _candidates():
        if (root / "scaffold" / "cli.py").is_file():
            sys.path.insert(0, str(root))
            from scaffold.cli import main

            return main
        if (root / "task_engine" / "scaffold" / "cli.py").is_file():
            sys.path.insert(0, str(root))
            from task_engine.scaffold.cli import main

            return main
    raise SystemExit(
        "找不到 task_engine 脚手架代码：\\n"
        f"  已记录路径：{ENGINE_DIR}\\n"
        "  解决：设置 TASK_ENGINE_HOME=<task_engine 目录> 后重试"
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    config = HERE / CONFIG_NAME
    if not config.is_file():
        raise SystemExit(f"找不到配置文件：{config}")
    if "--config" not in args:
        args = ["--config", str(config), *args]
    if "--dir" not in args:
        # 目录被改名也不影响：显式指定父目录，优先级高于配置文件里的 dir
        args = [*args, "--dir", str(HERE.parent)]
    return _import_main()(args)


if __name__ == "__main__":
    sys.exit(main())
'''
)


def render_runner(engine_dir: Path) -> str:
    """渲染自举脚本；``engine_dir`` 是 task_engine 包目录的绝对路径。"""
    return _TEMPLATE.substitute(engine_dir=repr(str(Path(engine_dir).resolve())))


def write_runner(path: Path, *, engine_dir: Path, overwrite: bool = False) -> bool:
    """写出自举脚本（默认不覆盖已有文件）；返回是否真的写了。"""
    if path.exists() and not overwrite:
        return False
    path.write_text(render_runner(engine_dir), encoding="utf-8")
    try:
        path.chmod(0o755)
    except OSError:  # Windows 上 chmod 语义有限，失败不影响运行
        pass
    return True


__all__ = ["BOOTSTRAP_NAME", "render_runner", "write_runner"]
