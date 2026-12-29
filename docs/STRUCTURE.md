# 目录结构与职责规范

> 本文档是 `task_engine/` 重构后的**布局唯一真源**：新增文件前先查「落位决策表」，
> 目录职责或边界有变化时同步更新本文档与 `README.md` 的目录树。

## 1. 顶层布局

```
task_engine/
├── __init__.py       顶层 re-export（导入顺序即依赖顺序）
├── run.py            引擎启动入口（组合根：参数、扩展、协调、信号）
├── cli.py            本地 CLI（启停 / 状态 / 单任务控制）
├── Makefile          快捷命令（run / test / demo / audit-gate）
├── pyproject.toml    ruff / mypy 配置
├── core/             ① 核心模块
├── common/           ⑪ 公共基础组件（线程池/进程池/队列/时间/脱敏/日志上下文，零业务语义）
├── messages/         ⑫ 跨模块/跨进程消息协议（ProtoBuf 单一真源）
├── network/          ② 网络接口模块
├── docs/             ③ 文档模块（含 docs/specs/）
├── tests/            ④ 测试模块
├── scripts/          ⑤ 脚本模块（含 scripts/deploy/）
├── tasks/            ⑥ 任务实例模块
├── adapters/         ⑦ 适配器模块
├── business/         ⑧ 特殊功能模块
├── scaffold/         ⑨ 子项目脚手架（new-project）
├── config/           ⑩ 统一配置目录（engine.json / tasks/*.json / registry.json）
├── examples/         可运行示例（demo / usecases / remote 客户端）
└── task_io_logs/     运行期产物（events.jsonl、jobs.db、日志）
```

`run.py` 与 `cli.py` 刻意留在仓库根：对外启动命令
`python cli.py run --http-port 8765 ...` 与 `python run.py` 不能随重构改变。
`examples/` 不属于九类模块，它是**可运行入口**（教程与端到端自测），
因此不放进 `tests/`，避免被 pytest 误收集。

## 2. 模块目录的职责

### ① `core/` — 核心模块

存放任务引擎的纯逻辑：生命周期、调度、发现、事件、扩展契约、持久队列与协调。

| 内容 | 示例 |
|------|------|
| 核心基类 | `base.py`（ThreadService） |
| 执行载体 | `execution.py`（`execution` 声明解析：thread / async / process / auto） |
| 外部任务监控 | `external.py`（租约表：注册 / 心跳判活 / pause-resume-stop 指令队列） |
| 核心配置 / 契约 | `params.py`、`task_levels.py`、`extensions.py` |
| 任务与进程管理 | `task_manager.py`、`process_service.py`、`worker*.py`、`job_queue.py` |
| 发现与历史 | `registry.py`、`hot_registry.py`、`history.py` |
| 事件总线 | `events.py` |
| 多实例协调 | `coordination/` |

**不存放**：HTTP handler、Socket 协议实现、任何业务字段（止盈/订单/行情等）。

### ② `network/` — 网络接口模块

统一归类「协议 ↔ 引擎内部对象」的转换代码。

| 内容 | 示例 |
|------|------|
| 协议无关执行入口 | `transport.py`：`RunRequest` / `RunResult` / `dispatch()` |
| 底层话题传输 | `pubsub.py`：local / NNG 帧、压缩、传输统计（兼容接口） |
| 统一消息门面 | `messaging/`：MessageBus、声明式路由、NNG / Redis Stream 适配 |
| 消息控制观测 | `messaging/extension.py`、`messaging/panel.html`（`GET /messaging`）、`messaging/dataplane.py`（跨进程唯一键聚合） |
| HTTP 服务端 | `http/api_server.py`、`http/health.py`、`http/sse.py` |
| 控制与监控面板 | `http/panel.html`（由 `GET /panel` 直接返回，无构建链） |

**边界**：
- `transport.py` 只做「消息 → 类路径 → 实例化 → 执行」的收敛，三种入口
  （HTTP / Redis Stream / NNG）共用同一份校验与执行逻辑。
- `network/` 不感知业务语义，也不 import `business/`；由
  `tests/test_core_purity.py` 同时守护 `core/` 与 `network/`。
- **任务形态的协议客户端**（`tasks/redis_consumer.py`、`tasks/nng_consumer.py`、
  `tasks/nng_control.py`）留在 `tasks/`：它们是「可被引擎调度、有生命周期」的
  `ThreadService` 子类，属于任务实例而非协议层；它们只调用 `network.transport`。
- `__init__.py` 保持零导入，避免 `transport` / `api_server` 反向引用顶层包时
  形成循环导入；使用方写全路径 `from task_engine.network.transport import ...`。

### ③ `docs/` — 文档模块

| 内容 | 示例 |
|------|------|
| 上手与教程 | `README.md`、`../README.md` |
| 架构与设计 | `architecture.html`、`multi-instance-coordination.html`、`STRUCTURE.md` |
| 长期设计目标与开发准则 | `design-guidelines.md`（通信、可靠投递、持久化与归档的规范真源） |
| 运维清单 | `deployment_checklist.md` |
| 审计 / 复盘 / 测试报告 | `task-engine-audit*.html`、`test_report_*.md` |
| 设计 Spec 与冒烟报告归档 | `specs/`（原仓库根 `specs/` 整体迁入） |

日期命名的报告属于**历史证据**，按当时路径记录，不随重构回改；
需要反映新布局的文档（README、教程、架构图、检查清单）必须同步更新。

### ④ `tests/` — 测试模块

| 内容 | 示例 |
|------|------|
| pytest 套件 | `test_*.py` |
| 夹具与公共数据 | `conftest.py` |
| 演示型测试客户端 | `local_task.py`、`remote_task.py`、`examples.py` |
| 性能基准 | `bench_task_engine.py` |
| 低延迟审计与 SLO 门禁 | `audit/`（`run_gate.py` + `bench_*.py` + `slo.json`） |

测试通过 `PYTHONPATH=..`（仓库根 = 包目录）以 `task_engine.*` 全路径导入，
不依赖 cwd；新增测试沿用该约定。

### ⑤ `scripts/` — 脚本模块

存放「不随引擎启动、由人或定时器触发」的可执行脚本。

| 内容 | 示例 |
|------|------|
| 运维脚本 | `db_maintenance.py`（WAL checkpoint + 一致性备份） |
| 质量门禁 | `quality_gate.py`（lint + format + 类型 + 全量 pytest）、`type_gate.py`（core 零基线）、`drill/`（演练与证据清单） |
| 跨平台演示 / 联调 | `nng_cross_platform_server.py`、`windows_nng_producer.py` |
| 状态面板 | `monitor.py` |
| 部署模板 | `deploy/task-engine.service.example`（systemd，`Type=notify` + `WatchdogSec=60`） |
| 监控模板 | `deploy/prometheus.yml.example`（抓取）、`deploy/alerts.yml.example`（12 条告警规则，含订单流与控制面 SLO） |

脚本允许在文件头做 `sys.path` 自举（`parents[2]` 指向包根），
但**不得**把业务逻辑或协议实现写进脚本。

### ⑥ `tasks/` — 任务实例模块

存放 `ThreadService` 子类：示例任务、消费端任务、热发现任务。
任务发现根固定为 `task_engine.tasks`，因此该目录保持扁平（不建子包），
新增任务直接丢 `.py` 即可被 `discover_services()` 发现。

**外部定义、内部引用**：`tasks/video_samples.py` 是引用层示例——业务定义在
`video_samples` 子项目，本目录只放一层**继承**（不能原样 `import`，否则
`__module__` 仍在外部包，`discover_services` 不会发现）。引用缺失时模块导入
失败并留下 ERROR 日志，引擎跳过该组任务继续启动。

**不存放**：基类、注册表、协议实现、业务规则。

### ⑦ `adapters/` — 适配器模块

存放与外部系统 / 正式版 `stock_services` 的兼容层。

| 内容 | 示例 |
|------|------|
| 依赖桥接 | `bridge.py`（`StockServiceBase`、`construct_stock_service`） |

适配器可以 import `core/`，但不能被 `core/` / `network/` 反向 import。
logger 名为 `task_engine.adapters`。

### ⑧ `business/` — 特殊功能模块

存放业务定制逻辑，通过 `Extension` 契约挂载，核心不感知。

| 内容 | 示例 |
|------|------|
| 交易业务 | `trading/`（extension / runtime / engine / feed / executor / models / store / api） |

挂载方式：`--extension task_engine.business.trading`。
业务可以依赖 `core/`、`network/`，但方向不可逆。

### ⑨ `scaffold/` — 子项目脚手架

`cli.py new-project` 的实现：把「参数契约 → project.cfg → 项目骨架」收敛在一处，
模板只渲染、不执行生成结果。

| 内容 | 示例 |
|------|------|
| 参数契约与校验 | `spec.py`（字段默认值、取值范围、跨字段约束） |
| 配置文件读写 | `config_file.py`（`project.cfg` 模板含全部参数注释） |
| 模板渲染与落位 | `generator.py`（只补缺失文件，`--with-overwrite` 才强刷） |
| 命令行入口 | `scaffold/cli.py`（`--init-config` / `--config` / `--execution`） |
| 骨架模板 | `templates/project/`（inline：`app.py`；external：`run.py` + `client.py`） |

**边界**：脚手架不 import 引擎运行时对象，只依赖 stdlib；模板不是测试
（`templates/` 已在 ruff 的 `extend-exclude` 中），生成物的正确性由
`tests/test_scaffold.py` 覆盖（含 `compile()` 与模板默认值一致性）。

### ⑩ `config/` — 统一配置目录

「引擎参数 + 每个任务的参数 + 运行期注册快照」的唯一落点，JSON 格式（stdlib 可写）。

| 内容 | 示例 |
|------|------|
| 引擎参数 | `engine.json`（`server` / `runtime` / `execution` / `jobs` / `coordination` / `logging` / `panel` / `external`） |
| 单任务参数 | `tasks/<name>.json`（`enabled` / `params` / `note` 归用户，元数据由引擎维护） |
| 运行期快照 | `registry.json`（所有已注册任务 + status / paused / runs / errors） |
| 读写与校验 | `store.py`（`ConfigStore`：严格校验、原子写、`sync()` 同步动态注册） |
| 周期同步 | `loop.py`（`ConfigSyncLoop`：1–5s 一次，异常只记录不致命） |

**边界**：`config/` 只被 `run.py`（读参数 / 启动同步）与 `network/http/api_server.py`
（面板读写配置）依赖，不反向 import 业务或核心运行对象；`tasks/*.json` 与
`registry.json` 属运行期产物，已在 `.gitignore` 中忽略。

### ⑪ `common/` — 公共基础组件

统一收拢零业务语义、仅依赖 Python 标准库的可复用基础组件；`core/`、`network/`、
`business/` 可依赖它，它不反向依赖任何引擎层。

| 内容 | 示例 |
|------|------|
| 有界可复用守护线程池 | `thread_pool.py`（`BoundedDaemonThreadPool`，供 JobRunner 使用） |
| 进程池封装 | `process_pool.py`（`BoundedProcessPool`，面向短任务/CPU 批处理，区别于 `core.worker_pool` 的常驻服务宿主） |
| 队列组件 | `queue.py`（`LockedQueue` 有锁有界队列、`SPSCQueue` CPython GIL 原子无显式锁队列、`create_queue` 工厂） |
| 时间工具 | `timeutils.py`（`utc_now` / `utc_ms_now`，统一毫秒 UTC ISO） |
| 脱敏规则 | `redaction.py`（日志/审计/快照共用） |
| 日志上下文/格式 | `logging_utils.py`（request_id/trace_id contextvars、结构化 JSON/文本格式、脱敏） |

**边界**：`common/` 不 import `core/`、`network/`、`business/`、`messages/`；
队列工厂仅支持 `locked` 与 `spsc` 两种后端，未知后端显式 fail-loud，不静默回退。

### ⑫ `messages/` — 跨模块消息协议（ProtoBuf）

所有跨模块/跨进程通信协议的单一真源：

| 内容 | 示例 |
|------|------|
| 协议定义 | `protocol.proto`（`MarketSnapshot` / `TradingCommand` / `MonitorStatus` / `MessageEnvelope`） |
| Python 绑定 | `protocol_pb2.py` + `protocol_pb2.pyi`（protoc 生成 + 类型桩；生成文件已从 ruff/mypy 检查中排除） |
| 编解码与校验 | `codec.py`（deterministic 序列化、信封版本/必填字段校验、`MessageCodecError` fail-loud） |
| 统一导出 | `__init__.py`（消息类 + 编解码函数） |

**边界**：新增协议必须先改 `protocol.proto` 再重新生成绑定；业务模块不得另起
协议格式。`messages/` 只依赖可选 `protobuf`（已在 `requirements-optional.txt` 与
`requirements.lock` 固定），`core/` 与 `common/` 仍保持零第三方依赖。

## 3. 依赖方向

```
                 ┌──────────────┐
                 │ run.py / cli │  组合根
                 └──────┬───────┘
        ┌───────────────┼────────────────┐
        ▼               ▼                ▼
   ┌─────────┐    ┌──────────┐    ┌────────────┐
   │business │    │ adapters │    │  examples  │
   └────┬────┘    └────┬─────┘    └─────┬──────┘
        │              │                │
        └──────────────┴────────┬───────┘
                                ▼
                        ┌──────────────┐
                        │   network/   │  协议收敛
                        └──────┬───────┘
                               ▼
                        ┌──────────────┐        ┌──────────────┐
                        │    core/     │───────▶│   common/    │  纯基础组件
                        └──────┬───────┘        └──────────────┘
                               │
                               ▼
                        ┌──────────────┐
                        │  messages/   │  ProtoBuf 协议真源
                        └──────────────┘
```

规则：
1. 只允许上层依赖下层；`core/` 不 import `network/`、`business/`、`adapters/`。
2. `network/` 不 import `business/`；业务通过 `Extension` 注册路由，而非被核心引用。
3. 顶层 `__init__.py` 的 import 顺序是依赖顺序（`core.base` 先于
   `network.*`），不要按字母重排；该文件已有 `# noqa: I001` 说明。
4. 任务（`tasks/`）只依赖 `core/` 与 `network/`，不依赖 `business/`。
5. `tasks/` 引用引擎之外的任务定义时，只能"继承一层"再暴露（见 `tasks/video_samples.py`），
   且外部包不可用时必须能明确报错并跳过，不能让引擎启动失败。
6. `common/` 是零业务语义的基础层，可被上层依赖，但不得 import `core/`、
   `network/`、`business/` 或 `messages/`；`messages/` 只提供协议定义/编解码，
   不 import 业务实现。`core/thread_pool.py` 与 `core/security/redaction.py`
   保留薄兼容自旧路径导出，真实实现分别位于 `common/thread_pool.py` 与
   `common/redaction.py`。

## 4. 落位决策表

| 你要新增的内容 | 放到哪里 | 关键约束 |
|----------------|----------|----------|
| 新的任务类型 | `tasks/<name>.py` | 继承 `ThreadService`，类名唯一，目录保持扁平 |
| 声明任务用哪种执行载体 | 任务类属性 `execution = "auto" / "thread" / "async" / "process"` | 只声明，不自己开线程/进程；非法声明启动失败 |
| 引用引擎外部的任务定义 | `tasks/<ref>.py` 继承一层后暴露 | 原样 import 不会被发现；外部包缺失要可跳过 |
| 新的子项目骨架 / 模板 | `scaffold/templates/project/` + `generator.py` 落位 | 参数默认值只改 `spec.py`，模板由测试保证一致 |
| 新的跨模块/跨进程消息协议 | `messages/protocol.proto` + 重新生成 `protocol_pb2.py`/`.pyi` + `codec.py` 校验 | 单一 ProtoBuf 真源；不得在业务模块另起协议格式 |
| 新的可复用基础组件（线程/进程/队列/时间/脱敏等） | `common/` | 零业务语义、仅 stdlib；不得反向 import core/network/business/messages |
| 新的协议入口（Kafka / gRPC / ZMQ） | `network/` 新增 consumer 适配 + 复用 `transport.dispatch()` + 协议消息定义放 `messages/` | 不要复制执行逻辑 |
| 新的 HTTP 端点 | 业务用 `Extension` + `RouteRegistry`；通用探针放 `network/http/` | 鉴权在统一入口完成 |
| 新的核心调度能力 | `core/` | 禁止业务字段；补 `test_core_purity` 覆盖 |
| 新的业务规则 | `business/<domain>/` | 必须经 `Extension` 挂载 |
| 新的外部系统兼容 | `adapters/` | 单向依赖，不反向 |
| 一次性运维 / 演示脚本 | `scripts/` | 允许 `sys.path` 自举 |
| systemd / 部署模板 | `scripts/deploy/` | 保持 `.example` 后缀 |
| 新的单元 / 集成测试 | `tests/test_<area>.py` | 全路径 import `task_engine.*` |
| 性能 / SLO 基准 | `tests/audit/` | 注册到 `slo.json` 与 `run_gate.py` |
| 教程 / 设计 / 报告 | `docs/`；历史归档进 `docs/specs/` | 活文档随代码更新 |

## 5. 导入基准

```python
# 推荐：从顶层拿常用对象
from task_engine import ThreadService, APIServer, HealthServer, dispatch

# 需要细粒度时用分层路径
from task_engine.core.base import ThreadService
from task_engine.core.events import EventBus
from task_engine.core.execution import resolve_execution
from task_engine.core.external import ExternalTaskRegistry
from task_engine.common.thread_pool import BoundedDaemonThreadPool
from task_engine.common.queue import LockedQueue, create_queue
from task_engine.messages import MarketSnapshot, MessageEnvelope, make_envelope
from task_engine.network.transport import RunRequest, RunResult
from task_engine.network.http.api_server import APIServer
from task_engine.network.http.health import HealthServer
from task_engine.network.http import sse
```

旧路径（`task_engine.core.api_server` / `core.health` / `core.sse` /
`core.transport` / `task_engine.adapter`）已随本次重构移除，**不提供兼容 shim**；
如遇到旧路径，按上表替换。

## 6. 重构后的验证方式

```bash
cd task_engine
export TASK_ENGINE_TEST_REDIS_URL='redis://:<password>@127.0.0.1:6379/2'
export AUDIT_REDIS_URL="$TASK_ENGINE_TEST_REDIS_URL"
PYTHONPATH=.. python scripts/quality_gate.py       # lint + format + core 0 类型 + audit mypy + 全量 pytest
PYTHONPATH=.. python tests/audit/run_gate.py --profile quick   # 本地 SLO 诊断（report-only）
make audit-gate-strict                            # full ×3 + 真实 Redis + forbid-skip
make compileall                                   # 语法快速校验
```

合并/发布以真实 CI 的 `quality`、`gate_perf` 和聚合 `Required quality gate` 为准；
本地 quick/report-only、单独 pytest 或推送 main 都不能替代该证据。
