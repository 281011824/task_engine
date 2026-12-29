# 🛠️ task_engine — 最小可运行的后台任务引擎

`stock_services` 任务引擎的**独立副本**。核心层零业务依赖：单机 sample 模式不需要 MySQL / Redis / Tushare；多实例协调模式需要 Redis；业务扩展（如 `business/trading`）按需引入自己的依赖（`redis`），核心代码不随之改变。
复制整个 `task_engine/` 目录到任意 Python 3.10+ 项目即可使用。

> 本轮新增三条能力：任务只需**声明**执行载体（`thread/async/process/auto`），实际载体由引擎解析决定；外部进程任务可通过**租约 + 心跳**纳入同一套监控与控制；`python cli.py create project|module|task` 可按三种生命周期生成资源骨架。

**📖 架构、教程与交付进度 →** [docs/architecture.html](docs/architecture.html)
（整体架构 · 单机/多实例实操 · 容错与安全 · API/CLI 速查 · 45 分钟浸泡证据 · 后续路线）

**🧑‍💻 第三方开发者教程 →** [docs/developer-guide.html](docs/developer-guide.html)
（15 分钟跑通 · 写任务 · 执行载体与外部任务 · Extension/事件总线 · 远程链路 · 多实例 · 生产部署与质量门禁）

**📁 目录职责与新增文件落位 →** [docs/STRUCTURE.md](docs/STRUCTURE.md)

**金融生产整改与 NO-GO 台账 →** [docs/financial-production-guidance.md](docs/financial-production-guidance.md)
（八维审核 · 模块边界 · 易用性/复杂度门禁 · 分批整改与验收）

```
task_engine/
├── README.md                    ← 你在看的教程
├── Makefile                     ← 快捷命令
├── pyproject.toml               ← ruff / mypy 配置（非分发包，无 [project]）
├── run.py                       ← 引擎启动入口（main + run_engine 主逻辑）
├── cli.py                       ← 本地 CLI（python cli.py <cmd>，零 curl）
├── __init__.py                  ← 顶层 re-export（ThreadService / APIServer / EventBus / Extension 等）
├── common/                      ← 公共基础组件（线程池/进程池/队列/时间/脱敏，零业务、仅 stdlib）
├── messages/                    ← ProtoBuf 协议真源（行情快照/交易指令/监控状态/统一信封 + codec）
├── core/                        ← ① 核心模块（零业务语义、零网络协议）
│   ├── base.py                  │   ThreadService 基类（守护线程 + Event 唤醒 + 指数退避）
│   ├── execution.py             │   执行载体声明与解析（thread / async / process / auto）
│   ├── external.py              │   外部任务租约表（注册 / 心跳判活 / 指令队列）
│   ├── registry.py              │   自动发现 discover_services + 反射注入 construct_service + 多包合并
│   ├── hot_registry.py          │   热发现注册表（文件 sha256 版本化 / 滚动升级）
│   ├── process_service.py       │   子进程隔离（Pipe + heartbeat + 指数退避自动重启）
│   ├── events.py                │   通用事件总线（主题 / 重放 / 合并 / Gap）
│   ├── extensions.py            │   扩展契约 Extension + RouteRegistry + 加载器
│   ├── job_queue.py             │   持久化任务队列（租约 / 重试 / 死信 / 优先级）
│   ├── worker.py                │   Worker 子进程执行器
│   ├── worker_pool.py           │   Manager + Worker 池与自动扩缩
│   ├── task_manager.py          │   一次性任务状态机（6 状态 + 合法迁移表）
│   ├── params.py                │   任务参数契约（Pydantic/dataclass 校验）
│   ├── task_levels.py           │   优先级 / level 映射
│   ├── history.py               │   运行历史 SQLite
│   └── coordination/            │   多实例协调（DesiredState / Store / Leader / Agent）
│       ├── models.py            │   DesiredState / ObservedState 数据结构
│       ├── store.py             │   CAS 期望状态存储（Redis + memory 双后端）
│       ├── leader.py            │   Leader 选举 + 任务分配 + 故障接管
│       ├── agent.py             │   实例 Agent（按分配收敛本地任务）
│       └── _lifecycle.py        │   子进程任务生命周期辅助
├── network/                     ← ② 网络接口模块（统一收敛 HTTP / NNG / Redis 入口）
│   ├── transport.py             │   RunRequest / RunResult / dispatch — 协议无关的执行入口
│   ├── pubsub.py                │   底层 local / NNG 话题传输与兼容接口
│   ├── messaging/               │   MessageBus + 声明式路由 + Redis Stream + 控制观测页
│   └── http/                    │   stdlib HTTP 服务端
│       ├── api_server.py        │   APIServer REST 管理 + 业务扩展路由兜底
│       ├── panel.html           │   单文件控制与监控面板（/panel，零构建）
│       ├── health.py            │   HealthServer（/health /status /ready /metrics）
│       └── sse.py               │   通用 SSE 输出工具（不绑定业务字段）
├── config/                      ← 统一配置目录（引擎参数 + 每任务参数 + 运行期快照）
│   ├── engine.json              │   引擎参数（server/runtime/execution/jobs/panel...）
│   ├── tasks/<name>.json        │   每任务 enabled/params/note（运行期自动生成，可手改）
│   ├── registry.json            │   所有已注册任务 + 实时状态（自动刷新）
│   └── README.md                │   字段说明与优先级
├── tasks/                       ← ③ 任务实例模块（全部继承 ThreadService）
│   ├── counter_task.py          │   示例：简单计数器（run_count 自增）
│   ├── weather_task.py          │   示例：需外部依赖 + 异常退避
│   ├── hello_world.py           │   实战教程示例（每 3 秒问候 + remote_invocable）
│   ├── file_watcher.py          │   示例：时段感知的长时任务
│   ├── file_io_task.py          │   示例：文件 IO + events.jsonl 写入
│   ├── network_task.py          │   示例：HTTP 请求批量抓取
│   ├── image_task.py            │   示例：图片处理（PIL 依赖可选）
│   ├── long_running_task.py     │   示例：长周期监控类任务
│   ├── timed_task.py            │   示例：固定间隔 / cron-like 定时窗口与错过窗口观测
│   ├── redis_consumer.py        │   示例：Redis Stream 消费（收到消息即 dispatch）
│   ├── nng_consumer.py          │   示例：NNG PULL 消费（跨平台）
│   ├── nng_control.py           │   示例：NNG 控制面双向通信
│   ├── registry_task.py         │   热发现扫描任务（由引擎统一监控）
│   └── video_samples.py         │   外部定义、内部引用：把 video_samples 的 4 个任务拉进默认任务包
├── adapters/                    ← ④ 适配器模块（与正式版 stock_services 对接）
│   └── bridge.py                │   sample ↔ 正式版依赖适配 / 契约桥接
├── business/                    ← ⑤ 特殊功能模块（通过 Extension 挂载，核心不感知）
│   └── trading/                 │   止盈止损 / 移动止损 + tick/订单事件流
│       ├── extension.py         │   TradingExtension：CLI / 路由 / 生命周期
│       ├── runtime.py           │   规则索引 + 单线程评估 + 刹车 / 恢复
│       ├── engine.py            │   触发判定（纯函数，无 I/O）
│       ├── feed.py              │   Redis 行情订阅 + 重连快照恢复
│       ├── executor.py          │   有界队列 + 限速 + 失败刹车
│       ├── models.py            │   规则 / 指令 / Tick 模型与校验
│       ├── store.py             │   规则状态原子落盘
│       └── api.py               │   规则 CRUD + tick/订单 SSE
├── examples/                    ← 可运行示例（教程 / 端到端自测）
│   ├── demo.py                  │   全功能演示（V0~V12 场景化验证）
│   ├── usecases.py              │   7 类典型用法（命令式 API / Transport 层）
│   └── remote/                  │   远程冒烟客户端（本地 / 跨机通用）
│       ├── redis_client.py      │   Redis Stream 提交 + 结果回传
│       └── nng_client.py        │   NNG PUSH/SUB 提交 + 结果回传
├── scripts/                     ← ⑥ 脚本模块（启动 / 运维 / 演示）
│   ├── db_maintenance.py        │   SQLite WAL checkpoint + 一致性备份
│   ├── nng_cross_platform_server.py │ NNG 跨平台服务端演示
│   ├── windows_nng_producer.py  │   Windows NNG 生产者测试
│   ├── monitor.py               │   HealthServer /status 轮询面板（2s 刷新）
│   └── deploy/
│       └── task-engine.service.example │ systemd 单元模板
├── scaffold/                    ← 资源脚手架（create project/module/task）
│   ├── spec.py                  │   参数契约 + 校验（字段默认值的唯一真源）
│   ├── config_file.py           │   project.cfg 读写（模板含全部参数注释）
│   ├── generator.py             │   模板渲染与文件落位（只补缺失文件）
│   ├── cli.py                   │   命令行入口（命令行参数 > 配置文件 > 默认值）
│   └── templates/project/       │   骨架模板（inline：app.py；external：run.py + client.py）
├── tests/                       ← ⑦ 测试模块
│   ├── conftest.py              ← pytest 夹具（fake ThreadService / deps 池）
│   ├── test_pytest_core.py      ← 核心套件（base/registry/health/api_server/transport）
│   ├── test_coordination.py     ← 多实例协调套件（memory + Redis 双后端）
│   ├── test_task_manager.py     ← TaskManager 状态机（迁移/非法路径/清理/指标）
│   ├── test_consumers_and_tasks.py ← 消费端 + 任务（Redis/NNG Consumer + 任务集成）
│   ├── test_events.py           ← 通用事件总线（重放/合并/Gap/订阅上限）
│   ├── test_extensions.py       ← 扩展机制（CLI/路由/鉴权/生命周期）
│   ├── test_core_purity.py      ← 架构守护（core/network 禁止业务标识与反向依赖）
│   ├── test_business_trading.py ← 交易业务层（规则/持久化/dry-run/API/SSE）
│   ├── test_multi_package.py    ← 多任务包统一加载（重名即启动失败）
│   ├── test_scaffold.py         ← 脚手架（模板默认值 / 参数优先级 / 两步流程 / 生成物）
│   ├── test_execution.py        ← 执行载体声明与解析（auto 决策 / 非法声明）
│   ├── test_external.py         ← 外部任务租约（判活 / 指令队列 / HTTP 端点 / 监控聚合）
│   ├── test_config.py           ← 配置目录（默认值 / 严格校验 / 参数注入 / 动态同步）
│   ├── test_panel.py            ← 监控面板（静态页 / 状态聚合 / 配置写入 / 引擎控制）
│   ├── test_video_reference.py  ← 外部定义、内部引用（只验关系，不启动硬件）
│   ├── bench_task_engine.py     ← 单进程性能基准（吞吐 / p50 / p95，JSON 输出）
│   ├── local_task.py            ← 本地 HTTP 客户端演示（4 例）
│   ├── remote_task.py           ← 远程执行（NNG 控制面）演示
│   ├── examples.py              ← 7 类用法示例（可独立运行）
│   ├── test_audit_gate.py       ← SLO 门禁自测（统计/对比逻辑，秒级）
│   └── audit/                   ← 低延迟审计与 SLO 门禁
├── task_io_logs/                ← FileIOTask 写入的 events.jsonl 目录
└── docs/                        ← ⑧ 文档模块（教程 / 架构 / 报告归档）
    ├── STRUCTURE.md             │   目录职责与命名规范（重构后布局的唯一真源）
    ├── README.md                │   完整教程 + 架构剖析
    ├── architecture.html        │   可视化架构全景图
    ├── developer-guide.html     │   第三方开发者接入教程（含执行载体与外部任务）
    ├── multi-instance-coordination.html │ 多实例协调详解
    ├── deployment_checklist.md  │   部署检查清单
    ├── task-engine-audit*.html  │   审计与年度复盘（2 份）
    ├── test_report_*.md         │   历史测试报告（归档，按当时路径记录）
    └── specs/                   │   设计 Spec 与冒烟报告归档
        ├── stock-services-architecture/
        ├── smoke-test-20261201/
        └── smoke-test-report/
```

---

## 🧭 模块框图：目录 × 功能 × 关联

> 上面的目录树回答「文件放在哪」，这里回答「模块之间怎么连」。箭头方向就是 import 方向，只能向下。

```mermaid
flowchart TD
    subgraph ENTRY["入口 · 组合根"]
        R["run.py<br/>参数解析 · 依赖池 · 扩展加载 · 协调 · 信号"]
        C["cli.py<br/>run / stop / status · 单任务控制"]
        P["__init__.py<br/>顶层 re-export（导入顺序 = 依赖顺序）"]
    end
    subgraph MOUNT["挂载层 · 可插拔"]
        B["business/trading<br/>规则 · 行情 · 执行 · SSE"]
        A["adapters/bridge<br/>sample ↔ 正式版依赖桥接"]
        E["examples/<br/>demo · usecases · remote 客户端"]
    end
    subgraph PROTO["协议层"]
        TR["network/transport.py<br/>RunRequest · RunResult · dispatch"]
        HT["network/http/<br/>api_server · health · sse<br/>panel.html 控制台"]
    end
    CFG["config/<br/>engine.json · tasks/*.json · registry.json"]
    subgraph CORE["核心层 · 零业务 / 零协议"]
        BA["core/base · registry · hot_registry"]
        JQ["core/job_queue · worker · worker_pool"]
        EX["core/events · extensions · task_manager"]
        CO["core/coordination/<br/>desired · store · leader · agent"]
    end
    T["tasks/<br/>ThreadService 子类（扁平，可被自动发现）"]
    S["scripts/<br/>monitor · db_maintenance · deploy"]
    TS["tests/<br/>单测 · 集成 · SLO 门禁"]
    D["docs/<br/>教程 · 架构 · SPEC 归档"]

    R -->|加载扩展| B
    R -->|注册路由 / 事件总线| EX
    R -->|启动健康与控制服务| HT
    R -->|发现任务类| BA
    R -->|启用协调| CO
    C -->|HTTP 调用| HT
    P -->|re-export 公共对象| BA
    P -->|re-export 服务端类| HT
    B -->|提交执行| TR
    B -->|继承基类| BA
    A -->|注入依赖| BA
    E -->|本地调用| HT
    E -->|远程提交| TR
    HT -->|统一执行入口| TR
    TR -->|实例化并运行| BA
    CO -->|构造 / 收敛本地任务| BA
    R -->|读取参数 / 同步任务配置| CFG
    HT -->|面板读写配置| CFG
    T -->|继承| BA
    T -->|消费消息| TR
    S -->|轮询 /status| HT
    TS -.->|架构守护| BA
    TS -.->|端点回归| HT
```

实线 = 直接 import / 调用；虚线 = 只做校验与验证，不参与运行时链路。

| 目录 / 文件 | 功能 | 关联（→ 依赖谁；← 被谁依赖） |
|---|---|---|
| `run.py` / `cli.py` / `__init__.py` | 组合根：解析参数、准备依赖池、加载扩展、启停服务；CLI 提供零 curl 的控制面 | → 九类模块全部；← 无（进程入口） |
| `core/` | 核心模块：生命周期、发现注入、事件总线、扩展契约、持久队列、Worker 池、一次性任务状态机、多实例协调 | → 仅标准库与自身（Redis 客户端按需懒加载）；← network / tasks / business / adapters / examples |
| `network/` | 网络接口模块：`transport.dispatch()` 收敛三种入口，`http/` 提供 REST 管理、健康探针与 SSE | → core；← run / tasks / business / examples / scripts |
| `tasks/` | 任务实例模块：所有 `ThreadService` 子类（示例、消费端、热发现扫描），目录扁平以配合发现根 | → core / network；← 引擎发现后调度 |
| `business/` | 特殊功能模块：业务定制逻辑（`trading`：规则、行情订阅、执行、SSE），经 `Extension` 挂载 | → core / network；← 仅 run.py 通过 `--extension` 加载 |
| `adapters/` | 适配器模块：与正式版 `stock_services` 的依赖适配与契约桥接 | → core；← 迁移期业务代码 |
| `examples/` | 可运行示例：`demo.py`（V0~V12 全功能）、`usecases.py`、`remote/` 远程客户端 | → network / core；← 人与 CI 手动执行 |
| `scripts/` | 脚本模块：状态面板、SQLite 维护、NNG 联调、systemd 部署模板 | → network / core；← 人、定时器、运维流程 |
| `tests/` | 测试模块：单测、集成、性能基准、`audit/` SLO 门禁与架构守护 | → 全模块；← `make test` / CI |
| `docs/` | 文档模块：教程、架构图、部署清单、SPEC 与报告归档（`specs/`） | → 无代码依赖；← 所有开发者 |

四条依赖硬规则（由 [tests/test_core_purity.py](tests/test_core_purity.py) 守护）：

1. `core/` 不 import `network/`、`business/`、`adapters/`，也不含任何业务字段。
2. `network/` 不 import `business/`；业务通过 `Extension` 注册路由，而不是被核心引用。
3. `tasks/` 只依赖 `core/` 与 `network/`。
4. 依赖只能自上而下：入口 → 挂载 / 协议 → 核心。

---

## 🚀 5 分钟快速上手

> **推荐用 `cli.py`** —— 一条命令搞定启停、监控、单任务控制，零 curl。`run.py` / `scripts/monitor.py` 作为备选（见章节末尾的"其他方式"）。

```bash
cd task_engine/

# 1. 启动引擎（默认 http 8765 / api 8766，8 个示例任务自动启动）
python cli.py run

# 2. 另开终端 —— 实时看全引擎状态（CLI 表格化输出）
python cli.py status      # ✅ 引擎健康 + Ready checks + 所有服务列表
python cli.py list        # 📋 只列服务（名称 / alive / paused / runs / errors）

# 3. 控制单个任务（start / pause / resume / once / watch / stop / restart）
python cli.py hello_world start        # 启动 hello_world
python cli.py hello_world watch --interval 1   # 每秒刷新（Ctrl+C 退出）

# 4. 优雅停机（两种方式都可以）
python cli.py stop                    # 方式 A：CLI 优先（无论前台/daemon 都能用）
# 或 Ctrl+C                           # 方式 B：在前台引擎终端里直接按

# （可选）生产环境用 daemon 后台模式：
python cli.py run --http-port 8765 --api-port 8766 --daemon
# 退出终端后引擎继续跑；后续仍用 python cli.py stop 停止

# 5. 一键核心测试（pytest 核心 + 协调层）
make test           # 含 tests/test_pytest_core.py 与 tests/test_coordination.py
```

> 其他启动方式（不推荐，CLI 已封装）：
> - `python run.py` — 等同于 `python cli.py run`
> - `python run.py --once` — 跑一轮后退出（迁移验收用）
> - `python run.py --list-services` — 只列出能发现的任务类型，不启动
> - `python scripts/monitor.py` — 2s 刷新的简易 TUI 面板（CLI `watch` 更方便）

---

## 🎛️ 统一配置目录与监控面板

### `config/`：所有参数的唯一落点

```
task_engine/config/
├── engine.json       # 引擎参数（server / runtime / execution / jobs / ...）
├── tasks/<name>.json # 每个任务的参数（运行期自动生成，可手改）
├── registry.json     # 运行期快照：所有已注册任务 + 状态（自动刷新）
└── README.md         # 字段说明
```

**优先级：命令行 > `config/engine.json` > 代码内置默认值。** 也支持整体外置：

```bash
python cli.py run --config-dir /etc/task_engine   # 或 export TASK_ENGINE_CONFIG_DIR=...
```

`engine.json` 按分组维护，未知分组/未知键/类型不符会在启动时直接报错（返回码 2），避免拼写错误被静默忽略：

| 分组 | 关键项 |
|------|--------|
| `server` | `http_host` / `http_port` / `api_port` / `auth_token` |
| `runtime` | `tasks_package` / `only` / `watch_dirs` / `scan_interval` / `hot_registry` / `auto_start_new` |
| `execution` | `isolation`（进程隔离默认值）/ `worker_process` |
| `jobs` | `db` / `concurrency` / `lease_seconds` / `max_attempts` / `max_pending`（一次性执行待处理上限）/ `max_queue`（队列容量，超限入队报 `QueueFull`） |
| `coordination` | `enabled` / `redis_url` / `instance_id` / `zone` / `capacity` / `key_prefix` |
| `logging` | `daemon` / `log_file` / `log_max_bytes` / `log_backups` |
| `panel` | `enabled` / `refresh_interval` / `allow_engine_control` |
| `external` | `heartbeat_interval` / `lost_factor` / `command_ttl_seconds`（外部任务租约与未 ACK 指令有效期） |

`tasks/<name>.json` 中 **`enabled` / `params` / `note` 归你**，其余字段（`module` / `class` / `execution` / 时间戳）由引擎维护：

```jsonc
{
  "name": "counter",
  "enabled": true,              // false = 启动时跳过该任务
  "params": {"counter_name": "panel"},  // 按构造器签名 / params_schema 注入
  "note": "本机调试",
  "source": "discovered"        // discovered=启动时发现，dynamic=运行期注册
}
```

- 动态注册（`POST /api/v1/services` 或热发现新增文件）的任务会自动出现在 `config/tasks/`，并标 `source=dynamic`。
- 引擎每 1–5s 同步一次；参数改动需重启对应任务才生效（面板「重启」或 `POST /api/v1/services/{name}/restart`）。
- `registry.json` 含每个任务的 `status / paused / runs / errors / interval_seconds`，供面板与外部工具消费。
- 每条记录还带任务来源字段，用于区分内外部任务：

| 字段 | 含义 | 取值 |
| --- | --- | --- |
| `entry` | 任务模块入口的**绝对路径** | 内部任务如 `/opt/plugins/task_engine/tasks/image_proc.py`；外部任务如 `/opt/plugins/video_task/app.py` |
| `task_type` | 任务类型标识 | 仅 `内部任务` / `外部任务`；与 `entry` 归属严格一致（`task_engine/tasks/` 下 = 内部任务） |

校验（字段缺失、路径非绝对/不存在、类型与路径不匹配都会被列出来）：

```bash
python -c "from task_engine.config.store import validate_registry; \
print(validate_registry('config/registry.json') or 'OK')"
```

### `/panel`：浏览器控制台

引擎启动后直接打开 **http://127.0.0.1:8766/panel**（端口随 `api_port`）：

- 顶栏：引擎状态 / 模式 / PID / 端口 / uptime / 配置目录，以及「重启引擎」「停止引擎」。
- KPI：任务总数、运行中、暂停、累计异常、外部任务、外部失联。
- 任务页：逐个任务的载体（thread/async/process）、状态、runs / errors / 周期 / 最近结果，支持 **暂停 / 恢复 / 参数编辑（可保存并重启）/ 重启 / 停止**。
- 外部任务页：租约状态、心跳年龄、runs / errors / 最近结果、注销。
- 配置页：`engine.json` 只读展示 + `tasks/*.json` 列表 + `registry.json` 快照。
- 默认 1s 轮询（`panel.refresh_interval` 可调），页面隐藏时自动停轮询；设置 `panel.enabled=false` 可整体关闭。

面板背后的端点（都需要 `X-API-Token`，若配置了 token）：

| 方法与路径 | 作用 |
|---|---|
| `GET /panel` | 单文件 HTML 控制台 |
| `GET /api/v1/panel/state` | 引擎 + 服务 + 外部任务 + 配置目录的聚合快照 |
| `GET /api/v1/config` | `engine.json` + 任务配置 + `registry.json`（**已脱敏**：token/连接串密码显示为 `***`） |
| `GET/POST /api/v1/config/tasks/{name}` | 读取 / 修改单个任务配置（`enabled` / `params` / `note`）；读取同样脱敏，写回 `***` 会保留原值 |
| `POST /api/v1/services/{name}/restart` | 按最新配置重建并启动该任务 |
| `POST /api/v1/engine/stop` / `.../restart` | 停止 / 重启引擎（`allow_engine_control=false` 时返回 403） |
| `GET /api/v1/audit` | 审计事件 + 哈希链完整性（需 `approver` 及以上；`--rbac-config` 未配置时返回 501） |

控制面预算与安全（BATCH-28 / BATCH-32）：HTTP 并发上限默认 64，超限立即返回 `503` + `Retry-After: 1`；单连接读请求行/请求体超时默认 5s；按客户端 IP 统计认证失败，默认 5 次/60s 触发 60s 锁定并返回 `429` + `Retry-After`（成功认证清零）。BATCH-32 起控制面与健康端点共享 `network/http/bounded_server.py`：健康端点同样有界并发（默认 64、可配读超时、503 + `Retry-After`），listener backlog 放大为 `max(128, 2*budget)`（修复默认 backlog=5 在突发并发下导致的秒级 p99），`/metrics` 暴露 `task_http_requests_{accepted,rejected}_total`、`task_http_requests_{inflight,max_inflight}`、`task_http_auth_throttled_total`、`task_health_requests_rejected_total` 与 `task_health_requests_inflight`；峰值/慢连接/限速/恢复演练见 `scripts/drill/http_peak_slo.py`（阈值草案待业务/技术签字）。`/ready` 会额外探测已配置 Redis 连接、扩展状态（`healthy`/`ready`）与 `job_runner` 存活，任一失败返回 503；面板 `/api/v1/panel/` 高频轮询读不再写审计，其余敏感读仍保留审计。

Secret 与生产鉴权（BATCH-30 / Q-P1-04）：`config/engine.json` 的 `server.auth_token`、`coordination.redis_url` 以及 RBAC 配置 `tokens` 键支持 `env:NAME` / `file:PATH` 引用（相对路径以配置/RBAC 文件目录为基准；未支持的 `vault:`/`kms:` 等 scheme 会直接失败）。文件 secret 要求权限不向其他用户开放且非组可写（推荐 `0600`/`0640`）、≤64KB、非空；快照/读取接口绝不回显解析后的 secret，配置写回保留引用。`auth_token` 与 secret 文件可用换行分隔最多 8 个 token 形成灰度 ring（旧/新 token 同时接受，恒时比较）；RBAC `tokens` 可为同一主体配置多个引用做滚动轮换。非回环监听必须同时配置 `--rbac-config` 且具备有效 `auth_token`，否则启动阶段直接拒绝（开发回环显式告警，`--require-rbac` 可强制回环也检查）；详见部署清单 §6 与台账 §6.26。

### 🔒 RBAC、双人审批与防篡改审计（BATCH-4）

```bash
python run.py --api-port 8770 \
  --rbac-config rbac.json \
  --audit-log task_io_logs/audit.db \
  --approvals-db task_io_logs/approvals.db
```

`rbac.json` 把 token 映射为主体与角色（`viewer < operator < approver < admin`）；token 键可用 `env:NAME` / `file:PATH` 引用，同一主体可配置多个 token 做灰度轮换：

```json
{"tokens": {"env:TASK_ENGINE_RBAC_ALICE": {"subject": "alice", "roles": ["operator"]},
            "file:secrets/bob.token":      {"subject": "bob",   "roles": ["approver"]}}}
```

语义：

- 动作白名单，未登记端点一律 **403**（默认拒绝）；写操作按最小角色校验；
- 高风险动作（`engine:stop`/`engine:restart`、`service:terminate`、`task:delete`、`external:delete`）必须带 `X-Approval-Id`，且审批由**另一主体**批准、一次性核销、与动作+目标绑定、15 分钟过期；
- 每次放行/拒绝都写入 SQLite 审计台账（`synchronous=FULL`），`detail` 落库前脱敏；`GET /api/v1/audit` 返回事件与哈希链校验结果；
- 非回环监听或显式 `--require-rbac` 缺少 `--rbac-config` 时**启动阶段直接拒绝**；仅回环开发模式未配置时显式告警“仅单 token 鉴权，无角色/审批/审计”，不静默降级。

生成审批（运维脚本直接调用台账 API，避免自审）：

```python
from task_engine.core.security import ApprovalStore
store = ApprovalStore("task_io_logs/approvals.db")
aid = store.request(action="engine:stop", target="/api/v1/engine/stop", requester="alice")
store.approve(aid, "bob")   # 必须是另一个主体
print(aid)                  # 请求时带 X-Approval-Id: <aid>
```

---

## 📟 CLI 完整命令速查（必读）

`cli.py` 是引擎的**首选操作入口**——单文件、零外部依赖、自然语言语法（任务名当命令、操作当参数）。引擎启动后，所有控制都通过 `cli.py` 完成。

### 全局命令（不指定任务名）

| 命令 | 等价 curl / run.py | 作用 |
|------|-------------------|------|
| `python cli.py run [--http-port N --api-port N ...] [--daemon]` | `python run.py ...` | **启动引擎进程**（Ctrl+C 优雅停机；`--daemon` 后台运行，日志默认 `task_io_logs/task_engine_<port>.log`，按大小轮转） |
| `python cli.py stop` | —（信号控制） | **停止引擎进程**（读 PID 文件 → SIGTERM → 等 10s → SIGKILL；回退端口查找） |
| `python cli.py pause` | 批量 `POST /services/*/pause` | **引擎级暂停**所有已注册服务（逐个调 pause，跳过已暂停的） |
| `python cli.py resume` | 批量 `POST /services/*/resume` | **引擎级恢复**所有被暂停服务（跳过未暂停的） |
| `python cli.py list` | `GET /api/v1/services` | 列出所有已启动的任务（名称 / alive / paused / runs / errors） |
| `python cli.py status` | `GET /health` + `GET /ready` + `GET /api/v1/services` + `GET /api/v1/config` | 引擎就绪检查 + **运行中任务表** + **未运行任务表**（区分 🔴 未运行 / ⚪ 已禁用） |
| `python cli.py types` | `GET /api/v1/task-types` | 列出引擎能发现的所有任务类（Python 类路径） |
| `python cli.py discover` | `POST /api/v1/discover` | 强制触发热发现扫描（跳过 scan_interval） |
| `python cli.py create <project\|module\|task> --name demo` | —（本地生成文件） | **创建资源骨架**（见下节，不需要引擎在跑） |

### 创建资源（`create project|module|task`）

统一命令 `python3 cli.py create <resource> --name <名字>` 按**生命周期与运行模式**产出三类骨架：

| 资源 | 默认目录 | 运行模式 | 任务载体 |
|---|---|---|---|
| `project` | `packages/projects/<名字>/` | 独立进程，受引擎生命周期控制与状态监控 | `process` |
| `module` | `packages/modules/<名字>/` | 依附引擎现有进程，完全受引擎控制 | `process` |
| `task` | `packages/tasks/<名字>/` | 内置引擎进程，载体由引擎动态决策 | `auto` |

创建只写两类文件：`<kind>.cfg` 与 `scaffold.py`，不预置任何业务代码：

```bash
python3 cli.py create module --name demo_module
# → packages/modules/demo_module/
#     ├── module.cfg    配置参数（含全部注释，可先改）
#     └── scaffold.py   生成入口
cd packages/modules/demo_module && python3 scaffold.py init
# → 按 module.cfg 生成六层结构代码；再次执行只补缺失文件，不改配置和手写代码
```

生成的目录结构（`project` 用 `run.py` + `client.py`，`module` / `task` 用 `app.py`）：

| 分层 | 目录 | 职责 |
|---|---|---|
| 输入订阅 | `input/` | 订阅输入主题、拉取原始事件（`subscriber.py`） |
| 服务 | `services/` | 配置单例、健康判定、总线原语、引擎扩展（inline） |
| 数据 | `data/` | 记录模型 `Record` 与有界线程安全存储 `Store` |
| 任务 | `tasks/` | `ThreadService` 子类与 tick/streaming 基类 |
| 工作流 | `workflow/` | 编排「输入 → 落库 → 输出发布」，任务统一出口 |
| 输出发布 | `output/` | 发布记录到输出主题（`PUBLISH_OUTPUT` 开关） |

层次约束：任务只做计算、工作流只做编排、数据只做模型与存取，输入/输出只碰消息边界，跨层调用统一经过 `workflow`。

配置文件名随资源类型变化（`project.cfg` / `module.cfg` / `task.cfg`），完整保留原有参数，并新增两个**必填**消息名：

```ini
[messages]
input = demo_module.input    # 输入订阅消息名（必填；create 会预填 <服务前缀>.input）
output = demo_module.output  # 输出消息名（必填；create 会预填 <服务前缀>.output）
```

配置文件里留空会在 `init` 阶段直接报错——空话题意味着消息链路没接上，不允许生成“看起来能跑”的骨架。

一轮完整流程固定为「输入 → 计算 → 数据 → 输出」，由 `workflow` 组装：tick 任务每轮 `consume` 输入、`tick(records)` 计算、`complete` 落库并发布；streaming 任务持续消费输入并逐条处理。`local` 后端下 `process` 载体的资源（`project` / `module`）总线只在子进程内可见，生成时会关闭输出发布；把 `[transport] backend` 改为 `nng` 后跨进程链路才成立，输出发布不再受载体限制。`streaming` 需要共享总线，因此只允许 `task` 资源（载体 `auto`），对 `project` / `module` 会直接报错而不是静默收不到事件。

### 传输后端：MessageBus（AUTO / 手动）与底层 local、NNG、Redis

`core.events.EventBus` 是**进程内**发布订阅：事件只在同一 Python 进程的订阅者之间可见，既不序列化也没有压缩，更无法在 `process` 载体与外部 `project` 之间传递。A 股全行情（数千只股票 × 十几个字段，单帧上百 KB）以及逐层筛选后的流动数据，走 EventBus 只能得到“同进程单测能过、跨进程全丢”的假链路。

因此生成的脚手架把消息通道抽象成 `[transport]` 段（默认 `local` 保持单测/单进程兼容）：

```ini
[transport]
backend = auto                             # auto / local / nng / redis
guarantee = realtime                       # realtime / reliable
pub_address = tcp://127.0.0.1:5589         # NNG 发布监听地址（可留空）
sub_address = tcp://127.0.0.1:5588         # NNG 上游订阅地址（可留空）
redis_url = redis://localhost:6379/0       # reliable / redis 时必填
redis_group = demo_messages                # Consumer Group（可留空自动派生）
```

- `local`：包装 EventBus，API 与 NNG 一致，仅同进程可见；
- `nng`：`pynng.Pub0(listen)` + `Sub0(dial)`，`pub_address` / `sub_address` 至少填一个，订阅端按 `topic + 空格` 前缀过滤；
- 帧格式 `<topic> SP <flag> <body>`：`flag=0` 为 UTF-8 JSON，`flag=1` 为 zlib 压缩 JSON；
- 超过 64KB 自动压缩（实测 5000 只股票 185KB JSON → 12KB 帧），超过 64MB 抛 `MessageTooLarge`，不静默截断；
- PUB/SUB 不持久化、慢订阅者会丢消息：业务按“最新快照”消费，需要可靠投递走引擎任务队列/Redis Stream；
- `status()` 暴露 `published / received / bytes_out / bytes_in / compressed / decode_errors`，便于确认链路真的在跑。

#### 统一 MessageBus 与控制观测

新业务只依赖 `task_engine.network.messaging.MessageBus`：通道在初始化时按声明式策略绑定，稳态发布只增加一层门面调用，业务无需判断底层后端。

| 语义 | AUTO | 手动覆盖 | 明确禁止 |
|---|---|---|---|
| `realtime` | NNG | NNG / Redis；`local` 仅旧进程内配置兼容 | 把 PUB/SUB 发送成功当成可靠处理 |
| `reliable` | Redis Stream | Redis Stream | NNG、EventBus、本地或故障降级 |

可靠订阅使用 `subscription.run_once(handler)`。handler 内的业务处理与下游可靠写入成功返回后才 XACK；临时异常保留 PENDING 并有界退避，永久异常或超过投递上限先写死信再 XACK。重投保留同一 `message_id`，业务必须幂等，接口只承诺 at-least-once。

保留边界（BATCH-2A 冻结）：

- 发布不使用 `XADD MAXLEN`，`maxlen` 是容量水位而不是裁剪目标；
- 达到水位时只尝试用 `XTRIM MINID` 回收严格早于最早未确认 ID 的条目（需 Redis >= 6.2）；无法安全回收即抛 `BackpressureError`，不会删掉未确认正文；
- 服务端探测不到 `XAUTOCLAIM` 时，可靠订阅直接失败（`RouteUnavailable`），`health()` 与扩展启动都会显示不可用，不做降级；
- `status()["retention"] == "never_trim_unacked"`，并暴露 `capabilities`、`server_version`、容量水位与背压拒绝次数。

因此 RELIABLE + Redis 的平台要求是 **Redis >= 6.2**；6.0/6.1 无法接管 PENDING，不能宣称 at-least-once。

通过 JSON 声明控制面通道（示例保存为 `messaging.json`）：

```json
{
  "channels": [
    {"topic": "market.tick", "guarantee": "realtime", "backend": "auto"},
    {"topic": "trade.signal", "guarantee": "reliable", "backend": "auto"}
  ],
  "nng": {
    "pub_address": "tcp://127.0.0.1:5588",
    "sub_address": "tcp://127.0.0.1:5587"
  },
  "redis": {
    "url": "redis://localhost:6379/0",
    "group": "task-engine-messages",
    "consumer_name": "engine-a",
    "maxlen": 100000,
    "max_delivery": 5
  }
}
```

```bash
python3 -m task_engine.run \
  --extension task_engine.network.messaging.extension \
  --messaging-config /absolute/path/messaging.json
```

该扩展是必需扩展：配置非法或所选可靠依赖不可用会拒绝引擎启动，不会只记日志后继续运行。页面为 `http://127.0.0.1:8766/messaging`，与现有控制 API 共用端口和 `X-API-Token` 鉴权。

| 方法与路径 | 作用 |
|---|---|
| `GET /api/v1/messaging` | 通道、能力、健康、积压、重试、死信、ACK 与审计快照；含 `data_planes` 跨进程聚合 |
| `GET /api/v1/messaging/instances` | 已注册数据面实例、目标代际与逐实例通道；键冲突显式返回 `complete=false` |
| `GET /api/v1/messaging/health` | 当前通路健康；失败返回 503 |
| `GET /api/v1/messaging/channels/{topic}/explain` | 当前路由、选择原因与待生效覆盖 |
| `GET /api/v1/messaging/audit` | 有界路由审计窗口 |
| `POST /api/v1/messaging/channels/{topic}/override` | body `{"backend":"auto|nng|redis"}`；原子写入声明，重启生效 |

跨进程聚合口径：project 进程把 `MessageBus.snapshot()` 压成 `channels` 随心跳上报，租约记录其 `generation`；聚合键是「实例 + 代际 + topic」，`totals` 只对唯一键求和并给出 `sources`。同一 topic 的多个实例不会被加成一个数；旧代际上报返回 409，重复键或非法上报使 `complete=false`，不静默合并。未绑定租约表时 `available=false`，只显示本进程通道。

同步 `RunRequest / RunResult`、交易下单、SSE、SQLite 任务状态和专门归档仍使用各自专用接口，不纳入此次通用异步消息抽象。

### 完整示例：A 股全行情 → 特征 → 5 交易员 7 层筛选

仓库自带一套可直接运行的三级 demo（分别在 `packages/tasks/ticker`、`packages/modules/feature`、`packages/projects/stock_screen`）：

| 节点 | 类型 | 载体 | 输入 → 输出 | NNG 地址 |
|---|---|---|---|---|
| `ticker` | task | 引擎线程 | （无）→ `market.tick` | pub `5588` |
| `feature` | module | process | `market.tick` → `market.feature` | sub `5588` / pub `5589` |
| `stock_screen` | project | 外部进程 | `market.feature` → `screening.result` | sub `5589` / pub `5590` |

- `ticker`：每秒用 `services/market_sim.py` 生成 300 只股票的随机游走快照（价格/涨跌幅/成交额/换手/PE/PB/均线等）；
- `feature`：`services/indicators.py` 按 symbol 维护 20 点价格序列，计算 `mom5 / mom10 / vol20 / vol_ratio / ma_gap` 与市场宽度；
- `stock_screen`：`services/profiles.py` 内置 5 套交易员参数，`workflow/screening.py` 固定 7 层漏斗（行业 → 价格 → 涨跌幅 → 成交额 → 换手率 → PE/PB → 动量/波动/均线），线程池并行 5 路，记录每层剩余数量与 TopN。

```bash
python3 packages/run_demo.py --seconds 8
# 启动引擎（ticker + feature）→ 启动外部 stock_screen → 订阅 screening.result 校验
# 输出每个交易员的漏斗（7 层）与命中个股，报告写入 packages/.demo/report.json
```

端到端校验要求：收到 `screening.result` 且其中恰好 5 个交易员、每个漏斗 7 层；逻辑单测在 `packages/tests/test_demo_logic.py`，传输层单测在 `tests/test_pubsub.py`。

常用形式：

```bash
python3 cli.py create project --name demo --tasks detect,report   # 指定初始任务
python3 cli.py create task --name demo --mode streaming           # 流式任务
python3 cli.py create module --name demo --dry-run                # 只列将写入的文件
python3 scaffold.py init --dry-run                                # 只列将生成的代码文件
python3 scaffold.py init --with-overwrite                         # 强制覆盖模板文件
python3 scaffold.py check                                         # 挂载自检（只导入，不启动）
python3 scaffold.py mount                                         # 挂载运行（自动补 PYTHONPATH）
```

自定义方式（生成后的代码里都有 demo 与注释）：
- **任务**：复制 `tasks/demo_task.py`，改类名/`name`，实现 `tick(records)`；落库与发布由 `workflow` 统一完成；
- **服务**：在 `services/` 新建模块（参考 `services/policy.py`），只放纯业务能力，用单例 + `get_xxx()` 共享；
- **工作流**：只改 `workflow/pipeline.py` 的 `run_cycle` / `Pipeline` 即可调整编排顺序与聚合策略，任务代码不动。

要点：
- 默认父目录是 task_engine 同级的 `packages/{projects,modules,tasks}`，可用 `--dir` 指定；
- 创建不落代码；`init` 才生成，且是幂等的：配置与手改过的代码默认不覆盖；
- `scaffold.py` 先找 `TASK_ENGINE_HOME`，再找生成时记录的引擎目录，最后沿上级目录找同级 `task_engine/`；
- inline 资源（`module` / `task`）必须由承载它的引擎进程导入，不能热插到已运行实例：用 `scaffold.py mount` 启动（或 `make up`），换包后重启；
- `project` 是外部进程，运行 `scaffold.py mount` 即可注册到已有引擎（环境变量 `<名字大写>_ENGINE_URL` 指向引擎 API）；
- 单测在 `tests/test_scaffold.py`、`tests/test_create_resources.py`、`tests/test_scaffold_mount.py`；
- 旧的 `new-project` 命令已废弃，执行时只返回迁移指引。

**为什么是“工作流一个轮回订阅一次 + 任务结束发布”，而不是在 `services/` 里起异步订阅/定时发布线程**：
消息边界只允许一个所有者。放在 `workflow` 里按轮回驱动，顺序确定（输入→计算→落库→发布）、可测试（无需起引擎）、天然有背压（处理慢就自然少拉），也不会出现多个任务各自订阅造成 `max_subscribers` 冲突或重复消费；把订阅/发布放进 `services` 后台线程则会引入隐藏并发、启动顺序依赖和无法复现的时序问题。streaming 任务保留长订阅，但仍由 `workflow` 拥有订阅对象，只是跨轮回复用。

### 引擎如何发现与控制子项目

`task_engine/tasks/` **不需要、也不应该**出现子项目的任务文件。引擎掌控的是“发现入口 + 控制面”，不是把业务代码拷回核心仓库：

```text
inline（默认，引擎托管代码）
video_tasks/app.py
  └─ task_engine.run.main(--tasks-package video_tasks.tasks
                          --extension video_tasks.tasks.extension)
       └─ core/registry.py 扫描 video_tasks/tasks/*.py → ThreadService 子类
            └─ 引擎服务管理器（start / pause / resume / stop / snapshot）
                 └─ HTTP: /api/v1/tasks、/api/v1/services/{name}、/api/v1/run/{task_id}
                      └─ cli.py list / status / <任务名> pause|resume|stop

external（引擎托管租约，不托管进程）
video_tasks/run.py + client.py（独立进程）
  ├─ POST /api/v1/external/tasks                 注册租约
  ├─ POST /api/v1/external/tasks/{id}/heartbeat  心跳 + runs/errors/last_result
  └─ GET  /api/v1/external/tasks/{id}/commands   拉取 pause/resume/stop 并自行执行
       └─ core/external.py 租约表：heartbeat_interval × lost_factor 无心跳 → lost
```

inline 模式的归属规则很关键：发现器只接收 `obj.__module__ == mod.__name__` 的任务类，所以子项目 `tasks/__init__.py` 不要 import 任务类，否则会被判成“不属于任何任务模块”而漏发现。external 模式则是“引擎排队指令、进程自己执行”：引擎不会直接杀外部进程，外部进程崩溃也不会被自动重启，只会如实标记 `lost`。

启动后可这样验证（以 `video_tasks` 为例）：

```bash
cd /opt/plugins/video_tasks && make up
# 另开终端
python cli.py list
python cli.py status
python cli.py video_tasks_detect pause   # 再 resume / stop
curl -s localhost:8766/api/v1/tasks | head
```

若需同时加载内置示例与子项目任务，`--tasks-package` 支持逗号分隔或重复传参，例如 `--tasks-package task_engine.tasks,video_tasks.tasks`。

### 任务跑在哪：`execution` 声明与执行载体

任务类只**声明**期望载体，最终用哪种由引擎解析决定（`core/execution.py`，启动日志逐条打印）：

| 声明 | 解析结果 | 说明 |
|------|----------|------|
| `execution = "auto"`（默认） | `run_once` 是协程 → `async`，否则 `thread` | 引擎自动决策，不需要写死 |
| `execution = "thread"` | `thread` | 显式线程载体（协程任务也允许：线程内跑独立事件循环） |
| `execution = "async"` | `async` | 要求 `run_once` 是 `async def`，否则启动失败（返回码 2） |
| `execution = "process"` | `process` | 必须显式声明：进程隔离要求构造参数/返回值可 pickle，不能被"猜"出来 |

无论哪种载体，`start / stop / pause / resume / snapshot` 都由引擎统一调用，
控制与监控权不随载体变化。声明与实现不一致（如声明 `async` 但写的是同步函数）
**启动期直接失败**，不静默降级成线程执行。

```python
class DetectTask(ThreadService):
    name = "detect"
    execution = "process"   # 显式进程载体；启动日志：执行载体 detect → process(declared=process)
```

### 外部进程任务：租约 + 心跳 + 指令（引擎仍能监控）

脚手架 `--execution external` 生成的项目不启动引擎：`run.py` 把任务跑在自己的进程里，
`client.py` 负责与引擎通信。协议（全部走 APIServer，复用 `--auth-token`）：

| 方法 | 路径 | 作用 |
|------|------|------|
| `POST` | `/api/v1/external/tasks` | 注册，返回 `task_id`（同 `task_id` 重复注册 → 409） |
| `POST` | `/api/v1/external/tasks/{id}/heartbeat` | 心跳 + 回传 `runs / errors / last_result`；可带 `generation` 与 `messaging` 数据面指标 |
| `GET` | `/api/v1/external/tasks` | 全部外部任务（含 `lost` 判定与心跳年龄） |
| `GET` | `/api/v1/external/tasks/{id}/commands` | 拉取带 `command_id` / 有效期的指令；未 ACK 按同 ID 重投 |
| `GET` | `/api/v1/external/tasks/{id}/commands/{command_id}` | 查询投递次数、ACK 状态与执行结果 |
| `POST` | `/api/v1/external/tasks/{id}/commands/{command_id}/ack` | 执行后 ACK + 回传结果；重复 ACK 幂等 |
| `POST` | `/api/v1/external/tasks/{id}/pause\|resume\|terminate` | 排队控制指令；可传固定 `command_id` 保证提交重试幂等 |
| `DELETE` | `/api/v1/external/tasks/{id}` | 注销租约（正常退出时调用） |

判活与边界：

- 超过 **3 × 心跳周期**（引擎侧默认 5s，即 15s）没有心跳 → 状态变 `lost`；下一次心跳自动恢复；
- 引擎**只排队指令，不直接杀进程**：`pause/resume/stop` 由外部进程拉取后自己执行；
- 外部进程崩溃**不会被引擎自动重启**（进程不归引擎托管），引擎只如实报告 `lost`；
- 指令在同一 `task_id` 租约内 **at-least-once**：GET 只租出指令，未 ACK 时按心跳周期以同一 `command_id` 重投；
  外部进程执行后回传 `succeeded / failed + result/error`，首次 ACK 固定结果，重复 ACK 不覆盖；
- 指令有效期由 `external.command_ttl_seconds` 控制（默认 300s），过期不交付、首次迟到 ACK 返回 409；
  新脚手架客户端会检查有效期并在旧引擎缺 `deliveries` 时直接报错，不静默降级；
- 该交付与结果历史不跨引擎重启持久化；跨重启强持久执行语义仍走持久任务队列 `jobs`；
- 数据面指标随心跳上报时必须带注册响应里的 `generation`：缺代际 400、旧代际 409；控制面按「实例+代际+topic」聚合，同一 topic 多实例不会重复计数；
- 同名旧租约处于 `lost` 时，新进程注册会自动清掉旧行，避免面板上留幽灵条目。

监控入口：`GET /status` 的 `external` 区块、`GET /api/v1/tasks` 的 `external` 字段，
以及 `python cli.py list` 的第二张表（NAME / STATUS / HEARTBEAT / RUNS / ERRORS）。

### 外部定义、内部引用（`tasks/video_samples.py`）

任务可以定义在引擎之外，再被引擎默认任务包引用，作为**内部任务**一起拉起。
示例是 `video_samples` 子项目：4 个任务定义在 `video_samples/tasks/`，引擎侧只放一层薄引用：

```python
# task_engine/tasks/video_samples.py
from video_samples.tasks.camera_task import CameraTask as _ExternalCameraTask


class CameraTask(_ExternalCameraTask):
    """name / params_schema / execution 全部继承，不复制业务逻辑。"""
```

为什么必须继承一层：`discover_services` 按 `obj.__module__ == 模块名` 判定归属
（防止 `tasks/__init__.py` 误 import 导致漏发现）。原样 import 的类归属仍在外部包，
不会被发现；继承后归属落在引用模块，`name` / 载体声明照旧继承。

```bash
cd /opt/plugins
python -m task_engine.run          # Discovered N services 里会出现 4 个 video_*
# 或只跑视频链路并带 /video/ 页面：
python -m task_engine.run --only video_camera,video_grayscale,video_display,video_reporter \
                          --extension video_samples.tasks.extension
```

> `--only` 支持逗号或空格混写（`--only "video_camera video_display"`）。
> 名字写错会直接报错退出（返回码 2）并列出可用任务，不会静默启动 0 个服务。
> 被 `delete`（`enabled=false`）的任务即使写进 `--only` 也不会启动，日志会提示"已禁用"。

引用层失败（外部包不在 `sys.path`）时会先打一条 ERROR 再抛出：引擎发现器会跳过该模块，
但启动日志里能看到「为什么少了这组任务」。测试见 `tests/test_video_reference.py`
（只验证引用关系与载体声明，不启动硬件）。

### 多个子项目跑在同一个引擎里（统一控制面）

`workspace/` 是统一宿主：一个引擎进程加载多个任务包，`/status`、pause/resume、历史库只有一份。

```bash
# /opt/plugins/workspace/workspace.cfg
#   [workspace]
#   packages = task_engine.tasks, video_task.tasks, video_samples.tasks
#   extensions = video_task.tasks.extension
cd workspace && make list && make up
```

引擎侧支持：`--tasks-package` 可重复或用逗号分隔（`discover_packages` 合并）。
跨包服务重名时**启动失败**并打印两个来源模块（返回码 2），不做静默覆盖；
多包模式下热发现自动禁用并告警（热注册表只按单包建模）。
子项目自带的 `app.py` 仍可单独启动，用于隔离调试。

> 💡 `run` 成功启动后会写 `/tmp/task_engine_<http_port>.pid`（引擎正常退出时自动清理）。`stop` 优先读 PID 文件停止——即使 HealthServer 没启动也能用。PID 文件丢失时回退到 `fuser` / `ss` 查找端口占用。

### 单任务控制（`python cli.py <任务名> <操作>`）

| 操作 | 等价 REST | 作用 |
|------|----------|------|
| `python cli.py <name> start [--kwargs key=val]` | `POST /api/v1/services` | **启动/注册**一个任务实例（引擎自动发现类路径） |
| `python cli.py <name> stop` | `DELETE /api/v1/services/{name}` | 停止并移除（⚠️ 引擎没有"只 stop 不 remove"粒度） |
| `python cli.py <name> pause` | `POST /api/v1/services/{name}/pause` | 暂停执行（ThreadService 下一个 idle 检查点生效） |
| `python cli.py <name> resume` | `POST /api/v1/services/{name}/resume` | 恢复执行 |
| `python cli.py <name> terminate` | 同 stop | 别名（= stop + remove） |
| `python cli.py <name> disable` | `DELETE /api/v1/services/{name}` + `POST /api/v1/config/tasks/{name}` `{"enabled":false}` | **禁用**：停实例并落盘 `enabled=false`，任务仍可见；恢复用 `enable` + `start` |
| `python cli.py <name> delete` | `DELETE /api/v1/services/{name}`（若在跑）+ `DELETE /api/v1/config/tasks/{name}` | **从注册表删除**：删配置记录并写入 `runtime.excluded_tasks`，之后不再可见、不再被热发现；恢复需手改该列表 |
| `python cli.py <name> enable` | `POST /api/v1/config/tasks/{name}` `{"enabled":true}` | **使能**：只写配置，不启动（启动用 `start`） |
| `python cli.py <name> start` | `POST /api/v1/services` | 启动任务；`enabled=false` 会拒绝，长跑任务（未声明 `remote_invocable`）需重启引擎 |
| `python cli.py <name> once` | `POST /api/v1/run` + `GET /api/v1/run/{id}` | 触发一次性 run_once() 并等待结果 |
| `python cli.py <name> restart` | stop + start | 便捷：先停再起（热发现新版本） |
| `python cli.py <name> watch [--interval N]` | 循环 `GET /status` | 实时监控（每秒刷新，Ctrl+C 退出） |
| `python cli.py <name> status` | `GET /api/v1/services/{name}` | 单个任务的健康快照 |

#### 禁用 / 删除 / 恢复任务

三种"让任务停下"的方式，语义完全不同：

| 命令 | 实例 | 配置 | 重启后 | 恢复方式 |
| --- | --- | --- | --- | --- |
| `stop` | 停 | 不变 | 自动再启动 | `start` |
| `disable` | 停 | `enabled=false` | 不启动（仍可见） | `enable` + `start` |
| `delete` | 停 | 记录删除 + 排除名单 | 不启动且不可见 | 手改 `engine.json` 的 `runtime.excluded_tasks` |

```bash
python3 cli.py video_camera disable   # 停用但保留，随时可恢复
python3 cli.py video_camera enable    # 使能（不启动）
python3 cli.py video_camera start     # 再启动
python3 cli.py video_camera delete    # 从注册表彻底移除
```

等价 REST：

- disable：`DELETE /api/v1/services/video_camera` → `POST /api/v1/config/tasks/video_camera {"enabled": false}`
- delete：`DELETE /api/v1/services/video_camera` → `DELETE /api/v1/config/tasks/video_camera`

> `delete` 会写 `config/engine.json` 的 `runtime.excluded_tasks`，因此热发现与重启都不会把它加回来；
> 恢复时从该列表删掉名字并重启：若任务来自 `tasks_package`，会被重新发现并自动重建配置，
> 否则需手动恢复 `config/tasks/<name>.json`。退出时间 / 退出码没有持久化记录（服务移除后快照即消失），
> `status` 只呈现配置态与累计计数。

### 全局参数（放在全局命令或任务操作之前）

| 参数 | 作用 | 默认 |
|------|------|------|
| `--health-url HOST:PORT` | HealthServer 地址 | `127.0.0.1:8765` |
| `--api-url HOST:PORT` | APIServer 地址 | `127.0.0.1:8766` |
| `--kwargs key=val`（可重复） | start 时给任务传 kwargs（支持 JSON 智能类型） | 无 |
| `--interval N` | watch 模式刷新秒数 | `2.0` |

> `--extension`、`--job-*`、`--trading-*` 等是 `run` 子命令的启动参数，会直接透传给 `run.py`。业务扩展参数只有加载对应扩展后才存在，例如 `python cli.py run --extension task_engine.business.trading --trading-live`。

### 远程服务器用法

```bash
# SSH 到引擎所在机器执行（CLI 需要能访问 HealthServer/APIServer 端口）
ssh user@engine-host 'cd /opt/stock_pro && python -m task_engine.cli list'
ssh user@engine-host 'python -m task_engine.cli counter watch --interval 1'

# 或者直接指定远程地址（确保 HealthServer 绑定 0.0.0.0 且 auth_token 一致）
python cli.py --health-url 10.0.0.5:8765 --api-url 10.0.0.5:8766 list
python cli.py --health-url 10.0.0.5:8765 --api-url 10.0.0.5:8766 status
```

> 🔒 安全提示：HealthServer 绑定非回环地址（`0.0.0.0` / `::`）时必须设置 `--auth-token`，否则 `/status` / `/metrics` 返回 401。

---

## 🎯 实战：一个新任务从创建到控制全流程（10 分钟）

下面完整演示一遍：**写代码 → 启动引擎 → 让引擎发现 → 动态启动 → 实时监控 → 暂停/恢复 → 终止/移除**。所有命令可直接复制运行。

### Step 0：启动引擎

```bash
cd task_engine/

# 方式 A — CLI 前台（推荐，便于看日志 + 跟随后续命令）
python cli.py run --http-port 8765 --api-port 8766 --no-hot-registry

# 方式 B — CLI daemon 后台（临时/单机快速启动）
python cli.py run --http-port 8765 --api-port 8766 --no-hot-registry --daemon
# 日志 → task_io_logs/task_engine_8765.log（10MB 轮转，保留 5 份）
# PID   → /tmp/task_engine_8765.pid

# 方式 C — 直接 run.py（等价于方式 A 的 cli.py run 封装）
python run.py --http-port 8765 --api-port 8766 --no-hot-registry
```

> 💡 引擎启动后会自动写 `/tmp/task_engine_8765.pid`，后续用 `python cli.py stop` 即可优雅停止（前台模式也能 stop，不必 Ctrl+C）。daemon 日志默认在 `task_io_logs/task_engine_8765.log`，可用 `--log-file` 覆盖，`--log-max-bytes` / `--log-backups` 控制轮转。
>
> 🔒 生产环境请加 `--auth-token mysecret123`，否则非回环地址无法绑定。

---

### Step 1：写一个新任务文件

在 `task_engine/tasks/` 下创建 `hello_world.py`（**已存在**于仓库中，直接跳过即可）：

```python
# task_engine/tasks/hello_world.py
from task_engine import ThreadService

class HelloWorldTask(ThreadService):
    # ① 必须：引擎用这个名字做监控 key 和 API 查找
    name = "hello_world"
    # ② 可选：标记为 True 后，才允许被 POST /api/v1/run 一次性远程执行
    remote_invocable = True

    def __init__(self, *, say_hello: str = "hi", **kwargs):
        super().__init__(**kwargs)
        self.say_hello = say_hello
        self._count = 0

    def run_once(self):
        # ③ 核心业务逻辑：每被调用一次，计数 +1，存一份结果
        self._count += 1
        self.last_result = {
            "msg": self.say_hello,
            "count": self._count,
            "at": __import__("time").time(),
        }
        self.logger.info("hello_world #%d: %s", self._count, self.say_hello)
        return self.last_result

    def idle_seconds(self) -> float:
        # ④ 可选：默认 1.0s，覆盖后每 N 秒跑一次
        return 3.0   # 每 3 秒执行一轮
```

---

### Step 2：让引擎发现这个任务

两种方式：

**方式 A — 重启引擎让启动时就自动加载**（最简单，实战教程用这个）
```bash
# 优雅停掉引擎（无论前台还是 daemon 都能用）
python cli.py stop
# 重启
python cli.py run --http-port 8765 --api-port 8766
# 启动日志里会看到 hello_world 在发现列表里
```

**方式 B — 引擎已经启动但开了热发现**
```bash
python cli.py discover          # 立即触发扫描（跳过 scan_interval）
python cli.py types             # 查看任务类型列表，应该能看到 hello_world
```

> 如果没看到 hello_world，检查文件里有没有 `name = "hello_world"`，或者看引擎日志有没有 error 行。

---

### Step 3：启动这个任务（动态注册 + start）

```bash
# CLI 会自动推导类路径 task_engine.tasks.hello_world.HelloWorldTask
python cli.py hello_world start
# ✅ 启动成功  name=hello_world

# 或者带自定义参数
python cli.py hello_world start --kwargs say_hello=bonjour
# ✅ 启动成功  name=hello_world
```

> 如果引擎启动时就已经自动加载了 hello_world，再 start 会返回 `[409] service already exists`，正常——直接跳到 Step 4。

---

### Step 4：实时监控它

```bash
# 最常用：表格化列出所有任务状态
python cli.py list
# NAME        │ ALIVE │ PAUSED │ RUNS │ ERRORS │ LAST_RESULT
# hello_world │ 🟢 运行  │ ⬜ —    │ 42   │ 0      │ msg=hi, count=42...

# 单任务详情（等价于 list 里过滤出 hello_world）
python cli.py hello_world status

# 实时监控（Ctrl+C 退出，默认 2s 刷新）
python cli.py hello_world watch --interval 1

# 引擎就绪检查（含健康检查 + ready checks + 完整列表）
python cli.py status
```

> 远程服务器上想看表格？`ssh user@host 'python cli.py list'` 就能用。

---

### Step 5：暂停 / 恢复

```bash
python cli.py hello_world pause
# ✅ 已暂停（下一个 idle 检查点生效）  name=hello_world

python cli.py hello_world resume
# ✅ 已恢复执行  name=hello_world

# 验证效果
python cli.py hello_world status
# 如果暂停：runs 不再增长 + PAUSED 列显示 🟡 暂停
# 恢复后：runs 继续增长 + PAUSED 列显示 ⬜ —
```

---

### Step 6：一次性执行（不等常驻）

如果只想让任务 **跑一次就返回结果**（不等它周期循环）：
```bash
python cli.py hello_world once
# 🔵  一次性执行 hello_world ... (最多等 15s)
# ✅  完成  result={'msg': 'hi', 'count': 5, 'at': 1734356123.45}
```

---

### Step 7：停止 / 移除 / 清理

```bash
# 停止并移除（引擎没有只 stop 不 remove 的粒度）
python cli.py hello_world stop
# ✅ 已停止并移除  name=hello_world
#     当前共 8 个服务在跑

# 验证已移除（返回未找到）
python cli.py hello_world status
# ❌  服务 'hello_world' 未找到（共 8 个服务）

# 便捷：重启（自动 stop + start）
python cli.py hello_world restart

# 引擎整体优雅停机
python cli.py stop        # 读 PID 文件 → SIGTERM → 端口释放 → PID 清理
```

---

### Step 8：热更新版本（改文件 → 不重启引擎）

```bash
# 修改 hello_world.py 里的默认 say_hello 值
# 保存后触发扫描（需要引擎开了 --hot-registry）
python cli.py discover

# 注意：已在跑的实例不受影响——要让新版本生效：
python cli.py hello_world stop            # 先停掉旧实例
python cli.py hello_world start           # 用新版本重新启动
```

---

### 全流程速查表（CLI 优先 · 真实输出已验证）

| 阶段 | CLI 命令 | 真实输出 | curl 等价（远程服务器） |
|------|----------|----------|----------------------|
| 启动引擎 | `python cli.py run --http-port 8765 --api-port 8766 --no-hot-registry` | 8 个服务自动启动 | 同左（在引擎所在机器执行） |
| 列出全部 | `python cli.py list` | 🟢 counter 🟢 hello_world ... 表格化 | `GET /api/v1/services` |
| 单任务状态 | `python cli.py hello_world status` | NAME ALIVE PAUSED RUNS 表格 | `GET /api/v1/services/hello_world` |
| 启动 | `python cli.py hello_world start` | ✅ 启动成功 name=hello_world | `POST /api/v1/services` |
| 暂停 | `python cli.py hello_world pause` | ✅ 已暂停（下一个 idle 检查点生效） | `POST .../pause` |
| 恢复 | `python cli.py hello_world resume` | ✅ 已恢复执行 | `POST .../resume` |
| 一次性执行 | `python cli.py hello_world once` | ✅ 完成 result={...} | `POST /run` + `GET /run/{id}` |
| 实时监控 | `python cli.py hello_world watch --interval 1` | 清屏每秒刷新（Ctrl+C 退出） | 循环 `GET /status` |
| 停止并移除 | `python cli.py hello_world stop` | ✅ 已停止并移除 当前共 8 个服务在跑 | `DELETE /services/{name}` |
| 重启（便捷） | `python cli.py hello_world restart` | stop + start | 手动先停再起 |
| 强制扫描 | `python cli.py discover` | 扫描完成 generation=N | `POST /api/v1/discover` |
| 可用类型 | `python cli.py types` | 8 个任务类型列表 | `GET /api/v1/task-types` |
| 就绪检查 | `python cli.py status` | ✅ 引擎健康 + Ready checks | `GET /health` + `GET /ready` + `/status` |

> 远程服务器上用 CLI：`ssh user@host 'python task_engine/cli.py list'`。curl 保留给没有 Python 环境或需要 REST API 的客户端。

---

## ① 写自定义任务的 4 步

```python
# tasks/my_task.py
from task_engine import ThreadService

class MyTask(ThreadService):
    # ① 必须：设置 name 类属性（日志 / 监控 key）
    name = "my_task"

    # ② 可选：声明需要什么外部依赖
    def __init__(self, *, my_db=None, interval_sec: float = 10.0, **kwargs):
        super().__init__(**kwargs)
        self.db = my_db
        self.interval = interval_sec

    # ③ 必须：实现核心逻辑
    def run_once(self):
        rows = self.db.query(...)
        self.last_result = rows          # 监控会读到
        self.logger.info("processed %d rows", len(rows))

    # ④ 可选：控制跑多勤（默认 1.0s）
    def idle_seconds(self) -> float:
        return self.interval
```

完成。引擎自动发现、自动注入、自动启动。

> 🔄 长期运行的引擎无需重启：新增 `.py` 放入 `--watch-dir`（或任务包目录），热发现会在 `--scan-interval` 内注册为新的任务类型版本。详见「动态任务注册」。

| 你做 | 引擎自动做 |
|------|-----------|
| 在 `tasks/` 下放 .py | `discover_services()` 扫描 |
| 设 `name = "xxx"` | 注册 + 监控 key + 日志命名 |
| 实现 `run_once()` | 循环 + 异常捕获 + 指数退避 |
| （可选）声明依赖参数 | `construct_service()` 反射注入 |
| （可选）覆盖 `idle_seconds()` | 控制频率 |

> 🔒 若任务需要被 `POST /api/v1/run`、NNG 或 Redis 一次性通道远程执行，必须在类上声明 `remote_invocable = True`；默认不可远程执行（见「安全边界」）。

---

## ② 依赖注入怎么玩

引擎**只传构造器签名显式声明了的参数**。没声明的不会硬塞。

```python
# run.py 里准备的 deps 池
deps = {
    "weather_api": _MockWeatherAPI(),
    "my_cache": {...},
}

# Service 构造器里声明了哪个，引擎就塞哪个
class WeatherTask(ThreadService):
    def __init__(self, *, weather_api=None, **kwargs): ...   # ✅ 拿到 weather_api

class CounterTask(ThreadService):
    def __init__(self, **kwargs): ...                       # ✅ 不拿 deps（不声明）
```

实战建议：
- 简单任务：只留 `**kwargs`，不传 deps
- 需要 DB/Redis：显式声明 `def __init__(self, *, db=None, **kwargs)`
- 特殊配置：走 `settings` 参数（正式版是 frozen dataclass）

---

## ③ 监控任务状态（4 种方式）

### 方式 1：CLI（最推荐 —— 自然语言 + 表格化 + 实时刷新）

```bash
# 引擎健康 + Ready checks + 所有服务列表（一行出全貌）
python cli.py status

# 只列服务表格（名称 / alive / paused / runs / errors / last_result）
python cli.py list

# 单个任务实时监控（每秒刷新，Ctrl+C 退出）
python cli.py hello_world watch --interval 1

# 单个任务健康快照
python cli.py hello_world status

# 远程服务器直接看
python cli.py --health-url 10.0.0.5:8765 --api-url 10.0.0.5:8766 status

# --- 引擎级运维（批量操作所有服务 / 进程级控制）---
python cli.py pause          # 批量暂停所有服务（运维窗口前先停）
python cli.py resume         # 批量恢复所有服务（运维完成后重启）
python cli.py stop           # 优雅停止引擎进程（PID → SIGTERM → 超时 SIGKILL）
```

> CLI 内部归一化了 HealthServer `/status` 和 APIServer `/services` 两种结构，下游只处理 dict/table。全局参数见 [📟 CLI 完整命令速查（必读）](#-cli-完整命令速查必读)。

### 方式 2：HTTP 端点（curl / 第三方监控集成）

```bash
# 所有端点 GET，返回 JSON
curl http://127.0.0.1:8765/health    ← 依赖连通性探活
curl http://127.0.0.1:8765/status    ← 各服务实时状态（最常用）
curl http://127.0.0.1:8765/ready     ← 综合就绪检查（进程+所有服务+NNG+Redis）
curl http://127.0.0.1:8765/metrics   ← Prometheus exposition 格式（可接 Grafana / Prometheus）
```

> 🔒 `auth_token` 为空且绑定非回环地址（`0.0.0.0` / `::` 等）时，`/status` 与 `/metrics` 将返回 401。建议部署时设置 `--auth-token`。

`/metrics` 指标族（全部零依赖手写）：

| 指标 | 类型 | 含义 |
| --- | --- | --- |
| `task_run_total{name}` | counter | 每个任务的累计运行次数 |
| `task_errors_total{name}` | counter | 每个任务的累计异常次数 |
| `task_paused_gauge{name}` | gauge | 暂停状态（0=运行，1=暂停） |
| `task_service_alive{name}` | gauge | 服务线程是否存活（1=活，0=已退出）；`min()==0` 即"有服务死了" |
| `nng_control_connected` | gauge | NNG 控制面连通性（1=通） |
| `task_queue_jobs{status}` | gauge | 持久队列按状态计数（pending/running/succeeded/dead） |
| `task_worker_count` | gauge | Worker 进程池当前进程数（仅 worker 模式） |
| `task_worker_restarts_total` | counter | Worker 进程累计重启次数 |
| `task_external_tasks` / `task_external_lost` | gauge | 外部任务租约总数 / 失联数 |

`/status` 返回（真实字段已补全）：
```json
{
  "count": 3,
  "services": {
    "counter": {"alive": true, "runs": 2, "errors": 0, "paused": false, "last_result": null},
    "weather": {"alive": true, "runs": 2, "errors": 1, "paused": false, "last_result": {"city": "Beijing", "temp": 22}}
  }
}
```

| 字段 | 含义 |
|------|------|
| `alive` | 线程（或子进程）是否在跑 |
| `runs` | run_once() 调用次数 |
| `errors` | 累计异常次数 |
| `paused` | 当前是否处于暂停状态（ThreadService 下一个 idle 检查点生效；ProcessService 通过 Pipe 下发立即生效） |
| `last_result` | 最近一次 run_once() 的产物（可为 null） |

### 方式 3：编程轮询

```python
from task_engine import construct_service, discover_services

svc = construct_service(discover_services()[0])
svc.start()

while True:
    print(svc.alive, svc.run_count, svc.last_result)
    time.sleep(2)
```

### 方式 4：`scripts/monitor.py`

```bash
python scripts/monitor.py    # 2s 刷新一次的简易面板（CLI watch 更方便）
```

---

## ④ 引擎生命周期 & 错误恢复

```
  start() ──→ Thread 跑 ──→ run_once() ──→ idle_seconds() ──→ stop()
                              │                    │              │
                              │                    ↓              └─ stop_event.set()
                              └── 异常 → 退避 → Event.wait()           └─ join(10s)
                                  (delay × 2^n, 上限 30s)
```

### 可调参数

```python
ThreadService(
    name="my_task",
    stop_timeout=10.0,        # stop() 等多久（默认 10s）
    max_backoff_seconds=30,   # 连续错误退避上限（默认 30s）
    recovery_on_success=True  # 成功后清零连续错误计数（默认 True）
)
```

### 错误行为

| 场景 | 引擎行为 |
|------|---------|
| run_once() 抛异常 | error_count++, 连续错误计数++, delay 指数退避 |
| 连续错误 | delay = min(delay × 2^n, max_backoff), n 从 1 到 5 |
| 成功执行 | 连续错误计数清零（recovery_on_success=True） |
| `stop()` 超过 `stop_timeout` | 实例标记 `abandoned`、线程保留；**同名新实例 `start()` 直接返回 `False`**（进程内同名租约，BATCH-19），直到旧线程真正退出 |
| stop() 信号 | Event.set → wait 立即返回 → 不额外等 idle |
| 线程 10s 内不退出 | daemon 线程被放弃，进程照退 |

---

## ⑤ 编程启动（不跑 run.py）

```python
import signal, sys, time
from task_engine import HealthServer, construct_service, discover_services

descriptors = discover_services()
services = [construct_service(d, extra_deps={
    "weather_api": _MockWeatherAPI(),
    # 正式版多几个: db=..., snapshots=..., outputs=..., calendar=..., settings=...
}) for d in descriptors]

health = HealthServer(services, host="0.0.0.0", port=8765)
health.start()

for svc in services: svc.start()

def _shutdown(*_):
    for svc in services: svc.stop()
    health.stop()
    sys.exit(0)

signal.signal(signal.SIGTERM, _shutdown)
signal.signal(signal.SIGINT, _shutdown)

while True: time.sleep(1)
```

---

## 🛰️ 远程链路：Redis Stream / NNG（可跨机）

**结论：传输、执行、结果回传三条链路都已实现，并已用真实 Redis 与 pynng 本机端到端验证。**
本轮补齐了生产入口的接线：`run.py` 之前只能用 `examples/demo.py` 起 Consumer，且 NNG 默认不回传结果；现在两条链路都能直接在引擎进程里启用。

### 能力状态

| 链路 | 提交 | 执行 | 结果回传 | 可靠性 | 鉴权 |
|---|---|---|---|---|---|
| HTTP `POST /api/v1/run` | ✅ | ✅ | ✅ `GET /run/{task_id}` | 内存 + 可选 SQLite 持久队列 | Bearer token |
| **Redis Stream** | ✅ `XADD` | ✅ `RedisConsumerTask` | ✅ `XADD` 结果流（按 `request_id` 过滤） | ✅ PENDING + autoclaim + 死信流 | Redis 密码 / ACL |
| **NNG PULL→PUB** | ✅ `Push0` | ✅ `NngConsumerTask` | ✅ 结果 PUB（必须显式 `--nng-result-pub`） | ❌ 无持久化 / 无 ACK | ❌ 无（可信内网 / VPN） |
| NNG REP 控制面 | `list/pause/resume/term/query` | — | ✅ REP 同步回复 | — | `--auth-token` |

### 通信与存储选型（长期架构决策）

> 规范真源：[长期设计目标与开发准则](docs/design-guidelines.md)。新增任务、消息链路或存储前必须先确定数据类别与权威存储，不允许因为某个组件“已经安装”就把它同时当通信、队列和数据库使用。

| 场景 | 默认载体 | 必须遵守的边界 |
|---|---|---|
| 同进程低延迟事件分发 | EventBus | 只在本进程可见；不跨进程、不持久化 |
| 全行情、实时特征、筛选中间结果等“最新快照优先”数据 | **NNG PUB/SUB** | 允许丢旧帧、保最新；消费者重启后等待新快照，不承诺补发 |
| 远程控制、低延迟请求/响应、明确允许丢失的任务快路径 | **NNG REQ/REP 或 PUSH/PULL** | PULL 的背压不等于持久化；进程退出后在途消息可丢失 |
| 不允许静默丢失的任务提交、结果通知、审计消息、离线补收与重放 | **Redis Stream** | 使用 Consumer Group + PENDING + XACK；结果/状态可靠写入后才 ACK |
| 一次性任务的权威状态、租约、重试、死信与长期查询 | **SQLite job_queue / history** | SQLite 仍是长期任务状态真源；单机单写者，不因引入 Redis 而替换 |
| 全量历史行情与大规模分析数据 | **专门归档存储** | 采用 Parquet、ClickHouse 等按数据量和查询需求选型；NNG/Redis 只承担传输或短期缓冲 |
| 多实例期望状态与协调 | Redis DesiredStateStore | Pub/Sub 仅作唤醒加速，轮询兜底；不能把 Redis Pub/Sub 当可靠队列 |

硬性规则：

- **NNG 只做实时通信，不做数据保存**；任何“不允许丢失”的数据都不能只走 NNG。
- **Redis Pub/Sub 不等于 Redis Stream**；前者仍是 best-effort，可靠投递只能使用 Stream 或持久任务队列。
- Redis Stream 是**有保留上限的可靠消息缓冲**，不是永久归档；`maxlen` 是背压水位而不是 `XADD` 裁剪参数，未确认消息只能按 `XTRIM MINID` 安全回收，必须配置持久化、内存策略与长期归档方案。
- Redis 恢复投递和 SQLite 队列均按 **at-least-once** 设计；业务必须用 `request_id` 等稳定键去重并保证副作用幂等。
- 全量行情需要完整留存时，先写权威归档/可靠流并携带序号，再经 NNG 分发；不能把 NNG 发布成功当作落盘成功。

### 启动引擎（服务端，本机或远程电脑）

```bash
cd task_engine

# A. Redis Stream 入口
python run.py --http-port 8765 --api-port 8766 \
  --redis-stream-url 'redis://:PASSWORD@127.0.0.1:6379/0' \
  --redis-stream smoke:run_requests \
  --redis-group smoke-grp \
  --redis-result-stream smoke:results

# B. NNG 入口（16400 收任务，16401 回结果）
python run.py --http-port 8765 --api-port 8766 \
  --nng-bind 'tcp://*:16400' \
  --nng-result-pub 'tcp://*:16401'
```

| 参数 | 作用 | 默认 |
|---|---|---|
| `--redis-stream-url` | 启用 Redis Stream 入口（**独立于**协调模式 `--redis-url`） | 关闭 |
| `--redis-stream` / `--redis-group` | 任务 Stream / Consumer Group | `task_engine:run_requests` / `task-engine-grp` |
| `--redis-result-stream` | 结果 Stream | `task_engine:results` |
| `--redis-ingest-journal` | Redis 入口持久 inbox 台账路径（`off` 关闭） | `task_io_logs/ingest.db` |
| `--nng-bind` | 启用 NNG 入口（PULL 或 SUB bind） | 关闭 |
| `--nng-ingest-journal` | NNG 入口持久 inbox 台账路径（`off` 关闭） | `task_io_logs/nng_ingest.db` |
| `--nng-result-pub` | 结果 PUB bind；**不填则只执行、不回传** | 关闭 |
| `--nng-socket-type` | `pull`（传输背压，不持久化）或 `sub`（广播） | `pull` |

> 启动期 fail-loud：依赖未安装、Redis 连不上、端口 bind 失败都会直接退出并打印原因，不会静默降级成“只跑本地任务”。

### 客户端（本地或另一台电脑）

```bash
# Redis：pip install redis
python examples/remote/redis_client.py \
  --redis-url 'redis://:PASSWORD@SERVER_IP:6379/0' \
  --stream smoke:run_requests --result-stream smoke:results --count 5

# NNG：pip install pynng
python examples/remote/nng_client.py --host SERVER_IP --count 5

# 一键冒烟（HTTP 走 nginx:80 + NNG 任务通道）
python3 tests/remote_task.py --host 10.66.0.2
```

真实输出（本机验证）：

```text
→ 已提交 3 个任务到 smoke:run_requests (class=...HelloWorldTask, 期望=done)
✅ smoke-f071df34ae14 status=done latency=1.1ms result={"msg": "remote-smoke", "count": 1, ...}
✅ PASS  3/3 收到结果, 0 个不符合预期
```

错误回传也验证过（类不存在 → `status=error`）：

```bash
python examples/remote/redis_client.py --class no.such.Class --expect-status error
# ✅ smoke-... status=error latency=1.1ms result=unknown task class: no.such.Class
```

NNG 客户端在无引擎监听时会明确失败（退出码 2），不会假装成功。

### 消息协议（自己写客户端时照这个发）

请求体（Redis 放在 `json` 字段；NNG 直接发 UTF-8 JSON）：

```json
{
  "class": "task_engine.tasks.hello_world.HelloWorldTask",
  "kwargs": {"say_hello": "hi"},
  "request_id": "任意唯一字符串"
}
```

结果体：

```json
{"request_id": "...", "status": "done", "result": {"...": "..."},
 "error": null, "error_type": null}
```

- Redis 结果流字段：`request_id` / `class` / `status` / `result`(JSON 字符串) / `error` / `finished_at`。
- NNG 结果帧：`request_id` / `status` / `result` / `error` / `error_type`。
- 只执行 `remote_invocable = True` 的任务类；其余返回 `ClassNotAllowed`。

### 边界与注意事项（重要）

- **幂等**：Redis 链路是 at-least-once（60s 未 ACK 会被 XAUTOCLAIM 重投；Redis 6.0 无 XAUTOCLAIM 时自动走 XPENDING+XCLAIM 等价回收，两者都不可用则启动失败）；任务必须幂等或用 `request_id` 去重。NNG 无持久化，引擎崩溃时在途消息会丢。
- **可靠 ACK 与去重**：`RedisConsumerTask` 已改为“结果快照持久化成功后才 `XACK`”，结果 `XADD` 或 `XACK` 失败都保留 PENDING；Redis 与 NNG 入口默认分别启用 `task_io_logs/ingest.db`、`task_io_logs/nng_ingest.db` 持久 inbox，以稳定键收敛重投，重投只重放结果、不重复执行；`--*-ingest-journal off` 会显式告警关闭去重。语义仍为 at-least-once，“副作用已发生但未登记已应用”之间崩溃仍可能再执行一次，需要任务自带幂等键；详见[整改台账](docs/financial-production-guidance.md)。
- **结果关联**：Redis 结果是**共享流**，客户端必须按 `request_id` 过滤；结果流与死信流默认**不携带 `MAXLEN`**（避免未消费结果被盲裁剪），需要的容量上限必须由运维显式配置并配套归档/消费确认策略；`reply_to` 字段目前未实现，不能指定每请求独立结果流。
- **NNG 安全**：数据面没有鉴权与加密，只允许可信内网；跨公网请套 VPN / SSH 隧道，并在防火墙只放通 16400/16401。
- **NNG PUB/SUB**：客户端先 `subscribe` 再发送，并预热 0.5s（`--warmup`）；PUB 对慢订阅者不保证不丢首批结果。结果发送超时 2s，避免慢订阅者阻塞消费线程。
- **中断退出**：`tests/remote_task.py` 的 NNG 接收最多阻塞 500ms，Ctrl+C 可在 1s 内退出并关闭 socket；旧版 `runner_new.py` 客户端没有 send_timeout，对端未启动时会卡死，请勿再用。
- **并发模型**：单个 Consumer 在 `run_once` 内逐条 `dispatch`；横向扩展靠多实例（Redis 同一 Group 的不同 consumer 会自动分流），不是单实例并行。
- **远程执行环境**：任务类必须在**服务端**可导入（`--tasks-package` 或工作目录内），客户端只发类路径与 kwargs。

---

## 🔧 从 stock_services 正式版迁移

正式版多 5 个可注入依赖（和 sample 完全兼容）：

| 依赖 | 说明 | 注入方式 |
|------|------|---------|
| `db` | SQLAlchemy Database 封装 | `def __init__(self, *, db=None, ...)` |
| `snapshots` | Redis SnapshotStore | `def __init__(self, *, snapshots=None, ...)` |
| `outputs` | Redis OutputStore | `def __init__(self, *, outputs=None, ...)` |
| `calendar` | TradingCalendar | `def __init__(self, *, calendar=None, ...)` |
| `settings` | Settings 单例 | `def __init__(self, *, settings=None, ...)` |

runner.py 构造时一次性注入：
```python
construct_service(d, db=db, snapshots=snapshots, outputs=outputs, calendar=calendar, settings=settings)
```

---

## 🔐 安全边界（H-1 / H-2）

- **远程执行白名单**：只有声明 `remote_invocable = True` 的 `ThreadService` 子类，才能被 `dispatch()`（Transport 层）或 APIServer 按类路径实例化执行；其余返回 `ClassNotAllowed`。`kwargs` 必须是字符串键的 dict。注意三条执行路径的白名单校验位置不同：NNG Consumer / Redis Consumer 走 `transport.dispatch()`（严格按 remote_invocable 判定），APIServer 的 `POST /run` 走 `_load_task_class()` 内部白名单（同规则），APIServer 的 `POST /services` 走 HotTaskRegistry 或 reflection 白名单（同规则）。
- **读接口鉴权**：`/api/v1/*` 的 GET 与写接口一致校验 token；仅 `/api`、`/api/v1`、`/api/v1/` 三个发现入口公开。
- **空 token 限制**：`auth_token` 为空时只允许绑定回环地址（`127.0.0.1` / `localhost` / `::1`），绑定 `0.0.0.0` 等非回环地址会在启动配置阶段拒绝运行；非回环还同时要求 `--rbac-config`。`auth_token` 与 secret 文件支持换行分隔的多 token 灰度 ring（最多 8 个，恒时比较）。
- **HealthServer 鉴权**：`/health`、`/ready` 保持公开；`/status`、`/metrics` 在设置 `auth_token` 时需 `Authorization: Bearer` 或 `X-Auth-Token`（同样支持多 token ring 与恒时比较）。空 token 时仅回环可读，非回环返回 401（不泄露 `last_result`）。
- **桥接层**（adapters/bridge.py）：sample 与正式版 `stock_services` 的依赖适配层。sample 版本无外部依赖（零 MySQL / Redis / Tushare），正式版在 `construct_service()` 时一次性注入 `db / snapshots / outputs / calendar / settings` 等依赖；未显式声明的参数不会被塞进构造器。

---

## 🛡 运行容错（M-1～M-5）

- **毒消息**：Redis 消费遇到坏 JSON 会记录并 ACK；合法 JSON 但非对象或构造失败会写入 `<stream>:dead` 死信 Stream 后 ACK，不再被 autoclaim 无限重投。
- **停机**：`APIServer.stop()` 使用有界等待（5s）+ `cancel_futures`，未完成任务标记为 `ServerShutdown` error，不会无限挂起。持久队列按 `drain_timeout`（默认 5s）排空在跑任务；超时返回 `drained=False` 并记 ERROR，租约保留、重启后按 at-least-once 恢复；队列关闭后迟到写回抛 `JobQueueClosed`，不会写进已关闭的 SQLite。
- **背压**：一次性执行待处理上限为 32，超过返回 HTTP 429。
- **重启保护**：`ThreadService.stop()` 超时后保留线程引用并拒绝再次 `start()`，需重建实例；同名新实例同样被拒（进程内同名租约），直到旧线程真正退出。
- **列表并发**：服务列表迭代统一做快照，避免动态增删时 `RuntimeError`。
- **任务查询与指标**：`TaskManager.get_task()` 直接返回 `result`；指标口径统一为 `tasks_total == entry_count == status_sum`（当前条目数），累计注册数见 `tasks_registered_total`。

---

## 🔄 动态任务注册（热发现）

引擎运行期每 `--scan-interval` 秒扫描任务目录，无需重启即可注册新任务：

| 文件变化 | 引擎行为 |
|---|---|
| 新增 `.py` | 加载为新任务类型（`active`），进入任务池 |
| 修改 `.py` | 以新版本加载；旧实例继续用旧代码，新实例自动用最新版本（滚动升级） |
| 删除 `.py` | 标记 `missing`，不自动停止已运行实例 |
| 文件报错 | 记录到 `errors`，不影响其他任务 |

```bash
python run.py --api-port 8770 --auth-token *** \
    --watch-dir /data/tasks --scan-interval 2
```

```bash
# 放入 /data/tasks/my_task.py 后：
curl -H "Authorization: Bearer ***" localhost:8770/api/v1/task-types
curl -X POST -H "Authorization: Bearer ***" localhost:8770/api/v1/discover
curl -X POST -H "Authorization: Bearer ***" -H "Content-Type: application/json" \
     -d '{"name":"my_task","class":"my_task"}' localhost:8770/api/v1/services
```

| 控制 | 接口 | 说明 |
|---|---|---|
| 类型 / 版本 / 状态 | `GET /api/v1/task-types` | 含 `active` / `superseded` / `missing` 状态 |
| 立即扫描 | `POST /api/v1/discover` | 强制刷新一次目录扫描 |
| 注册并启动 | `POST /api/v1/services` | 动态实例化 + start() + 加入 services 列表 |
| 暂停 / 恢复 | `POST .../pause`、`.../resume` | 仅对已运行实例生效；pause 让线程跳过 run_once（keep-alive） |
| 停止 | `POST /api/v1/services/{name}/terminate` 或 `DELETE .../{name}` | **两种等价**：stop() + services.remove()（彻底从列表清理，无"只 stop 不 remove"端点） |
| 运行状态 / 结果 | `GET /api/v1/services`、`/services/{name}` | 实时 snapshot（alive / runs / errors / paused / last_result） |
| 一次性执行 | `POST /api/v1/run` + `GET /api/v1/run/{task_id}` | 后台 ThreadPoolExecutor 执行，返回 task_id |
| 一次性任务列表 / 查询 | `GET /api/v1/tasks`、`/api/v1/tasks/{id}` | TaskManager 状态机视图（6 状态 + 结果） |

约束：

- 只扫描显式目录的**直接子文件**；任务文件请使用绝对导入（如 `from task_engine import ThreadService`）。
- 修改文件不会替换已运行实例；通过「删除旧实例 → 注册新实例」完成滚动升级。
- 生产环境务必设置 `--auth-token`；`--auto-start-new` 默认关闭（新任务仅注册，不自动启动）。
- 热加载代码与引擎同进程运行，`--watch-dir` 必须是可信目录。

#### 生产不停机上线 SOP（已实机验证）

长期后台运行时，新增/更新/下线任务都**不需要重启引擎**。前提：启动时开了热注册并指向发布专用目录，例如
`python cli.py run --daemon --watch-dir /data/tasks --scan-interval 2 --auth-token ***`（**不要**加 `--no-hot-registry`）。

```bash
# ① 新增：把 my_task.py 放进 /data/tasks（发布流程写，非手工）
#    引擎在 scan-interval 内注册为新类型（只注册，不启动，auto_start=false）
curl -H "Authorization: Bearer ***" localhost:8766/api/v1/task-types | grep my_task
#    人工确认后显式启动（这道人工闸门是生产与开发的区别）
curl -X POST -H "Authorization: Bearer ***" -H "Content-Type: application/json" \
     -d '{"class":"my_task"}' localhost:8766/api/v1/services
python cli.py list   # my_task 🟢运行，进入统一管控

# ② 更新：直接覆盖 my_task.py → 新版本 active、旧版本 superseded，
#    运行中实例仍跑旧代码（不中断）；滚动切换到新代码：
curl -X DELETE -H "Authorization: Bearer ***" localhost:8766/api/v1/services/my_task
curl -X POST  -H "Authorization: Bearer ***" -H "Content-Type: application/json" \
     -d '{"class":"my_task"}' localhost:8766/api/v1/services

# ③ 下线：先停实例，再删文件
curl -X DELETE -H "Authorization: Bearer ***" localhost:8766/api/v1/services/my_task
rm /data/tasks/my_task.py   # 文件消失仅标记 missing，不影响其他任务
```

新增任务有三条进入管控的通道，按生产适用度排序：

| 通道 | 做法 | 生产建议 |
|---|---|---|
| 热注册 + API 显式启动（上面的 SOP） | 文件进可信目录 → 注册 → 人工 POST 启动 | ✅ 推荐：代码经发布流程落地，启动有人工闸门 |
| 纯 API 反射 | `POST /api/v1/services {"class":"pkg.mod.Cls"}`，类须 `remote_invocable=True` 且已在 `sys.path` | 仅适合已随发布装进包的类，新文件不适用 |
| `--auto-start-new` | 新文件一注册就自动启动 | ⚠️ 生产慎用：任何落入 watch-dir 的文件都会被直接执行，少一道闸门 |

安全边界：`--watch-dir` 就是代码执行信任边界（目录写权限 = 在引擎进程内执行代码的权限），必须只授权给发布流程；`--auto-start-new` 保持关闭；API 务必带 `--auth-token`。不需要不停机新增的场景，直接 `--no-hot-registry` 最稳。

---

## 🏛 分层架构：通用核心 + 业务扩展

### 依赖方向

> 目录职责、完整框图与落位规则见 [docs/STRUCTURE.md](docs/STRUCTURE.md) 与 [docs/architecture.html](docs/architecture.html)；这里只强调「业务 / 核心 / 基础组件」边界。

```text
业务层 business/*        →  协议收敛 network/  →  引擎核心 core/  →  基础组件 common/
                                  │                                    （仅 stdlib）
                                  └──────── 消息协议 messages/（ProtoBuf 单一真源，可选 protobuf）
```

四条硬规则：

1. **core 不 import business**，也没有任何具体业务标识（由 `tests/test_core_purity.py` 守护）。
2. 业务包可以依赖 core，反向依赖禁止。
3. 新增业务只新增业务包 + `--extension` 参数，不改核心代码。
4. `common/` 零业务、仅 stdlib，不得反向 import core/network/business/messages；`messages/` 协议变更先改 `protocol.proto` 再重新生成绑定（由 `tests/test_common_messages.py` 守护边界）。

### 核心层职责

| 能力 | 核心入口 | 说明 |
|---|---|---|
| 任务生命周期 | `core/base.py` / `process_service.py` / `worker*.py` | 线程、子进程、Worker 池三种执行形态 |
| 调度与可靠性 | `core/job_queue.py` | 持久队列、优先级、租约续期、重试、死信、崩溃恢复 |
| 任务状态机 | `core/task_manager.py` / `network/transport.py` | 一次性任务状态迁移与统一请求/响应 |
| 事件定义与分发 | `core/events.py` | 主题注册、单调序号、有界重放、按 key 合并、显式 Gap |
| 实时输出 | `network/http/sse.py` | 通用 SSE 帧输出，不含业务字段 |
| 扩展机制 | `core/extensions.py` | `Extension` 契约、`RouteRegistry`、`load_extensions` |
| 监控与历史 | `network/http/health.py` / `history.py` | 健康检查、Prometheus 指标、运行历史 |

### 扩展机制

业务扩展继承 `core.extensions.Extension`，按需覆盖 5 个钩子：

| 钩子 | 调用时机 | 用途 |
|---|---|---|
| `register_cli(parser)` | 完整参数解析前 | 注册业务自己的命令行参数 |
| `register_routes(ctx)` | APIServer 启动前 | 把 HTTP 路由写入 `ctx.routes` |
| `start(ctx)` | 服务启动前 | 构建业务运行时、订阅事件、启动后台线程 |
| `stop()` | 停机第一步 | 停止业务线程、取消未完成的外部操作 |
| `status()` | 启动日志 / 排障 | 返回业务自检信息 |

```python
from task_engine import Extension


class MyExtension(Extension):
    name = "my"

    def register_routes(self, ctx):
        ctx.routes.add("GET", "/api/v1/my/status", self._status)

    def start(self, ctx):
        ctx.event_bus.register_topic("my.events", history=1000)

    def _status(self, handler, path):
        handler._send_json(200, {"ok": True})


EXPORT = MyExtension
```

加载方式：

```bash
python cli.py run --http-port 8765 --api-port 8766 \
  --extension task_engine.business.trading
# 也支持显式类名：--extension my.pkg:MyExtension
```

行为约定：

- 扩展在完整参数解析前加载，因此它可以注册自己的 `--xxx` 参数；`cli.py run` 会自动透传。
- 扩展路由在内置路由之后、404 之前匹配，支持精确路径与 `path/` 前缀；**同样先经过统一鉴权**。
- 扩展加载失败 → 启动直接报错退出（配置问题要显式暴露）。
- 扩展启动失败 → 记录异常并继续运行冷路径；其路由返回 503，不会静默假装成功。
- 停机时先 `stop()` 扩展，再停服务，最后停 API。

### 通用事件总线

核心只提供机制，订阅语义由业务选择：

```python
from task_engine import get_event_bus

bus = get_event_bus()
bus.register_topic("my.events", history=1000, max_subscribers=64)

bus.publish("my.events", {"k": "v"}, key="k1")          # key 供合并/路由使用

sub = bus.subscribe("my.events", conflate_key="k")      # 同 key 只留最新
batch = sub.poll(1.0)
batch.events     # 实际投递的事件
batch.gaps       # 落后于重放窗口时的显式缺口
batch.dropped    # 被合并掉的条数（按 key）
```

| 能力 | 说明 |
|---|---|
| 顺序号 | 每个主题单调递增 `seq`，可直接作为 SSE 的 `id` |
| 重放 | `subscribe(last_event_id=n)` 从 `n+1` 续传；超出保留窗口返回 `Gap`，不静默跳过 |
| 合并 | `conflate_key="symbol"` 时同一 key 的积压折叠为最新一条，`dropped` 计数 |
| 初始快照 | `latest=True` 时连接即拿到窗口内每个 key 的最新值 |
| 上限 | 主题级 `max_subscribers`，超限由业务返回 429 |

边界：事件只存在发布进程内，重启即丢失；需要跨机/持久重放时由业务层接 Redis Stream，核心不引入该依赖。`get_event_bus()` 返回的是**当前进程**的单例，不是跨进程代理。

#### 通信可见性：哪些形态之间通不了

| 生产方 → 消费方 | 主进程 EventBus 是否直达 | 正确通道与当前边界 |
|---|---|---|
| 主进程线程任务 / Extension → 同进程订阅者 | 是 | 直接使用 EventBus；适合盘中热路径等进程内低延迟分发 |
| `ProcessService` 子进程 → 主进程订阅者 | **否** | Pipe 当前只传命令、状态、心跳与结果，没有 `event` 消息类型；子进程发布的事件不会转发到父进程 |
| Worker / WorkerPool 子进程 → Manager 订阅者 | **否** | Worker Pipe 只传命令、响应、快照与心跳，不承担业务事件扇出 |
| 外部进程 → 引擎内订阅者 | **否** | 外部任务租约只负责注册、心跳与控制指令，不是业务事件总线 |
| 本机任务 A → 任务 B（可跨进程） | 不适用 | 优先通过 `job_queue` 把结果元数据作为 B 的 `kwargs` 提交，由 B 领取执行 |
| 跨机生产者 → 消费者 | **否** | 使用 Redis Stream 或外部 broker；本机 EventBus 与 SQLite `job_queue` 都不是跨机通道 |

特别要避免：在 `ProcessService` / Worker 子进程中调用 `get_event_bus().publish()`，然后期待主进程收到。调用本身可能成功，但事件只写进该子进程自己的总线，当前不会转发，也不会自动告警。若未来确有子进程 → 主进程的实时事件需求，应先在现有 Pipe 协议显式增加 `type="event"` 消息并由父侧转调 `bus.publish()`，同时补端到端测试；协议实现前仍按上表的“不可达”处理，不另引入 `multiprocessing.Queue`。

因此，通信模型固定为两层：**进程内 pub/sub + 进程间任务队列**，Pipe 位于执行载体层，负责命令与运行状态，不是第三条业务数据通道。

跨进程传数据时，A 任务应把结果作为 B 任务的构造参数提交持久队列；大结果只传文件路径或 URI，不把原始二进制塞进 `kwargs`：

```python
from task_engine.core.job_queue import JobQueueStore
from my_project.tasks import BTask

q = JobQueueStore("task_io_logs/jobs.db")
# A 已把完整结果写入外部存储；B 是可导入且 remote_invocable=True 的任务类。
job_id = q.submit(
    BTask,
    input_path=str(result_path),
    source_job_id=source_job_id,
    label="a-to-b",
)
```

这条路径具备 SQLite 持久化、租约与重试、死信恢复、`GET /api/v1/jobs` 可观测性以及 `task_queue_jobs` 指标；语义为 at-least-once，B 必须幂等。代价是毫秒级磁盘 I/O，适合盯盘等异步接续，不适合撮合等热路径。盘中热路径应留在同一进程的线程任务与 EventBus 内，不为跨进程传递另造通道。

### 业务层：交易热路径（`business/trading`）

```bash
python cli.py run --http-port 8765 --api-port 8766 \
  --extension task_engine.business.trading \
  --trading-redis-url 'redis://:PASSWORD@127.0.0.1:6379/0'
# 默认 dry-run：只产生决策事件；确认后加 --trading-live 才写订单流
```

数据流：

```
Redis Pub/Sub (md:ticks) ──► tick feed ──► runtime.on_tick（单线程串行）
                                  │            ├─► 规则评估 → OrderExecutor 有界队列
                                  │            │        └─► Redis Stream trading:orders
                                  │            └─► EventBus(market.ticks) ─► SSE /stream/ticks
                                  └─ 重连时读 md:last:{symbol} 快照恢复
OrderExecutor ──► EventBus(trading.orders) ──► SSE /stream/orders
```

规则示例：

```json
{"symbol":"600519.SH","account":"acc","side":"long","qty":100,
 "entry_price":100,"stop_loss":95,"trailing_distance":5}
```

| 端点 | 说明 |
|---|---|
| `POST /api/v1/trading/rules` | 注册规则（多空、止损、止盈、移动止损，至少一项触发条件） |
| `GET /api/v1/trading/rules` | 规则列表与触发状态 |
| `DELETE /api/v1/trading/rules/{id}` | 删除规则 |
| `GET /api/v1/trading/state` | 运行状态（feed 状态、决策数、队列深度、是否 dry-run、`order_stream` 容量/消费组/告警快照） |
| `POST /api/v1/trading/halt` / `resume` | 刹车 / 恢复 |
| `POST /api/v1/trading/rearm` | 运维显式复位已触发的规则（body `{"rule_id": "..."}`，未知规则 404，非 triggered 幂等）；复位会自增 `rearm_count`，因此已成功发出的单也能真正重发 |
| `GET /api/v1/stream/ticks?symbols=A,B` | tick SSE（按 symbol 合并） |
| `GET /api/v1/stream/orders?client_id=acc&last_event_id=n` | 订单事件 SSE（可重放） |

安全与恢复：

- 默认 **dry-run**；`--trading-live` 才写 `trading:orders`。
- 订单发送走有界队列（默认 1000）+ 每秒限速（默认 50）；队列满或 Redis 写失败立即 `halt`，不静默丢单。
- `client_order_id = intent_id`，且 `intent_id = sha256(rule_id|rule.created_at|触发原因|rearm_count)[:32]`：规则是「触发一次即转 triggered」的状态机，因此同一规则实例同一原因在崩溃重放后得到同一个 ID，网关侧可幂等去重；`created_at` 保证删除后重建的同名规则不会撞旧键；`rearm_count` 只在运维 `rearm` 时自增，是唯一被允许改变键的动作。执行器另有一层进程内 intent_id 去重（窗口 4096），重复提交不会二次入队。
- 规则只有在订单成功入队后才转 `triggered`；入队失败（队列满）时规则保持 `active` 并刹车，resume 后重新触发，不丢单也不重复下单。
- 发送失败（队列已消费但 Redis 写失败）时规则已是 `triggered`，`resume()` 不会自动重发——是否重发属于资金决策。运维确认未成交后调 `POST /api/v1/trading/rearm {"rule_id": "..."}` 复位规则；失败的单会同时从执行器去重窗口摘掉，因此复位后同一个 `intent_id` 可以重新发出（去重只为挡重放，不为挡真重试）。
- `rearm` 对「已成功发出」的单同样有效：复位时 `rearm_count` 自增，`intent_id` 与 `client_order_id` 随之换新，不会被执行器的去重窗口当成重放静默吞掉（旧实现只复位状态，结果规则转回 `triggered` 却一单未发）。
- `resume` 会重新武装失败刹车（`/state` 里 `brake_armed` 可见）；否则一次发送失败后运维恢复，通道再坏也不会二次刹车。
- 停机时未发送的指令逐条发出 `status=canceled` 事件，便于对账；队列打满时停机也不会阻塞（sentinel 用 `put_nowait`，消费线程本身带 0.2s 超时）。
- **订单流安全保留/归档（BATCH-31 / M-P1-04）**：实盘订单流默认不带 `MAXLEN`，严禁盲裁；`business/trading/order_stream.py` 以所有消费组「最早 PENDING，若 PENDING=0 取 last-delivered-id」的最小值为安全边界，只处理严格更早且已确认的条目。先归档到独立 Stream（默认 `<stream>:archive`，可用 `--trading-order-stream-archive-maxlen` 指定上限）全部成功后再按精确 ID 批量 `XDEL`；无消费组/XPENDING 异常/无效锚点/归档失败一律 fail-closed（不删除原消息）。最后一个已投递条目保守保留作为锚点，等待消费组继续推进。
- 运行时后台按 `--trading-order-stream-sample-interval` 采样订单流长度、最老消息年龄、总 PENDING、内存水位、归档长度与阈值告警，写入 `/api/v1/trading/state.order_stream` 并经扩展 `metrics()` 暴露到 `/metrics` 的 `task_trading_order_stream_*`（`up/length/oldest_age_seconds/pending/memory_bytes/archive_length/alert`）；`maxmemory-policy != noeviction` 报 critical，探测失败报 `stream_probe_failed` 且 `up=0`（不假绿）。生产 Redis 必须 `noeviction`，交易网关负责建立并推进消费组；引擎不自动创建消费组、不代替 ACK。运维裁剪用 `scripts/order_stream_maintenance.py --stream trading:orders`（默认只读，`--prune` / `--dry-run` 才归档删除），演练用 `scripts/drill/order_stream_retention.py`，详见部署清单 §6.9–6.11 与台账 §6.27。
- **HTTP 峰值/慢连接/限速/恢复 SLO（BATCH-32 / PERF-P1-01）**：`network/http/bounded_server.py` 统一承载控制面与健康端点的并发预算、503 `Retry-After`、线程峰值统计与 listener backlog 放大（`max(128, 2*budget)`）；`api_server.py`/`health.py` 的 `budget_stats()` 与 `/metrics` 的 `task_http_*`/`task_health_*` 可观测过载和 429 限速。演练 `scripts/drill/http_peak_slo.py` 用真实 HTTP/socket 与独立子进程负载覆盖 20/100 并发、慢连接占满预算后超时释放、认证失败 401→429 锁定与恢复、恢复追峰，输出脱敏证据 JSON 且失败非零退出；默认证据 14/14 通过（20/100 并发 p99 5.425/37.503ms、慢连接 5.004s 关闭 72/72、恢复追峰 100% 成功）。SLO 阈值为草案，须业务/技术签字并回写台账后方可作为承诺，失败不得调松阈值；详见部署清单 §6.12–6.13 与台账 §6.28。
- 规则与触发状态原子落盘；文件损坏时启动即刹车，不带病交易。
- 重连 Redis 后先读最新快照再续订，避免价格空窗；快照只回填最新价并计入 `ticks_snapshot`，不参与规则评估（陈旧快照不会下单）。

脏行情闸门（`TradingRuntime.on_tick` → `_admit_tick`，命中即不进入评估，只计数并在 `/state` 可见）：

| 闸门 | 判定 | 行为 | 计数 |
|---|---|---|---|
| 非有限价格 | `price` 为 NaN / Inf | 整条丢弃（否则所有 `</>` 比较都为 False，会绕过全部闸门） | `ticks_price_anomaly` |
| 陈旧快照 | `tick.source == "snapshot"` | 只更新 `last_price`，不评估 | `ticks_snapshot` |
| 乱序 tick | `ts_exchange` 归一成 epoch 后早于该 symbol 已见的最大值 | 整条丢弃，不回退 `last_price` | `ticks_out_of_order` |
| 时间戳坏格式 | `ts_exchange` 解析失败（时区/类型混用） | 跳过单调校验，tick 照常处理，不抛异常 | `ticks_bad_ts` |
| 价格离谱 | 相对上一 tick 偏离 > `price_deviation_pct`（默认 30，可传 `None` 关闭） | 整条丢弃，不写价格基线、不评估 | `ticks_price_anomaly` |

只有通过闸门的 tick 才会更新价格基线、静默计时和 `tick_observer`（SSE `/stream/ticks`），保证行情视图与决策视图一致。

- `ts_exchange` 支持 `Z` / `+08:00` 的 ISO-8601 与 int/float epoch（秒或毫秒），统一归一成 epoch 秒再比；直接按字符串字典序比会把同一时刻误判成乱序。只给接收时间的源仍按到达顺序处理。
- 交易所时间戳只在 tick 被接纳之后才推进：否则一条「价脏但 ts 最新」的 tick 被丢弃后，会把随后一条「价正常、ts 介于两者之间」的 tick 判成乱序丢掉。
- **基线不会锁死**：首个 tick 没有历史价时以该 symbol 全部规则的 `entry_price` 为基准（全部偏离超阈值才判脏）；该 symbol 没有任何规则时**不建立基线**（此时判断不了价格是否离谱）；连续 `price_rebaseline_ticks`（默认 3，0 关闭）个互相一致的异常价视为行情换档，`log.critical` 重设基线并计数 `price_rebaselined`。
- **换档不是「条数到了就翻」**：脏价连刷（行情源卡死重放、快照回灌、桩数据）同样会让若干条一致异常价连续到来，若无条件换档就会在错误价位触发止损。因此换档还要满足两条硬约束，并且换档那条**只更新基线、不参与触发评估**：
  - 价位合理：相对现基线（无基线时相对最接近的 `entry_price`）的变动不超过 `price_rebaseline_max_move_pct`（默认 50%，A 股单日涨跌停远小于它；`<=0`/`None` 不限制）。实测 `100 → 0.01 ×3` 一律被拒，绝不产生 `trigger_price=0.01` 的止损单。
  - 时间足够长：一致价必须持续 `price_rebaseline_min_seconds`（默认 3 秒），毫秒内连刷三条不足以换档（0 表示只按条数判定）。
  - **可达性约束**：换档只对「已判脏」的 tick 生效（偏差 `> price_deviation_pct`），所以 `max_move_pct` 必须**大于** `price_deviation_pct`，否则换档永远不可达（等于关掉「基线不锁死」这条兜底）。两者配置冲突时启动会打 `price baseline re-base is unreachable` 告警，不会静默失效。
  - 想收紧到 A 股口径时**两个阈值要一起降**，例如 `--trading-price-deviation-pct 25 --trading-rebaseline-max-move-pct 30`（主板 ±10%、创业板/科创板 ±20%、ST ±5%，单日不可能出现 30% 以上的真实跳空）；默认值保持宽松是因为该扩展不只服务 A 股，加密货币/期货 30% 日内波动是常态。
- **脏 tick 日志限流**：闸门拒绝日志按「类别 + symbol」做 5 秒窗口限流，同窗口内只写一行并补一条 `suppressed N similar lines` 汇总；`/state` 的 `ticks_*` 计数逐条累加，**不丢信号**。行情源卡死重放时逐条写日志会产生上千行/秒（实测 ≈150 KB/s 持续灌盘），而运维真正需要的是「计数在涨 + 一眼看到拒绝原因」。
- `resume()` 会清空价格基线、交易所时间戳、换档窗口与静默起算点：否则旧基线会把已换档的行情永久判脏，旧起算点会让引擎在恢复后 1 秒内被再次刹车。
- 行情静默看门狗：`feed_silence_halt_seconds` 默认 **关闭**（非交易时段的正常静默会在开盘前把引擎刹停）；显式配置后，超过该秒数没有**通过闸门**的 tick 即 `halt(feed silent...)`，`/state` 的 `last_tick_age` 暴露距上一有效 tick 的秒数；巡检粒度取 `min(1s, 阈值/2)`。
- 看门狗**只在存在活跃规则时武装**：该 symbol 还没有规则（或重启后规则全是 `triggered`）时，首个 tick 会被闸门丢弃、静默计时永远不续命，照常武装就会在行情正常时误刹；从「无活跃规则」变成「有」（新增规则 / `rearm`）时静默窗口会重开，不会拿旧起算点立刻刹车。
- 看门狗是**全局**的（任一 symbol 有 tick 就续命），多 symbol 部署下「某个 symbol 断流」不会体现在 `last_tick_age`；`/state` 的 `symbol_tick_age` 按有活跃规则的 symbol 逐个给出距上一条有效 tick 的秒数（`null` 表示该 symbol 至今没有通过闸门的 tick），用于定位是哪个标的断流，刹车判定仍走全局口径。
- `/state` 同时导出换档可达性 `rebaseline: {enabled, reachable, blocked_reason}`：启动日志里的 `re-base is unreachable` 只出现一次，面板与巡检应改读该字段。`enabled=false` 是主动关闭（`price_rebaseline_ticks=0`）；`enabled=true` 且 `blocked_reason=max_move_pct<=price_deviation_pct` 才是配置互斥导致的永久不可达。
- 脏 tick 限流表 `_dirty_logs` 不再只增不减：symbol 的规则全部删除后回收对应键，键数超过 4096 时整体重置（只影响日志折叠，不影响闸门计数）；当前键数由 `/state.dirty_log_keys` 暴露。

闸门参数在 CLI 上可调（同值也可直接传给 `TradingRuntime`）：

| 参数 | 默认 | 含义 |
|---|---|---|
| `--trading-price-deviation-pct` | 30 | 脏价格偏离阈值（%，`<=0` 关闭） |
| `--trading-feed-silence-seconds` | 关闭 | 行情静默刹车阈值（秒） |
| `--trading-rebaseline-ticks` | 3 | 连续多少条一致的异常价触发基线重设（0 关闭） |
| `--trading-rebaseline-min-seconds` | 3 | 换档要求的最短持续时间（秒，`<=0` 只按条数判定） |
| `--trading-rebaseline-max-move-pct` | 50 | 换档允许相对现基线的最大变动（%，`<=0` 不限制） |
| `--trading-max-order-rate` | 50 | 每秒最大下单指令数 |
| `--trading-order-stream-archive` | `<stream>:archive` | 订单归档 Stream 名 |
| `--trading-order-stream-archive-maxlen` | 0 | 归档 Stream 上限（`<=0` 不设上限；生产须设上限或外部备份保留） |
| `--trading-order-stream-warn-entries` / `--trading-order-stream-critical-entries` | 100000 / 500000 | 订单流长度告警/严重阈值 |
| `--trading-order-stream-warn-pending` / `--trading-order-stream-critical-pending` | 1000 / 10000 | 总 PENDING 告警/严重阈值 |
| `--trading-order-stream-warn-age-seconds` / `--trading-order-stream-critical-age-seconds` | 3600 / 21600 | 最老消息年龄告警/严重阈值（秒） |
| `--trading-order-stream-warn-memory-mb` / `--trading-order-stream-critical-memory-mb` | 256 / 1024 | 订单流内存水位告警/严重阈值（MB） |
| `--trading-order-stream-sample-interval` | 10 | 后台采样间隔（秒） |

边界：规则自带入场价/数量，引擎不维护真实持仓；券商回报、持仓对账、订单流消费组由交易网关负责（引擎不自动创建消费组/代替 ACK，只按现有消费组确认边界安全归档裁剪）。评估是单进程单线程，保证顺序但不做多核扩展。

### 接入一个新业务（不改核心）

1. 新建 `task_engine/business/<name>/`，实现 `Extension` 子类并导出 `EXPORT`。
2. 在 `register_cli` 注册业务参数，在 `register_routes` 注册业务路径，在 `start` 构建运行时并订阅/发布自己的事件主题。
3. 启动时加 `--extension task_engine.business.<name>`。
4. 业务测试放在 `tests/test_business_<name>.py`；架构守护测试会自动禁止核心出现该业务标识。

**测试与守护**：`test_events.py`（8）覆盖通用事件的重放/合并/Gap；`test_extensions.py`（3）覆盖扩展加载、路由与鉴权；`test_core_purity.py`（3）扫描 `core/` 与 `run.py`，禁止业务标识和反向依赖；`test_business_trading.py`（70）覆盖交易链路（含 intent_id 幂等、刹车复位、拒单不置 triggered、快照/乱序/脏价格/NaN/inf、基线重设的价位与时间双确认、换档可达性告警与 `/state` 导出、脏日志键回收与上限、时间戳归一且只在接纳后推进、observer 一致性、满队列停机、静默看门狗及其武装条件与 per-symbol 可见性、脏 tick 日志限流、CLI 接线、规则 rearm 与成功单重发、`parse_rule` 逐条边界）；`test_api_services.py`（3）固化 `POST /api/v1/services` 的状态码与错误字段；`test_worker_pool.py`（3）覆盖 Worker 子进程托管路径。当前全量基线以 `docs/README.md` 为准（2026-12-28 BATCH-37 实施后复验：真实 Redis 全量 **908 passed / 0 skipped**、**210 文件**格式通过、core/生产包 mypy **0 errors / 0 files**；新增 `test_environment_checks.py`/`test_storage_guard.py` 与 `test_process_service.py` 扩展共 44 例覆盖 POSIX/cwd/绝对路径启动接线、Redis 7.2/6.0 基线回退说明、NFS/CIFS/SMB 拒绝与危险开关、真实跨进程 SQLite 写者锁阻断/释放、异常窗口/总预算与真实崩溃循环停止不重启；BATCH-36 新增 `test_production_q_p2_01.py` 7 例（生产模板全 secret 引用/权限 0640·0600/双 token 灰度与旧失效/RBAC 多引用/演练脱敏）与 `test_process_leases.py` 9 例（同名进程租约同/跨进程互斥、释放重试、`daemon=False` 任务再派生子进程、多轮 start/stop 无僵尸/无子进程累积、halted/超时释放租约）；BATCH-37 新增 `tests/test_capacity_soak.py` 24 例（容量基线严格配置校验、JobQueue WAL/FULL 吞吐/恢复基准与阈值失败路径、soak 资源/延迟采样与 `full_4h_soak_executed` 边界、真实 Redis backlog 追峰与脱敏清理）、`tests/test_external_persistence.py`（外部任务 SQLite 持久化/重启恢复/补偿契约/代际 fencing/未 ACK 原 command_id 重投/ACK 持久化/StorageGuard）、`tests/test_job_retention.py`（终态按时间保留/归档/容量第二道防线/pending·running 保护/与审计·审批·运行历史策略双向解耦/容量评估/CLI 退出码）；另有 `test_deployment_rollout.py` 21 例覆盖 K8s 清单渲染/静态校验反例/镜像摘要固定/回滚超时与假 kubectl 成功-失败-超时-回滚失败路径/干跑证据边界，`test_release_supply_chain.py` 7 例覆盖依赖锁/SBOM/签名正反例/唯一 `artifact_id`/CI 静态断言/端到端发布链路，`test_http_peak_slo.py` 9 例 + drill 冒烟 1 例覆盖 HTTP 预算/慢连接/429/RBAC 审计链/峰值吞吐；以下历史数字为当时快照）。后续整改排期见 `docs/production-execution-plan-2026-12-27.md`（§3.0 标准化任务台账、§3.8 边界闭环/人工转交台账、§3.9 BATCH-33、§3.10/§4.6 BATCH-34、§4.7 下一步详细实施方案步骤、§4.8 BATCH-35 实施记录、§4.9 并行工作流、§4.10 BATCH-36 汇总记录、§4.11/§4.12 BATCH-37 并行工作流与汇总记录、§4.4 测试计划、§4.5 BATCH-33 `R-P1-01` 范围与验证节点）。

---

## 🧊 子进程隔离

把任务放到独立子进程执行，父引擎只做监督，任务崩溃不会带走引擎：

```bash
python run.py --isolation --watch-dir /data/tasks
```

| 方式 | 用法 |
|---|---|
| 全局隔离 | `--isolation`（所有任务走子进程） |
| 单任务隔离 | 任务类声明 `process_isolated = True` |
| API 指定 | `POST /api/v1/services` body 增加 `"isolation": true` |

行为：

- 子进程异常 / `os._exit` / 崩溃后按指数退避自动重启（默认最多 5 次）
- `pause / resume / stop` 通过 Pipe 下发；`stop` 超时后 SIGTERM → SIGKILL
- `snapshot` 增加 `mode=process`、`pid`、`restarts`、`last_error`、`started_at`
- 子进程每 5s 心跳；超时由父进程判定并重启

约束：

- 入口脚本必须有 `if __name__ == "__main__":` 保护（`spawn` 会重新导入主模块）
- 传给任务的 `kwargs` 必须可 pickle；子进程与父进程不共享内存状态
- 这是**故障隔离**，不是安全沙箱；不可信代码请使用容器/独立节点

---

## 🧵 Manager + Worker 进程（Phase 1/2）

默认仍是单进程多线程；加 `--worker-process` 后，Manager 只保留管理面，任务放进 Worker 子进程。Phase 2 支持按负载自动扩到 2 个 Worker：

```bash
python cli.py run --worker-process --http-port 8765 --api-port 8766 --daemon
```

```text
Manager（API / Health / 热发现 / 监督 / 扩缩器）
   ├── Worker-1（默认）
   └── Worker-2（CPU 持续超阈值时按需创建）
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--worker-max` | 4 | Worker 上限（不超过 CPU 核数） |
| `--worker-scale-up-cpu` | 75 | 扩容 CPU 阈值（%） |
| `--worker-scale-down-cpu` | 35 | 缩容 CPU 阈值（%） |
| `--worker-scale-up-windows` | 3 | 连续多少个采样窗口超阈值才扩容 |
| `--worker-scale-up-tasks` | 0 | 任务数达到该值且 CPU 超过缩容阈值时扩容；0=关闭 |
| `--worker-sample-interval` | 5 | 负载采样间隔（秒） |
| `--worker-scale-cooldown` | 60 | 两次扩缩之间的冷却（秒） |
| `--worker-scale-down-idle` | 600 | 低负载持续多久后缩容（秒） |

行为：

- Health / API / 热发现仍在 Manager，重任务不会拖慢管理面
- Worker 每 1s 心跳；崩溃后自动重启（最多 3 次，指数退避），任务随之恢复
- `pause / resume / stop / once`、动态注册、`POST /run` 都会转发给对应 Worker，CLI 用法不变
- 扩缩按「最近耗时 / 间隔」估算任务利用率，优先迁移最重的任务；迁移顺序是 `stop(source) → create(target)`，失败自动回滚
- 缩容先排空 Worker 再退出；迁移中的等待受任务 `stop_timeout` 约束
- 运行历史由 Worker 写入（环境变量继承），`--history-db` 照常生效
- `GET /api/v1/workers` 查看 Worker 数量、PID、CPU 与承载任务
- 日志中 Worker 行带 `[worker:<pid>]` 前缀

约束：

- 只做同机多进程，不做跨机分布式调度；跨机请用 `--coordination`
- 不能与 `--coordination`、`--isolation` 同时使用（会拒绝或忽略）
- Worker 内重建依赖（当前内置 `weather_api`）；自定义不可 pickle 依赖需在 `core/worker.py` 的 `_build_deps()` 注册
- 任务迁移依赖 `stop → start`，有状态任务请自行实现幂等/恢复；迁移期间该任务短暂停跑
- Manager 退出前会先停任务再关 Worker；`SIGKILL` Worker 可由监督线程拉起

---

## 💾 一次性任务持久队列（Phase 3）

`POST /api/v1/run` 不再只存在内存：默认写入 SQLite `task_io_logs/jobs.db`，Manager 崩溃重启后继续执行。

```bash
python cli.py run --job-db task_io_logs/jobs.db --job-max-attempts 3 --daemon
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--job-db` | `task_io_logs/jobs.db` | 队列路径；传 `off` 关闭（退回内存模式） |
| `--job-concurrency` | 8 | 同时执行的一次性任务数（I/O 型可继续调高） |
| `--job-lease` | 300 | 任务租约秒数；执行中会自动续租 |
| `--job-max-attempts` | 3 | 最大尝试次数，超过进入死信 |
| `--max-queue` | 100000 | 队列容量（pending + running）；超限入队抛 `QueueFull`，`POST /api/v1/run` 返回 429 |

接口：

```bash
# 入队，立即返回 task_id
curl -X POST http://127.0.0.1:8766/api/v1/run \
  -d '{"class":"task_engine.tasks.image_proc.ImageProcTask","kwargs":{"threshold":128}}'

curl http://127.0.0.1:8766/api/v1/run/<task_id>   # pending / in_progress / done / error
curl http://127.0.0.1:8766/api/v1/jobs?limit=20   # 最近任务（含死信）
```

> `{"service": "..."}` 表示执行已注册实例，不接受 `kwargs`（传了会返回 400）；需要覆盖参数请用 `class` 路径。参数契约校验失败同样直接返回 400，不会入队。

> 背压：`max_queue` 是显式拒绝而不是无限堆积——容量检查按 1s 节流（最多超发 1s 的量），超限抛 `QueueFull`，HTTP 侧是 429 而不是 503（503 只表示队列本身不可用）。

进程内脚本直接入队可以用 `submit()`，不必手写类路径字符串：

```python
from task_engine.core.job_queue import JobQueueStore
from task_engine.tasks.hello_world import HelloWorldTask

q = JobQueueStore("task_io_logs/jobs.db")
q.submit(HelloWorldTask, say_hello="yo", label="hello")  # 落盘仍是 module.qualname
```

`submit()` 只接受可导入的 `ThreadService` 子类：函数内定义的类（`<locals>`）与普通函数会在入队前被拒绝，避免入队成功、Worker 执行时才报 ImportError。落盘格式与 `enqueue(class_path=...)` 完全一致，不改变跨进程重建与 at-least-once 语义。

### 任务排队、优先级与死信恢复

这里的“单任务为主”指的是**不提供 DAG / 任务链 / 上下游依赖编排**；队列、优先级、重试和死信恢复是具备的。

任务等级固定为四个，重要程度递增：

| level | 内部 priority | 用途 |
|---|---:|---|
| `low` | 10 | 可延迟的后台任务 |
| `normal` | 0 | 默认等级 |
| `high` | 20 | 重要任务 |
| `emg` | 30 | 紧急任务，下一执行槽优先 |

- 入队使用 `level`；相同等级按入队时间 FIFO
- **队列按等级顺序排序，再按 priority 排序**；因此即使 `low=10 > normal=0`，`normal` 仍优先于 `low`
- `priority` 仍保留，用于同等级内的自定义排序；`level` 与 `priority` 同时出现会返回 400
- 待执行任务可通过 API 调整等级，实现“插队”
- 失败任务超过 `--job-max-attempts` 后进入死信；可按状态筛选并手动重新入队

```bash
# 紧急任务入队
curl -X POST http://127.0.0.1:8766/api/v1/run \
  -d '{"class":"task_engine.tasks.image_proc.ImageProcTask","level":"emg","kwargs":{"threshold":128}}'

# 查看死信
curl 'http://127.0.0.1:8766/api/v1/jobs?status=dead&limit=20'

# 调整待执行任务等级（运行中/终态返回 409）
curl -X POST http://127.0.0.1:8766/api/v1/jobs/<task_id>/priority \
  -d '{"level":"high"}'

# 死信重新入队（重置 attempts，保留 max_attempts）
curl -X POST http://127.0.0.1:8766/api/v1/jobs/<task_id>/retry -d '{}'
```

`GET /api/v1/run/{task_id}` 和 `GET /api/v1/jobs` 会返回 `level` 与内部 `priority`。死信任务的错误类型会保留在 `error.type`，完整异常只写服务端日志；`GET /api/v1/jobs?status=dead` 可用于告警或人工恢复。

**终态清理与租约回收（2026-12-23 复审修复）**

- 终态任务保留最近 2000 条，但清理是**摊销**的：每 64 次入队才检查一次，用 `(status, finished_at)` 覆盖索引数出溢出量，再按索引序只删溢出那几行。旧实现每次 `enqueue()` 都在写事务里做「全终态排序 + `NOT IN` 反连接」，终态表写满 2000 行后单次入队多付约 8.5 ms（实测入队 1992 → 114 tasks/s）；修复后在同样「2000 条终态 + 2000 条 pending」的表上实测 **2911 tasks/s**。
- 无在跑任务时，租约回收（`recover_expired`）按 `lease_seconds/3` 节流，不再每次唤醒都起 `BEGIN IMMEDIATE` 写事务去和入队抢 SQLite 单写锁。
- 启动时是否强制回收全库 `running` 由 `recover_on_start` 控制：单 Manager 默认 `True`（回收上次遗留）；**协调模式（`store` 非空）自动传 `False`**，避免第二个实例起来就把别的 Manager 正在跑的任务全部回收重跑。

### 异步 I/O 任务

`ThreadService.run_once` 可以直接写成 `async def`：

```python
import asyncio
from task_engine import ThreadService


class AsyncFetchTask(ThreadService):
    name = "async_fetch"
    remote_invocable = True
    interval_seconds = 3600

    async def run_once(self):
        await asyncio.sleep(0.2)      # 或 await 异步 HTTP / DB 客户端
        return {"ok": True}
```

引擎通过 `execute_once()` 在任务线程内用独立事件循环执行协程；并发度仍由 `--job-concurrency` 控制。例如 8 个异步 I/O 任务可以并发等待，不需要把整个引擎改成 asyncio。

仓库内置示例见 `tasks/async_io.py`：并发请求本机 `/health`，返回 `requests/ok/failed/elapsed_ms`；可用 `url`、`requests`、`concurrency`、`timeout` 参数调整。

注意：

- 不要复用创建在其他事件循环里的客户端；在 `run_once` 内创建，或使用线程/循环安全的连接池
- 这是“线程 + 每任务独立事件循环”，不是单一共享事件循环；数千级 async 并发仍应选 ARQ / Taskiq
- 纯 CPU 的 async 函数不会因为 `async` 获得并行；CPU 任务仍应使用 `--worker-process` 或 `--isolation`

语义与恢复：

- **at-least-once**：崩溃恢复可能重复执行，业务侧需幂等
- 租约过期自动回队；`lease_token` 栅栏保证旧执行者不能覆盖新结果
- 失败按 5s、10s… 指数退避重试；超过 `--job-max-attempts` 标记 `dead`
- Manager 启动时回收上次遗留的 `running` 任务；Worker 崩溃时 RPC 失败会触发重试
- 协调模式（`--coordination`）下禁用本地队列，避免多实例重复消费

---

## 🏭 长期稳定运行（单机生产部署）

单机长期运行推荐用 systemd 托管**前台进程**，不要依赖 `--daemon` 作为守护器。示例见 [scripts/deploy/task-engine.service.example](scripts/deploy/task-engine.service.example)。

```bash
# 如运行用户不存在（示例用户名 taskengine）
sudo useradd --system --home /var/lib/task-engine --shell /usr/sbin/nologin taskengine
sudo cp scripts/deploy/task-engine.service.example /etc/systemd/system/task-engine.service
# 按实际用户、路径修改 User/Group/ExecStart 后：
sudo systemctl daemon-reload
sudo systemctl enable --now task-engine
```

关键点：

- `Restart=always`：主进程异常退出后自动拉起
- `Type=notify` + `WatchdogSec=60`：服务起来后才算启动成功；进程卡死（不退出）时停止喂狗，由 systemd 重启——崩溃与挂死两种故障都覆盖
- `/etc/task-engine/env` 可选，用来放 `TASK_ENGINE_CONFIG_DIR` 等环境变量，避免 token 进命令行
- `StateDirectory` / `LogsDirectory`：SQLite 和日志放在持久目录
- `/ready` 覆盖进程、所有服务、NNG、Redis；监控系统发现非 200 应告警
- Worker 连续崩溃 3 次会放弃，此时进程仍在但 `/ready` 为 false，需要外部告警介入
- 进程隔离服务（`isolation=true`）连续崩溃达到 `max_restarts`（默认 5，指数退避约 1 分钟耗尽）后**停止自愈**并保持 `alive=false`：`/ready` 转 0、`TaskServiceDead` 告警触发，处理方式是 `POST /api/v1/services/<name>/restart` 或先排查崩溃原因
- 多实例（`--coordination`）代码路径只在单机验证过，**未做生产多机验证**；跨机部署前请自行完成一轮验证
- 单机不需要 `--coordination`；不要用 `--job-db off`，否则失去崩溃恢复

### 监控与告警

抓取与规则模板都在 [`scripts/deploy/`](scripts/deploy/)：

| 文件 | 用途 |
|---|---|
| `prometheus.yml.example` | 15s 抓取 `127.0.0.1:8765/metrics`（非回环时配 Bearer token） |
| `alerts.yml.example` | 12 条规则：引擎不可达 / 未就绪 / 服务线程死亡 / 队列积压 / 死信增长 / 外部任务失联 / Worker 反复重启 / 订单流不可用 / 订单流 critical / 订单流 warning / 控制面过载拒绝 / 认证限速 |

`/metrics` 里 `task_ready` 与 `/ready` 是同一判据，所以"进程在但自检不过"可以直接告警，不必再挂 blackbox exporter。

### 版本与依赖

- `/status` 与 `/api/v1/panel/state` 的 `engine.version` / `engine.commit` 来自 `__version__` + `git describe --dirty`；线上排障先看这两项
- 内核零第三方依赖；`pynng` / `redis` 按需安装，版本区间见 [`requirements-optional.txt`](requirements-optional.txt)，生产镜像请按它 `pip freeze` 冻结

### 日志

| 参数 | 默认 | 说明 |
|---|---|---|
| `--log-file` | daemon 下 `task_io_logs/task_engine_<port>.log` | 日志路径；前台传入时同时保留控制台输出 |
| `--log-max-bytes` | 10 MB | 单文件大小上限；0 表示不轮转 |
| `--log-backups` | 5 | 轮转保留份数 |

systemd 场景也可以不传 `--log-file`，由 `StandardOutput=journal` 统一交给 journald。

### SQLite 维护

引擎已经自动裁剪历史（每服务 500 条）和终态任务（2000 条）。终态裁剪是摊销执行的（每 64 次入队一次，按 `(status, finished_at)` 索引只删溢出量），因此稳态入队不会被清理拖慢。建议每天低峰期做一次 checkpoint + 一致性备份：

```bash
python scripts/db_maintenance.py \
  --job-db task_io_logs/jobs.db \
  --history-db task_io_logs/run_history.db \
  --backup-dir /var/backups/task_engine --keep 7
```

cron 示例：

```cron
0 4 * * * cd /opt/plugins/task_engine && /opt/plugins/env/bin/python scripts/db_maintenance.py --backup-dir /var/backups/task_engine --keep 7 >> /var/log/task-engine/maintenance.log 2>&1
```

脚本使用 SQLite backup API，可在引擎运行时执行；`--checkpoint-mode PASSIVE` 避免阻塞正常写入。

### 推荐启动参数

```bash
python run.py --http-port 8765 --api-port 8766 \
  --job-db /var/lib/task-engine/jobs.db \
  --history-db /var/lib/task-engine/run_history.db \
  --log-file /var/log/task-engine/engine.log \
  --worker-process --worker-max 4
```

- **生产环境默认加 `--no-hot-registry`**：热注册是唯一一个"引擎运行中行为会被文件系统事件改变"的通道——任务文件被修改/新增会在运行中加载或卸载服务。生产环境任务文件应当只随发布变更，因此默认关闭；只有确实需要热插拔的开发/调试场景才保留默认开启
- 纯 I/O、轻量周期任务：可以去掉 `--worker-process`
- 图像处理/CPU 重任务：保留 Worker 池，或改用 `--isolation`
- 一次性任务默认 `at-least-once`，业务侧需保证幂等

---

## 🌐 多实例部署（多实例协调，已落地）

完整设计见 📄 [docs/multi-instance-coordination.html](docs/multi-instance-coordination.html)。
控制面写 Redis `desired` 状态，Leader 负责分配与滚动，实例 Agent 幂等收敛；任务统一由 `ProcessService` 隔离运行。执行语义为 **at-least-once**，业务侧需保证幂等。

> 协调模式需要额外安装 Redis 客户端：`pip install redis`。引擎核心（单机模式）仍然零外部依赖。

### 启动

```bash
# 节点 A（多节点同命令；instance-id 默认 hostname-pid，建议显式固定）
python run.py --coordination --redis-url redis://127.0.0.1:6379/0 \
    --instance-id node-a --zone az1 --capacity 16 \
    --http-port 8765 --api-port 8771

# 节点 B（同机验证时错开健康与 API 端口）
python run.py --coordination --redis-url redis://127.0.0.1:6379/0 \
    --instance-id node-b --zone az1 --capacity 16 \
    --http-port 8766 --api-port 8772
```

创建 2 个副本并观察收敛（本机空 token 示例；非回环部署必须配置 `--auth-token`）：

```bash
curl -X POST localhost:8771/api/v1/services \
    -H 'Content-Type: application/json' \
    -d '{"name":"counter","class":"task_engine.tasks.counter_task.CounterTask","replicas":2}'

# 202 表示 desired 已接受；ready_count >= replicas 且 converged=true 才表示完成
curl localhost:8772/api/v1/services/counter
```

### 开关

| 开关 | 说明 |
|---|---|
| `--coordination` | 启用多实例协调；不再本地预启动发现的任务，一切由 `desired` 驱动 |
| `--redis-url` | Redis 地址：状态、锁、事件总线；缺省为 memory，仅支持单进程，真正多实例必须显式传入 |
| `--instance-id` | 实例唯一标识（默认 `hostname-pid`）；故障恢复后保持不变可快速认领 |
| `--zone` | 可用区元数据标签；当前不参与 Leader 分配打分 |
| `--capacity` | 本实例可承载任务上限（默认 10） |
| `--key-prefix` | Redis key 前缀（默认 `te`），多套环境隔离 |

> 协调模式下 `--only / --isolation / --auto-start-new` 不再生效（告警后忽略）。

### 行为

- **Leader 选举**：所有节点竞争 Redis 租约（`SET NX PX` + 周期续租），同一时刻唯一 Leader；非 Leader 仅作为 Agent 收敛分配给自己的任务。
- **分配收敛**：Leader 把每个任务的 `replicas` 补齐到活跃实例，按最少负载 + 容量上限平衡；心跳过期（默认 15s）的实例被回收，其任务在存活节点重新拉起（**故障接管**）。
- **滚动升级**：改 `version` 触发，默认 `maxSurge=1`——新版本先 ready 再停旧版本，单任务零停机；跨节点滚动由 Leader 编排。
- **脑裂防护**：每实例每任务持有槽位锁（`te:lock:{task}:{instance}`，默认 8s）并周期续租，续租失败立即停本地任务；写入带 fencing token（`INCR te:fencing:{task}` 单调递增）。
- **事件总线**：desired / assignment 变更经 Redis Pub/Sub（`te:events`）扇出，Agent 即时收敛；轮询兜底，事件本身 best-effort。
- **优雅停机**：先停 Leader → 再停 Agent → 其余服务；Agent 停机前上报 `ABSENT`，Leader 随后把任务重新分配出去。

### API 变化（协调模式）

| 端点 | 行为 |
|---|---|
| `POST /api/v1/services` | CAS 写 `desired`（带 generation）→ 202；版本冲突 → 409 并返回当前记录 |
| `DELETE /api/v1/services/{name}` | CAS 置 `status=stopped` → 全集群停止（支持 `?generation=N`） |
| `GET /api/v1/services[/{name}]` | 聚合 `desired / assignment / observed / local / ready_count / converged` |
| `POST .../pause \| resume` | 仅作用于本地 Agent（本实例） |
| `POST .../terminate` | 置全局 `stopped` |

### 验证

- 单元测试 `task_engine/tests/test_coordination.py`（26 项，memory + 真实 Redis 双后端）：`make test`
- 双实例 E2E（真实 Redis + 真实子进程）：选举唯一 Leader → 收敛 → 跨节点共享视图 → **SIGKILL 故障接管** → 滚动升级 → 优雅停机，全部通过。
- **45 分钟 staging 浸泡（2026-12-14，实测 PASS）**：2 节点 / 6 任务 / 8 副本，依次注入滚动升级、非 Leader SIGKILL、Leader SIGKILL、扩缩容、优雅重启（SIGTERM）：
  - 硬故障 0：无脑裂、无超发持续 >30s、无长期无主；软告警 0；任务进程异常重启 0
  - Leader 切换 2 次（崩溃、优雅停机各一次），接管在 16s 内完成，失联实例的任务由存活节点接管
  - 最终全绿收敛；节点内存峰值 1.35x 基线且无增长趋势；退出码 0/0，遗留子进程 0，全部节点日志 0 ERROR / 0 Traceback
  - 唯一观测滞后样本 1 个（硬杀后 observed 停留在 TTL 窗口内），属预期语义，不影响收敛判定
  - 报告路径变更说明：soak 报告原文（md）已归档，最新可查看 [docs/specs/smoke-test-report/smoke-test-report.html](docs/specs/smoke-test-report/smoke-test-report.html) 冒烟测试 HTML 报告
- 待验证：`stock_services/runner_new.py` 尚未接入 `--coordination` 开关，需在其上复跑一遍上述场景。

---

## 📊 测试与性能基线（2026-12-20）

环境：Linux，32 vCPU / 31 GB，Python 3.10.12，回环网络，文件缓存已预热。数值是单机参考基线，不是 SLA。

### 功能验证

| 检查项 | 结果 |
|---|---|
| 服务发现 | 11 个任务全部发现并 alive |
| `/health` `/ready` `/metrics` | 正常 |
| 参数契约 | 越界与未知参数均返回 400；`service` + `kwargs` 明确拒绝，需覆盖参数请走 `class` |
| 动态注册 / 删除 | 201 / 200，`threshold=120` 生效 |
| 暂停 / 恢复 | 暂停 2.2s 内 runs 增量为 0 |
| 单次执行 | 通过 `class` 路径执行 image_proc，threshold=69，连通域 3 个 |
| watch 目录启动 | `--watch-dir` + `--auto-start-new` 启动即拉起外部任务 |
| 持久队列 | 15 次顺序 + 30 个并发全部 `done` |
| 自动重试 | 首次执行失败、第二次成功，attempts=2，约 5s 后重试 |
| 重试 / 死信 | 执行期异常（输入文件不存在）→ `error`、`dead`，错误类型保留、完整异常写日志 |
| 租约栅栏 | 过期旧 token 无法改写新 owner 领取的任务 |
| 租约续租 | 1s 任务 / 0.9s 租约仅续租 3 次，不再每 0.5s 写库 |
| 日志轮转 | 512B 上限测试生成 `engine.log`、`.1`、`.2` |
| SQLite 维护 | checkpoint + 一致性备份成功，`busy=false` |
| 运行历史 | 写入正常，统计可查 |
| Worker 模式 | 1→2 扩容、2→1 缩容、崩溃自动恢复 |
| 子进程隔离 | counter 在独立子进程运行，runs 正常增长 |
| Manager 崩溃恢复 | 任务 `in_progress` → 杀掉 Manager → 重启后 `done`，attempts=2 |
| 两实例协调 | 期望状态收敛，任务只分配到 verify-a，`converged=true` |
| 回退模式 | `--job-db off` 恢复内存任务语义 |

### 性能数据

| 指标 | 结果 | 条件 |
|---|---|---|
| 启动到健康（单进程） | 0.07s | daemon，11 个任务，缓存预热 |
| 启动到健康（Worker） | 0.40s | Manager + Worker 子进程 |
| `/health` 延迟 | p50 0.86ms / p95 1.41ms | 100 次串行 |
| `/api/v1/services` 延迟 | p50 1.89ms / p95 3.60ms | 100 次串行 |
| 持久任务顺序延迟 | p50 27.1ms / p95 36.0ms | image_proc，15 次 |
| 持久任务并发吞吐 | 30 个 image_proc 预热后 0.24–0.45s，约 67–126 jobs/s | 执行并发 8；短任务测量抖动较大 |
| I/O 型并发吞吐 | 4.9 / 18.6 / 37.1 / 54.1 jobs/s | sleep 0.2s，并发 1 / 4 / 8 / 16 |
| CPU 型线程并发 | 约 10.6–24.7 jobs/s，远低于 I/O 线性扩展 | 纯 Python CPU 任务，受 GIL 限制，方差较大 |
| Worker 模式任务延迟 | p50 13.6ms / p95 15.8ms | 10 次 |
| 自动扩容 | 1.63s | 阈值 30%、2 个窗口、采样 1s |
| 自动缩容 | 5.39s | 空闲 5s |
| Worker 崩溃恢复 | 2.09s，4/4 服务存活 | SIGKILL Worker |
| Manager 崩溃恢复 | 4.31s | 任务本身耗时 4s |
| Manager 内存 | 33 MB | 11 个任务 |
| Worker 模式 Manager 内存 | 23 MB | 4 个任务 + 1 个 Worker |

数据库：运行历史保留每服务最近 500 条；持久队列保留最近 2000 条终态任务。本次基线中历史库约 5.8 MB，任务库约 16 KB。

### 复现

```bash
# 单进程基线
python run.py --http-port 9775 --api-port 9776 --daemon \
  --history-db /tmp/h.db --job-db /tmp/j.db --job-concurrency 8

# Worker / 自动扩缩（测试用激进阈值）
python run.py --http-port 9875 --api-port 9876 --worker-process --daemon \
  --worker-scale-up-cpu 30 --worker-scale-up-windows 2 \
  --worker-sample-interval 1 --worker-scale-down-idle 5

# 两实例协调（需要可用的 Redis）
pip install redis
python run.py --coordination --redis-url redis://127.0.0.1:6379/0 \
  --instance-id node-a --http-port 10075 --api-port 10076
```

说明：

- 50 个并发提交会触发 429（pending 上限约 32，实测 33 个被接受）
- weather 任务有 30% 概率模拟超时；network 任务依赖外网，失败属预期
- 已执行 pytest：`test_pytest_core.py` 23 passed；`test_coordination.py` 19 passed / 7 skipped；`test_task_manager.py` 9 组通过；`test_consumers_and_tasks.py` 33/33
- 协调模式的 Redis 用例依赖可用的 Redis 服务，未配置时自动 skip
- 数字受机器负载与文件缓存影响，建议在目标环境复测后再做容量规划

## 📊 全量测试与性能基线（2026-12-21）

> 上一节（2026-12-20）是**场景化端到端**口径；本节是**全量 pytest + 真实进程冒烟 + 单进程微基准**，可用一条命令复现。
> 两者环境相同、测量对象不同，数字不要混用。

**环境**：Intel i9-14900HX（32 逻辑核）/ 31 GB / Linux / Python 3.10.12 / SQLite 3.37.2；单进程、回环网络、文件缓存预热。
性能取 **3 个独立进程运行的中位数**；每次运行重新建库、建总线，不是 SLA。

### 1) 功能完整性：174 个用例

| 套件 | 用例 | 覆盖范围 |
|---|---:|---|
| `test_cli.py` | 44 | CLI 参数/路由、EngineClient 双端点归一化（API list ↔ Health dict）、真实 HealthServer 回退、start/pause/resume/once/stop |
| `test_pytest_core.py` | 24 | ThreadService 生命周期与退避、自动发现/反射注入、HealthServer（`/health` `/status` `/ready` `/metrics`）、APIServer、transport |
| `test_coordination.py` | 26 | DesiredState CAS、租约/槽位锁、Agent 收敛、Leader 选举/故障接管/滚动升级（19 内存 + 7 真实 Redis） |
| `test_business_trading.py` | 12 | 规则校验、纯函数触发（止损/止盈/移动止损）、状态落盘、dry-run、REST CRUD、tick/order SSE |
| `test_task_manager.py` | 9 | 一次性任务 6 状态机、非法迁移、清理、指标 |
| `test_events.py` | 8 | 事件重放、合并（conflate）、Gap、订阅上限、主题隔离 |
| `test_consumers_and_tasks.py` | 8 | NNG/Redis 消费端、FileIO/LongRunning/Image/Network/Weather/Timed（mock socket/redis/subprocess） |
| `test_core_purity.py` | 3 | 架构守护：core 零业务标识、依赖方向 |
| `test_extensions.py` | 3 | Extension 路由/CLI/鉴权/生命周期 |
| `test_audit_gate.py` | 37 | SLO 门禁自测：分位数/统计、slo.json 校验、阈值与抖动判定、基线回填、采样异常收集、私有 API 契约、`--from` 端到端（不跑压测） |

| 运行方式 | 结果 |
|---|---|
| 默认（先停掉常驻引擎；Redis 测试 URL 不带密码） | **167 passed, 7 skipped**（0 失败，23.9s） |
| 本机 8765/8766 有常驻引擎时 | 164 passed, 7 skipped, **3 failed**（`test_cli.py` 连到真实引擎，属环境干扰） |
| 提供 `TASK_ENGINE_TEST_REDIS_URL` 后 | **174 passed**（干净环境） |

```bash
cd task_engine
python3 -m pytest tests -q

# Redis 需要密码时（默认库是 db2，用例结束自动清理；密码不要写进仓库）
TASK_ENGINE_TEST_REDIS_URL='redis://:<password>@localhost:6379/2' \
  python3 -m pytest tests -q
```

结论：**干净环境 0 失败**。7 个 skip 只是 Redis 连接串缺认证，不是功能缺陷；补上认证后 174/174 全绿。
若本机 8765/8766 已跑着真实引擎，`test_cli.py` 的 3 个用例会连到该引擎而失败——先 `python3 cli.py stop` 再跑即可。

### 2) 端到端冒烟：真实 `run.py` 进程 12/12

启动真实引擎（18765 健康 / 18766 API，持久队列落到临时库），逐项打真实端点：

| 检查 | 结果 |
|---|---|
| `/health` `/ready` `/metrics` `/status` | 200，`status=ok` |
| `/api/v1/services` | 200，11 个服务 |
| `/api/v1/task-types` | 200，11 个可提交类 |
| `POST /api/v1/run` → `GET /run/{id}` | `pending → done`，结果 `{msg, count, at}` |
| `/api/v1/jobs` | 同一 task 落库且终态 `done`（持久队列生效） |
| `pause` / `resume` | 200 / 200 |
| 动态 `POST` / `DELETE /api/v1/services` | 201 / 200 |
| `cli.py list`（连真实端口） | 返回码 0，表格含 `hello_world` |
| 冒烟结束再查 `/health` | 仍为 200（无崩溃/泄漏迹象） |

```bash
cd task_engine
python3 run.py --http-port 18765 --api-port 18766 \
  --no-hot-registry --job-db /tmp/e2e_jobs.db
```

### 3) 单进程性能基线（3 次中位数）

| 路径 | 吞吐（中位数） | p50 | p95 | 条件 |
|---|---:|---:|---:|---|
| EventBus publish | **144,300 events/s** | 3.60 ms | 6.42 ms | 1 个订阅者；延迟=发布→poll 收到 |
| EventBus consume | 143,426 events/s | — | — | 与上同一轮，50,000 事件 |
| JobQueue `enqueue` | **3,977 jobs/s** | 0.174 ms | 0.300 ms | SQLite WAL，单进程串行 |
| JobQueue `enqueue`（稳态：2000 终态 + 2000 pending） | **2,911 jobs/s** | — | — | 2026-12-23 复审后实测；修复前同场景 114 jobs/s |
| JobQueue `claim` | **1,504 jobs/s** | 0.436 ms | 0.655 ms | `BEGIN IMMEDIATE` + 租约 token |
| JobQueue `succeed` | 1,504 jobs/s | 0.142 ms | 0.227 ms | 与 claim 串行配对 |
| JobQueue claim+succeed | **1,504 jobs/s** | — | — | 3,000 个任务排空，0 残留 |
| `ThreadService.execute_once` | **418,335 次/s** | 2.3 µs | 2.4 µs | 空任务，无线程调度参与 |
| `ThreadService.snapshot` | 1,405,541 次/s | 0.6 µs | 0.7 µs | 含 `deepcopy(last_result)` |
| `trading.evaluate`（纯函数） | **1,759,547 次/s** | 0.5 µs | 0.5 µs | 多条件分支，无 I/O |
| `TradingRuntime.on_tick` | **515,837 ticks/s** | 1.8 µs | 2.0 µs | 100 条规则、命中 1 条/ tick |
| API `POST /api/v1/run` 提交 | — | **1.34 ms** | 2.39 ms | 100 次串行，回环 HTTP |
| API 一次性任务端到端 | — | **2.48 ms** | 4.38 ms | 提交→轮询到 `done`，100/100 |
| API 并发端到端（8 客户端） | **308 runs/s** | — | 16.03 ms | 400 个任务，0 错误；p99 17.65 ms |
| `GET /health`（8 客户端） | **905 QPS** | 4.83 ms | 6.48 ms | stdlib `ThreadingHTTPServer`，2,000 次 |
| 进程 RSS（API+Health+100 规则） | 47.6 MB | — | — | 基准进程含服务端，非纯 Manager |

### 怎么读这些数字

- **纯计算路径很快**：`evaluate` 0.5 µs、`on_tick` 1.8 µs（微基准均值/p50），单核可支撑数十万 tick/s；瓶颈不在判定逻辑。**别把均值当承诺**：同一指标的 p99 见 `slo.json` 的 `low.on_tick_100rule.p99_ms`（22.5 µs），按 p99 口径单核约 4.4 万 tick/s，容量规划请用 p99 而不是 p50。
- **SQLite 单写者决定队列上限**：约 4k 入队/s、1.5k 领取/s。这是“落盘 + 租约栅栏”的代价；超过 5k/s 应分库、批量提交或换 broker。
- **EventBus 的 p50 3.6 ms 不是 publish 成本**：144k/s 吞吐说明单次约 7 µs；3.6 ms 主要是订阅线程被唤醒的调度延迟。追求低延迟时应在同线程直接分发，而不是跨线程 poll。
- **HTTP 是 stdlib 服务**：`/health` 约 905 QPS、一次性任务约 308 runs/s（8 并发）。需要更高入口吞吐时，用 Worker 池/多实例，或在前端加生产级 WSGI/ASGI 网关。
- **GIL 仍在**：CPU 密集任务不会因线程池线性扩展；这类任务用 `ProcessService` / `--worker-process` 隔离，或交给外部进程池。
- **CLI 冷启动约 3 s（已知特性）**：`python cli.py ...` 会全量导入引擎模块（约 750 个模块加载），单次调用 2.8–3.2 s。运维一天调几十次会有感知；常驻引擎本身不受影响。若确实需要更快，可改为按命令懒加载，但这会削弱"导入即自检"的启动期校验，暂不做。

### 复现

```bash
cd task_engine

# 全量功能（若系统 python3 未装 pytest，换成项目 venv 的解释器）
python3 -m pytest tests -q
python3 tests/bench_task_engine.py /tmp/bench.json   # 明细 JSON（env/jobs/http/trading）
make bench                                           # 同上，输出固定到 /tmp/task_engine_bench.json
```

基准脚本只依赖标准库 + 本仓库（`tests/bench_task_engine.py`），不访问外网、不写业务库；每次运行使用临时目录建 SQLite。

### 本轮结论与边界

- 功能：干净环境 167 passed / 7 skipped（补齐 Redis 后 174/174）；本机 8765/8766 常驻引擎会额外造成 3 例 `test_cli.py` 失败。**生产代码零改动**；仅把 Redis 测试 URL 改为支持 `TASK_ENGINE_TEST_REDIS_URL` 覆盖（此前需密码的环境只能 skip）。
- 未覆盖：真实 NNG 跨主机链路、真实券商下单通道（交易仅 dry-run）、45 分钟浸泡未在本轮重跑、Windows 未验证。
- 静态检查（辅助，不阻塞）：`ruff 0.17.8` 对 `core/` + `business/` 报 145 项既有风格/现代化问题（`BLE001` 54、`UP045` 14、`S110` 14、`RUF100` 11 等，60 项可自动修复）。本轮未做批量重构，避免与功能验证混在一起。
- 硬超时：常驻线程任务没有“到点强杀”语义（协作式停止）；需要强隔离/可杀的任务请用 `ProcessService`。

---

## 🚦 低延迟 SLO 与审计门禁（2026-12-21，P0 基线）

> 本节的数字来自 2026-12-21 的审计实测（`audit_20261221/`），只用于**防回归**，不是优化目标。
> 优化目标（例如 5000 规则 on_tick ≤ 200µs）属于审计报告 Phase 1+，不要拿本节阈值当验收目标。

### 目录与命令

```
task_engine/tests/audit/
├── slo.json              ← 阈值基线（baseline 实测值 / threshold 容差上限）
├── run_gate.py           ← 编排测量 → 对比 → 打印对比表 → 退出码
├── common.py             ← 分位数 / 统计 / HTTP 轮询（纯标准库）
├── trading_helpers.py    ← 交易运行时与规则构造（唯一依赖业务层的模块）
├── bench_tasks.py        ← 供 APIServer 反射加载的审计任务类
├── bench_low_latency.py  ← tick → 决策 → 订单 → SSE / 突发 / 干扰 / 解码
├── bench_normal.py       ← 持久队列端到端 / 并发 / 饱和 / /health
├── bench_boundaries.py   ← 交易模块 8 个边界行为记录
└── bench_redis.py        ← 真实 Redis 链路（需 AUDIT_REDIS_URL，默认跳过）
```

| 命令 | 档位 | 行为 | 耗时 |
|---|---|---|---|
| `make audit-gate` | quick | **report-only**，产出对比表；指标失败不阻塞，基础设施错误退出 2 | ~40s |
| `make audit-gate-full` | full | report-only，对比表写入 `/tmp/task_engine_audit_gate.json` | ~90s |
| `make audit-gate-strict` | full ×3 | `--strict --strict-jitter --with-redis --forbid-skip --repeat 3`：关键阈值、真实 Redis、SKIP 或抖动失败均退出非零 | ~5min |
| `make quality-gate` | 全量 | Ruff lint + Ruff format + core 类型门禁 + 生产包 0 类型门禁（`type_gate.py --production`）+ audit mypy + 全量 pytest；金融/核心测试 SKIP 即失败 | ~2min |
| `make gate` | 全量 + full ×3 | 与 CI 唯一 required 状态一致：`quality-gate` 后接 `audit-gate-strict` | 依环境 |
| `python3 tests/audit/run_gate.py --from DIR` | — | 复用既有测量 JSON，只跑对比逻辑（秒级） | <1s |
| `python3 tests/audit/run_gate.py --write-baseline GATE_JSON` | — | 用既有门禁产物回填 `baseline`（`threshold` 不动） | <1s |
| `AUDIT_REDIS_URL=... python3 tests/audit/run_gate.py --with-redis` | full | 附带真实 Redis Pub/Sub 与 XADD 测量 | +15s |
| `make type-gate` | core + 生产包 | core 门禁（[`scripts/type_baseline.json`](scripts/type_baseline.json) 为 `{}`）与生产包 `type_gate.py --production`（排除 tests/scaffold/templates，无 baseline），**任何错误均退出 1**；当前两者均为 0 errors | ~6s |
| `python3 scripts/freeze_artifact.py` | 发布冻结 | 仅在干净提交上生成配置/源码/依赖清单哈希与确定性 `artifact_digest`（不落盘敏感值）；`--verify <清单>` 校验当前检出与配置；脏工作树拒绝 | <2s |

`quality-gate` 必须设置 `TASK_ENGINE_TEST_REDIS_URL`；`audit-gate-strict` 还必须设置 `AUDIT_REDIS_URL`。缺少真实 Redis 或出现金融 SKIP 均不能用退出码 0 冒充验证完成。

单独的 `run_gate.py` 性能门禁不需要 pytest、不连业务库；除 `bench_redis.py` 外也不连 Redis（`redis_url` 指向 `127.0.0.1:1`，只构造不连接）。`quality_gate.py` 则必须运行 pytest 和真实 Redis，两者不要混用口径。

### 阈值口径

`threshold` 锚定 2026-12-21 审计值 × 1.5~2 容差，**不随重测漂移**；`baseline` 是按当前脚本/样本量实测的中位数（`baseline_protocol` / `baseline_env` 记录口径与环境）。亚微秒指标用绝对下限（`evaluate` 1.5µs）防止噪声误报。

| 指标 | 基线 | 阈值 | 判定 |
|---|---:|---:|---|
| `evaluate` 纯函数 p99 | 0.2 µs | **1.5 µs** | max |
| `on_tick` 1 规则 p99 | 1.2 µs | **6 µs** | max |
| `on_tick` 100 规则 p99 | 22.5 µs | **80 µs** | max |
| `on_tick` 1000 规则 p99 | 291 µs | **1.0 ms** | max |
| `add_rule`（fsync + 持锁）p95 | 9.37 ms | **20 ms** | max |
| 写盘期间 tick 最大停顿 | 9.37 ms | **20 ms** | max |
| 单笔决策→订单 p99 | 1.21 ms | **2 ms** | max |
| 1000/s 限速 10 笔突发 p99 | 12.67 ms | **30 ms** | max |
| 1000/s 限速 50 笔突发 p99 | 56.81 ms | **120 ms** | max（仅 full） |
| 执行器空发布吞吐 | 46,949/s | **≥15,000/s** | min |
| 执行器发布 1ms 时 p99 | 343.06 ms | **800 ms** | max |
| publish→SSE 客户端 p99 | 0.94 ms | **3 ms** | max |
| 行情解码 | 1.95 µs/tick | **8 µs/tick** | max |
| 1kHz 行情间隔抖动 p99 | 1.30 ms | **4 ms** | max（环境敏感） |
| 持久队列 e2e p95 | 6.75 ms | **30 ms** | max |
| 内存路径 e2e p95 | 5.80 ms | **15 ms** | max |
| 持久队列 20ms 睡眠附加开销 p50 | 6.77 ms | **15 ms** | max |
| 持久队列 8 客户端并发吞吐 | 113.3/s | **≥60/s** | min |
| 内存路径并发 p95 | 20.03 ms | **60 ms** | max（环境敏感，约 3x 基线） |
| `/health` 空载 p95 | 2.87 ms | **6 ms** | max |
| `/health` + 8 CPU 任务 p95 | 343.01 ms | **1200 ms** | max（环境敏感） |
| Redis 行情 500/s p99 | 1.17 ms | **5 ms** | max（需 URL） |
| Redis XADD ack p99 | 60.8 ms | **150 ms** | max（需 URL） |
| Redis 突发消费吞吐 | 12,143 tick/s | **≥4,000** | min（需 URL） |

判定语义：

- **report-only（默认）**：只打印 `PASS/FAIL/SKIP` 与余量列；指标失败不以退出码表达，但**基础设施错误**（测量子进程失败、slo 与结果脱节、边界用例崩溃）一律退出 2，不静默降级。
- **`--strict`**：把 `must-encode` 与已显式启用的 `env-gated` 指标的**阈值失败**变成退出码 1；`environment-sensitive` 仍只报告。
- **`--forbid-skip`**：任何已声明指标为 SKIP 都退出 1；金融 CI 与 `--with-redis` 同时使用，禁止缺少 Redis 时假绿。
- **`--strict-jitter`**：额外把多轮 p99 抖动超过 `policy.jitter_limit_pct`（30%）变成退出码 1。阈值和抖动是两种失效模式，分开开关，避免共享开发机噪声误挡合并。
- **`jitter_abs_tolerance`**：单个指标可声明绝对噪声底（单位同该指标）。仅当偏差同时超过「30% 相对值」和「绝对噪声底」才判抖动超限；`evaluate`（0.5µs）与 `on_tick` 单规则（1µs）已声明，因为这两个量级已接近本机时钟/调度粒度。
- **基础设施错误退出 2**：测量子进程失败、`slo.json` 与测量结果路径脱节、边界用例抛异常——这些必须暴露，不能当成通过。
- **`environment-sensitive`**（CPU 干扰、并发内存路径）只报告，不参与退出码。
- **`env-gated`**（Redis）未设置 `AUDIT_REDIS_URL` 时默认为 `SKIP`；显式传 `--forbid-skip` 后即为失败。显式测量后，阈值失败也参与 `--strict` 退出码。
- 测量值为 0 的延迟指标直接判 `FAIL`（疑似没采到样本，避免“0 延迟”假通过）。

### 最近一次复测（2026-12-21）

命令：`python3 tests/audit/run_gate.py --profile full --strict --strict-jitter --repeat 3`

**阈值：21/21 PASS**，最小余量 1.66x（`order_single`）；多数指标余量 2x~4x。

| 指标 | 3 轮中位数 | 抖动 | 结果 |
|---|---:|---:|---|
| evaluate p99 | 0.2 µs | 0.0% | PASS |
| on_tick 1 规则 p99 | 1.2 µs | 8.3% | PASS |
| on_tick 100 规则 p99 | 22.5 µs | 10.2% | PASS |
| on_tick 1000 规则 p99 | 291 µs | 1.6% | PASS |
| add_rule p95 | 9.37 ms | 7.3% | PASS |
| 写盘期间 tick 最大停顿 | 9.37 ms | 36.5% | PASS（抖动超限） |
| 单笔决策→订单 p99 | 1.21 ms | 16.7% | PASS |
| 1000/s 限速 10 笔突发 p99 | 12.67 ms | 15.9% | PASS |
| 1000/s 限速 50 笔突发 p99 | 56.81 ms | 9.3% | PASS |
| 执行器空发布吞吐 | 46,949/s | 26.1% | PASS |
| 执行器发布 1ms p99 | 343.06 ms | 1.9% | PASS |
| publish→SSE p99 | 0.94 ms | 1.6% | PASS |
| 行情解码 | 1.95 µs/tick | 5.0% | PASS |
| 1kHz 行情间隔抖动 p99 | 1.30 ms | 3.0% | PASS |
| 持久队列 e2e p95 | 6.75 ms | 54.3% | PASS（抖动超限） |
| 内存路径 e2e p95 | 5.80 ms | 45.9% | PASS（抖动超限） |
| 持久队列 20ms 睡眠开销 p50 | 6.77 ms | 1.0% | PASS |
| 持久队列并发吞吐 | 113.3/s | 10.2% | PASS |
| 内存路径并发 p95 | 20.03 ms | 38.5% | PASS |
| `/health` 空载 p95 | 2.87 ms | 19.4% | PASS |
| `/health` + 8 CPU 任务 p95 | 343.01 ms | 5.3% | PASS |

**抖动：18/21 在 ±30% 内**，3 个超限（`tick_gap_under_add` 36.5%、`durable_e2e` 54.3%、`memory_e2e` 45.9%）。
连续 4 轮复测的“超限名单”每次都不同（先后出现 `evaluate`、`on_tick_1rule`、`add_rule`、`order_single`、`executor_noop`、`sse_idle`、`on_tick_100rule`、`memory_e2e`、`tick_gap` 等），而**阈值从未失败**——这是共享宿主机的调度噪声，不是性能漂移。

因此：

- 开发机可用默认 report-only 做诊断；合并凭证必须来自下方强制 CI，不能用该退出码 0 代替。
- 「连续 3 次 p99 抖动 ≤ ±30%」只在**独占 CPU（或 `taskset` 绑核、无邻居）** 的 `gate_perf` runner 上判定；本机 32 核共享环境无法让全部 21 个指标稳定在 ±30% 以内。

上表的实测中位数已通过 `--write-baseline` 回填为 `slo.json` 的 `baseline`（`baseline_protocol={profile: full, repeat: 3}`），**`threshold` 未改动**，仍锚定 2026-12-21 审计值。

Phase B/C 重构（打流失败即报错、SSE 线程收尾、路由实测、ruff/mypy 接入）后单轮复跑：**21/21 PASS**，最小余量 1.91x（`memory_concurrent`），8 条边界用例无异常、无采样异常。

### CI 接入（强制门禁）

[`.github/workflows/audit-gate.yml`](.github/workflows/audit-gate.yml) 提供两个执行 job 与一个聚合状态：

| job | runner | 命令 | 作用 |
|---|---|---|---|
| `quality` | `ubuntu-latest` + Redis 7.2 service | `python scripts/quality_gate.py` | Ruff lint、Ruff format、core 0 类型门禁、生产包 0 类型门禁、audit mypy 与全量 pytest；除仓库外示例外，任何 SKIP 都失败 |
| `gate_perf` | `[self-hosted, perf]` + Redis 7.2 service | `--profile full --strict --strict-jitter --with-redis --forbid-skip --repeat 3` | 唯一有权判定 ±30% 抖动的环境；真实 Redis 指标也阻断 |
| `gate` | `ubuntu-latest` | 检查两个上游 result 必须都是 `success` | 唯一应设为 branch protection required 的状态；上游失败/取消时它仍运行并失败 |

执行 job 均不带 `continue-on-error`，日志写入 `$GITHUB_STEP_SUMMARY` 并上传 artifact。Redis 由隔离 service 提供，测试库为 db2，无需把业务 Redis 密码写入 CI。

workflow 只监听 `pull_request` 与 `workflow_dispatch`：**推送 `main` 本身不会触发运行**。合并/发布凭证必须记录同一 commit 的 run URL，并确认 `quality`、`gate_perf` 与聚合 `gate` 全为 success；当前远端运行和 required 核验状态见 [`docs/financial-production-guidance.md`](docs/financial-production-guidance.md)。

- 非 GitHub 平台：保持同一 `quality_gate.py` 与 full strict 命令，并确保聚合结果在上游失败/取消时为失败。
- `ruff check .` 与 `ruff format --check .` 覆盖全仓；`scripts/type_gate.py` 要求 core 0 类型错误，`scripts/type_gate.py --production` 要求生产包（排除 tests/scaffold/templates）0 类型错误，`python -m mypy` 另检查 `tests/audit`。
- 格式漂移与生产包类型债已清零并纳入强制门禁（无 baseline 豁免）；BATCH-27/28/29 已提交为 `b8b7178` 并生成/验真制品清单（`task_io_logs/release/artifact.json`，不入库）；BATCH-30 完成 `Q-P1-04`/`SEC-P1-01`（Secret 引用/双 token 轮换/生产强制 RBAC）、BATCH-31 完成 `M-P1-04`（订单流消费组安全边界/归档裁剪/容量告警/指标/演练）、BATCH-32 完成 `PERF-P1-01`（HTTP 有界健康端点/listen backlog 修复/过载与限速指标/20-100 并发/慢连接/429/恢复追峰演练 14/14 通过）、2026-12-28 完成台账更新与 **BATCH-33 `R-P1-01` 本地实施**：`requirements.lock`（20 包精确版本+sha256）+ `scripts/dependency_lock.py`、确定性 CycloneDX 1.5 风格 SBOM（`scripts/generate_sbom.py`）、openssl detached 签名/验签（`scripts/sign_artifact.py`）、唯一 `artifact_id` 与 SBOM 绑定（`scripts/freeze_artifact.py`）、CI `supply_chain` job（锁安装/SBOM/冻结/签名/验签/上传 `release-artifact`，密钥仅 `secrets.RELEASE_SIGNING_KEY`）、部署清单密钥保管/90 天轮换/吊销与 G-02/S-07/S-08 条款、`tests/test_release_supply_chain.py` 7 例；全量 **743 passed / 0 skipped**、191 文件格式、core/生产 mypy 0/0；用户授权本地提交（不 push）并冻结签名制品（忽略目录 `task_io_logs/release/`）。2026-12-28 用户授权按推荐值代录 `docs/go-approval.json`、§6.0.1 23 项复核与 D-P0-01/G-02/R-06/S-07/S-08 签核（AI 未独立判定），`go_readiness.py --json` 为 `ready=true`（仅材料齐备）；真实 CI run、生产签名密钥注入、掉电注入与 NNG 边界现场核查未伪造，仍须责任人补齐；`R-P1-01` 保持 `CLOSED-PENDING-REVIEW`，其余待复核项已按授权代录。后续排期见 `docs/production-execution-plan-2026-12-27.md`（§3.9 BATCH-33、§3.10/§4.6 BATCH-34 记录），性能阈值失败也不得通过调阈值消除；BATCH-34 `H-P1-01` 本地已交付 K8s 多 AZ StatefulSet 模板/渲染/静态校验（zone/hostname 反亲和、readiness `/ready`、`maxUnavailable=1`、镜像 `@sha256` 摘要绑定、PDB、每 Pod RWO PVC 禁 RWX）、带回滚超时的 `scripts/deploy/rollout_rollback.py`、干跑证据（`task_io_logs/release/rollout_rollback_dry_run.json`，`cluster_touched=false`）与 21 例测试；BATCH-34 已获用户 2026-12-28 授权本地提交（`3d28e08fce27`，不 push）并重新冻结/签名（`artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`；旧制品归档 `archive/3d28e08/`），文档同步提交 `b43eb46` 已再次重冻结；未执行真实集群/多 AZ 演练（本机无 kubectl，未伪造），`H-P1-01` 保持 `CLOSED-PENDING-REVIEW`。**BATCH-35 本地实施完成（`E-02/E-03`、`A-06`、`C-03`）**：新增 `core/environment_checks.py`、`core/redis_compat.py`、`core/storage_guard.py`，接入 `run.py`、`redis_consumer.py`、`RedisStreamAdapter`、6 个 SQLite 存储与 `core/process_service.py` 异常窗口/总预算/`halted`；新增 44 个测试；全量 **808 passed / 0 skipped / 199 文件 / core·生产 mypy 0/0 / audit mypy 8**；已获授权本地提交并重新冻结/签名（不 push；旧文档制品归档 `archive/b43eb46/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH35_FREEZE_RECORD.json` 为准），`E-02/E-03`/`A-06`/`C-03` 为 `CLOSED-PENDING-REVIEW`。**BATCH-36 已按 §4.9 并行工作流完成并汇总（`Q-P2-01`、`C-04/F-05`）**：新增生产配置/RBAC 模板（全 secret 引用）、`scripts/check_production_templates.py`、`scripts/drill/token_rotation_drill.py`（本地证据 `task_io_logs/release/token_rotation_drill.json`，`local_only=true`、无明文、未伪造真实集群/CI）、`core/process_leases.py`、`core/process_service.py` 租约/`daemon=False`/统一回收及 7+9 例测试；两分支写入集不相交、无冲突，全量 **824 passed / 0 skipped / 204 文件 / core·生产 mypy 0/0 / audit mypy 8**；已获授权本地提交并重新冻结/签名（不 push；旧 BATCH-35 制品归档 `archive/0ba7ee2/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准），`Q-P2-01`/`C-04/F-05` 为 `CLOSED-PENDING-REVIEW`，轨道 A 真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`。**BATCH-37 按 §4.11 并行工作流完成并汇总（`P-03/P-04`、`F-04/P-05`）**：B1 新增 `config/capacity_baseline.json`、`scripts/drill/jobqueue_soak.py`、`tests/test_capacity_soak.py` 24 例，交付 JobQueue WAL/FULL 入队/claim/完成/租约与重启恢复基线、4h soak 资源/延迟判定（默认 14400s）与真实 Redis backlog 追峰，本地 5s smoke/500 条追峰证据明确 `full_4h_soak_executed=false`/`redis_restart_simulated=false`/`local_only=true`（真实 4h、真实 Redis 重启、混合负载峰值与阈值签字待补）；B2 新增 `core/external_store.py`、`scripts/job_retention_archive.py`、`tests/test_external_persistence.py`、`tests/test_job_retention.py`，修改 `core/external.py`/`core/job_queue.py`/`run.py`，交付外部任务 SQLite 持久化与重启补偿契约（generation 单调/lost/同 task_id+generation 恢复/未 ACK 原 command_id 重投/ACK 持久化/`recovery_report()`/默认 `external_tasks.db`）及终态 job 时间保留/归档（默认 7 天、归档 30 天、容量 2000 第二道防线）与审计/审批/运行历史策略解耦、容量评估；容量 smoke `task_io_logs/release/job_retention_capacity_smoke.json`；全量 **908 passed / 0 skipped / 210 文件 / core·生产 mypy 0/0 / audit mypy 8**；`P-03/P-04`/`F-04/P-05` 为 `CLOSED-PENDING-REVIEW`，已按授权本地提交并重新冻结/签名（不 push；旧 BATCH-36 制品归档 `archive/3aaa60b/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH37_FREEZE_RECORD.json` 为准），轨道 A 真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`。**详细下一步实施方案见 `docs/production-execution-plan-2026-12-27.md` §4.7/§4.8/§4.9/§4.10/§4.11/§4.12**（立即人工/平台门禁 + BATCH-39 M-06/M-08、O-01 + 后续路线与检查点）。BATCH-38 结构规范化与基础设施批（`common/`、`messages/`、JobRunner 固定线程池）已按用户 2026-12-29 授权本地提交并重新冻结（不 push，工作树干净）：全量 919 passed / 222 文件 / 依赖锁 21 包（`protobuf==6.33.6`）；BATCH-38 收尾已完成。**BATCH-39（M-06/M-08、O-01）于 2026-12-29 开发/测试/文档收尾完成，主提交 `7c9d654` 已推送 `origin/main`（收尾增量待授权提交）**：关键业务主题强制 RELIABLE+Redis 与 SLA/显式 outbox 示例、API/健康端点 request_id/trace 贯通与 JSON 脱敏结构化日志、协调层静默异常改为 WARNING、12 条 SLO 告警规则写入部署清单 §4.6–4.8；全量 **954 passed / 0 skipped / 226 文件**、依赖锁 21 包；并已按用户要求清理未使用的队列引用；当前收尾增量未提交、制品仍绑定 BATCH-38 `3091a786a207`，收尾增量授权提交并重冻结后进入 BATCH-40（M-P2-02 旧 JSON 协议迁移与 P3，可提前 P-06/F-06）；整体仍 **NO-GO**。详见 `docs/BATCH39_COMPLETION_REPORT.md`、`docs/BATCH39_TEST_VERIFICATION_REPORT.md`、`docs/BATCH40_ROADMAP.md`。

### 边界行为只记录、不改判

`bench_boundaries.py` 固定跑 8 个已知边界。下表是 2026-12-23 的现状（用例保留作为防回归）：

| 边界 | 现状 | 行为 |
|---|---|---|
| 陈旧快照 | ✅ 已修 | 快照只回填 `last_price`，计入 `ticks_snapshot`，不进入评估 |
| 行情静默不刹车 | ✅ 已修（默认关） | 配置 `feed_silence_halt_seconds` 后静默超时即 `halt`；`last_tick_age` 可见 |
| `price=0.01` 触发 | ✅ 已修 | 偏离超 `price_deviation_pct`（默认 30%）的 tick 丢弃，不写基线 |
| 乱序 tick 回退最新价 | ✅ 已修 | 按 `ts_exchange` 单调性丢弃迟到 tick；无该字段的源无法检测 |
| 队列打满后 `stop()` 卡住 | ✅ 已修 | sentinel 改 `put_nowait`，满队列停机立即返回 |
| 下单失败后规则滞留 `triggered` | ⚠️ 开放 | 发送失败即刹车，但规则已 `triggered`；resume 不重发，需人工补单 |
| 刹车期间价格穿越 | ⚠️ 开放 | 恢复后在穿越后的价格触发，无缺口保护/补偿单 |
| 无 re-arm 接口 | ✅ 已修 | `POST /api/v1/trading/rearm` 复位规则；失败单释放去重窗口可重发。撤单补偿仍开放 |

这些是**当前实现的行为事实**；门禁把它们原样打印进对比表，**不能**据此判定“通过/失败”。唯一视为失败的情况是用例执行抛异常——那说明基线本身坏了。开放的三条属于 Phase 1+，修掉后用例保持不变、期望值随之更新即可。

### 2026-12-23 全维度复审（F1–F12）处理情况

第二轮复审在 8 条旧边界之上又提了 F1–F12。本轮修掉的：

| 编号 | 问题 | 处理 |
|---|---|---|
| F1 | 价格闸门基线锁死：脏 tick 写坏基线 / `resume()` 不清基线 | 无规则时不建基线；脏 tick 不入基线；连续 3 条一致异常价自动重设（`price_rebaselined`）；`resume()` 清空基线 |
| F2 | 新闸门参数未接 CLI | `--trading-price-deviation-pct` / `--trading-feed-silence-seconds` / `--trading-rebaseline-ticks` 已接线，含 CLI→runtime 单测 |
| F3 | 看门狗被丢弃的脏 tick 续命 | `_last_tick_monotonic` 只在通过闸门的 tick 上更新 |
| F4 | `resume()` 后 1 秒内再次刹车 | `resume()` 重置静默起算点与 `last_tick_age` |
| F5 | `ts_exchange` 时区/格式/类型混用误判乱序 | 统一解析成 epoch 秒；坏格式只计 `ticks_bad_ts` 不抛异常 |
| F6 | observer/SSE 在闸门前就看到脏 tick | 只有通过闸门的 tick 才推给 observer |
| F7 | NaN 绕过闸门；看门狗粒度 1 s | 闸门最前面 `math.isfinite`；巡检粒度 `min(1s, 阈值/2)` |
| F8 | `_prune_locked` 每次入队全表排序 | 覆盖索引 + 每 64 次入队摊销 + 只删溢出量；实测 114 → 2911 tasks/s |
| F9 | 每次唤醒都跑 `recover_expired()` 写事务 | 无在跑任务时按 `lease/3` 节流 |
| F10 | 启动无条件回收全库 `running` | `recover_on_start` 开关，协调模式自动关闭 |
| F11 | `sha1` / 非恒时 token 比较 / 硬编码 `/tmp` | `usedforsecurity=False`、`hmac.compare_digest`、`tempfile.gettempdir()`（cli 与 run 共用） |
| F12 | `run.py` 不可达 `return 0` | 删除 |

同一轮还闭环了两条评审项：

- **P0-2 资金边界三条**：`POST /api/v1/trading/rearm` 提供运维显式复位（未知规则 404、非 triggered 幂等）；失败的单从执行器去重窗口摘除，复位后同一 `intent_id` 可重发；刹车期间的价格穿越不产生任何订单（单测固化）。
- **§5 `parse_rule` 复杂度 D(27)**：拆成 `_symbol` / `_side` / `_optional_number` + 方向的 `_BAND_CHECKS` 表驱动校验，规则解析的每条资金边界都有参数化单测。
- **§6 `job_queue.py` 覆盖盲区**：补齐失败退避（`2**n*5` 封顶 60s）、死信 `requeue`、租约过期回收（`LeaseExpired`）三类用例。

未做、需要单独排期的：`run_engine`（radon F 级）等热点拆分、生产代码整体纳入 mypy（已于 BATCH-29 完成，见 `docs/financial-production-guidance.md` §6.25）、`cli.py` 的 `urlopen` scheme 白名单（URL 由固定 `http://` + 主机参数拼成，不存在用户可控 scheme）、以及上表仍开放的 2 条交易语义项（刹车期穿越的补偿单、缺口保护）。

### 2026-12-23 第三轮复审（G1–G5）处理情况

第三轮复审确认 F1–F12 全部闭环，对新暴露的 5 条残余设计问题只做「能挡住资金损失、代价可控」的部分：

| 编号 | 问题（复审结论） | 处理 |
|---|---|---|
| G1 | 换档可被 3 条相同脏价利用：`100 → 0.01 ×3` 翻基线并在 0.01 触发止损单；同一机制还能让脏 tick 给静默看门狗续命 | 换档加两条硬约束：价位合理（`--trading-rebaseline-max-move-pct`，默认 50%）+ 时间足够久（`--trading-rebaseline-min-seconds`，默认 3s）；换档那条只重设基线、不参与触发评估。脏价连刷不再能翻基线，看门狗也不被它续命 |
| G2 | `rearm` 对「已成功发出」的单无效：`intent_id` 不含 `rearm_count`，复位后同一键被去重窗口静默吞掉 | `Rule.rearm_count` 参与 `intent_id` / `client_order_id`，`rearm_rule()` 自增；成功单复位后生成新键真正重发（单测断言 `orders_sent` 1 → 2 且 `orders_deduped=0`） |
| G3 | `parse_rule` 接受 inf / nan：`inf <= 0` 为 False 能穿过下界校验，`entry_price=inf` 会让偏离闸门恒为 False | `_positive()` 前置 `math.isfinite`，inf/-inf/nan 一律 400；五个数值字段参数化单测 |
| G4 | 无活跃规则时看门狗会在正常行情下误刹（首个 tick 被闸门丢弃、静默计时不续命） | 看门狗只在存在活跃规则时武装；从「无活跃规则」变「有」时重开静默窗口，避免拿旧起算点立刻刹车 |
| G5 | 被丢弃的脏 tick 已先推进 `_last_exchange_ts`，把随后一条正常 tick 判成乱序 | 时间戳提交挪到 tick 接纳之后 |
| — | mypy 生产代码 151 errors / 19 files；bandit `cli.py` 三处 `urlopen`（B310）；`run_engine` F(126) 等 E/F 级热点 | 仍未动：属独立的类型/复杂度治理变更集，不在本轮范围（`cli.py` 的 URL 由固定 scheme + 主机参数拼成，不存在用户可控 scheme） |

本轮质量门禁：`ruff check` 全绿、`ruff format --check` 全绿、仓库既定 mypy 范围（`tests/audit`）Success、`pytest` 306 passed / 7 skipped（3 个 `test_cli.py` 用例在引擎 daemon 常驻时按已知口径假失败）。

### 2026-12-23 第四轮复审（H1–H5）处理情况

第四轮复审确认 G1–G5 全部闭环（含 `100 → 0.01 ×3` 零订单、成功单 rearm 换键且跨重启稳定），交易层评级 B− → A−，并对剩余 5 条 P2/P3 逐条处置：

| 编号 | 问题（复审结论） | 处理 |
|---|---|---|
| H1 | 脏价洪泛无日志限流：每条被拒 tick 各写一行，行情源卡死重放时 ≈1,000 行/s、≈150 KB/s 持续灌盘 | 按「类别 + symbol」做 5 秒窗口限流，窗口内只写一行并补 `suppressed N similar lines` 汇总；`/state` 的 `ticks_*` 计数逐条累加不丢信号。单测断言 50 条脏 tick 只写 1 行 |
| H2 | `add_rule` / `rearm` 无条件重开静默窗口，会掩盖「本来就已断流」 | **不改**：两者在进程内不可区分（都是「无活跃规则 + 无被接纳 tick」），重开窗口是给刚武装的看门狗一个公平的等待期，否则新增规则会立刻误刹。可见性交给 `last_tick_age` / `symbol_tick_age`——断流与否运维一眼可见 |
| H3 | 看门狗是全局的，多 symbol 时「某标的断流」不可见 | `/state` 新增 `symbol_tick_age`：按有活跃规则的 symbol 逐个给出距上一条有效 tick 的秒数（`null` = 从未有 tick 通过闸门）。刹车仍走全局口径（`halt` 是资金级全局动作，不宜按 symbol 拆分） |
| H4 | `test_generates_expected_tree` 用 `str(Path)` 比对正斜杠路径，Windows 必失败 | 改为 `p.relative_to(root).as_posix()` |
| H5 | `max_move_pct=50` 对 A 股偏宽（100 → 51 持续 3s 仍会被接受） | **不降默认值**：换档只对「已判脏」的 tick 生效，`max_move_pct` 必须大于 `price_deviation_pct`（30）才可达，直接降到 20 会让换档路径静默失效、基线重新锁死。改为①启动时检测该冲突并告警 `price baseline re-base is unreachable`；②文档给出 A 股口径的组合配置（`--trading-price-deviation-pct 25 --trading-rebaseline-max-move-pct 30`） |
| — | mypy 生产代码 151 errors / 19 files；bandit `cli.py` 三处 B310；`run_engine` F(126)、scaffold 新增两个 D 级（`load_file`、`validate`）；`worker`/`worker_pool` 覆盖率 0% | 仍未动：属独立的类型/复杂度/覆盖率治理变更集，不在本轮范围 |

本轮质量门禁：`ruff check` / `ruff format --check` 全绿、既定 mypy 范围 Success、`pytest` 312 passed / 7 skipped（0 失败，引擎 daemon 已停）。

### 复现与回滚

```bash
cd task_engine

# 快速回归（report-only）
make audit-gate

# 完整基线 + 连续 3 轮抖动校验（严格档）
make audit-gate-strict

# 复用已产出的测量结果，只跑对比（随时可离线复盘）
python3 tests/audit/run_gate.py --from /tmp/te_gate_xxx --out /tmp/gate.json

# 刷新 baseline（用门禁产物；threshold 不变，缺值/缺指标会拒绝写入）
python3 tests/audit/run_gate.py --write-baseline /tmp/task_engine_audit_gate.json
```

回滚：门禁本体最初只新增 `tests/audit/`、`tests/test_audit_gate.py`、`pyproject.toml`（ruff/mypy 配置）与 `.github/workflows/audit-gate.yml`，不改生产代码。
当前强制 CI 已依赖这些文件，不能再靠删除 Makefile 目标或保留默认 report-only 绕过合并门禁。回滚必须同时评审并回退 workflow 与 branch protection 的 required 设置，且金融生产 NO-GO 状态不得随工具回退而解除。

---

## 🆚 与 ARQ / Taskiq 横向对比（2026-12-21）

> 题述 “Taskid” 按 **Taskiq** 理解。版本与依赖来自 PyPI 元数据（2026-12-21）：
> ARQ **0.28.0**（2026-04-16）、Taskiq **0.13.0**（2026-09-26）。能力描述以各自官方文档为准。

### 一句话定位

- **task_engine**：单机优先的“常驻服务管理器 + 持久任务队列”。标准库核心，自带 REST/CLI/健康检查/热发现/多实例期望状态协调；适合同步 Python 任务、交易常驻服务、需要暂停/恢复/隔离的进程型工作负载。
- **ARQ**：asyncio + Redis 的极简任务队列/RPC。约 700 行，API 面小；适合“已有 Redis、任务全是 async、只要延迟/重试/cron/结果”的场景。
- **Taskiq**：async-first 的分布式任务框架。broker、结果后端、中间件、依赖注入均可插拔，生态更接近“现代化 Celery”；适合多 broker、多团队、需要 Prometheus/OTel 的项目。

### 基础信息

| 维度 | task_engine | ARQ | Taskiq |
|---|---|---|---|
| 版本 | 本仓库（未发 PyPI） | 0.28.0 | 0.13.0 |
| 发布时间 | — | 2026-04-16 | 2026-09-26 |
| Python | 3.10+ | >=3.9 | >=3.10,<4 |
| 核心依赖 | 标准库（单机）；Redis 可选 | `redis[hiredis]>=4.2,<6`、`click` | `aiohttp`、`anyio`、`pycron`、`pydantic v2`、`taskiq-dependencies` |
| 许可证 | 仓库内 | MIT | MIT |
| 执行模型 | 线程 + 可选子进程隔离/进程池 | asyncio tasks（单事件循环） | asyncio（同步函数走 executor） |
| 任务定义 | 类 + `run_once()` / `idle_seconds()` | 函数名字符串 + `WorkerSettings.functions` | `@broker.task` 装饰器 |
| 提交方式 | REST / CLI / 编程 API / NNG/Redis transport | `ArqRedis.enqueue_job()`（async） | `task.kiq()`（async） |
| 结果读取 | REST + SQLite 历史 | `Job.result()/info()`（Redis） | `wait_result()` + 结果后端 |

### 能力矩阵

| 能力 | task_engine | ARQ | Taskiq |
|---|---|---|---|
| 常驻周期任务 | ✅ `run_once` + `idle_seconds` | ⚠️ cron 定时；无常驻循环 | ⚠️ 调度器定时；无常驻循环 |
| 一次性任务 | ✅ REST/CLI/持久队列 | ✅ `enqueue_job` | ✅ `kiq` |
| 延迟执行 | ❌ 无公开延迟参数（内部 `available_at` 仅用于重试） | ✅ `_defer_by` / `_defer_until` | ✅ 调度器 / 延迟标签 |
| cron / 定点调度 | ⚠️ 任务自定义（`TimedTask`），非集中调度器 | ✅ `cron_jobs` | ✅ `TaskiqScheduler` + schedule source |
| 优先级 | ✅ `emg/high/normal/low` | ❌ 未见公开优先级参数（按入队时间） | ⚠️ 取决于 broker/标签 |
| 重试 | ✅ 指数退避 + `max_attempts` | ✅ `Retry` / `max_tries`（默认 5） | ✅ 重试中间件 |
| 死信 | ✅ `dead` + `POST /jobs/{id}/retry` | ⚠️ 失败结果保留，无独立 DLQ 语义 | ⚠️ 由 broker/中间件决定 |
| 租约 / 防旧执行者回写 | ✅ `lease_token` 栅栏 + 续租 | ⚠️ 悲观执行（失败可重跑），无租约 token | ⚠️ 依赖 broker ack/中间件 |
| 投递语义 | at-least-once | at-least-once（悲观执行，可能重跑） | at-least-once（broker 决定） |
| 持久化 | SQLite（jobs + history） | Redis | broker + 结果后端 |
| 结果存储 | SQLite + 5 分钟内存缓存 | Redis（`keep_result`） | 可插拔后端（可关闭） |
| 任务级硬超时 | ❌ 常驻线程无强杀；子进程可重启 | ⚠️ 结果等待超时；任务级超时未见核心文档 | ✅ `labels(timeout=...)` |
| 并发控制 | 线程数 / `--job-concurrency` / Worker 池 | `max_jobs` | worker 进程数 + 并发配置 |
| Broker 抽象 | ❌ 固定 HTTP/NNG/Redis/SQLite 组合 | ❌ 仅 Redis | ✅ InMemory/Redis/NATS/RabbitMQ 等 |
| REST 管理 API | ✅ 服务/任务/队列/历史 | ❌ | ❌（自行集成） |
| CLI | ✅ `cli.py`（run/stop/list/watch…） | ✅ `arq`（`--check` `--burst` `--watch`） | ✅ `taskiq worker/scheduler` |
| 健康 / 就绪 / 指标 | ✅ `/health` `/ready` `/metrics` | ✅ 健康键 + `arq --check` | ⚠️ 需接 Prometheus 扩展/自建 |
| SSE / 实时事件 | ✅ EventBus + SSE（重放/合并/Gap） | ❌ | ❌ |
| 多实例 / 选主 | ✅ Redis CAS 期望状态 + Leader + 故障接管 | ❌ 多 worker 抢队列，无选主 | ❌ 多 worker 消费，无选主 |
| 滚动升级 / 版本漂移 | ✅ 文件 sha256 + 协调版本 | ❌ | ❌ |
| 子进程隔离 | ✅ `ProcessService` | ❌ | ❌ |
| 扩展机制 | ✅ `Extension`（CLI/路由/生命周期） | ⚠️ 启动/关闭钩子 + 少量配置 | ✅ 中间件/依赖注入/broker 插件 |
| 可观测性生态 | ⚠️ 自带指标，无 OTel | ⚠️ 日志 + 健康键 | ✅ Prometheus / OpenTelemetry extras |
| 学习成本 | 中（服务/队列/协调/扩展多概念） | 低（~700 行） | 中（broker/backend/middleware 组合） |
| 典型规模 | 单机 ~ 小集群，10³–10⁵ 任务/天 | 小中型 async 任务 | 中大型分布式 |

### 性能对比：只给可证实的结论

本次**没有**在本机对 ARQ/Taskiq 跑同一负载，因此不并列三者的吞吐数字——不同 broker、不同事件循环、不同结果后端下的对比没有意义。

- ARQ 官方文档自述：短任务（无 I/O）约比 RQ 快 7 倍，有 I/O 时差距更大；属于**项目自述**，未独立复测。
- Taskiq 官方未给出统一基准；其优势主要在 broker 抽象与异步并发模型。
- 本引擎已测得：`evaluate` 0.5 µs、`on_tick` 1.8 µs、SQLite 队列 1.5k 领取/s、API 一次性任务 p50 2.48 ms（详见上一节）。

要得到可信的横向数字，建议固定：同一主机 + 同一 Redis + 同一任务体（空函数/10 ms sleep）+ 相同并发（1/8/32）+ 相同结果后端，分别测提交 p50/p95、端到端 p50/p95、稳态吞吐与 RSS；仅比较“单次函数调用”会把 broker 与序列化成本漏掉。

### 选型建议

| 你的情况 | 更合适 |
|---|---|
| 需要常驻服务、暂停/恢复、热更新、子进程隔离、自带 REST+CLI+健康检查 | **task_engine** |
| 单机/小集群，想用“期望状态 + Leader”做多实例收敛与滚动升级 | **task_engine** |
| 已有 Redis，任务全是 async，只需要延迟/重试/cron/结果，想要极小依赖 | **ARQ** |
| 需要 RabbitMQ/NATS 等 broker、可插拔结果后端、中间件/DI/Prometheus/OTel | **Taskiq** |
| 需要“常驻交易服务 + 批量离线任务”混合 | task_engine 管常驻，ARQ/Taskiq 管批量，通过 Redis/NNG/HTTP 对接 |

### 不可比 / 容易误解的点

- 本引擎的 SQLite 队列是**本机持久化**，不是跨机 broker；跨机要么走协调模式（Redis 期望状态），要么外接 broker。
- 三者的投递语义都是 **at-least-once**，都可能重复执行；业务必须用幂等键/事务兜底（交易扩展已用确定性 `intent_id` 做券商侧幂等键，并在执行器内做进程内去重）。
- ARQ 的“悲观执行”会在 worker 停机时取消并重跑任务；本引擎靠租约过期 + 重试恢复，二者恢复路径不同，但都不是 exactly-once。
- Taskiq 的调度依赖额外常驻 `taskiq scheduler` 进程；本引擎的周期任务由任务自身 `idle_seconds()` 决定，没有集中 cron 视图。

---

## ❓ 常见问题

| 问题 | 答 |
|------|----|
| 新增任务要改 runner.py 吗？ | 不需要。丢个 .py 进 tasks/ 并设 name |
| 多任务同名？ | registry 按 name 去重，按文件名排序稳定 |
| 只在交易时段跑？ | 覆盖 `idle_seconds()`：交易时段内高频 + 夜间长休眠 |
| run_once() 卡住？ | daemon + stop_timeout=10s，进程照退。要彻底就用 `job_timeout_seconds` + Timer |
| 加 config.toml 支持？ | 写 `load_config()` 读 TOML，构造时通过 `settings` 注入 |

---

## 📎 核心文件对照

| 能力 | sample 位置 | 正式版位置 |
|------|------------|-----------|
| ThreadService 基类 | `task_engine/core/base.py` | `stock_services/services/base.py` |
| 自动发现 + 反射注入 | `task_engine/core/registry.py` | `stock_services/services/registry.py` |
| HealthServer 监控 | `task_engine/network/http/health.py` | `stock_services/health.py` |
| 引擎入口 runner | `task_engine/run.py` | `stock_services/runner.py` |
| 子进程隔离 | `task_engine/core/process_service.py` | 待迁移 |
| 多实例协调（desired/agent/leader） | `task_engine/core/coordination/` | 待迁移 |
| 通用事件总线 | `task_engine/core/events.py` | 待迁移 |
| 业务扩展机制 | `task_engine/core/extensions.py` | 待迁移 |
| SSE 输出工具 | `task_engine/network/http/sse.py` | 待迁移 |
| 交易业务（止盈止损） | `task_engine/business/trading/` | 待迁移 |
| 配置 | 无（sample 硬编码） | `stock_services/config.py` |
| 长期运行部署 | `scripts/deploy/task-engine.service.example` | 待迁移 |
| SQLite 维护 | `scripts/db_maintenance.py` | 待迁移 |
| DB/Redis 封装 | 无 | `stock_services/db.py` / `redis_store.py` |
| 测试 | `task_engine/tests/test_pytest_core.py` + `tests/test_coordination.py` + `tests/test_core_purity.py` | `tests/test_smoke_architecture.py` |

---

## 🧪 实战教程：接入自定义模块（image_proc）与调试运行

本教程以与 `task_engine` **同级**的 `image_proc` 为例：业务代码完全不依赖引擎，任务壳只负责参数注入、周期调度和结果上报。后续新增 `text_proc`、`video_proc` 等模块照此复制即可。

### 目录约定

```text
/opt/plugins/
├── image_proc/                  # 业务模块：可独立运行、可单独测试
│   ├── __init__.py
│   ├── png.py                   # 零依赖 PNG 编解码（8-bit，含 CRC 校验）
│   ├── pipeline.py              # 灰度化 → 阈值化 → 连通域分割
│   └── sample.py                # 生成确定性示例图
├── sample_images/shapes.png     # 首次运行自动生成
└── task_engine/
    └── tasks/image_proc.py      # 任务壳：只做“注入参数 + 调业务 + 写 last_result”
```

> `image_proc` 与 `task_engine` 同级，靠 `cli.py` / `run.py` 把 `/opt/plugins` 插入 `sys.path` 才能 `import image_proc`。换目录启动时设置 `PYTHONPATH=/opt/plugins`。

### 第 1 步：先让业务代码独立跑通

```bash
cd /opt/plugins
PYTHONPATH=/opt/plugins python -c "
from image_proc import ensure_sample_image, run_pipeline
result = run_pipeline(ensure_sample_image(), '/tmp/image_proc_out')
print(result.to_dict())
"
```

先脱离引擎验证，能把“引擎问题”和“业务问题”分开。示例输出：`threshold=69`、`region_count=3`、三张 PNG（灰度 / 二值 / 分割）。

### 第 2 步：写任务壳（tasks/image_proc.py）

```python
from dataclasses import dataclass
from pathlib import Path

from image_proc import ensure_sample_image, run_pipeline
from task_engine import TaskParams, ThreadService


@dataclass(frozen=True)
class ImageProcParams(TaskParams):
    """构造参数契约：未知参数 / 类型错误 / 越界值在注册阶段直接 400。"""

    input_path: str | None = None
    output_dir: str = "task_io_logs/image_proc"
    threshold: int | None = None
    min_area: int = 30
    interval: float = 15.0

    def __post_init__(self) -> None:
        if self.interval <= 0:
            raise ValueError("interval must be > 0")
        if self.min_area < 1:
            raise ValueError("min_area must be >= 1")
        if self.threshold is not None and not 0 <= self.threshold <= 255:
            raise ValueError("threshold must be in [0, 255]")


class ImageProcTask(ThreadService):
    name = "image_proc"        # 监控 / CLI 使用的逻辑名，全局唯一
    remote_invocable = True    # 允许 CLI / HTTP 按类路径动态注册与一次性执行
    params_schema = ImageProcParams   # ← 参数契约入口

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)     # 基类按 params_schema 校验并生成 self.params
        params = self.params
        if not isinstance(params, ImageProcParams):
            raise TypeError("image_proc requires params_schema=ImageProcParams")
        self._input = (
            Path(params.input_path) if params.input_path else ensure_sample_image()
        )
        self._output = Path(params.output_dir)
        self._threshold = params.threshold
        self._min_area = params.min_area
        self._interval = params.interval

    def run_once(self) -> dict[str, object]:
        result = run_pipeline(
            self._input, self._output,
            threshold=self._threshold, min_area=self._min_area,
        )
        self.last_result = result.to_dict()   # status / HTTP 可直接读取
        return self.last_result               # once / POST /run 的结果

    def idle_seconds(self) -> float:
        return self._interval
```

| 要点 | 说明 |
|------|------|
| 类必须定义在 `tasks` 包内 | 发现逻辑要求 `类的 __module__` 等于所在模块，`import` 进来的类不算 |
| `name` | 全局唯一；重复时后发现的被跳过 |
| `params_schema` | 声明后，未知参数 / 类型错误 / 缺参在注册阶段抛 `ParamContractError`（HTTP 400） |
| `self.params` | 校验后的 dataclass 实例；`__post_init__` 做范围校验 |
| `remote_invocable` | 不设为 `True` 时，HTTP 反射注册/一次性执行会被拒绝 |
| `run_once()` 返回 dict | `once` 与 `POST /api/v1/run` 直接返回它；循环模式忽略返回值 |
| 不写 `last_result` | `status` / `/api/v1/services/{name}` 看不到结果 |

> 每次 `run_once()` 的耗时、结果与异常会自动写入运行历史（默认 `task_io_logs/run_history.db`，可用 `--history-db off` 关闭）：
> `python cli.py image_proc history --limit 10` 或 `GET /api/v1/history?service=image_proc&limit=10`。

### 第 3 步：启动并确认被托管

```bash
cd /opt/plugins/task_engine
python cli.py run --http-port 8765 --api-port 8766 --daemon   # daemon 模式
python cli.py status                                          # 应出现 image_proc 🟢
curl -s http://127.0.0.1:8766/api/v1/task-types | head        # 热注册表可见类型
grep image_proc task_io_logs/task_engine_8765.log | tail -3           # started + 运行日志
```

引擎启动时会扫描 `tasks/` 下所有模块，`image_proc` 与内置任务一样被自动启动、自动纳入监控。

### 调用与管理

**CLI（推荐日常使用）**

```bash
cd /opt/plugins/task_engine
python cli.py image_proc status          # 单任务快照
python cli.py image_proc once            # 立即执行一次，返回统计结果
python cli.py image_proc pause
python cli.py image_proc resume
python cli.py image_proc stop            # 停止并从运行列表移除
python cli.py image_proc start --kwargs interval=5 --kwargs threshold=100
python cli.py image_proc watch --interval 1
```

> `--kwargs` 每个键写一次；`start` 只能启动尚未在运行的实例，已在运行会返回 409，先 `stop` 或换 `--kwargs` 重新注册。

**HTTP API（第三方集成 / 远程调用）**

```bash
# 动态注册（运行中的引擎无需重启）
curl -X POST http://127.0.0.1:8766/api/v1/services \
  -H 'Content-Type: application/json' \
  -d '{"name":"image_proc_lowthr",
       "class":"task_engine.tasks.image_proc.ImageProcTask",
       "kwargs":{"threshold":100,"min_area":50,"interval":8}}'

# 一次性执行（不进入常驻列表）
curl -X POST http://127.0.0.1:8766/api/v1/run \
  -d '{"class":"task_engine.tasks.image_proc.ImageProcTask",
       "kwargs":{"threshold":128}}'
# → {"task_id": "...", "status": "pending"}
curl -s http://127.0.0.1:8766/api/v1/run/<task_id>

# 查询 / 暂停 / 停止
curl -s http://127.0.0.1:8766/api/v1/services/image_proc
curl -X POST http://127.0.0.1:8766/api/v1/services/image_proc/pause
curl -X DELETE http://127.0.0.1:8766/api/v1/services/image_proc
```

`class` 支持两种写法：`"image_proc"`（热注册表按逻辑名解析，推荐）或完整类路径（反射加载，需 `remote_invocable = True`）。同一任务要跑不同参数时，用不同的 `name` 注册多个实例。

> 重计算、可能崩溃或需要强隔离的图像/视频任务，在注册时加 `"isolation": true`（或用 `--isolation` 启动），任务会跑在子进程里，崩溃不影响引擎主进程。

### 调试运行（按顺序排查）

1. **业务层先跑**：用第 1 步命令直接调 `run_pipeline`，确认不是引擎问题。
2. **看引擎日志**：`tail -f task_io_logs/task_engine_8765.log`，`ERROR` 行会带完整 traceback（如 `RuntimeError: ...`）。
3. **单次复现**：`python cli.py image_proc once`，避免周期调度干扰，直接看返回值和异常。
4. **确认发现状态**：`python cli.py discover`（新增/更新/缺失）、`python cli.py types`（类型与 `remote_invocable`）。
5. **确认进程与端口**：`ss -ltn | grep -E '8765|8766'`，端口占用会导致引擎拒绝启动。
6. **改了代码不生效**：Python 已 import 的模块不会热更新（热注册表只跟踪 `tasks/` 文件变化），改业务模块后执行 `python cli.py stop` 再重启。
7. **参数没传进去**：检查构造器是否显式声明了该参数、`kwargs` 是否为 JSON 对象、类型是否匹配（`interval` 需为正数）。

### 本教程常见问题

| 现象 | 原因与处理 |
|------|-----------|
| `ModuleNotFoundError: No module named 'image_proc'` | 启动目录不在 `/opt/plugins`；设 `PYTHONPATH=/opt/plugins` 或在 `/opt/plugins` 下启动 |
| `unknown task class` | `class` 写错，或类未声明 `remote_invocable = True` |
| `service already exists`（409） | 同名实例已存在；换 `name` 或先 `DELETE /api/v1/services/{name}` |
| `status` 里 `last_result` 为空 | 任务还没跑完一轮，或 `run_once()` 未写 `self.last_result` |
| 产物路径找不到 | 默认 `task_io_logs/...` 相对于**引擎工作目录**，可用 `--kwargs output_dir=/abs/path` 指定绝对路径 |
| 新增任务在运行中没自动启动 | 热发现默认只注册不启动；用 `--auto-start-new`，或手动 `start` |
| 任务卡住 / 崩溃拖垮引擎 | 用 `isolation: true` 走子进程隔离，并检查 `stop_timeout` |

### 提交前自检

```bash
cd /opt/plugins/task_engine
python -m compileall -q ../image_proc tasks/image_proc.py          # 语法
PYTHONPATH=/opt/plugins python -c "from image_proc import run_pipeline"  # 导入
```

- 非法参数要显式报错：`threshold=300`、`min_area=0`、输入文件不存在都应抛异常，**不要静默返回空结果或假数据**。
- 输出保持确定性：示例图由固定规则生成，同一输入多次运行结果一致。
- 公开函数带类型注解与 docstring；`run_once()` 返回可 JSON 序列化的 dict。
