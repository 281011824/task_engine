"""资源规格：``create project|module|task`` 的全部可配置项、默认值与校验规则。

设计约束：

* **一处定义默认值**：``ProjectSpec`` 的字段默认值就是唯一来源，配置文件模板
  由它渲染生成（见 ``config_file.TEMPLATE``），CLI 参数默认值也来自它；
* **纯校验**：``validate()`` 不碰文件系统，方便单测；涉及目录的检查单独放
  ``validate_target()``；
* **一次报全**：校验返回错误列表而不是抛第一个错，用户一次就能改完。
"""

from __future__ import annotations

import keyword
import re
from dataclasses import MISSING, dataclass, fields
from pathlib import Path

MODE_TICK = "tick"
MODE_STREAMING = "streaming"
MODES = (MODE_TICK, MODE_STREAMING)

# 任务跑在哪：
#   inline   — 注册进引擎，由引擎决定载体（thread/async/process）并统一控制监控
#   external — 独立进程运行，通过租约心跳把状态回报给引擎（引擎仍可监控与下发指令）
EXECUTION_INLINE = "inline"
EXECUTION_EXTERNAL = "external"
EXECUTIONS = (EXECUTION_INLINE, EXECUTION_EXTERNAL)

# 三类资源对应三种生命周期与运行模式：
#   project — 独立进程运行，由任务引擎统一控制与监控（execution = external，process 载体）
#   module  — 依附任务引擎现有进程执行，完全受引擎控制（execution = inline，process 载体）
#   task    — 内置于任务引擎，线程/进程载体由引擎动态决策（execution = inline，载体 auto）
RESOURCE_PROJECT = "project"
RESOURCE_MODULE = "module"
RESOURCE_TASK = "task"
RESOURCES = (RESOURCE_PROJECT, RESOURCE_MODULE, RESOURCE_TASK)

RESOURCE_CONFIG_NAMES = {
    RESOURCE_PROJECT: "project.cfg",
    RESOURCE_MODULE: "module.cfg",
    RESOURCE_TASK: "task.cfg",
}
# 默认生成位置：相对 task_engine 的同级目录 packages/
RESOURCE_PACKAGE_DIRS = {
    RESOURCE_PROJECT: "packages/projects",
    RESOURCE_MODULE: "packages/modules",
    RESOURCE_TASK: "packages/tasks",
}
RESOURCE_EXECUTIONS = {
    RESOURCE_PROJECT: EXECUTION_EXTERNAL,
    RESOURCE_MODULE: EXECUTION_INLINE,
    RESOURCE_TASK: EXECUTION_INLINE,
}

MIN_INTERVAL = 0.1  # 引擎调度下限：core/base.py 里 delay = max(raw_delay, 0.1)

# 消息传输后端：local 仅进程内；auto 按投递保证选择 nng / redis
TRANSPORT_LOCAL = "local"
TRANSPORT_NNG = "nng"
TRANSPORT_AUTO = "auto"
TRANSPORT_REDIS = "redis"
TRANSPORTS = (TRANSPORT_LOCAL, TRANSPORT_NNG, TRANSPORT_AUTO, TRANSPORT_REDIS)
GUARANTEE_REALTIME = "realtime"
GUARANTEE_RELIABLE = "reliable"
GUARANTEES = (GUARANTEE_REALTIME, GUARANTEE_RELIABLE)
MAX_INTERVAL = 3600.0
MIN_HEARTBEAT = 0.5
MAX_HEARTBEAT = 300.0
MAX_PORT = 65535
MAX_NAME_LENGTH = 40
MAX_TOPIC_LENGTH = 64

# 任务文件名会被引擎扫描，这些名字有特殊含义或会与引擎内部模块冲突
RESERVED_TASK_NAMES = frozenset(
    {"base", "bus", "extension", "registry", "health", "config", "app", "__init__"}
)
# 生成的项目是顶层包，不能用这些会与引擎/工具链重名的名字
RESERVED_PROJECT_NAMES = frozenset(
    {"task_engine", "tasks", "tests", "scripts", "docs", "examples", "core", "services"}
)

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]*$")


class ScaffoldError(RuntimeError):
    """参数或环境错误：``errors`` 里逐条列出，CLI 直接打印。"""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


@dataclass(frozen=True)
class TaskEntry:
    """一个待生成任务的派生信息（文件、类名、服务名都由任务名推导）。"""

    name: str

    @property
    def module(self) -> str:
        return f"{self.name}_task"

    @property
    def file_name(self) -> str:
        return f"{self.module}.py"

    @property
    def class_name(self) -> str:
        return "".join(part.capitalize() for part in self.name.split("_")) + "Task"

    @property
    def params_class(self) -> str:
        return "".join(part.capitalize() for part in self.name.split("_")) + "Params"


@dataclass(frozen=True)
class ProjectSpec:
    """生成一个外部任务子项目所需的全部参数（默认值即推荐值）。"""

    name: str
    directory: str = "."
    description: str = "task_engine 外部任务子项目"
    tasks: tuple[str, ...] = ("demo",)
    service_prefix: str = ""
    mode: str = MODE_TICK
    tick_interval: float = 1.0
    execution: str = EXECUTION_INLINE
    heartbeat_interval: float = 5.0
    engine_token: str = ""
    engine_path: str = "../task_engine"
    http_host: str = "127.0.0.1"
    http_port: int = 8775
    api_port: int = 8776
    python: str = "python3"
    with_extension: bool = True
    with_tests: bool = True
    with_scripts: bool = True
    with_makefile: bool = True
    with_readme: bool = True
    with_gitignore: bool = True
    overwrite: bool = False
    # 资源类型：决定默认目录、配置文件名与运行形态（project / module / task）
    resource: str = RESOURCE_PROJECT
    # 消息名：留空时按服务前缀派生（<prefix>.input / <prefix>.output）
    input_topic: str = ""
    output_topic: str = ""
    # 消息传输：默认保留 local；auto 按 guarantee 选择 nng / redis
    transport: str = TRANSPORT_LOCAL
    guarantee: str = GUARANTEE_REALTIME
    pub_address: str = ""
    sub_address: str = ""
    redis_url: str = ""
    redis_group: str = ""

    # ---------------------------------------------------------------- 派生属性
    @property
    def prefix(self) -> str:
        """服务名/主题/路由前缀；未显式指定时与项目名一致。"""
        return self.service_prefix or self.name

    @property
    def config_name(self) -> str:
        """该资源类型的配置文件文件名（project.cfg / module.cfg / task.cfg）。"""
        return RESOURCE_CONFIG_NAMES.get(self.resource, f"{self.resource}.cfg")

    @property
    def resolved_input_topic(self) -> str:
        """生效的输入订阅消息名；未显式配置时按服务前缀派生。"""
        return self.input_topic.strip() or f"{self.prefix}.input"

    @property
    def resolved_output_topic(self) -> str:
        """生效的输出消息名；未显式配置时按服务前缀派生。"""
        return self.output_topic.strip() or f"{self.prefix}.output"

    @property
    def task_carrier(self) -> str:
        """生成的任务类 ``execution`` 值。

        project / module 的资源体本身跑在独立进程里，任务载体固定为
        ``process``；内置 task 交给引擎在线程 / 异步 / 进程之间动态决策。
        """
        if self.is_external or self.resource == RESOURCE_MODULE:
            return "process"
        return "auto"

    @property
    def create_command(self) -> str:
        """可复现该资源的创建命令（写进 README 与错误提示）。"""
        return f"python3 cli.py create {self.resource} --name {self.name}"

    @property
    def env_prefix(self) -> str:
        """环境变量前缀，例如 ``DEMO_``。"""
        return f"{self.name.upper()}_"

    @property
    def root(self) -> Path:
        """项目根目录（``directory`` 是父目录，项目落在 ``<directory>/<name>``）。"""
        return Path(self.directory).expanduser().resolve() / self.name

    @property
    def entries(self) -> tuple[TaskEntry, ...]:
        return tuple(TaskEntry(name=task) for task in self.tasks)

    @property
    def service_names(self) -> tuple[str, ...]:
        return tuple(f"{self.prefix}_{entry.name}" for entry in self.entries)

    @property
    def task_count(self) -> int:
        return len(self.tasks)

    @property
    def is_external(self) -> bool:
        """是否生成「外部进程执行」形态（不启动引擎，靠心跳被引擎监控）。"""
        return self.execution == EXECUTION_EXTERNAL

    @property
    def engine_url(self) -> str:
        """外部形态下要连接的引擎 APIServer 地址。"""
        return f"http://{self.http_host}:{self.api_port}"


def spec_defaults() -> dict[str, object]:
    """``ProjectSpec`` 的字段默认值（用于配置文件模板与 CLI 缺省）。"""
    return {
        field.name: field.default
        for field in fields(ProjectSpec)
        if field.default is not MISSING
    }


def _check_identifier(value: str, *, label: str, errors: list[str]) -> None:
    if not value:
        errors.append(f"{label} 不能为空")
    elif not _IDENT_RE.match(value):
        errors.append(
            f"{label} 必须是 snake_case（小写字母/数字/下划线，且不以数字开头）：{value!r}"
        )
    elif keyword.iskeyword(value):
        errors.append(f"{label} 不能是 Python 关键字：{value!r}")
    elif len(value) > MAX_NAME_LENGTH:
        errors.append(f"{label} 太长（{len(value)} > {MAX_NAME_LENGTH}）：{value!r}")


def _check_topic(value: str, *, label: str, errors: list[str]) -> None:
    """消息名必须非空、无空白、长度受控，便于跨节点对齐与日志检索。"""
    if not value:
        errors.append(f"{label} 不能为空：在配置 [messages] 填写，或用命令行参数覆盖")
    elif any(char.isspace() for char in value):
        errors.append(f"{label} 不能包含空白字符：{value!r}")
    elif len(value) > MAX_TOPIC_LENGTH:
        errors.append(f"{label} 太长（{len(value)} > {MAX_TOPIC_LENGTH}）：{value!r}")


def validate(spec: ProjectSpec) -> list[str]:
    """校验参数的合法性（不碰文件系统），返回全部错误。"""
    errors: list[str] = []

    _check_identifier(spec.name, label="项目名 name", errors=errors)
    if spec.name in RESERVED_PROJECT_NAMES:
        errors.append(f"项目名 {spec.name!r} 是保留名，会与引擎目录重名")
    if not spec.description.strip():
        errors.append("description 不能为空")
    if "\n" in spec.description:
        errors.append("description 不能包含换行")

    if not spec.tasks:
        errors.append("tasks 至少需要一个任务名")
    seen: set[str] = set()
    for task in spec.tasks:
        _check_identifier(task, label="任务名", errors=errors)
        if task in RESERVED_TASK_NAMES:
            errors.append(f"任务名 {task!r} 是保留名（引擎/本项目内部模块占用）")
        if task in seen:
            errors.append(f"任务名重复：{task!r}")
        seen.add(task)

    prefix = spec.prefix
    _check_identifier(prefix, label="服务前缀 service_prefix", errors=errors)
    class_names = [entry.class_name for entry in spec.entries]
    # 任务名重复时已报过「重复」，这里只检查不同名字是否撞类名，避免同一个根因报两遍
    if len(set(spec.tasks)) == len(spec.tasks) and len(set(class_names)) != len(
        class_names
    ):
        errors.append(f"任务类名冲突（换一个任务名）：{class_names}")

    if spec.mode not in MODES:
        errors.append(f"mode 只能是 {' / '.join(MODES)}，实际为 {spec.mode!r}")
    if spec.execution not in EXECUTIONS:
        errors.append(
            f"execution 只能是 {' / '.join(EXECUTIONS)}，实际为 {spec.execution!r}"
        )
    if spec.transport not in TRANSPORTS:
        errors.append(
            f"transport 只能是 {' / '.join(TRANSPORTS)}，实际为 {spec.transport!r}"
        )
    if spec.guarantee not in GUARANTEES:
        errors.append(
            f"guarantee 只能是 {' / '.join(GUARANTEES)}，实际为 {spec.guarantee!r}"
        )
    if spec.guarantee == GUARANTEE_RELIABLE and spec.transport in (
        TRANSPORT_LOCAL,
        TRANSPORT_NNG,
    ):
        errors.append("guarantee=reliable 时 transport 只能是 auto / redis")

    needs_nng = spec.transport == TRANSPORT_NNG or (
        spec.transport == TRANSPORT_AUTO and spec.guarantee == GUARANTEE_REALTIME
    )
    if needs_nng:
        if not spec.pub_address.strip() and not spec.sub_address.strip():
            errors.append(
                "transport=nng 或 auto+realtime 时 pub_address / sub_address 至少填一个"
            )
        for label, address in (
            ("pub_address", spec.pub_address),
            ("sub_address", spec.sub_address),
        ):
            if address.strip() and "://" not in address:
                errors.append(
                    f"{label} 需要 scheme（如 tcp://127.0.0.1:5588）：{address!r}"
                )

    needs_redis = spec.transport == TRANSPORT_REDIS or (
        spec.transport == TRANSPORT_AUTO and spec.guarantee == GUARANTEE_RELIABLE
    )
    redis_url = spec.redis_url.strip()
    if needs_redis and not redis_url:
        errors.append("transport=redis 或 auto+reliable 时 redis_url 不能为空")
    if redis_url and not redis_url.startswith(("redis://", "rediss://")):
        errors.append("redis_url 必须使用 redis:// 或 rediss:// scheme")

    local_bus = spec.transport == TRANSPORT_LOCAL
    if (
        local_bus
        and spec.execution == EXECUTION_EXTERNAL
        and spec.mode == MODE_STREAMING
    ):
        errors.append(
            "execution=external + transport=local 只支持 mode=tick：外部进程与引擎"
            "不共享事件总线；需要流式请把 [transport] backend 改为 nng"
        )
    elif local_bus and spec.mode == MODE_STREAMING and spec.task_carrier == "process":
        errors.append(
            "mode=streaming + process 载体 + transport=local 收不到事件（主题在子进程里）；"
            "请改用 mode=tick，或把 [transport] backend 改为 nng"
        )
    if not MIN_HEARTBEAT <= spec.heartbeat_interval <= MAX_HEARTBEAT:
        errors.append(
            f"heartbeat_interval 必须在 [{MIN_HEARTBEAT:g}, {MAX_HEARTBEAT:g}] 秒，"
            f"实际为 {spec.heartbeat_interval}"
        )
    if "\n" in spec.engine_token or "\r" in spec.engine_token:
        errors.append("engine_token 不能包含换行")
    if not MIN_INTERVAL <= spec.tick_interval <= MAX_INTERVAL:
        errors.append(
            f"tick_interval 必须在 [{MIN_INTERVAL:g}, {MAX_INTERVAL:g}] 秒，"
            f"实际为 {spec.tick_interval}"
        )

    for label, port in (("http_port", spec.http_port), ("api_port", spec.api_port)):
        if not 1 <= port <= MAX_PORT:
            errors.append(f"{label} 必须在 [1, {MAX_PORT}]，实际为 {port}")
    if spec.http_port == spec.api_port:
        errors.append(f"http_port 与 api_port 不能相同（都是 {spec.http_port}）")

    if not spec.http_host.strip():
        errors.append("http_host 不能为空")
    if not spec.engine_path.strip():
        errors.append("engine_path 不能为空")
    if not spec.python.strip():
        errors.append("python 不能为空")

    if spec.resource not in RESOURCES:
        errors.append(
            f"资源类型只能是 {' / '.join(RESOURCES)}，实际为 {spec.resource!r}"
        )
    _check_topic(spec.input_topic, label="输入订阅消息名", errors=errors)
    _check_topic(spec.output_topic, label="输出消息名", errors=errors)
    if (
        spec.input_topic.strip()
        and spec.input_topic.strip() == spec.output_topic.strip()
    ):
        errors.append(f"输入订阅消息名与输出消息名不能相同（都是 {spec.input_topic}）")

    return errors


def validate_target(spec: ProjectSpec) -> list[str]:
    """校验目标目录状态（需要文件系统）。"""
    root = spec.root
    errors: list[str] = []
    if root.exists() and not root.is_dir():
        errors.append(f"目标路径已存在且不是目录：{root}")
    elif root.is_dir() and not spec.overwrite:
        # 有本类型的配置文件说明是本工具建的目录：允许「增量补全」，不报非空
        has_marker = (root / spec.config_name).is_file()
        leftovers = [
            item.name for item in root.iterdir() if item.name != spec.config_name
        ]
        if leftovers and not has_marker:
            errors.append(
                f"目标目录非空：{root}（含 {', '.join(sorted(leftovers)[:5])}；"
                "加 --overwrite 允许覆盖同名文件）"
            )
    parent = root.parent
    if parent.exists() and not parent.is_dir():
        errors.append(f"父路径不是目录：{parent}")
    return errors


def preflight_warnings(spec: ProjectSpec) -> list[str]:
    """不阻塞生成的提醒（引擎路径不存在等）：照常生成，但把风险说清楚。"""
    warnings: list[str] = []
    engine_root = (spec.root / spec.engine_path).resolve()
    if not (engine_root / "__init__.py").exists():
        warnings.append(
            f"未在 {engine_root} 找到 task_engine 包；生成的项目会按 engine_path 注入 sys.path，"
            "如引擎在别处请改 --engine-path"
        )
    return warnings


__all__ = [
    "EXECUTIONS",
    "EXECUTION_EXTERNAL",
    "EXECUTION_INLINE",
    "GUARANTEES",
    "GUARANTEE_REALTIME",
    "GUARANTEE_RELIABLE",
    "MAX_HEARTBEAT",
    "MAX_INTERVAL",
    "MAX_TOPIC_LENGTH",
    "MIN_HEARTBEAT",
    "MIN_INTERVAL",
    "MODES",
    "MODE_STREAMING",
    "MODE_TICK",
    "RESOURCES",
    "RESOURCE_CONFIG_NAMES",
    "RESOURCE_EXECUTIONS",
    "RESOURCE_MODULE",
    "RESOURCE_PACKAGE_DIRS",
    "RESOURCE_PROJECT",
    "RESOURCE_TASK",
    "TRANSPORTS",
    "TRANSPORT_AUTO",
    "TRANSPORT_LOCAL",
    "TRANSPORT_NNG",
    "TRANSPORT_REDIS",
    "ProjectSpec",
    "ScaffoldError",
    "TaskEntry",
    "preflight_warnings",
    "spec_defaults",
    "validate",
    "validate_target",
]
