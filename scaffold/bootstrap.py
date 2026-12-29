"""``create`` 写进资源目录的自举脚本：负责生成、挂载与挂载自检。

目标：``cd`` 进资源目录后即可完成全部操作，不用回 task_engine、不用手设
``PYTHONPATH``：
    python3 scaffold.py init     # 按配置生成全部代码
    python3 scaffold.py check    # 挂载自检（只导入，不启动）
    python3 scaffold.py mount    # 挂载：inline 起引擎；project 跑外部执行入口
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from string import Template

BOOTSTRAP_NAME = "scaffold.py"
DEFAULT_CONFIG_NAME = "project.cfg"

_TEMPLATE = Template(
    '''#!/usr/bin/env python3
"""资源自举脚本（由 task_engine 生成）。

用法：
    python3 scaffold.py init [--dry-run|--with-overwrite]   # 生成代码
    python3 scaffold.py check                               # 挂载自检
    python3 scaffold.py mount [引擎参数...]                  # 挂载运行
"""

from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_NAME = "$config_name"
# 创建时记录的 task_engine 目录；engine 挪过就用 TASK_ENGINE_HOME 覆盖
ENGINE_DIR = Path($engine_dir)

USAGE = """用法：
    python3 scaffold.py init [--dry-run|--with-overwrite]   # 按配置生成代码
    python3 scaffold.py check                               # 挂载自检（只导入）
    python3 scaffold.py mount [--http-port 9100 ...]        # 挂载运行
"""


def _candidates():
    env = os.environ.get("TASK_ENGINE_HOME")
    if env:
        yield Path(env).expanduser()
    yield ENGINE_DIR
    for parent in (HERE, *HERE.parents):
        yield parent / "task_engine"


def _engine_root():
    """找到包含脚手架代码的 task_engine 目录。"""
    for root in _candidates():
        if (root / "scaffold" / "cli.py").is_file():
            return root
        if (root / "task_engine" / "scaffold" / "cli.py").is_file():
            return root / "task_engine"
    raise SystemExit(
        "找不到 task_engine 脚手架代码：\\n"
        f"  已记录路径：{ENGINE_DIR}\\n"
        "  解决：设置 TASK_ENGINE_HOME=<task_engine 目录> 后重试"
    )


def _import_main():
    root = _engine_root()
    sys.path.insert(0, str(root))
    from scaffold.cli import main

    return main


def _read_config():
    parser = configparser.ConfigParser()
    path = HERE / CONFIG_NAME
    if not path.is_file():
        raise SystemExit(f"找不到配置文件：{path}")
    parser.read(path, encoding="utf-8")
    return parser


def _value(parser, key, default=""):
    if not parser.has_section("project"):
        return default
    return parser.get("project", key, fallback="").strip() or default


def _identity():
    parser = _read_config()
    return _value(parser, "name", HERE.name), _value(parser, "kind", "project")


def _prepare_check_paths():
    root = _engine_root()
    for path in (str(root), str(root.parent), str(HERE.parent)):
        if path not in sys.path:
            sys.path.insert(0, path)


def _check():
    """只做导入自检：把「挂不上」变成一条能看懂的错误。"""
    name, kind = _identity()
    package = f"{name}.tasks"
    _prepare_check_paths()
    try:
        from task_engine.core.registry import discover_services
    except Exception as exc:
        raise SystemExit(f"❌ 无法导入引擎：{exc}") from None
    try:
        services = discover_services(package)
    except Exception as exc:
        raise SystemExit(
            f"❌ 无法导入任务包 {package}：{exc}\\n"
            f"  目录：{HERE}\\n"
            "  解决：先运行 python3 scaffold.py init；仍失败就看上面的 ImportError"
        ) from None
    if not services:
        raise SystemExit(
            f"❌ 任务包 {package} 里没有发现 ThreadService 子类\\n"
            "  检查：tasks/ 下每个文件是否定义了带 name 的 ThreadService 子类"
        )
    print(f"✅ {kind} {name} 可挂载：{len(services)} 个任务")
    for svc in services:
        print(
            f"   - {svc.name:<28} carrier={svc.cls.execution:<8}"
            f" module={svc.module_path}"
        )
    print("   下一步：python3 scaffold.py mount")
    return 0


def _mount(extra):
    """挂载运行：inline 启动引擎；project 运行外部执行入口（注册到已有引擎）。"""
    name, kind = _identity()
    entry = HERE / ("run.py" if kind == "project" else "app.py")
    if not entry.is_file():
        raise SystemExit(
            f"❌ 尚未生成代码（缺少 {entry.name}）：先运行 python3 scaffold.py init"
        )
    env = os.environ.copy()
    parent = str(HERE.parent)
    inherited = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = parent + (os.pathsep + inherited if inherited else "")
    if kind == "project":
        command = [sys.executable, str(entry), *extra]
        cwd = HERE
    else:
        # 包名可能不等于目录名，以配置里的 name 为准
        command = [sys.executable, "-m", name, *extra]
        cwd = HERE.parent
    print(f"▶ 挂载 {kind} {name}（cwd={cwd}）：{' '.join(command)}", flush=True)
    try:
        return subprocess.call(command, cwd=cwd, env=env)
    except KeyboardInterrupt:
        return 130


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        raise SystemExit(USAGE)
    command, extra = args[0], args[1:]
    if command == "init":
        if "-h" in extra or "--help" in extra:
            print(USAGE)
            return 0
        return _import_main()(
            ["--config", str(HERE / CONFIG_NAME), "--dir", str(HERE.parent), *extra]
        )
    if command == "check":
        return _check()
    if command == "mount":
        if "--check" in extra:
            return _check()
        return _mount([item for item in extra if item != "--check"])
    raise SystemExit(USAGE)


if __name__ == "__main__":
    sys.exit(main())
'''
)


def render_runner(engine_dir: Path, *, config_name: str = DEFAULT_CONFIG_NAME) -> str:
    """渲染自举脚本；``engine_dir`` 是 task_engine 包目录的绝对路径。"""
    return _TEMPLATE.substitute(
        engine_dir=json.dumps(str(Path(engine_dir).resolve())),
        config_name=config_name,
    )


def write_runner(
    path: Path,
    *,
    engine_dir: Path,
    config_name: str = DEFAULT_CONFIG_NAME,
    overwrite: bool = False,
) -> bool:
    """写出自举脚本（默认不覆盖已有文件）；返回是否真的写了。"""
    if path.exists() and not overwrite:
        return False
    path.write_text(
        render_runner(engine_dir, config_name=config_name), encoding="utf-8"
    )
    with contextlib.suppress(OSError):  # Windows 上 chmod 语义有限，失败不影响运行
        path.chmod(0o755)
    return True


__all__ = ["BOOTSTRAP_NAME", "DEFAULT_CONFIG_NAME", "render_runner", "write_runner"]
