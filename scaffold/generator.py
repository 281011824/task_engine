"""把 ``ProjectSpec`` 渲染成一个可被 task_engine 直接加载的子项目。

模板放在 ``templates/project/`` 下（真实文件，便于阅读与 diff），占位符统一用
``{{字段}}``；未替换的占位符会**直接报错**而不是生成带 ``{{...}}`` 的坏代码。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from . import config_file
from .spec import ProjectSpec, ScaffoldError, TaskEntry

TEMPLATE_ROOT = Path(__file__).resolve().parent / "templates" / "project"

_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


@dataclass(frozen=True)
class GenerationResult:
    """生成结果；``written`` 按相对路径排序，输出稳定便于测试与 diff。"""

    root: Path
    written: tuple[Path, ...]
    preserved: tuple[Path, ...] = ()

    @property
    def relative(self) -> tuple[str, ...]:
        return tuple(str(path.relative_to(self.root)) for path in self.written)


def _template_text(name: str) -> str:
    path = TEMPLATE_ROOT / name
    if not path.is_file():
        raise ScaffoldError([f"模板缺失：{path}"])
    return path.read_text(encoding="utf-8")


def _render(name: str, context: Mapping[str, str]) -> str:
    text = _template_text(name)
    for key, value in context.items():
        text = text.replace("{{" + key + "}}", value)
    leftover = sorted(set(_PLACEHOLDER_RE.findall(text)))
    if leftover:
        raise ScaffoldError([f"模板 {name} 存在未替换的占位符：{leftover}"])
    return text


def _literal(names: list[str]) -> str:
    """渲染成 Python 列表字面量；用双引号，避免生成的文件被 formatter 再改一遍。"""
    return "[" + ", ".join(f'"{name}"' for name in names) + "]"


def _smoke_port(port: int) -> int:
    """验收脚本默认用「项目端口 +100」，避免和正在运行的实例抢端口。"""
    return port + 100 if port <= 65435 else port - 100


def _config_blocks(spec: ProjectSpec) -> dict[str, str]:
    """config.py 里「仅外部形态才需要」的引擎连接字段；inline 时全部展开为空。"""
    if not spec.is_external:
        return {
            "engine_constants": "",
            "engine_fields": "",
            "engine_validation": "",
            "engine_env_str": "",
            "engine_env_float": "",
        }
    return {
        "engine_constants": (
            f'DEFAULT_ENGINE_URL = "{spec.engine_url}"\n'
            f'DEFAULT_ENGINE_TOKEN = "{spec.engine_token}"\n'
            f"DEFAULT_HEARTBEAT_INTERVAL = {spec.heartbeat_interval:g}"
        ),
        "engine_fields": (
            "    engine_url: str = DEFAULT_ENGINE_URL\n"
            "    engine_token: str = DEFAULT_ENGINE_TOKEN\n"
            "    heartbeat_interval: float = DEFAULT_HEARTBEAT_INTERVAL\n\n"
        ),
        "engine_validation": (
            "        if not self.engine_url.strip():\n"
            '            raise ValueError("engine_url must not be blank")\n'
            "        if self.heartbeat_interval <= 0:\n"
            '            raise ValueError("heartbeat_interval must be > 0")\n'
            "\n"
        ),
        "engine_env_str": (
            '    "ENGINE_URL": "engine_url",\n    "ENGINE_TOKEN": "engine_token",\n'
        ),
        "engine_env_float": '    "HEARTBEAT_INTERVAL": "heartbeat_interval",\n',
    }


def _readme_blocks(spec: ProjectSpec) -> dict[str, str]:
    """README 随 execution 变化的三段：形态说明、快速开始、观测方式。"""
    if not spec.is_external:
        return {
            "execution_note": (
                "任务注册进引擎，**由引擎决定执行载体**（线程 / 异步 / 进程）"
                "并统一控制与监控。"
            ),
            "quickstart": (
                "```bash\n"
                "# 在本目录执行\n"
                "make up          # 启动引擎（前台，Ctrl+C 停机）\n"
                "make status      # 另开终端：引擎视角的任务列表\n"
                "make smoke       # 自动验收：起引擎 → 断言 → 优雅停机\n"
                "```"
            ),
            "app_row": (
                "| `app.py` | 组合根：预检、拼引擎参数、写 `.runtime/engine.pid` |\n"
                f"| `services/extension.py` | 引擎扩展：CLI 参数、`/{spec.prefix}/status` 路由 |"
            ),
            "config_extra_rows": (
                f"| `{spec.env_prefix}HTTP_HOST` | `{spec.http_host}` | 绑定地址 |\n"
                f"| `{spec.env_prefix}HTTP_PORT` | `{spec.http_port}` | HealthServer 端口 |\n"
                f"| `{spec.env_prefix}API_PORT` | `{spec.api_port}` | APIServer 端口 |"
            ),
            "observe_block": (
                f"* `http://{spec.http_host}:{spec.http_port}/status` — "
                "引擎视角：每个任务的 runs / errors / last_result\n"
                f"* `http://{spec.http_host}:{spec.api_port}/{spec.prefix}/status` — "
                "业务视角：健康结论 + 计数 + 各任务新鲜度"
            ),
        }
    return {
        "execution_note": (
            "本形态下任务是**独立进程**，不启动引擎：`run.py` 注册到已运行的引擎，"
            "按周期发心跳与最近结果，并轮询引擎下发的 pause / resume / stop 指令。\n\n"
            "引擎侧视图：`GET /api/v1/external/tasks`（或 `cli.py list` 的第二张表）。"
            "超过 3 个心跳周期没有心跳会标成 `lost`；进程崩溃引擎**不会自动重启**，"
            "只会如实报告失联。"
        ),
        "quickstart": (
            "先确保引擎已运行（本机任意实例即可）：\n\n"
            "```bash\n"
            f"# 引擎地址来自 config.py / {{env_prefix}}ENGINE_URL（默认 {spec.engine_url}）\n"
            "make up       # 启动本项目的任务进程（前台，Ctrl+C 停机）\n"
            "make status   # 另开终端：引擎视角（含外部任务租约与心跳年龄）\n"
            "make smoke    # 自动验收：起进程 → 等引擎看到心跳 → 下发 stop → 断言退出\n"
            "```"
        ).replace("{{env_prefix}}", spec.env_prefix),
        "app_row": (
            "| `run.py` | 外部执行入口：跑任务 + 心跳上报（不启动引擎） |\n"
            "| `client.py` | 引擎客户端：注册 / 心跳 / 拉取控制指令 |"
        ),
        "config_extra_rows": (
            "| `{prefix}ENGINE_URL` | `{url}` | 引擎 APIServer 地址 |\n"
            "| `{prefix}ENGINE_TOKEN` | `{token}` | 引擎鉴权 token（空=免鉴权） |\n"
            "| `{prefix}HEARTBEAT_INTERVAL` | `{hb}` | 心跳周期（秒） |\n"
            "| `{prefix}HTTP_PORT` | `{http}` | 仅预留（外部形态不启动 HealthServer） |"
        ).format(
            prefix=spec.env_prefix,
            url=spec.engine_url,
            token=spec.engine_token or "（空）",
            hb=spec.heartbeat_interval,
            http=spec.http_port,
        ),
        "observe_block": (
            f"* `GET {spec.engine_url}/api/v1/external/tasks` — "
            "引擎侧租约列表（状态 / 心跳年龄 / runs / errors / last_result）\n"
            f"* `python {spec.engine_path}/cli.py list` — 第二张表就是外部任务\n"
            "* 心跳年龄超过 `3 × heartbeat_interval` → `lost`；恢复心跳即回到 `running`"
        ),
    }


def build_context(spec: ProjectSpec) -> dict[str, str]:
    """全局占位符（单个任务的占位符由 ``task_context`` 追加）。"""
    entries = spec.entries
    bullets = "\n".join(
        f"- `{entry.file_name}` → 服务名 `{spec.prefix}_{entry.name}`"
        f"（类 `{entry.class_name}`）"
        for entry in entries
    )
    class_prefix = "".join(part.capitalize() for part in spec.name.split("_"))
    external = spec.is_external
    ctx: dict[str, str] = {
        "name": spec.name,
        "description": spec.description,
        "resource": spec.resource,
        "config_name": spec.config_name,
        "create_command": spec.create_command,
        "input_topic": spec.resolved_input_topic,
        "output_topic": spec.resolved_output_topic,
        "transport": spec.transport,
        "guarantee": spec.guarantee,
        "pub_address": spec.pub_address,
        "sub_address": spec.sub_address,
        "redis_url": spec.redis_url,
        "redis_group": spec.redis_group,
        "publish_output": (
            "False" if external or spec.task_carrier == "process" else "True"
        ),
        "prefix": spec.prefix,
        "env_prefix": spec.env_prefix,
        "class_prefix": class_prefix,
        "mode": spec.mode,
        "execution": spec.execution,
        "tick_interval": f"{spec.tick_interval:g}",
        "heartbeat_interval": f"{spec.heartbeat_interval:g}",
        "engine_url": spec.engine_url,
        "http_host": spec.http_host,
        "http_port": str(spec.http_port),
        "api_port": str(spec.api_port),
        "smoke_http_port": str(_smoke_port(spec.http_port)),
        "smoke_api_port": str(_smoke_port(spec.api_port)),
        "python": spec.python,
        "engine_path": spec.engine_path,
        "task_count": str(spec.task_count),
        "task_bullets": bullets,
        "task_carrier": spec.task_carrier,
        "service_names_literal": _literal(
            [f"{spec.prefix}_{entry.name}" for entry in entries]
        ),
        "task_imports": "\n".join(
            f"from {spec.name}.tasks.{entry.module} import {entry.class_name}"
            "  # noqa: E402"
            for entry in entries
        ),
        "task_classes_literal": "[" + ", ".join(e.class_name for e in entries) + "]",
        "entry_command": f"python -m {spec.name}",
        "entry_module": "run" if external else "app",
        "layout_rows": (
            "    run.py         外部执行入口：跑任务 + 心跳上报（不启动引擎）\n"
            "    client.py      引擎客户端：注册 / 心跳 / 拉取控制指令\n"
            "    input/         输入订阅模块：输入主题订阅与事件拉取\n"
            "    services/      服务模块：配置单例、健康判定、总线原语\n"
            "    data/          数据模块：记录模型与有界存储\n"
            "    tasks/         任务模块：ThreadService 子类与任务基类\n"
            "    workflow/      工作流模块：输入 → 落库 → 发布编排\n"
            "    output/        输出发布模块：输出主题发布"
            if external
            else "    app.py         组合根：预检 + 拼引擎参数 + 写 PID\n"
            "    input/         输入订阅模块：输入主题订阅与事件拉取\n"
            "    services/      服务模块：配置单例、健康判定、总线原语、引擎扩展\n"
            "    data/          数据模块：记录模型与有界存储\n"
            "    tasks/         任务模块：ThreadService 子类与任务基类\n"
            "    workflow/      工作流模块：输入 → 落库 → 发布编排\n"
            "    output/        输出发布模块：输出主题发布"
        ),
        "with_extension": "True" if (spec.with_extension and not external) else "False",
        "with_tests": "True" if spec.with_tests else "False",
        "up_command": (
            "$(PY) run.py"
            if external
            else (
                "cd $(PARENT) && $(PY) -m $(PKG) "
                "--http-port $(HTTP_PORT) --api-port $(API_PORT)"
            )
        ),
        "up_help": (
            "启动外部任务进程（前台；需引擎已在运行，Ctrl+C 停机）"
            if external
            else "启动引擎（前台，Ctrl+C 停机）"
        ),
        "pid_file": ".runtime/external.pid" if external else ".runtime/engine.pid",
        "status_command": (
            "$(PY) $(ENGINE)/cli.py list --api-url $(API)"
            if external
            else "$(PY) $(ENGINE)/cli.py list --health-url $(HEALTH) --api-url $(API)"
        ),
        # Makefile 里的可选 target：缺组件时给出明确提示而不是让 make 报「文件不存在」
        "smoke_target": (
            "smoke:\n\t$(PY) scripts/smoke.py"
            if spec.with_scripts
            else 'smoke:\n\t@echo "生成时未包含 scripts/（components.scripts = false）"'
        ),
        "test_recipe": (
            "$(PY) -m pytest tests -q"
            if spec.with_tests
            else '@echo "生成时未包含 tests/（components.tests = false）"'
        ),
    }
    ctx.update(_config_blocks(spec))
    ctx.update(_readme_blocks(spec))
    return ctx


def task_context(spec: ProjectSpec, entry: TaskEntry) -> dict[str, str]:
    """单个任务模板的额外占位符。"""
    return {
        "task": entry.name,
        "task_module": entry.module,
        "task_file": entry.file_name,
        "class_name": entry.class_name,
        "params_class": entry.params_class,
        "service_name": f"{spec.prefix}_{entry.name}",
        # external / module 走线程载体；内置 task 交给引擎动态决策
        "task_execution": spec.task_carrier,
    }


def collect_files(spec: ProjectSpec) -> list[tuple[str, str]]:
    """返回 ``[(相对路径, 文件内容)]``，按生成顺序排列。"""
    ctx = build_context(spec)
    external = spec.is_external
    files: list[tuple[str, str]] = [
        ("__init__.py", _render("__init__.py.tmpl", ctx)),
        ("__main__.py", _render("__main__.py.tmpl", ctx)),
    ]
    if external:
        # 外部进程形态：不启动引擎，也不注册扩展；入口是 run.py，另带引擎客户端
        files.extend(
            [
                ("run.py", _render("run.py.tmpl", ctx)),
                ("client.py", _render("client.py.tmpl", ctx)),
            ]
        )
    else:
        files.append(("app.py", _render("app.py.tmpl", ctx)))
    files.extend(
        [
            ("config.py", _render("config.py.tmpl", ctx)),
            ("pyproject.toml", _render("pyproject.toml.tmpl", ctx)),
            ("requirements.txt", _render("requirements.txt.tmpl", ctx)),
            (spec.config_name, config_file.dump_resolved(spec)),
            # 服务模块：配置单例、健康判定、总线原语（+ inline 的引擎扩展）
            ("services/__init__.py", _render("services/__init__.py.tmpl", ctx)),
            ("services/runtime.py", _render("services/runtime.py.tmpl", ctx)),
            ("services/health.py", _render("services/health.py.tmpl", ctx)),
            ("services/bus.py", _render("services/bus.py.tmpl", ctx)),
            (
                "services/transport.py",
                _render("services/transport.py.tmpl", ctx),
            ),
            ("services/policy.py", _render("services/policy.py.tmpl", ctx)),
            # 输入订阅模块
            ("input/__init__.py", _render("input/__init__.py.tmpl", ctx)),
            ("input/subscriber.py", _render("input/subscriber.py.tmpl", ctx)),
            # 数据模块
            ("data/__init__.py", _render("data/__init__.py.tmpl", ctx)),
            ("data/models.py", _render("data/models.py.tmpl", ctx)),
            ("data/store.py", _render("data/store.py.tmpl", ctx)),
            # 工作流模块
            ("workflow/__init__.py", _render("workflow/__init__.py.tmpl", ctx)),
            ("workflow/pipeline.py", _render("workflow/pipeline.py.tmpl", ctx)),
            # 输出发布模块
            ("output/__init__.py", _render("output/__init__.py.tmpl", ctx)),
            ("output/publisher.py", _render("output/publisher.py.tmpl", ctx)),
            # 任务模块
            ("tasks/__init__.py", _render("tasks/__init__.py.tmpl", ctx)),
            (
                "tasks/base.py",
                _render(f"tasks/base_{spec.mode}.py.tmpl", ctx),
            ),
        ]
    )

    if spec.with_extension and not external:
        files.append(
            ("services/extension.py", _render("services/extension.py.tmpl", ctx))
        )

    for entry in spec.entries:
        files.append(
            (
                f"tasks/{entry.file_name}",
                _render(
                    f"tasks/task_{spec.mode}.py.tmpl",
                    {**ctx, **task_context(spec, entry)},
                ),
            )
        )

    if spec.with_tests:
        files.append(("tests/conftest.py", _render("tests/conftest.py.tmpl", ctx)))
        files.extend(
            [
                ("tests/test_config.py", _render("tests/test_config.py.tmpl", ctx)),
                ("tests/test_data.py", _render("tests/test_data.py.tmpl", ctx)),
                ("tests/test_workflow.py", _render("tests/test_workflow.py.tmpl", ctx)),
            ]
        )
        for entry in spec.entries:
            files.append(
                (
                    f"tests/test_{entry.module}.py",
                    _render(
                        f"tests/test_task_{spec.mode}.py.tmpl",
                        {**ctx, **task_context(spec, entry)},
                    ),
                )
            )

    if spec.with_scripts:
        smoke_tmpl = (
            "scripts/smoke_external.py.tmpl" if external else "scripts/smoke.py.tmpl"
        )
        files.append(("scripts/smoke.py", _render(smoke_tmpl, ctx)))
    if spec.with_makefile:
        files.append(("Makefile", _render("Makefile.tmpl", ctx)))
    if spec.with_readme:
        files.append(("README.md", _render("README.md.tmpl", ctx)))
    if spec.with_gitignore:
        files.append((".gitignore", _render("gitignore.tmpl", ctx)))

    return files


def generate(spec: ProjectSpec) -> GenerationResult:
    """写出缺失的文件；已存在的文件默认**保留**（避免覆盖用户改过的代码）。

    需要强制刷新模板文件时用 ``overwrite=True``（CLI: ``--with-overwrite``）。
    """
    root = spec.root
    written: list[Path] = []
    preserved: list[Path] = []
    try:
        for relative, content in collect_files(spec):
            target = root / relative
            if target.exists() and not spec.overwrite:
                preserved.append(target)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            written.append(target)
    except OSError as exc:
        raise ScaffoldError([f"写入失败：{exc}"]) from None
    written.sort()
    preserved.sort()
    return GenerationResult(
        root=root, written=tuple(written), preserved=tuple(preserved)
    )


__all__ = [
    "GenerationResult",
    "TEMPLATE_ROOT",
    "build_context",
    "collect_files",
    "generate",
    "task_context",
]
