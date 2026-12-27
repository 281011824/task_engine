"""资源脚手架命令行实现。

两种入口：

* ``create <resource>`` — 统一创建命令，``resource`` 取 ``project`` / ``module`` /
  ``task``，在 ``packages/{projects,modules,tasks}/<名字>/`` 下只写出配置文件与
  ``scaffold.py``（不预置其他文件）；
* ``--config <cfg>`` / ``--name`` — 生成入口（``scaffold.py init`` 内部使用）。

生成入口：``cd <资源目录> && python3 scaffold.py init``，按配置生成全部代码，
不必回到 task_engine 目录、也不用设 ``PYTHONPATH``。
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path

from . import bootstrap, config_file, generator
from .config_file import ConfigError
from .spec import (
    EXECUTIONS,
    GUARANTEES,
    MODES,
    RESOURCE_CONFIG_NAMES,
    RESOURCE_EXECUTIONS,
    RESOURCE_PACKAGE_DIRS,
    RESOURCE_PROJECT,
    RESOURCES,
    TRANSPORTS,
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

PROG = "python3 cli.py create"
PROG_LEGACY = "python3 cli.py"
CONFIG_TEMPLATE_NAME = RESOURCE_CONFIG_NAMES[RESOURCE_PROJECT]
# ``--init-config`` 不带路径时的哨兵：创建「待配置项目目录」而不是写成单个文件
AUTO_PROJECT = "__auto_project__"
# 默认父目录 = task_engine 的同级目录（scaffold → task_engine → 上一级）
ENGINE_PARENT = Path(__file__).resolve().parents[2]
# task_engine 包目录本身（生成时写进 scaffold.py 与 engine_path）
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
        prog=f"{PROG_LEGACY} create <resource>",
        description="创建一个可被 task_engine 直接加载的资源（project / module / task）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
三类资源（默认生成到 task_engine 同级的 packages/ 下）：
  python cli.py create project --name demo   → packages/projects/demo/（独立进程）
  python cli.py create module  --name demo   → packages/modules/demo/（依附引擎进程）
  python cli.py create task    --name demo   → packages/tasks/demo/（内置引擎，载体动态决策）

创建流程：create 只写出 <kind>.cfg 与 scaffold.py；
  cd <资源目录> && python3 scaffold.py init 按配置生成全部代码。
重复执行是幂等的：已存在的配置文件与用户改过的代码不会被覆盖。

第二步手工生成（在资源目录内）：
  python3 scaffold.py init
  python3 scaffold.py init --dry-run          # 只列将写入的文件
  python3 scaffold.py init --with-overwrite   # 强制覆盖模板文件

可用 --dir 指定父目录；优先级：命令行 > 配置文件 > 内置默认值。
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
        "--input-topic",
        default=None,
        help="输入订阅消息名（默认 <服务前缀>.input，不可为空）",
    )
    parser.add_argument(
        "--output-topic",
        default=None,
        help="输出消息名（默认 <服务前缀>.output，不可为空）",
    )
    parser.add_argument(
        "--transport",
        default=None,
        choices=TRANSPORTS,
        help="消息后端：local / nng / auto / redis",
    )
    parser.add_argument(
        "--guarantee",
        default=None,
        choices=GUARANTEES,
        help="投递保证：realtime / reliable（后者只能选 auto 或 redis）",
    )
    parser.add_argument("--pub-address", default=None, help="NNG 发布监听地址")
    parser.add_argument("--sub-address", default=None, help="NNG 上游订阅地址")
    parser.add_argument("--redis-url", default=None, help="Redis 连接 URL")
    parser.add_argument("--redis-group", default=None, help="Redis consumer group")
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
        "input_topic": args.input_topic,
        "output_topic": args.output_topic,
        "transport": args.transport,
        "guarantee": args.guarantee,
        "pub_address": args.pub_address,
        "sub_address": args.sub_address,
        "redis_url": args.redis_url,
        "redis_group": args.redis_group,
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
        resource=_as_str(merged, "resource"),
        input_topic=_as_str(merged, "input_topic"),
        output_topic=_as_str(merged, "output_topic"),
        transport=_as_str(merged, "transport"),
        guarantee=_as_str(merged, "guarantee"),
        pub_address=_as_str(merged, "pub_address"),
        sub_address=_as_str(merged, "sub_address"),
        redis_url=_as_str(merged, "redis_url"),
        redis_group=_as_str(merged, "redis_group"),
    )


# --------------------------------------------------------------------- 输出
def _print_errors(title: str, errors: Sequence[str]) -> None:
    print(f"❌ {title}", file=sys.stderr)
    for item in errors:
        print(f"   - {item}", file=sys.stderr)


def _write_pending(spec: ProjectSpec, *, overwrite: bool) -> int:
    """写出 ``<kind>.cfg`` 与就地生成入口；配置已存在时原样保留。"""
    config_path = spec.root / spec.config_name
    if config_path.exists() and not overwrite:
        print(f"   · {config_path} 已存在，保留现有配置")
    else:
        try:
            config_file.write_template(
                config_path,
                overwrite=overwrite,
                name=spec.name,
                description=spec.description,
                values=_template_values(spec),
            )
        except ConfigError as exc:
            _print_errors("配置文件未写出", exc.errors)
            return EXIT_IO
        except OSError as exc:
            _print_errors("配置文件未写出", [str(exc)])
            return EXIT_IO
        print(f"   ✓ {config_path}（含全部参数与注释）")

    runner = spec.root / bootstrap.BOOTSTRAP_NAME
    try:
        wrote = bootstrap.write_runner(
            runner,
            engine_dir=ENGINE_DIR,
            config_name=spec.config_name,
            overwrite=overwrite,
        )
    except OSError as exc:
        _print_errors("就地生成入口未写出", [str(exc)])
        return EXIT_IO
    if wrote:
        print(f"   ✓ {runner}（就地生成入口，已记录引擎路径 {ENGINE_DIR}）")
    else:
        print(f"   · {runner} 已存在，保留原文件（--overwrite 可重写）")
    return EXIT_OK


def _template_values(spec: ProjectSpec) -> dict[str, str]:
    """按资源类型预填配置模板：kind / execution / 消息名 / 引擎相对路径。"""
    return {
        "kind": spec.resource,
        "execution": spec.execution,
        "tasks": ", ".join(spec.tasks),
        "mode": spec.mode,
        "tick_interval": f"{spec.tick_interval:g}",
        "input": spec.resolved_input_topic,
        "output": spec.resolved_output_topic,
        "backend": spec.transport,
        "guarantee": spec.guarantee,
        "pub_address": spec.pub_address,
        "sub_address": spec.sub_address,
        "redis_url": spec.redis_url,
        "redis_group": spec.redis_group,
        "path": spec.engine_path,
        "http_port": str(spec.http_port),
        "api_port": str(spec.api_port),
    }


def _fill_default_messages(spec: ProjectSpec) -> ProjectSpec:
    """命令行/创建路径未显式给消息名时，按服务前缀派生默认值。"""
    return replace(
        spec,
        input_topic=spec.input_topic.strip() or f"{spec.prefix}.input",
        output_topic=spec.output_topic.strip() or f"{spec.prefix}.output",
    )


def _create_pending_project(args: argparse.Namespace) -> int:
    """裸 ``--init-config``：建项目目录 + 只写 project.cfg，等用户改完再生成代码。"""
    if not args.name:
        _print_errors(
            "缺少项目名",
            [f"用法：{PROG} project --name <项目名>"],
        )
        return EXIT_USAGE

    directory = Path(args.directory).expanduser() if args.directory else ENGINE_PARENT
    try:
        spec = spec_from_values(
            {**spec_defaults(), "name": args.name, "directory": str(directory)}
        )
        spec = _fill_default_messages(spec)
    except ScaffoldError as exc:
        _print_errors("参数有误", exc.errors)
        return EXIT_USAGE

    errors = validate(spec) + validate_target(spec)
    if errors:
        _print_errors("参数校验未通过", errors)
        return EXIT_USAGE

    print(f"✅ 已创建待配置项目目录：{spec.root}")
    code = _write_pending(spec, overwrite=bool(args.overwrite))
    if code != EXIT_OK:
        return code

    config_path = spec.root / spec.config_name
    print("\n下一步：")
    print("  1) 按需修改该文件（tasks / mode / http_port / engine.path ...）")
    print(
        f"  2) cd {spec.root} && python3 {bootstrap.BOOTSTRAP_NAME} init"
        "   # 按配置生成全部代码"
    )
    print(f"     （等价于在 task_engine 里跑 {PROG_LEGACY} --config {config_path}）")
    return EXIT_OK


def _print_next_steps(spec: ProjectSpec) -> None:
    print("\n下一步：")
    print(f"  1) cd {spec.root}")
    if spec.is_external:
        print(f"  2) 先确保引擎已运行在 {spec.engine_url}")
        print(
            f"  3) {spec.python} scaffold.py mount   # 注册外部任务（自动补 PYTHONPATH）"
        )
        if spec.with_makefile:
            print("     make mount / make status / make down")
        return
    print(f"  2) {spec.python} scaffold.py check    # 挂载自检：只导入并列任务")
    print(f"  3) {spec.python} scaffold.py mount    # 启动引擎并挂载（= make up）")
    if spec.resource != RESOURCE_PROJECT:
        print(
            "     注意：inline 资源只能由承载它的引擎进程导入；换包后需重启引擎，"
            "不能热插到已运行实例"
        )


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
    print(f"   改好后运行：{PROG_LEGACY} --config {absolute}")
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
        if not args.config:
            # 一步式生成：消息名按前缀派生；配置文件路径下则必须显式填写
            spec = _fill_default_messages(spec)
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
        keep_config = any(p.name == spec.config_name for p in result.preserved)
        detail = f"（含你的 {spec.config_name}）" if keep_config else ""
        print(
            f"   已跳过   : {len(result.preserved)} 个已存在文件{detail}；"
            "加 --with-overwrite 可强制覆盖"
        )
    _print_next_steps(spec)
    return EXIT_OK


# ================================================================== create 子命令
CREATE_EPILOG = """
示例：
  python3 cli.py create project --name demo_project
  python3 cli.py create module  --name demo_module --tasks ingest,report
  python3 cli.py create task    --name demo_task --mode streaming
  python3 cli.py create project --name demo --dry-run      # 只列出将生成的文件

三类资源的默认目录（task_engine 同级）：
  project → packages/projects/   独立进程运行，受引擎生命周期控制与监控
  module  → packages/modules/    依附引擎现有进程执行，受引擎控制与监控
  task    → packages/tasks/      内置引擎，线程/进程载体由引擎动态决策
"""


def _build_create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{PROG_LEGACY} create",
        description="创建 project / module / task 三类资源",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=CREATE_EPILOG,
    )
    parser.add_argument("resource", choices=RESOURCES, help="资源类型")
    parser.add_argument("--name", default=None, help="资源名（snake_case，必填）")
    parser.add_argument(
        "--dir",
        dest="directory",
        default=None,
        help="父目录（默认 task_engine 同级的 packages/{projects,modules,tasks}）",
    )
    parser.add_argument("--description", default=None, help="一句话说明")
    parser.add_argument(
        "--tasks", default=None, help="初始任务名，逗号分隔（默认 demo）"
    )
    parser.add_argument("--mode", default=None, choices=MODES, help="任务形态")
    parser.add_argument(
        "--transport",
        default=None,
        choices=TRANSPORTS,
        help="消息后端：local / nng / auto / redis",
    )
    parser.add_argument(
        "--guarantee",
        default=None,
        choices=GUARANTEES,
        help="投递保证：realtime / reliable（后者只能选 auto 或 redis）",
    )
    parser.add_argument("--input-topic", default=None, help="输入订阅消息名")
    parser.add_argument("--output-topic", default=None, help="输出消息名")
    parser.add_argument("--pub-address", default=None, help="NNG 发布监听地址")
    parser.add_argument("--sub-address", default=None, help="NNG 上游订阅地址")
    parser.add_argument("--redis-url", default=None, help="Redis 连接 URL")
    parser.add_argument("--redis-group", default=None, help="Redis consumer group")
    parser.add_argument(
        "--overwrite", action="store_true", help="覆盖已存在的配置与模板文件"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="只列出将生成的文件，不落盘"
    )
    return parser


def _default_engine_path(root: Path) -> str:
    """从资源目录到 task_engine 的相对路径（跨盘时退回绝对路径）。"""
    try:
        return Path(os.path.relpath(ENGINE_DIR, root)).as_posix()
    except ValueError:  # Windows 跨盘符无法计算相对路径
        return Path(ENGINE_DIR).as_posix()


def _create_spec(args: argparse.Namespace) -> ProjectSpec:
    """按资源类型组装 ProjectSpec：目录、执行形态与消息名都有类型默认值。"""
    directory = (
        Path(args.directory).expanduser()
        if args.directory
        else ENGINE_PARENT / RESOURCE_PACKAGE_DIRS[args.resource]
    )
    values: dict[str, object] = {
        **spec_defaults(),
        "name": args.name,
        "directory": str(directory),
        "resource": args.resource,
        "execution": RESOURCE_EXECUTIONS[args.resource],
    }
    if args.description:
        values["description"] = args.description
    if args.mode:
        values["mode"] = args.mode
    for key in (
        "transport",
        "guarantee",
        "pub_address",
        "sub_address",
        "redis_url",
        "redis_group",
        "input_topic",
        "output_topic",
    ):
        override = getattr(args, key, None)
        if override is not None:
            values[key] = override
    if args.tasks is not None:
        values["tasks"] = tuple(
            part.strip() for part in args.tasks.split(",") if part.strip()
        )
    spec = spec_from_values(values)
    spec = _fill_default_messages(spec)
    # 目录深度随 --dir / packages 子目录变化，engine_path 一律按实际位置换算
    return replace(spec, engine_path=_default_engine_path(spec.root))


def create_main(argv: list[str] | None = None) -> int:
    """``python3 cli.py create <resource>`` 的统一入口。"""
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or raw[0].startswith("-"):
        _print_errors(
            "缺少资源类型",
            [
                f"用法：{PROG} <{' | '.join(RESOURCES)}> --name <名字>",
                "三类资源：project（独立进程）/ module / task（内置引擎）",
            ],
        )
        return EXIT_USAGE

    parser = _build_create_parser()
    args = parser.parse_args(raw)

    if not args.name:
        _print_errors(
            "缺少资源名",
            [
                f"用法：{PROG} {args.resource} --name <名字>",
                "名字规则：snake_case，小写字母/数字/下划线，且不以数字开头",
            ],
        )
        return EXIT_USAGE

    try:
        spec = _create_spec(args)
    except ScaffoldError as exc:
        _print_errors("参数有误", exc.errors)
        return EXIT_USAGE

    errors = validate(spec) + validate_target(spec)
    if errors:
        _print_errors("参数校验未通过", errors)
        return EXIT_USAGE

    for warning in preflight_warnings(spec):
        print(f"⚠️  {warning}", file=sys.stderr)

    if args.dry_run:
        return _print_plan(spec)

    spec.root.mkdir(parents=True, exist_ok=True)
    print(f"✅ 创建 {spec.resource}：{spec.name} → {spec.root}")
    code = _write_pending(spec, overwrite=args.overwrite)
    if code != EXIT_OK:
        return code

    print("\n下一步：")
    print(f"  1) 按需修改 {spec.root / spec.config_name}")
    print(f"  2) cd {spec.root}")
    print("  3) python3 scaffold.py init    # 按配置生成全部代码")
    return EXIT_OK


__all__ = ["build_parser", "create_main", "main", "spec_from_values"]


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
