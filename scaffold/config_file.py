"""配置文件模板与解析（INI）。

为什么用 INI 而不是 TOML：引擎基线是 Python 3.10（见 README「Python 3.10+」），
``tomllib`` 3.11 才有；INI 走标准库 ``configparser``，零依赖，且原生支持 ``#`` 注释，
满足「模板里每个参数都写清用途/取值/示例」的要求。

优先级：**命令行 > 配置文件 > ProjectSpec 默认值**（CLI 只在显式传入时覆盖）。
"""

from __future__ import annotations

import configparser
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .spec import ProjectSpec

SECTION_PROJECT = "project"
SECTION_ENGINE = "engine"
SECTION_COMPONENTS = "components"
SECTION_MESSAGES = "messages"
SECTION_TRANSPORT = "transport"

# 配置文件键 → ProjectSpec 字段（名字不同才需要映射）
_KEY_TO_FIELD: dict[tuple[str, str], str] = {
    (SECTION_PROJECT, "name"): "name",
    (SECTION_PROJECT, "kind"): "resource",
    (SECTION_PROJECT, "dir"): "directory",
    (SECTION_PROJECT, "description"): "description",
    (SECTION_PROJECT, "tasks"): "tasks",
    (SECTION_PROJECT, "service_prefix"): "service_prefix",
    (SECTION_PROJECT, "mode"): "mode",
    (SECTION_PROJECT, "tick_interval"): "tick_interval",
    (SECTION_PROJECT, "execution"): "execution",
    (SECTION_PROJECT, "python"): "python",
    (SECTION_PROJECT, "overwrite"): "overwrite",
    (SECTION_MESSAGES, "input"): "input_topic",
    (SECTION_MESSAGES, "output"): "output_topic",
    (SECTION_TRANSPORT, "backend"): "transport",
    (SECTION_TRANSPORT, "guarantee"): "guarantee",
    (SECTION_TRANSPORT, "pub_address"): "pub_address",
    (SECTION_TRANSPORT, "sub_address"): "sub_address",
    (SECTION_TRANSPORT, "redis_url"): "redis_url",
    (SECTION_TRANSPORT, "redis_group"): "redis_group",
    (SECTION_ENGINE, "path"): "engine_path",
    (SECTION_ENGINE, "http_host"): "http_host",
    (SECTION_ENGINE, "http_port"): "http_port",
    (SECTION_ENGINE, "api_port"): "api_port",
    (SECTION_ENGINE, "heartbeat_interval"): "heartbeat_interval",
    (SECTION_ENGINE, "token"): "engine_token",
    (SECTION_COMPONENTS, "extension"): "with_extension",
    (SECTION_COMPONENTS, "tests"): "with_tests",
    (SECTION_COMPONENTS, "scripts"): "with_scripts",
    (SECTION_COMPONENTS, "makefile"): "with_makefile",
    (SECTION_COMPONENTS, "readme"): "with_readme",
    (SECTION_COMPONENTS, "gitignore"): "with_gitignore",
}

_INT_FIELDS = frozenset({"http_port", "api_port"})
_FLOAT_FIELDS = frozenset({"tick_interval", "heartbeat_interval"})
_BOOL_FIELDS = frozenset(
    {
        "overwrite",
        "with_extension",
        "with_tests",
        "with_scripts",
        "with_makefile",
        "with_readme",
        "with_gitignore",
    }
)
_LIST_FIELDS = frozenset({"tasks"})

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})


class ConfigError(ValueError):
    """配置文件语法/取值错误；``errors`` 逐条列出，CLI 直接打印。"""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


TEMPLATE = """\
# ============================================================================
# task_engine 资源 — 配置文件模板（project.cfg / module.cfg / task.cfg 通用）
#
# 三类资源由同一条命令体系创建，区别只在生命周期与运行模式：
#   python cli.py create project --name <名字>   # 独立进程，受引擎生命周期控制与监控
#   python cli.py create module  --name <名字>   # 依附引擎现有进程，受引擎控制与监控
#   python cli.py create task    --name <名字>   # 内置引擎，载体由引擎动态决策
#
# 创建命令只会写出本配置文件与 scaffold.py 两类文件，不预置其他内容。
# 生成代码：进入资源目录执行 `python3 scaffold.py init`（按本文件参数生成全部代码）。
#
# 需要重新生成时：python3 scaffold.py init [--dry-run|--with-overwrite]
# 优先级：命令行 > 本文件 > 内置默认值（命令行只在显式传入时覆盖）。
# 校验失败会一次列出全部问题，不会生成半成品目录。
# ============================================================================

[project]
# 项目名（必填）：snake_case，将作为 Python 包名与 `python -m <name>` 的模块名。
# 取值：^[a-z][a-z0-9_]*$，≤40 字符，不能是关键字，不能与 task_engine/tasks/tests 等重名。
# 示例：demo_project
name = demo_project

# 资源类型（由 create 命令写入，一般不用手改）：
#   project — 独立进程运行，引擎负责生命周期控制与状态监控
#   module  — 依附引擎现有进程执行（线程载体），完全受引擎控制
#   task    — 内置于引擎，线程/进程载体由引擎动态决策
# 取值：project / module / task
kind = project

# 项目位置：留 . 时有两种含义——
#   · 配置文件所在目录名 == 项目名（就地生成）→ 就在该目录原地生成；
#   · 否则 → 当前工作目录下新建 <项目名>/。
# 取值：任意可写路径（相对路径按当前工作目录解析）。示例：/opt/plugins
dir = .

# 项目一句话说明：写进 README、pyproject 注释与日志 banner。
# 取值：非空且不含换行。示例：图像检测任务集合
description = task_engine 外部任务子项目

# 初始任务列表：逗号分隔的 snake_case 名字，每个任务生成 tasks/<名字>_task.py。
# 取值：至少 1 个；不能重复；不能占用 base/bus/extension/health 等保留名。
# 示例：detect, report
tasks = demo

# 服务名前缀：任务注册到引擎时的名字为 <前缀>_<任务名>，必须全局唯一。
# 取值：snake_case；留空则等于项目名。示例：demo
service_prefix =

# 任务形态：
#   tick      — 周期任务，run_once 立即返回，runs 正常递增（推荐，最易观测）
#   streaming — 流式任务，run_once 常驻循环，延迟更低但 runs 恒为 0
# 取值：tick / streaming
mode = tick

# tick 模式的执行周期（秒）；streaming 模式用作空转让出 CPU 的间隔。
# 取值：[0.1, 3600]（引擎调度下限就是 0.1s）。示例：2.5
tick_interval = 1.0

# 任务跑在哪（决定生成的入口代码与引擎关系）：
#   inline   — 注册进引擎，由引擎自动决定线程/异步/进程载体并统一控制、监控
#   external — 独立进程执行；通过租约心跳把 runs/errors/last_result 回报引擎，
#              引擎仍能看到状态并下发 pause/resume/stop 指令（不自动重启）
# 取值：inline / external（project 用 external，module/task 用 inline）
execution = inline

# Makefile 使用的 Python 解释器（生成的命令都走它）。
# 取值：可执行文件名或绝对路径。示例：/opt/plugins/env/bin/python
python = python3

# 目标目录已存在且非空时是否允许覆盖同名文件。
# 取值：true / false
overwrite = false

[messages]
# 输入订阅消息名（必填）：本节点从系统内其他节点消费的事件主题。
# 取值：非空且不含空白，≤64 字符；create 命令会预填 <服务前缀>.input。示例：demo.input
input =

# 输出消息名（必填）：本节点把结果发布给系统内其他节点的事件主题。
# 取值：非空且不含空白，≤64 字符；create 命令会预填 <服务前缀>.output。示例：demo.output
output =

[transport]
# 消息传输后端：
#   local — 引擎进程内事件总线（仅 realtime；兼容既有单进程场景）
#   nng   — 跨进程 NNG PUB/SUB（仅 realtime，不持久化）
#   auto  — realtime 自动选 nng，reliable 自动选 redis（AUTO 永不选 local）
#   redis — Redis Stream consumer group（realtime / reliable 均可）
# 取值：local / nng / auto / redis；reliable 只能使用 auto / redis
backend = local

# 投递保证：realtime 允许丢消息；reliable 在处理成功后才 ACK，采用 at-least-once。
# 取值：realtime / reliable。可靠重投仍需业务持久幂等，不代表 exactly-once。
guarantee = realtime

# nng / auto+realtime：本节点输出监听地址（PUB listen）；留空表示本节点不发布。
# 取值：tcp://host:port 或 ipc:///path。示例：tcp://127.0.0.1:5588
pub_address =

# nng / auto+realtime：上游发布地址（SUB dial）；留空表示本节点不订阅。
# 取值：tcp://host:port 或 ipc:///path。示例：tcp://127.0.0.1:5587
sub_address =

# redis / auto+reliable：Redis 连接 URL；必须带 redis:// 或 rediss:// scheme。
# 示例：redis://127.0.0.1:6379/0；URL 含密码时注意配置文件访问权限。
redis_url =

# Redis consumer group；留空时由服务前缀派生，同一消费组共同消费输入主题。
redis_group =

[engine]
# task_engine 目录相对项目根的位置（用于注入 sys.path 与 Makefile 调 cli.py）。
# 取值：相对路径或绝对路径。示例：../task_engine
path = ../task_engine

# 引擎 HealthServer / APIServer 的绑定地址。
# 取值：非空字符串；跨机访问才改成 0.0.0.0（并自行加鉴权）。示例：127.0.0.1
http_host = 127.0.0.1

# HealthServer 端口（/status、/health、/ready）。
# 取值：[1, 65535] 且不能与 api_port 相同。示例：8775
http_port = 8775

# APIServer 端口（REST API + 扩展路由）。
# 取值：[1, 65535] 且不能与 http_port 相同。示例：8776
api_port = 8776

# 外部任务心跳周期（秒）：仅 execution = external 时生效。
# 引擎在 3 × 该值收不到心跳时把任务标记为 lost。
# 取值：[0.5, 300]。示例：5
heartbeat_interval = 5.0

# 连接引擎 APIServer 的鉴权 token：仅 execution = external 时生效。
# 留空表示引擎未启用鉴权（仅限回环地址）。示例：change-me
token =

[components]
# 生成两个文件：tasks/extension.py 与对应的 --extension 启动参数。
# 取值：true / false
extension = true

# 生成 tests/（conftest + 配置测试 + 任务测试），可直接 pytest。
# 取值：true / false
tests = true

# 生成 scripts/smoke.py（起引擎→断言→优雅停机的自动验收）。
# 取值：true / false
scripts = true

# 生成 Makefile（up/down/status/smoke/test/lint/type/check）。
# 取值：true / false
makefile = true

# 生成 README.md（目录地图 + 运行方式 + 排错）。
# 取值：true / false
readme = true

# 生成 .gitignore（.runtime/、__pycache__/ 等）。
# 取值：true / false
gitignore = true
"""


def _replace_value(text: str, key: str, value: str) -> str:
    """替换模板中 ``key = ...`` 的默认值行；模板缺少该键时报错而不是静默忽略。"""
    if "\n" in value or "\r" in value:
        raise ConfigError([f"配置项 {key} 不能包含换行：{value!r}"])
    pattern = re.compile(rf"^{re.escape(key)}[ \t]*=[ \t]*.*$", re.MULTILINE)
    replaced, count = pattern.subn(f"{key} = {value}", text, count=1)
    if count == 0:
        raise ConfigError([f"配置模板缺少 {key!r} 默认值行，无法写入 {value!r}"])
    return replaced


def render_template(
    *,
    name: str | None = None,
    description: str | None = None,
    values: Mapping[str, str] | None = None,
) -> str:
    """把模板里的示例值替换成用户给定的值（其余注释原样保留）。

    ``values`` 以配置文件键为键（如 ``kind`` / ``execution`` / ``input``），
    供 ``create`` 命令按资源类型预填默认值。
    """
    text = TEMPLATE
    overrides: dict[str, str] = {}
    if name:
        overrides["name"] = name
    if description:
        overrides["description"] = description
    overrides.update(values or {})
    for key, value in overrides.items():
        text = _replace_value(text, key, value)
    return text


def write_template(
    path: Path,
    *,
    overwrite: bool = False,
    name: str | None = None,
    description: str | None = None,
    values: Mapping[str, str] | None = None,
) -> Path:
    """写出配置模板；已存在且未允许覆盖时报错（不静默改用户文件）。"""
    if path.exists() and not overwrite:
        raise ConfigError([f"{path} 已存在；加 --overwrite 覆盖，或先备份后删除"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_template(name=name, description=description, values=values),
        encoding="utf-8",
    )
    return path


def _parse_bool(raw: str, *, where: str, errors: list[str]) -> bool | None:
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    errors.append(f"{where} 需要布尔值（true/false），实际为 {raw!r}")
    return None


def load_file(path: Path) -> dict[str, object]:
    """读取配置文件，返回 ``{ProjectSpec 字段: 值}``；错误一次性抛出。"""
    if not path.exists():
        raise ConfigError([f"配置文件不存在：{path}"])

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text(encoding="utf-8"), source=str(path))
    except (configparser.Error, UnicodeDecodeError) as exc:
        raise ConfigError([f"配置文件解析失败（{path}）：{exc}"]) from None

    errors: list[str] = []
    values: dict[str, object] = {}

    known_sections = {
        SECTION_PROJECT,
        SECTION_MESSAGES,
        SECTION_TRANSPORT,
        SECTION_ENGINE,
        SECTION_COMPONENTS,
    }
    for section in parser.sections():
        if section not in known_sections:
            errors.append(
                f"未知小节 [{section}]；可用小节：{', '.join(sorted(known_sections))}"
            )
            continue
        allowed = {key for sec, key in _KEY_TO_FIELD if sec == section}
        for key in parser.options(section):
            if key not in allowed:
                errors.append(
                    f"[{section}] 存在未知参数 {key!r}；可用：{', '.join(sorted(allowed))}"
                )

    for (section, key), field_name in _KEY_TO_FIELD.items():
        if not parser.has_option(section, key):
            continue
        raw = parser.get(section, key)
        where = f"[{section}] {key}"
        if field_name in _LIST_FIELDS:
            items = tuple(part.strip() for part in raw.split(",") if part.strip())
            if not items:
                errors.append(f"{where} 不能为空（示例：detect, report）")
                continue
            values[field_name] = items
        elif field_name in _BOOL_FIELDS:
            parsed = _parse_bool(raw, where=where, errors=errors)
            if parsed is not None:
                values[field_name] = parsed
        elif field_name in _INT_FIELDS:
            try:
                values[field_name] = int(raw.strip())
            except ValueError:
                errors.append(f"{where} 需要整数，实际为 {raw!r}")
        elif field_name in _FLOAT_FIELDS:
            try:
                values[field_name] = float(raw.strip())
            except ValueError:
                errors.append(f"{where} 需要数字，实际为 {raw!r}")
        else:
            values[field_name] = raw.strip()

    if errors:
        raise ConfigError(errors)
    return values


def merge(*layers: dict[str, object]) -> dict[str, object]:
    """按顺序合并多层参数，后者覆盖前者；``None`` 视为「未显式提供」而被忽略。"""
    merged: dict[str, object] = {}
    for layer in layers:
        for key, value in layer.items():
            if value is None:
                continue
            merged[key] = value
    return merged


def _render_bool(value: bool) -> str:
    return "true" if value else "false"


def dump_resolved(spec: ProjectSpec) -> str:
    """把生效参数写成可复现的配置文件（生成到资源目录内，便于回溯）。"""
    return "\n".join(
        [
            f"# 本文件由 `task_engine.cli create {spec.resource}` 生成，记录生成时的生效参数。",
            "# 需要重新生成（或复制到别处）：",
            f"#   cd . && python3 scaffold.py   # 等价于 {spec.create_command}",
            "",
            f"[{SECTION_PROJECT}]",
            f"name = {spec.name}",
            f"kind = {spec.resource}",
            "dir = .",
            f"description = {spec.description}",
            f"tasks = {', '.join(spec.tasks)}",
            f"service_prefix = {spec.service_prefix}",
            f"mode = {spec.mode}",
            f"tick_interval = {spec.tick_interval:g}",
            f"execution = {spec.execution}",
            f"python = {spec.python}",
            f"overwrite = {_render_bool(spec.overwrite)}",
            "",
            f"[{SECTION_MESSAGES}]",
            f"input = {spec.resolved_input_topic}",
            f"output = {spec.resolved_output_topic}",
            "",
            f"[{SECTION_TRANSPORT}]",
            f"backend = {spec.transport}",
            f"guarantee = {spec.guarantee}",
            f"pub_address = {spec.pub_address}",
            f"sub_address = {spec.sub_address}",
            f"redis_url = {spec.redis_url}",
            f"redis_group = {spec.redis_group}",
            "",
            f"[{SECTION_ENGINE}]",
            f"path = {spec.engine_path}",
            f"http_host = {spec.http_host}",
            f"http_port = {spec.http_port}",
            f"api_port = {spec.api_port}",
            f"heartbeat_interval = {spec.heartbeat_interval:g}",
            f"token = {spec.engine_token}",
            "",
            f"[{SECTION_COMPONENTS}]",
            f"extension = {_render_bool(spec.with_extension)}",
            f"tests = {_render_bool(spec.with_tests)}",
            f"scripts = {_render_bool(spec.with_scripts)}",
            f"makefile = {_render_bool(spec.with_makefile)}",
            f"readme = {_render_bool(spec.with_readme)}",
            f"gitignore = {_render_bool(spec.with_gitignore)}",
            "",
        ]
    )


def resolved_values(spec: ProjectSpec) -> dict[str, Any]:
    """把 spec 摊平成配置文件同构的字典（测试与回写用）。"""
    return {
        "name": spec.name,
        "resource": spec.resource,
        "directory": spec.directory,
        "description": spec.description,
        "tasks": spec.tasks,
        "service_prefix": spec.service_prefix,
        "mode": spec.mode,
        "tick_interval": spec.tick_interval,
        "execution": spec.execution,
        "python": spec.python,
        "overwrite": spec.overwrite,
        "input_topic": spec.resolved_input_topic,
        "output_topic": spec.resolved_output_topic,
        "transport": spec.transport,
        "guarantee": spec.guarantee,
        "pub_address": spec.pub_address,
        "sub_address": spec.sub_address,
        "redis_url": spec.redis_url,
        "redis_group": spec.redis_group,
        "engine_path": spec.engine_path,
        "http_host": spec.http_host,
        "http_port": spec.http_port,
        "api_port": spec.api_port,
        "heartbeat_interval": spec.heartbeat_interval,
        "engine_token": spec.engine_token,
        "with_extension": spec.with_extension,
        "with_tests": spec.with_tests,
        "with_scripts": spec.with_scripts,
        "with_makefile": spec.with_makefile,
        "with_readme": spec.with_readme,
        "with_gitignore": spec.with_gitignore,
    }


__all__ = [
    "ConfigError",
    "SECTION_MESSAGES",
    "TEMPLATE",
    "dump_resolved",
    "load_file",
    "merge",
    "render_template",
    "resolved_values",
    "write_template",
]
