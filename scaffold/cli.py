"""``new-project`` 命令行实现。

两种使用方式（可混用，命令行优先）::

    python cli.py new-project --name demo --tasks detect,report
    python cli.py new-project --config project.cfg [--name other] [--http-port 9001]

``--init-config`` 用于写出带注释的完整配置模板。裸用它（``new-project demo --init-config``）
还会在项目目录里放一个 ``scaffold.py``：改完配置后 ``cd demo && python3 scaffold.py``
就地生成全部文件，不必回到 task_engine 目录、也不用设 ``PYTHONPATH``。
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from . import bootstrap, config_file, generator
from .config_file import ConfigError
from .spec import (
    EXECUTIONS,
    MODES,
    ProjectSpec,
    ScaffoldError,
    preflight_warnings,
    spec_defaults,
    validate,
    validate_target,
)

EXIT_OK = 0
EXIT_IO = 1
EXIT_USAGE = 2

PROG = "python cli.py new-project"
CONFIG_TEMPLATE_NAME = "project.cfg"
# ``--init-config`` 不带路径时的哨兵：创建「待配置项目目录」而不是写成单个文件
AUTO_PROJECT = "__auto_project__"
# 默认父目录 = task_engine 的同级目录（scaffold → task_engine → 上一级）
ENGINE_PARENT = Path(__file__).resolve().parents[2]
# task_engine 包目录本身（--init-config 写出的 scaffold.py 里记录它）
ENGINE_DIR = Path(__file__).resolve().parents[1]


def _add_toggle(
    parser: argparse.ArgumentParser,
    *,
    name: str,
    dest: str,
    label: str,
    default_help: str,
) -> None:
    """成对生成 ``--with-x`` / ``--without-x``；不传则为 None（沿用配置文件/默认值）。"""
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        f"--with-{name}",
        dest=dest,
        action="store_const",
        const=True,
        default=None,
        help=f"生成{label}",
    )
    group.add_argument(
        f"--without-{name}",
        dest=dest,
        action="store_const",
        const=False,
        help=f"不生成{label}（默认：{default_help}）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="生成一个可被 task_engine 直接加载的外部任务子项目",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
两种用法：
  A. 两步（推荐）——先生成目录与配置，改完在项目目录里就地生成代码
     python cli.py new-project video_task --init-config
        → 创建 {ENGINE_PARENT}/video_task/，写入 project.cfg 与 scaffold.py
     编辑 video_task/project.cfg
     cd video_task && python3 scaffold.py
        → 原地生成完整代码（已存在的 project.cfg 不会被覆盖）
     （也可以在 task_engine 里跑 python cli.py new-project --config video_task/project.cfg）

  B. 一步——全部用命令行参数
     python cli.py new-project video_task --tasks detect,report --mode tick

其他：
  python cli.py new-project --init-config -        # 模板打印到终端
  python cli.py new-project demo --dry-run         # 只列将写入的文件
  python cli.py new-project --config project.cfg --http-port 9100   # 命令行覆盖配置

默认生成到 task_engine 的同级目录（{ENGINE_PARENT}）；可用 --dir 指定父目录。
优先级：命令行 > 配置文件 > 内置默认值。
""",
    )
    parser.add_argument(
        "--name", default=None, help="项目名（snake_case，必填除非配置里有）"
    )
    parser.add_argument(
        "--dir",
        dest="directory",
        default=None,
        help="项目父目录（默认 task_engine 的同级目录）",
    )
    parser.add_argument(
        "--config", default=None, help="配置文件路径（INI，见 --init-config）"
    )
    parser.add_argument("--description", default=None, help="项目一句话说明")
    parser.add_argument(
        "--tasks", default=None, help="初始任务名，逗号分隔（默认 demo）"
    )
    parser.add_argument(
        "--service-prefix", default=None, help="服务名前缀（默认等于项目名）"
    )
    parser.add_argument("--mode", default=None, choices=MODES, help="任务形态")
    parser.add_argument(
        "--execution",
        default=None,
        choices=EXECUTIONS,
        help="任务跑在哪：inline=注册进引擎（引擎决定载体）/ external=独立进程（心跳受监控）",
    )
    parser.add_argument(
        "--heartbeat-interval",
        type=float,
        default=None,
        help="外部形态的心跳周期秒数（默认 5，引擎按 3 倍判失联）",
    )
    parser.add_argument(
        "--engine-token", default=None, help="连接引擎的鉴权 token（外部形态）"
    )
    parser.add_argument(
        "--tick-interval", type=float, default=None, help="执行周期秒数（≥0.1）"
    )
    parser.add_argument(
        "--engine-path",
        default=None,
        help="task_engine 目录（相对项目根，默认 ../task_engine）",
    )
    parser.add_argument("--http-host", default=None, help="引擎绑定地址")
    parser.add_argument("--http-port", type=int, default=None, help="HealthServer 端口")
    parser.add_argument("--api-port", type=int, default=None, help="APIServer 端口")
    parser.add_argument("--python", default=None, help="Makefile 使用的解释器")

    _add_toggle(
        parser,
        name="extension",
        dest="with_extension",
        label=" tasks/extension.py",
        default_help="生成",
    )
    _add_toggle(
        parser, name="tests", dest="with_tests", label=" tests/", default_help="生成"
    )
    _add_toggle(
        parser,
        name="scripts",
        dest="with_scripts",
        label=" scripts/smoke.py",
        default_help="生成",
    )
    _add_toggle(
        parser,
        name="makefile",
        dest="with_makefile",
        label=" Makefile",
        default_help="生成",
    )
    _add_toggle(
        parser,
        name="readme",
        dest="with_readme",
        label=" README.md",
        default_help="生成",
    )
    _add_toggle(
        parser,
        name="gitignore",
        dest="with_gitignore",
        label=" .gitignore",
        default_help="生成",
    )
    _add_toggle(
        parser,
        name="overwrite",
        dest="overwrite",
        label="（覆盖已有同名文件）",
        default_help="不覆盖",
    )

    parser.add_argument(
        "--dry-run", action="store_true", help="只渲染并列出将写入的文件，不落盘"
    )
    parser.add_argument(
        "--init-config",
        nargs="?",
        const=AUTO_PROJECT,
        default=None,
        metavar="PATH",
        help="创建待配置项目目录（project.cfg + 就地生成入口 scaffold.py）；传具体路径写单文件，传 - 打印到终端",
    )
    return parser


# --------------------------------------------------------------------- 参数组装
def _cli_values(args: argparse.Namespace) -> dict[str, object]:
    """只收集显式传入的参数；``None`` 表示「命令行没说话」。"""
    values: dict[str, object] = {
        "name": args.name,
        "directory": args.directory,
        "description": args.description,
        "service_prefix": args.service_prefix,
        "mode": args.mode,
        "tick_interval": args.tick_interval,
        "execution": args.execution,
        "heartbeat_interval": args.heartbeat_interval,
        "engine_token": args.engine_token,
        "engine_path": args.engine_path,
        "http_host": args.http_host,
        "http_port": args.http_port,
        "api_port": args.api_port,
        "python": args.python,
        "with_extension": args.with_extension,
        "with_tests": args.with_tests,
        "with_scripts": args.with_scripts,
        "with_makefile": args.with_makefile,
        "with_readme": args.with_readme,
        "with_gitignore": args.with_gitignore,
        "overwrite": args.overwrite,
    }
    if args.tasks is not None:
        tasks = tuple(part.strip() for part in args.tasks.split(",") if part.strip())
        values["tasks"] = tasks
    return values


def _as_str(values: Mapping[str, object], key: str) -> str:
    value = values[key]
    if not isinstance(value, str):
        raise ScaffoldError([f"参数 {key} 需要字符串，实际为 {type(value).__name__}"])
    return value


def _as_int(values: Mapping[str, object], key: str) -> int:
    value = values[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ScaffoldError([f"参数 {key} 需要整数，实际为 {value!r}"])
    return value


def _as_float(values: Mapping[str, object], key: str) -> float:
    value = values[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ScaffoldError([f"参数 {key} 需要数字，实际为 {value!r}"])
    return float(value)


def _as_bool(values: Mapping[str, object], key: str) -> bool:
    value = values[key]
    if not isinstance(value, bool):
        raise ScaffoldError([f"参数 {key} 需要布尔值，实际为 {value!r}"])
    return value


def _as_tasks(values: Mapping[str, object], key: str) -> tuple[str, ...]:
    value = values[key]
    if isinstance(value, str):
        return tuple(part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (tuple, list)):
        return tuple(str(item) for item in value)
    raise ScaffoldError([f"参数 {key} 需要任务名列表，实际为 {value!r}"])


def spec_from_values(values: Mapping[str, object]) -> ProjectSpec:
    """把合并后的字典转成 ``ProjectSpec``（类型不对时报出具体键）。"""
    defaults = spec_defaults()
    merged: dict[str, object] = {**defaults, **values}
    if "name" not in merged:
        raise ScaffoldError(
            ["缺少项目名：用 --name 指定，或在配置文件 [project] name 里写"]
        )
    return ProjectSpec(
        name=_as_str(merged, "name"),
        directory=_as_str(merged, "directory"),
        description=_as_str(merged, "description"),
        tasks=_as_tasks(merged, "tasks"),
        service_prefix=_as_str(merged, "service_prefix"),
        mode=_as_str(merged, "mode"),
        tick_interval=_as_float(merged, "tick_interval"),
        execution=_as_str(merged, "execution"),
        heartbeat_interval=_as_float(merged, "heartbeat_interval"),
        engine_token=_as_str(merged, "engine_token"),
        engine_path=_as_str(merged, "engine_path"),
        http_host=_as_str(merged, "http_host"),
        http_port=_as_int(merged, "http_port"),
        api_port=_as_int(merged, "api_port"),
        python=_as_str(merged, "python"),
        with_extension=_as_bool(merged, "with_extension"),
        with_tests=_as_bool(merged, "with_tests"),
        with_scripts=_as_bool(merged, "with_scripts"),
        with_makefile=_as_bool(merged, "with_makefile"),
        with_readme=_as_bool(merged, "with_readme"),
        with_gitignore=_as_bool(merged, "with_gitignore"),
        overwrite=_as_bool(merged, "overwrite"),
    )


# --------------------------------------------------------------------- 输出
def _print_errors(title: str, errors: Sequence[str]) -> None:
    print(f"❌ {title}", file=sys.stderr)
    for item in errors:
        print(f"   - {item}", file=sys.stderr)


def _print_next_steps(spec: ProjectSpec) -> None:
    print("\n下一步：")
    print(f"  1) cd {spec.root}")
    if spec.is_external:
        print(f"  2) 先确保引擎已运行在 {spec.engine_url}")
        if spec.with_makefile:
            print("  3) make up       # 启动外部任务进程（前台，Ctrl+C 停机）")
            if spec.with_scripts:
                print("     make smoke    # 自动验收：注册 → 心跳 → stop 指令")
            print("  4) make status   # 引擎视角（第二张表是外部任务租约）")
        else:
            print(f"  3) {spec.python} run.py")
        return
    if spec.with_makefile:
        print("  2) make up       # 启动引擎（前台，Ctrl+C 停机）")
        if spec.with_scripts:
            print("     make smoke    # 自动验收：起引擎 → 断言 → 停机")
        print(
            f"  3) 另开终端：make status（或 {spec.python} {spec.engine_path}/cli.py list）"
        )
    else:
        print(f"  2) cd {spec.root.parent} && {spec.python} -m {spec.name}")


def _run_init_config(args: argparse.Namespace) -> int:
    target = str(args.init_config)
    if target == "-":
        sys.stdout.write(
            config_file.render_template(name=args.name, description=args.description)
        )
        return EXIT_OK
    if target == AUTO_PROJECT:
        return _create_pending_project(args)

    path = Path(target).expanduser()
    try:
        config_file.write_template(
            path,
            overwrite=bool(args.overwrite),
            name=args.name,
            description=args.description,
        )
    except ConfigError as exc:
        _print_errors("配置模板未写出", exc.errors)
        return EXIT_IO
    except OSError as exc:
        _print_errors("配置模板未写出", [str(exc)])
        return EXIT_IO
    absolute = path.resolve()
    print(f"✅ 已写出配置模板：{absolute}")
    print(f"   改好后运行：{PROG} --config {absolute}")
    return EXIT_OK


def _create_pending_project(args: argparse.Namespace) -> int:
    """裸 ``--init-config``：建项目目录 + 只写 project.cfg，等用户改完再生成代码。"""
    if not args.name:
        _print_errors(
            "缺少项目名",
            [
                f"用法：{PROG} <项目名> --init-config（例如 {PROG} video_task --init-config）"
            ],
        )
        return EXIT_USAGE

    directory = Path(args.directory).expanduser() if args.directory else ENGINE_PARENT
    try:
        spec = spec_from_values(
            {**spec_defaults(), "name": args.name, "directory": str(directory)}
        )
    except ScaffoldError as exc:
        _print_errors("参数有误", exc.errors)
        return EXIT_USAGE

    errors = validate(spec) + validate_target(spec)
    if errors:
        _print_errors("参数校验未通过", errors)
        return EXIT_USAGE

    config_path = spec.root / CONFIG_TEMPLATE_NAME
    try:
        config_file.write_template(
            config_path,
            overwrite=bool(args.overwrite),
            name=spec.name,
            description=args.description,
        )
    except ConfigError as exc:
        _print_errors("配置模板未写出", exc.errors)
        return EXIT_IO
    except OSError as exc:
        _print_errors("配置模板未写出", [str(exc)])
        return EXIT_IO

    print(f"✅ 已创建待配置项目目录：{spec.root}")
    print(f"   ✓ {config_path}（含全部参数与注释）")
    runner = spec.root / bootstrap.BOOTSTRAP_NAME
    try:
        wrote = bootstrap.write_runner(
            runner, engine_dir=ENGINE_DIR, overwrite=bool(args.overwrite)
        )
    except OSError as exc:
        _print_errors("就地生成入口未写出", [str(exc)])
        return EXIT_IO
    if wrote:
        print(f"   ✓ {runner}（就地生成入口，已记录引擎路径 {ENGINE_DIR}）")
    else:
        print(f"   · {runner} 已存在，保留原文件（--with-overwrite 可重写）")

    print("\n下一步：")
    print("  1) 按需修改该文件（tasks / mode / http_port / engine.path ...）")
    print(
        f"  2) cd {spec.root} && python3 {bootstrap.BOOTSTRAP_NAME}   # 就地生成全部代码"
    )
    print(f"     （等价于在 task_engine 里跑 {PROG} --config {config_path}）")
    return EXIT_OK


def _infer_directory(config_path: Path, values: dict[str, object]) -> dict[str, object]:
    """配置文件放在「与项目同名」的目录里时就地生成（两步流程的关键）。"""
    name = values.get("name")
    directory = values.get("directory", ".")
    if not isinstance(name, str) or not name:
        return values
    if str(directory).strip() not in ("", "."):
        return values  # 配置里显式指定了位置，尊重它
    resolved = config_path.expanduser().resolve()
    if resolved.parent.name != name:
        return values
    return {**values, "directory": str(resolved.parent.parent)}


def _print_plan(spec: ProjectSpec) -> int:
    try:
        files = generator.collect_files(spec)
    except ScaffoldError as exc:
        _print_errors("模板渲染失败", exc.errors)
        return EXIT_IO
    print(f"计划生成 {len(files)} 个文件到 {spec.root}")
    for relative, _ in files:
        print(f"   {relative}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.init_config is not None:
        return _run_init_config(args)

    defaults = spec_defaults()
    if args.directory is None:
        # 未指定位置时默认放到 task_engine 同级目录；配置文件里的 dir 仍可覆盖
        defaults["directory"] = str(ENGINE_PARENT)
    layers: list[dict[str, object]] = [defaults]
    if args.config:
        try:
            layers.append(config_file.load_file(Path(args.config)))
        except ConfigError as exc:
            _print_errors(f"配置文件有误（{args.config}）", exc.errors)
            return EXIT_USAGE
    layers.append(_cli_values(args))

    merged = config_file.merge(*layers)
    if args.config:
        merged = _infer_directory(Path(args.config), merged)
    try:
        spec = spec_from_values(merged)
    except ScaffoldError as exc:
        _print_errors("参数有误", exc.errors)
        return EXIT_USAGE

    errors = validate(spec) + validate_target(spec)
    if errors:
        _print_errors("参数校验未通过", errors)
        return EXIT_USAGE

    for warning in preflight_warnings(spec):
        print(f"⚠️  {warning}", file=sys.stderr)
    if spec.is_external and spec.with_extension:
        print(
            "ℹ️  execution=external：不生成 tasks/extension.py"
            "（扩展是挂进引擎进程的，外部形态没有宿主引擎）",
            file=sys.stderr,
        )

    if args.dry_run:
        return _print_plan(spec)

    try:
        result = generator.generate(spec)
    except ScaffoldError as exc:
        _print_errors("生成失败", exc.errors)
        return EXIT_IO

    print(f"✅ 已生成 {spec.name} → {result.root}")
    print(f"   服务名   : {', '.join(spec.service_names)}")
    print(f"   执行形态 : {spec.execution}")
    print(f"   模式/周期: {spec.mode} / {spec.tick_interval:g}s")
    print(f"   文件数   : {len(result.written)}")
    if result.preserved:
        keep_config = any(p.name == CONFIG_TEMPLATE_NAME for p in result.preserved)
        detail = "（含你的 project.cfg）" if keep_config else ""
        print(
            f"   已跳过   : {len(result.preserved)} 个已存在文件{detail}；"
            "加 --with-overwrite 可强制覆盖"
        )
    _print_next_steps(spec)
    return EXIT_OK


__all__ = ["build_parser", "main", "spec_from_values"]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
