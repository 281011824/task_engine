# task_engine 完整使用教程

> **读者**：stock_services 开发者、项目维护者、新加入的工程师
> **真值源**：通用用法以本文件 + 源码注释为准；通信、可靠投递、持久化与归档设计以 [design-guidelines.md](design-guidelines.md) 为规范真源
> **新鲜度**：跟随 `core/` 或 `tasks/` 源码变更时同步更新；每月检查一次
> **变更触发器**：新增核心组件 → 更新 §3.2；新增任务类型 → 更新 §5；修改 Transport Schema → 更新 §6

> **2026-12-21 架构更新**：引擎已重构为「通用核心 `core/` + 业务扩展 `business/`」两层。交易业务位于 `business/trading/`，通过 `--extension task_engine.business.trading` 挂载；核心层新增通用事件总线、扩展契约与 SSE 工具。最新分层说明见 [../README.md](../README.md) 的「分层架构」一章，本文 §2 保留早期三层视图作为历史参考。

---

## 文档定位与分工

task_engine 文档各有定位，互不替代：

| 文档 | 位置 | 定位 | 读者 |
|------|------|------|------|
| `README.md` | `task_engine/` | 快速上手 + 基础参考 | 初次接触、想 5 分钟跑起来的人 |
| **`docs/README.md`（本文档）** | `task_engine/docs/` | 完整教程 + 架构剖析 | 需要深入理解架构、写新任务、调试问题的人 |
| `docs/architecture.html` | `task_engine/docs/` | 可视化架构全景图 | 想快速建立全局认知（架构图、时序图、状态图）的人 |
| `docs/developer-guide.html` | `task_engine/docs/` | 第三方接入教程（含执行载体 / 外部任务 / 脚手架） | 不在本仓库日常开发、但要接入引擎的团队 |
| `docs/STRUCTURE.md` | `task_engine/docs/` | 目录职责、依赖方向与落位规范 | 要新增文件、判断代码归属的人 |
| `docs/design-guidelines.md` | `task_engine/docs/` | 长期设计目标与通信/存储开发准则 | 设计新消息链路、选择存储或评审架构的人 |
| `docs/financial-production-guidance.md` | `task_engine/docs/` | 金融生产 NO-GO 结论、模块边界、整改台账与分批验收 | 架构评审、整改负责人、运维与发布审批人 |
| `docs/review-queue.md` | `task_engine/docs/` | `CLOSED-PENDING-REVIEW` 逐项人工复核队列（签字栏留空） | 各责任角色复核人 |
| `docs/observability-and-capacity-template.md` | `task_engine/docs/` | 统一日志字段、12 条告警指标映射与容量规划模板 | 可观测/运维/交易负责人 |
| `docs/drill-cadence.md` | `task_engine/docs/` | 季度演练计划、证据命名与结论模板（真实演练待外部执行） | 运维/平台/合规 |
| `docs/dependency-governance.md` | `task_engine/docs/` | 锁/SBOM 巡检、升级回滚与非 POSIX 评估 | 发布/安全/平台 |
| `docs/external-evidence-plan.md` | `task_engine/docs/` | M12 外部取证 E1–E9 与空白检查单（`BLOCKED-EXTERNAL`） | 平台/基础设施/合规/安全/业务负责人 |

**读取建议**：先看 `docs/architecture.html` 建立脑图 → 再读本文档深入细节 → 新增文件前查 `docs/STRUCTURE.md` → 需要快速查 API 时翻 `README.md`；接入方直接读 `docs/developer-guide.html`。

> **换设备续接开发**：直接跳到 [financial-production-guidance.md §0 换机续接指南](financial-production-guidance.md#0-换机续接指南先读这一节)。
> 该节包含：五条命令恢复现场（全量测试 / Ruff / 类型门禁 / 13 个演练与基准/证据脚本 + 订单流运维脚本）、当前状态一屏速览
> （NO-GO 结论、已完成批次、待复核项、下一步入口）、目录与产物地图、不可回退的契约、以及换机易踩的三个坑。
>
> **当前开发门禁**：统一运行 `scripts/quality_gate.py`，覆盖 Ruff lint、Ruff format、core 0 类型、生产包 0 类型（`type_gate.py --production`）、audit mypy 和全量 pytest；最近一次全量实测（**2026-12-29 M-P2-02 接入与灰度演练后复验**，真实 Redis）为 **1034 passed / 0 skipped**，**249 文件**格式通过，core/生产包 **0 errors / 0 files（required 0）**。测试口径必须带环境：完整依赖环境（Redis/NNG/ProtoBuf 已装）要求 **0 skipped**；缺依赖环境不得与回归混写，`quality_gate.py` 会自动打印 `environment`、`skipped` 与 skip 原因分布（数字以当次运行输出为准，不手工抄写）。依赖锁 `requirements.lock` 21 包 sha256 校验与全新 venv `--require-hashes` 安装通过，SBOM 21 组件确定性可复算，openssl 签名/验签正反例与唯一 `artifact_id`/`--verify --sbom` 通过；K8s 多 AZ 清单渲染/静态校验、镜像摘要固定、readiness 门禁、`maxUnavailable=1`、PDB、带回滚超时执行器与干跑证据通过（21 例测试，真实集群/多 AZ 演练未执行、未伪造）；BATCH-35 本地完成 `E-02/E-03`（Redis 7.2 基线/6.0 回退能力探针口径 + POSIX/cwd/绝对路径启动校验并接 `run.py`）、`A-06`（NFS/CIFS/SMB 默认拒绝 + `TASK_ENGINE_ALLOW_NETWORK_FS=1` 审批危险开关 + `<db>.lock`/`fcntl.flock` 跨进程单写者锁，覆盖 6 个 SQLite 存储）、`C-03`（ProcessService 子进程任务异常 60s 窗口/5 次 + 总预算 20，超限退出码 78/`halted` ERROR 告警且不自动重启），新增 44 个测试（`test_environment_checks.py`、`test_storage_guard.py`、扩展 `test_process_service.py`；含真实跨进程写者锁阻断/释放与真实崩溃循环停止），相关文档同步（未运行真实 Redis 7.2 实例/真实 CI/集群，未伪造）。**BATCH-36 按执行计划 §4.9 并行工作流完成并汇总**：B1 `Q-P2-01` 新增 `config/engine.production.json`、`config/rbac.production.json`（全部 secret 为 `file:`/`env:` 引用 + 持久化绝对路径）、`scripts/check_production_templates.py`（schema/明文/相对路径/文件权限 0640/0600 校验）、`scripts/drill/token_rotation_drill.py`（本地三段式双 token 灰度与旧失效 + RBAC 多引用 + 权限负例，证据 `task_io_logs/release/token_rotation_drill.json`：`local_drill_passed`、`local_only=true`、无明文、未伪造真实集群/CI）与 7 例测试；B2 `C-04/F-05` 新增 `core/process_leases.py`（同名 flock 租约同/跨进程互斥、0640、fail-loud 含 pid、幂等释放、进程死亡释放、`TASK_ENGINE_PROCESS_LEASE_DIR`/`lease_dir`）、`ProcessService` 租约接入 start/stop/halt/超时、`daemon=False` 允许任务再派生子进程、统一回收/无僵尸、snapshot `lease_path`/`lease_held` 与 9 例测试；两分支写入集不相交、无冲突，主线复核汇总后全量 **824 passed / 0 skipped / 204 文件 / core·生产 mypy 0/0 / audit mypy 8**；真实 CI/集群/掉电/现场核查仍为外部门禁 `BLOCKED-EXTERNAL`。**BATCH-37 按执行计划 §4.11 并行工作流完成并汇总**：B1 `P-03/P-04` 新增 `config/capacity_baseline.json`（draft 阈值+严格 schema/范围 fail-loud）、`scripts/drill/jobqueue_soak.py`（真实 JobQueue WAL/FULL 入队/claim/完成/租约与重启恢复基线、4h soak RSS/fd/DB/WAL/延迟增长判定、真实 Redis backlog 追峰，短跑明确 `full_4h_soak_executed=false`、`redis_restart_simulated=false`）与 24 例测试，本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`/`redis_catchup_smoke.json`（真实 4h soak、真实 Redis 重启、混合负载峰值待补）；B2 `F-04/P-05` 新增 `core/external_store.py`（SQLite 持久化/重启补偿契约、generation 单调、lost、未 ACK 原 command_id 重投、ACK 持久化）、修改 `core/external.py`/`core/job_queue.py`/`run.py`（默认 `external_tasks.db`；终态 job 时间保留/归档至 `archived_jobs`、默认 7 天/归档 30 天/容量 2000 第二道防线、与 AuditLog/ApprovalStore/RunHistory 解耦、`capacity_report()`）、`scripts/job_retention_archive.py` 与持久化/保留测试，容量 smoke `task_io_logs/release/job_retention_capacity_smoke.json`；两分支写入集不相交、无冲突，主线复核汇总后全量 **908 passed / 0 skipped / 210 文件 / core·生产 mypy 0/0 / audit mypy 8**，`P-03/P-04`/`F-04/P-05` 为 `CLOSED-PENDING-REVIEW`，真实 4h/外部证据未伪造。2026-12-28 用户授权按推荐值代录 `docs/go-approval.json`、§6.0.1 复核与 D-P0-01/G-02/R-06/S-07/S-08 签核（AI 未独立判定），`go_readiness.py --json` 为 `ready=true`（仅材料齐备，真实 CI/现场核查/真实集群未伪造）。BATCH-27/28/29 已提交为 `b8b7178`；BATCH-30/31/32、台账更新与 BATCH-33 已获授权本地提交（`063c60f`）并在干净提交上冻结/签名（产物在忽略目录 `task_io_logs/release/`，不入库避免摘要自引用）；BATCH-34 本地实施完成后已获授权本地提交（`3d28e08fce27`，不 push）并在干净提交上重新冻结/签名（`artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`；旧制品归档 `archive/3d28e08/`）；台账/文档同步提交 `b43eb46` 已再次重新冻结（`BATCH34_DOCS_FREEZE_RECORD.json`）；BATCH-35 本地实施完成并已获授权本地提交/重新冻结（`0ba7ee2`，不 push；旧文档制品归档 `archive/b43eb46/`；旧 BATCH-35 制品归档 `archive/0ba7ee2/`）；BATCH-36 已按 §4.9 并行工作流本地完成并获授权本地提交/重新冻结（不 push，最新 commit/digest/artifact_id 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准）。**详细下一步实施方案步骤见 `docs/production-execution-plan-2026-12-27.md` §4.7（2026-12-28 确认版）**：轨道 A 仍需立即完成人工/平台门禁（真实 CI+签名制品→`R-P1-01`、真实集群滚动失败回滚/PDB/AZ→`H-P1-01`、D-P0-01/G-02/S-07/S-08 现场留证）；轨道 B **BATCH-35 已完成**（见 §4.8）、**BATCH-36 已按并行工作流本地完成并汇总**（Q-P2-01、C-04/F-05，见 §4.9/§4.10）；轨道 C 下一代码批 **BATCH-39**（M-06/M-08、O-01，原 BATCH-38 顺延；BATCH-38 为结构规范化本地批）与后续 BATCH-40+ 路线与检查点。后续全量任务分级/责任人/时限/验收/节奏见执行计划（含 §3.0 标准化任务台账、§3.8 边界闭环/人工转交台账、§3.9 BATCH-33、§3.10/§4.6 BATCH-34、§4.7 下一步详细实施方案、§4.8 BATCH-35 实施记录、§4.9 并行工作流、§4.10 BATCH-36 汇总记录、§4.11/§4.12 BATCH-37 并行工作流与汇总记录、§4.13 BATCH-38 本地记录与下一步、§4.4 测试计划、§4.5 BATCH-33 范围）；最新状态见金融台账 §6.30/§6.31/§6.32/§6.33/§6.34/§6.35 与 `docs/financial-production-audit-2026-12-27.md`（§10 全量审核、§11 BATCH-32、§12 台账更新、§13 BATCH-33、§14 BATCH-34、§15 BATCH-35、§16 BATCH-36、§17 BATCH-37、§18 BATCH-38）。真实 CI 只认同一 commit 的 PR/手动 dispatch 运行记录；`R-P1-01` 与 `H-P1-01` 均保持 `CLOSED-PENDING-REVIEW`。

> **2026-12-29 BATCH-39 收尾更新（M-06/M-08、O-01，主提交 `7c9d654` 已推送；收尾增量待授权提交）**：全量复验 **954 passed / 0 skipped / 226 文件**、core/生产 mypy 0/0、audit mypy 8、依赖锁 21 包；关键业务主题强制 `RELIABLE`+Redis（配置/`create_bus`/`Router` 三处及覆盖/`stage_override`，降级 `CapabilityError`），`delivery_sla` 明示可靠/允许丢失链路 SLA，新增 `network/messaging/outbox.py` 显式生产者 outbox 示例（边界/dead-letter/竞态测试齐全）；新增 `common/logging_utils.py`，API/健康端点/任务/消费链路贯通 `request_id`/`trace_id` 与结构化访问日志，文件日志默认 JSON 并脱敏，协调层静默异常全部改为 WARNING，`alerts.yml.example` 增至 12 条并写入部署清单 §4.6–4.8；按用户要求清理未使用的队列引用。当前收尾增量未提交，制品仍绑定 BATCH-38 `3091a786a207`，授权提交后须重冻结；真实 CI/集群/掉电/现场仍 `BLOCKED-EXTERNAL`，整体仍 **NO-GO**。详见 `docs/BATCH39_COMPLETION_REPORT.md`、`docs/BATCH39_TEST_VERIFICATION_REPORT.md`、`docs/BATCH40_ROADMAP.md`。

> **2026-12-29 BATCH-38 更新（已按用户授权本地提交并重新冻结，不 push）**：全量质量门禁已复验为 **919 passed / 0 skipped / 222 文件**、core/生产包 mypy **0 errors / 0 files**、audit mypy 8 文件；依赖锁更新为 **21 包**（新增 `protobuf==6.33.6`，仅 `messages/` 可选依赖）。新增 `common/` 公共基础组件层（线程池/进程池/有锁与 SPSC 队列/时间/脱敏，零业务、仅 stdlib）与 `messages/` ProtoBuf 协议真源（行情快照/交易指令/监控状态/统一信封 + `codec.py` 确定性 fail-loud 校验）；JobRunner 复用固定有界线程池，`/api/v1/jobs` 与 `/api/v1/workers` 暴露池状态；`tests/audit/common.py` 重命名为 `audit_common.py` 避免与顶层 `common/` 冲突。已按用户 2026-12-29 授权本地提交并重新生成 SBOM/制品/签名且验签/验真通过（不 push，旧 BATCH-37 制品归档 `archive/94b071e/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准），工作树干净；既有 JSON/HTTP/Redis/NNG 协议尚未迁移到 ProtoBuf（登记 `M-P2-02`）；真实 CI/集群/掉电/现场核查仍为外部门禁，整体仍 **NO-GO**。BATCH-38 收尾（提交/重冻结）已完成，下一步按执行计划 §4.13 推进 **BATCH-39**（`M-06/M-08`、`O-01`，可提前 `P-06`/`F-06`）。

---

## 1. 快速开始

### 环境要求

- Python 3.10+（引擎核心只用 stdlib，无第三方依赖）
- 可选：Redis Consumer 需要 `pip install redis`
- 可选：NNG Consumer 需要 `pip install pynng`

### 三种启动方式

```bash
# 方式 1：最简单（引擎入口，自动发现 tasks/ 下所有任务）
cd /opt/plugins/task_engine && python run.py
# 等价写法（包模式，推荐脚本/服务里用）：PYTHONPATH=/opt/plugins python -m task_engine.run
# 默认监听 http://127.0.0.1:8765/status

# 方式 2：显式构造所有 8 种任务（推荐用来学习）
python examples/demo.py              # 手动构造模式
python examples/demo.py --auto       # 自动发现模式
# Health: http://127.0.0.1:8765/status
# API:    http://127.0.0.1:8766/api/v1/

# 方式 3：跑一轮就退出（验证用）
python run.py --once
python examples/demo.py --once

# 辅助工具
python run.py --list-services   # 打印发现到的所有任务
python scripts/monitor.py      # 另开终端，2 秒刷新一次状态面板
```

### 一键冒烟测试

```bash
cd task_engine && make test
# 或
python tests/test_engine_smoke.py
# 预期输出：8/8 PASSED
```

---

## 2. 架构总览

### 分层架构

```
┌─────────────────────────────────────────────────────────┐
│                     入口层                              │
│  run.py  cli.py  examples/demo.py  scripts/monitor.py   │
│  负责：自动发现 / 依赖准备 / HealthServer / APIServer    │
│  不写业务逻辑，只做 orchestration                        │
├─────────────────────────────────────────────────────────┤
│                     核心层（core/）                     │
│  base.py        ThreadService 基类 + 守护线程循环        │
│  registry.py    discover_services + construct_service   │
│  events.py      通用事件总线（重放 / 合并 / Gap）       │
│  extensions.py  扩展契约 + 路由表                       │
│  job_queue.py   持久队列（租约 / 重试 / 死信）          │
│  零外部依赖！全用 stdlib（threading/importlib）         │
├─────────────────────────────────────────────────────────┤
│                 网络接口层（network/）                  │
│  transport.py   RunRequest/RunResult + dispatch 统一入口│
│  http/health.py HealthServer HTTP 监控（4 端点）        │
│  http/api_server.py APIServer REST 管理（7 端点）       │
├─────────────────────────────────────────────────────────┤
│                     任务层（tasks/）                     │
│  counter_task.py     最简模板                            │
│  weather_task.py     依赖注入 + 模拟异常                │
│  file_watcher.py     时段感知动态频率                    │
│  network_task.py     ThreadPoolExecutor 并发请求         │
│  file_io_task.py     JSONL + 轮转 + 跨平台文件锁        │
│  timed_task.py       cron-like / 固定间隔               │
│  long_running_task.py  multiprocessing 隔离 GIL         │
│  image_task.py       纯 stdlib PNG 编码器               │
│  redis_consumer.py   可选：Redis Stream Consumer         │
│  nng_consumer.py     可选：NNG PubSub Consumer          │
└─────────────────────────────────────────────────────────┘
```

> 上图是分层视图（入口层 / 核心层 / 网络接口层 / 任务层）。`core/` 只放生命周期、调度、事件、扩展与持久队列等纯逻辑；可复用基础组件（线程池/进程池/队列/时间/脱敏）统一归入 `common/`；跨模块/跨进程消息协议统一归入 `messages/`（ProtoBuf `.proto` 单一真源）；HTTP 与 Transport 归入 `network/`；具体业务放在 `business/`（如 `business/trading`），通过 `--extension` 挂载，不进入任务层 `tasks/`。`common/` 不依赖其他引擎层；`core/` 与 `network/` 都不允许出现具体业务标识或反向依赖业务包，分别由 `tests/test_core_purity.py` 与 `tests/test_common_messages.py` 守护边界。

### 核心组件职责表

| 组件 | 文件 | 关键类/函数 | 对外接口 |
|------|------|-------------|----------|
| ThreadService | `core/base.py` | `class ThreadService` | `start()`, `stop()`, `alive`, `snapshot()`, `run_once()` [抽象], `idle_seconds()` |
| 自动发现 | `core/registry.py` | `discover_services()`, `construct_service()` | 返回 `list[ServiceDescriptor]`；反射匹配构造器参数 |
| HealthServer | `network/http/health.py` | `class HealthServer` | HTTP `/health`, `/status`, `/ready`, `/metrics` |
| APIServer | `network/http/api_server.py` | `class APIServer` | REST `/api/v1/*` 11 端点（含 services pause/resume/terminate + tasks 子端点） |
| Transport | `network/transport.py` | `RunRequest`, `RunResult`, `dispatch()` | 统一收敛 HTTP/Redis/NNG 三种入口 |
| EventBus | `core/events.py` | `EventBus`, `Topic`, `Subscription`, `Batch`, `Gap` | `register_topic/publish/subscribe`，支持重放与按 key 合并 |
| Extension | `core/extensions.py` | `Extension`, `ExtensionContext`, `RouteRegistry` | 业务扩展的 CLI / 路由 / 生命周期挂载点 |
| JobQueue | `core/job_queue.py` | 持久队列 API | 优先级、租约、重试、死信与崩溃恢复 |
| 公共基础组件 | `common/` | `BoundedDaemonThreadPool`, `BoundedProcessPool`, `LockedQueue`, `SPSCQueue`, `redact`, `StructuredFormatter`, `request_log_context` | 线程池、进程池、队列、时间、脱敏与 request_id/结构化日志上下文；仅 stdlib |
| 消息协议 | `messages/` | `MarketSnapshot`, `TradingCommand`, `MonitorStatus`, `MessageEnvelope` | ProtoBuf 单一真源；`codec` 提供 deterministic 编解码与 fail-loud 校验 |
| 交易业务 | `business/trading/` | `TradingExtension`, `TradingRuntime` | `--extension task_engine.business.trading` 挂载，止盈止损与 tick/订单 SSE |

### 设计原则

| 原则 | 体现 |
|------|------|
| **零外部依赖** | core/ 与 common/ 全部只用 stdlib（threading/http/importlib/json/inspect）；messages/ 仅使用可选 protobuf（锁文件固定）；Consumer 可选装 |
| **daemon 线程 + graceful shutdown** | stop() 走 Event.set → wait 立即返回；stop_timeout 兜底；二次 Ctrl+C 强退 |
| **自动发现 + 反射注入** | 新增任务丢 .py 进 tasks/ 就生效；construct_service 只传构造器签名显式声明的参数 |
| **契约边界** | APIServer 只暴露 ThreadService 子类（不支持任意代码执行）；payload 限 1MB |
| **幂等** | POST /api/v1/services 按 name 幂等，重复提交返回 409 |
| **安全输入验证** | JSON 必须可解析；错误分 API 层（4xx）和任务执行层（200 + error 字段） |
| **Transport 统一入口** | HTTP handler / Redis Consumer / NNG Consumer 最终都调 dispatch()，不重复造轮子 |

---

## 3. 核心概念详解

### 3.1 ThreadService 生命周期

```
  start()                _loop()                       run_once()         idle_seconds()       stop()
  ────────               ────────                       ─────────          ──────────────       ────────
  清 stop_event          while not stop_event           │                  │                    set stop_event
  起 daemon 线程         try:                          │                  │                    join(stop_timeout)
  日志 "started"           run_once()                 │←─────────────────┘←─────────────────── 日志 "stopped"
                              │                         成功→run_count++   Event.wait(delay)
                              │                         异常→error_count++   │
                              │                         连续错误计数+1        │ stop_event 触发
                              │                         delay = backoff      └─→ wait 立即返回
                              │                                              下一轮循环检查 stop_event
```

**时序详解**：

1. `start()` 清除 `_stop_event`，起一个 daemon `threading.Thread(target=_loop)`
2. `_loop()` 进入主循环，检查 `_stop_event.is_set()`
3. 调 `run_once()` — 子类必须实现
4. 成功：`run_count++`；失败：`error_count++` + 连续错误计数累加
5. 调 `idle_seconds()` 计算 delay（可动态返回，见 FileWatcherTask 示例）
6. 如果连续错误计数 > 0，应用指数退避：`delay = min(delay × 2^n, max_backoff)`
7. `_stop_event.wait(delay)` — **不是 time.sleep！** 这意味着 stop() 触发 wait 立即返回
8. `stop()` 调 `_stop_event.set()` + `thread.join(stop_timeout)`；超时则放弃（daemon）

### 3.2 ThreadService 可调参数

```python
ThreadService(
    name="my_task",                    # 类属性，或构造器传；日志/监控用
    stop_timeout=10.0,                 # stop() 最多等多久（秒）
    max_backoff_seconds=30.0,          # 连续错误退避上限（秒）
    recovery_on_success=True,          # 成功后清零连续错误计数
)
```

### 3.3 自动发现 + 反射注入

引擎启动时调 `discover_services("task_engine.tasks")`：

```
pkgutil.iter_modules([tasks/])
    → 跳过 __init__ / 下划线开头文件
    → importlib.import_module 动态加载
    → inspect.isclass + issubclass(obj, ThreadService) 过滤
    → 去重 + 按 name 排序
    → 返回 list[ServiceDescriptor]
```

然后 `construct_service(descriptor, extra_deps={...})`：

```
inspect.signature(cls.__init__)
    → 遍历构造器参数（排除 self, name）
    → 只把 extra_deps 里**同名**的参数传进去
    → 不在构造器签名里的 deps 不会硬塞
```

**例子**：

```python
deps = {"weather_api": _MockWeatherAPI(), "my_cache": {...}}

class WeatherTask(ThreadService):
    def __init__(self, *, weather_api=None, **kwargs):
        ...  # ✅ 拿到 weather_api

class CounterTask(ThreadService):
    def __init__(self, **kwargs):
        ...  # ✅ 不拿 weather_api（构造器里没声明）
```

### 3.4 HealthServer — 四端点语义

| 端点 | 语义 | 响应示例 |
|------|------|----------|
| `GET /health` | 依赖连通性探针 | `{"status": "ok", "dependencies": {}}` |
| `GET /status` | 所有服务的 alive/runs/errors | `{"count": 3, "services": {"counter": {"alive": true, "runs": 5, "errors": 0}}}` |
| `GET /ready` | 就绪探针（process/services/nng/redis 四项检查） | `all=true → HTTP 200; 任一失败 → HTTP 503` |
| `GET /metrics` | Prometheus exposition 格式（手写，零依赖） | 4 组指标: `task_run_total`, `task_paused_gauge`, `task_errors_total`, `nng_control_connected` |

与 APIServer **职责分离**：HealthServer 只读、不支持写操作；APIServer 支持运行时动态注册/停止服务、执行一次性任务。

### 3.5 daemon 线程 + graceful shutdown

| 场景 | 行为 |
|------|------|
| `stop()` 被调用 | `_stop_event.set()` → `_loop` 里的 `Event.wait(delay)` 立即返回 → 检查 stop_event → 退出循环 |
| stop_timeout 内未退出 | `thread.join(10.0)` 返回 False → 日志警告 → daemon 线程被进程退出时自动放弃 |
| 二次 Ctrl+C | 强制 `sys.exit(1)` — 适合 run_once 有阻塞 IO 不想等的情况 |
| 优雅退出 | 先停所有 Service → 停 HealthServer → 打印最终 status JSON |

### 3.6 NngControlTask 控制面

NngControlTask 是 `runner_new.py` 的**唯一外部控制通道**，通过 NNG REP + PUB 双 socket 提供实时控制与事件广播。

**REP socket（同步请求-响应）** 命令表：

| 命令 | 鉴权 | 说明 | 返回 |
|------|------|------|------|
| `heartbeat` | **免鉴权** | 存活探针 — 必须在 `task_manager is None` check **之前**返回，保证未初始化阶段也能回应 | `{"ok": true, "alive": true}` |
| `list` | 需鉴权 | 列出所有服务 snapshot | `{"ok": true, "services": [...]}` |
| `pause` | 需鉴权 | 暂停所有服务的循环（不 stop） | `{"ok": true}` |
| `resume` | 需鉴权 | 恢复被 pause 的服务 | `{"ok": true}` |
| `term` | 需鉴权 | 请求引擎优雅退出 | `{"ok": true}` + 进程信号 |
| `query` | 需鉴权 | 查单个服务状态 | `{"ok": true, "service": {...}}` 或 404 |

**PUB socket（异步广播）** 事件：

| 事件 | 触发时机 | payload |
|------|---------|---------|
| `state_change` | 任意服务 run_once 完成（成功或失败） | `{"name": "...", "runs": N, "errors": M, "last_result": {...}}` |
| `service_state_change` | 服务 pause/resume/start/stop | `{"name": "...", "action": "pause|resume|start|stop"}` |
| `engine_stop` | runner 收到 SIGTERM / Ctrl+C | `{"reason": "signal|manual", "timestamp": "..."}` |

**鉴权机制**：构造器接收 `auth_token` 参数，空字符串表示**跳过鉴权**（开发态兼容）。所有非 heartbeat 命令必须在请求 JSON 里带 `"auth"` 或 `"auth_token"` 字段（两种字段名都已兼容），否则返回 `{"status": "error", "data": {"code": "AUTH_FAILED"}}`。

**安全设计**：`dispatch()` 内部异常**禁止** `str(exc)` 暴露内部信息，只返回固定的 `"error": "INTERNAL_ERROR"` 代码。调试时看 runner 日志。

```python
# runner_new.py 中构造
ctrl = NngControlTask(
    task_manager=None,        # 构造时还没有
    auth_token=os.environ.get("SS_CTRL_TOKEN", ""),
    rep_bind="tcp://127.0.0.1:15590",
    pub_bind="tcp://127.0.0.1:15591",
)
# ... 之后构造完 TaskManager 反向注入
ctrl._task_manager = task_manager
```

### 3.7 snapshot() deep copy + idle guard

**竞态修复（LO-HIGH-001）**：ThreadService.snapshot() 返回的 `last_result` 现在用 `copy.deepcopy()` 复制，防止 HealthServer / APIServer 读快照时与 run_once() 写 last_result 发生跨线程竞态。

```python
def snapshot(self) -> dict:
    with self._metrics_lock:
        return {
            "name": self.name,
            "alive": self.alive,
            "runs": self.run_count,
            "errors": self.error_count,
            "last_result": copy.deepcopy(self.last_result),  # ← 关键：deep copy
        }
```

**idle_seconds() 弹性保护（LO-HIGH-002）**：如果子类覆盖的 `idle_seconds()` 返回**负数**（bug 或异常边界条件），引擎会：

1. `error_count++`（记录一次错误）
2. `logger.warning("idle_seconds() returned negative: %s, clamping to 0.1", value)`
3. **clamp 到 0.1s（100ms）**，作为最小防 tight loop 阈值

这保证即使子类有 bug 返回 -1.0，引擎也不会空转死循环。

### 3.8 HealthServer /ready 四项扩展

`/ready` 端点现在执行 4 项独立检查，**任一失败即返回 HTTP 503**：

| 检查项 | 方法 | 失败含义 |
|--------|------|---------|
| `process` | 进程未收到退出信号（运行中） | 进程级故障 |
| `services` | 所有注册的 ThreadService `alive=True` | 至少一个服务线程挂了 |
| `nng` | NngControlTask REP socket 可响应 heartbeat | 控制面断连 |
| `redis` | `_RedisStore.ping()` 真实 TCP PING（2s timeout + auto reset） | Redis 连接断 |

HealthServer 构造器新增 `nng_ctrl` 和 `redis_client` 注入参数，用于上述检查。不注入则跳过对应项（视为通过）。

```python
HealthServer(
    services=[...],
    nng_ctrl=ctrl,              # ← NNG alive 检查
    redis_client=redis_store,    # ← 真实 .ping()
    port=8765,
)
```

`/metrics` 端点手写 Prometheus exposition 格式，零第三方依赖：

```
# HELP task_run_total Total run_once() successful executions
# TYPE task_run_total counter
task_run_total{name="counter"} 42
task_run_total{name="weather"} 17
# HELP task_errors_total Total run_once() failures
# TYPE task_errors_total counter
task_errors_total{name="counter"} 0
# HELP task_paused_gauge Current pause state (1=paused, 0=running)
# TYPE task_paused_gauge gauge
task_paused_gauge{name="weather"} 0
# HELP nng_control_connected Whether NngControlTask is alive (1=connected)
# TYPE nng_control_connected gauge
nng_control_connected 1
```

---

## 4. 错误恢复与指数退避

### 退避公式

```
连续错误计数 n (n ∈ [1,5])
delay = min( max(idle_seconds(), 1.0) × 2^n , max_backoff_seconds )
```

| 连续错误数 | delay 倍率（×idle_seconds） | 实际 delay（以 idle=5s, max_backoff=30s 为例） |
|-----------|---------------------------|-----------------------------------------------|
| 0（正常） | 1× | 5s |
| 1 | 2× | 10s |
| 2 | 4× | 20s |
| 3 | 8× | 30s（触顶） |
| 4 | 16× | 30s（触顶） |
| 5 | 32× | 30s（触顶，n 封顶 5） |

### 场景 → 引擎行为对照表

| 场景 | 引擎行为 |
|------|---------|
| `run_once()` 抛异常 | `error_count++`，连续错误计数 +1，delay 应用指数退避 |
| 连续错误 | delay = min(delay × 2^n, max_backoff)，n∈[1,5] |
| 成功执行 | 连续错误计数清零（`recovery_on_success=True` 时） |
| `idle_seconds()` 自己抛异常 | **独立处理**：只计一次 error_count，delay 直接用 `max_backoff`，不并入退避计数 |
| `stop()` 信号 | `Event.set()` → `wait` 立即返回 → 不额外等 idle |
| 线程超时不退出 | daemon 线程被放弃，进程照退 |

### Event.wait vs time.sleep 的关键区别

```python
# ❌ 用 time.sleep —— stop() 要等 sleep 完才能检查
def _loop(self):
    time.sleep(self.idle_seconds())   # 被 stop_event 也不会立即醒

# ✅ 用 Event.wait —— stop() 触发 wait 立即返回
def _loop(self):
    self._stop_event.wait(delay)      # stop_event.set() → 立即返回
```

这是引擎能优雅停止的核心设计。

---

## 5. 8 种内建任务类型 + 2 种可选 Consumer

### 5.1 CounterTask — 最简模板

**适用场景**：从 0 开始写一个新任务。复制它改一改就能跑。

**文件**：`tasks/counter_task.py`
**idle**：2.0s

```python
# 最小可运行版本
from task_engine import ThreadService

class MyTask(ThreadService):
    name = "my_task"

    def run_once(self):
        self.logger.info("doing work")
        self.last_result = {"status": "ok"}
```

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `counter_name` | str | `"default"` | 自定义标识（last_result 里用） |

---

### 5.2 WeatherTask — 依赖注入 + 模拟异常

**适用场景**：需要外部依赖（API Client / DB / Config）的任务；演示异常后指数退避。

**文件**：`tasks/weather_task.py`
**idle**：5.0s

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `weather_api` | 任意对象 | `None` | 注入的外部 API（`_MockWeatherAPI()` 可用于测试） |
| `city` | str | `"beijing"` | 查询哪个城市 |
| `simulate_flake` | bool | `True` | 30% 概率抛异常，演示退避 |
| `flake_probability` | float | `0.3` | 模拟异常的概率 |

**使用示例**：

```python
from task_engine import construct_service, discover_services
from task_engine.tasks.weather_task import _MockWeatherAPI

deps = {"weather_api": _MockWeatherAPI()}
svc = construct_service(discover_services()[1], extra_deps=deps)
svc.start()
```

---

### 5.3 FileWatcherTask — 时段感知动态频率

**适用场景**：长时守护任务；需要在不同时段不同频率执行。

**文件**：`tasks/file_watcher.py`
**idle**：`dynamic` — 9:00–18:00 返回 1.0s，其余时段返回 30.0s

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `watch_path` | str | `"/tmp/example.txt"` | 监控哪个文件/目录 |

**核心逻辑**：`idle_seconds()` 返回值可以**每次 run 动态计算**，引擎每次循环都会重新调用。这是 ThreadService 的一个关键设计点。

---

### 5.4 NetworkTask — 并发网络请求 + 超时

**适用场景**：需要同时请求多个外部 URL；展示 ThreadPoolExecutor 并发保护。

**文件**：`tasks/network_task.py`
**idle**：6.0s
**零外部依赖**（只用 stdlib `concurrent.futures` + `urllib`）

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `urls` | list[str] | `["https://httpbin.org/get", "https://example.com"]` | 要请求的 URL 列表 |
| `request_timeout` | float | `2.0` | 单个请求超时（秒） |
| `simulate_flake` | bool | `True` | 30% 概率抛异常 |
| `flake_probability` | float | `0.3` | 模拟异常概率 |

**设计要点**：
- 模块级 `ThreadPoolExecutor` 避免每次 run_once 新建线程池
- `fut.result(timeout=...)` 兜底 — 防止某个 URL 卡住整个循环
- 类覆盖 `stop()` 来清理线程池（`_pool.shutdown(wait=False)`）

---

### 5.5 FileIOTask — JSONL 追加 + 轮转 + 跨平台文件锁

**适用场景**：需要保证原子写入磁盘日志；多进程/多实例安全。

**文件**：`tasks/file_io_task.py`
**idle**：3.0s
**零外部依赖**

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `log_dir` | str | `"./task_io_logs"` | 日志目录（自动创建） |
| `max_bytes` | int | `1_048_576`（1MB） | 文件轮转阈值 |

**跨平台文件锁实现**：

```python
# Windows → msvcrt.locking
# Unix    → fcntl.flock(LOCK_EX)
with _FileLock(self._lock_file):
    self._rotate_if_needed()
    with open(self._log_file, "a") as f:
        f.write(json.dumps(record) + "\n")
        f.flush()
        os.fsync(f.fileno())   # 保证物理写入
```

**轮转逻辑**：`events.jsonl` → 超 `max_bytes` → 删除旧 `events.log.1` → rename → 继续写 `events.jsonl`。

---

### 5.6 TimedTask — cron-like 定时 / 固定间隔两种模式

**适用场景**：定时触发的业务逻辑（每 5 分钟、每小时、每天凌晨）；简单心跳。

**文件**：`tasks/timed_task.py`
**idle**：`dynamic` — cron-like 模式返回"到下一个触发时刻的秒数"；固定间隔模式直接返回 interval

**Schedule 枚举**：

| 常量 | 值 | 含义 |
|------|----|------|
| `Schedule.EVERY_MINUTE` | `"every_minute"` | 整分钟触发 |
| `Schedule.EVERY_5_MINUTES` | `"every_5_minutes"` | :00, :05, :10, ... |
| `Schedule.HOURLY` | `"hourly"` | 整点（可用 minute_offset 偏移） |
| `Schedule.DAILY` | `"daily"` | 每天 00:00（可用 custom_hour 偏移） |

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `schedule` | str | `"every_minute"` | cron-like 模式下的触发频率 |
| `interval` | float \| None | `None` | 不为 None 时切换到固定间隔模式（**优先级高于 schedule**） |
| `custom_hour` | int | `0` | DAILY 模式指定小时 |
| `custom_minute` | int | `0` | DAILY 模式指定分钟 |
| `minute_offset` | int | `0` | HOURLY 模式指定分钟偏移 |
| `min_trigger_gap` | float | `5.0` | 历史兼容参数；窗口判重不再依赖该阈值 |
| `label` | str | `"timed"` | 标识（last_result / 日志里用） |
| `timezone` | str \| None | `None` | 显式时区（zoneinfo），处理 DST 跳过/重复；不传则本地 naive |
| `deadline_seconds` | float \| None | `None` | 窗口过期多久后不再执行（标为 skipped 并计数） |
| `misfire_policy` | str | `"collapse_to_latest"` | 错过窗口策略：`collapse_to_latest` / `skip` / `backfill` |
| `ledger_path` | str \| None | `None` | 持久窗口台账路径；不传则仅进程内去重（日志显式告警） |

**两种模式使用**：

```python
# cron-like — 每 5 分钟整触发
TimedTask(schedule=Schedule.EVERY_5_MINUTES, label="sync-db")

# 固定间隔 — 每 15 秒跑一次（永不停止）
TimedTask(interval=15.0, label="heartbeat")

# 每小时 :30 分
TimedTask(schedule=Schedule.HOURLY, minute_offset=30)

# 每天凌晨 3 点（显式时区 + 持久台账）
TimedTask(
    schedule=Schedule.DAILY,
    custom_hour=3,
    timezone="Asia/Shanghai",
    ledger_path="task_io_logs/schedule.db",
    misfire_policy="backfill",
    deadline_seconds=3600.0,
)
```

**窗口与防重复语义**：执行循环在调用 `run_once()` 前先检查是否到期。目标时点前只等待，不执行业务；ProcessService 的 60 秒最大唤醒间隔也只负责检查，不会触发额外执行。hourly/daily 启动时选择最近的未来窗口，不跳过尚未到达的当次窗口。

**持久窗口台账（BATCH-3A）**：传入 `ledger_path` 时，每个窗口以 `任务名/标签:窗口起点` 为稳定键登记到 SQLite 台账（`synchronous=FULL`）。窗口到期先 `begin_window` 登记，执行后 `complete_window` 落 `applied`；`applied` 后重投返回 `skipped=True, reason=already_applied`，不再执行。手动触发（直接调 `execute_once`）不登记台账，避免与窗口 fire_id 冲突。

**错过窗口策略**：
- `collapse_to_latest`（默认）：跳过旧窗口，只执行最近一个已到期窗口，并累计 `missed_windows`；旧窗口在台账中标为 `skipped`。
- `skip`：跳过所有错过窗口只执行当前，全部标为 `skipped`。
- `backfill`：逐个补跑所有错过窗口（每个独立幂等），然后执行当前窗口。

**deadline**：`deadline_seconds` 过期的窗口标为 `skipped` 并计数，不静默丢弃。

**时区/DST**：显式 `timezone` 时用 `zoneinfo` 处理 DST：跳过的窗口不产生 fire_id（通过 UTC 往返检测），重复的窗口以 UTC offset 区分。

`snapshot()["schedule"]` 提供 `next_fire_at`、`last_fire_id`、`missed_windows`、`skipped_windows`、`misfire_policy`、`time_basis` 和台账计数。

---

### 5.7 LongRunningTask — multiprocessing 隔离 GIL

**适用场景**：CPU 密集型计算任务。直接在 ThreadService 线程里跑会占住 GIL，饿死其他 IO 型线程。

**文件**：`tasks/long_running_task.py`
**idle**：15.0s
**零外部依赖**（只用 stdlib `multiprocessing`）

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `prime_limit` | int | `50000` | 计算 2..limit 之间的素数个数 |
| `process_timeout` | float | `20.0` | 子进程超时强杀（秒） |

**GIL 隔离原理**：

```python
def run_once(self):
    queue = mp.Queue()
    proc = mp.Process(target=_count_primes, args=(limit, queue))
    proc.start()
    proc.join(self._process_timeout)
    if proc.is_alive():
        proc.terminate()    # 超时强杀
        proc.join(1)
```

选择 daemon 线程 vs 子进程的判断标准：
- **IO 密集**（网络/文件/API 调用）→ Thread 足够，daemon 线程即可
- **CPU 密集**（数学计算、数据处理、图像处理）→ **必须用子进程**，否则阻塞其他线程

---

### 5.8 ImageTask — 纯 stdlib PNG 编码器

**适用场景**：需要动态生成图片但不想引入 Pillow/OpenCV；做监控仪表盘的可视化。

**文件**：`tasks/image_task.py`
**idle**：10.0s
**零外部依赖**（只用 stdlib `struct` / `zlib` / `base64`）

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `width` | int | `100` | PNG 宽度 |
| `height` | int | `100` | PNG 高度 |

**核心实现**：`_PngWriter` 自己拼 PNG 的 IHDR / IDAT / IEND chunk，`_generate_wave` 用正弦波生成彩色像素。每次 run_once 递增 `phase`，波形看起来会"动"起来。生成的 base64 存在 `last_result` 里，可被 `/api/v1/services/image` 端点直接查到。

---

### 5.9 RedisConsumerTask（可选）

**适用场景**：需要从 Redis Stream 接收任务请求，解耦任务生产者和执行者。

**文件**：`tasks/redis_consumer.py`
**前置条件**：`pip install redis`
**注意**：类属性 `name = ""` → discover_services 默认跳过，需要**显式构造并传 name**

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `redis_url` | str | `"redis://localhost:6379/0"` | Redis 连接 |
| `stream` | str | `"task_engine:run_requests"` | 请求 Stream 名称 |
| `group` | str | `"task-engine-grp"` | Consumer Group 名称 |
| `result_stream` | str | `"task_engine:results"` | 结果回写 Stream |
| `block_ms` | int | `3000` | 阻塞等待超时（毫秒） |
| `max_messages_per_poll` | int | `10` | 每 poll 最多处理几条 |
| `journal_path` | str \| Path \| None | `None` | 持久 inbox 台账路径；不传则不做消费去重（启动告警） |

**inbox 去重（BATCH-2C）**：传入 `journal_path` 时，每条消息以 `流名/组名:request_id` 为稳定键登记；
执行成功先落「已应用 + 结果快照」再写结果流、最后 `XACK`。结果 `XADD` 失败或 `XACK` 失败会保留 PENDING，
重投时命中 `applied` 只重放结果、不再执行任务。语义仍是 at-least-once：崩溃在“副作用已发生、尚未登记已应用”
之间时仍可能再执行一次，需要下游自带幂等键。

**使用**：

```python
# examples/demo.py 里自动根据 --redis-url 启用
python examples/demo.py --redis-url redis://localhost:6379/0

# 或手动构造
from task_engine.tasks.redis_consumer import RedisConsumerTask
svc = RedisConsumerTask(
    redis_url="redis://localhost:6379/0",
    name="redis_consumer",  # 必须显式传 name
)
services.append(svc)
svc.start()
```

**消息隔离设计**：4 元组隔离（stream 名称 + group 名称 + consumer 实例名 + RunRequest Schema），保证其他系统往 Redis 里塞任务不会被这个引擎抢，反之亦然。

---

### 5.10 NngConsumerTask（可选）

**适用场景**：需要低延迟 P2P 消息传递、最新快照广播，或明确允许丢失的远程任务快路径。NNG 直连少一跳，但不承担数据保存；需要可靠投递、离线补收或重放时选择 Redis Stream。

**文件**：`tasks/nng_consumer.py`
**前置条件**：`pip install pynng`
**注意**：类属性 `name = ""` → discover_services 默认跳过，需要**显式构造并传 name**

**参数表**：

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `bind_url` | str | `None` | bind 地址（与 connect_url 二选一） |
| `connect_url` | str | `None` | connect 地址 |
| `topic` | str | `"task_engine.run_requests"` | SUB 模式下订阅的 topic |
| `socket_type` | str | `"pull"` | `"pull"` 或 `"sub"` |
| `recv_timeout_ms` | int | `3000` | recv 超时 |
| `result_pub_url` | str | `None` | 可选：结果通过 Pub socket 回传 |

**两种 socket 模式**：
- **pull（默认）**：引擎是 Pull socket，生产者 PUSH 进来 → 有传输背压，但**不持久化、无业务 ACK**，进程退出后在途消息可丢失
- **sub**：引擎是 Sub socket，生产者 PUB 广播 → 简单但无 ACK、可能丢消息，只适合最新快照或允许丢失的通知

---

## 6. Transport 消息驱动

### 为什么有 Transport 层？

HTTP handler、Redis Consumer、NNG Consumer 最终都要做同一件事：**加载任务类 → 实例化 → 执行 run_once() → 返回结果**。如果每个入口各自实现一遍 importlib + 反射实例化 + 异常处理，会导致：
1. 逻辑重复
2. 错误处理不一致
3. 新增入口时要重写一遍

Transport 层把这些收敛到一个地方：`dispatch(RunRequest)`。

### RunRequest Schema

三种 Transport 入口的消息统一为以下 JSON 格式：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `class` | str | ✅ | 完整类路径 `"pkg.mod.ClassName"` |
| `kwargs` | object | ❌ | 传给类构造器的参数，默认 `{}` |
| `request_id` | str | ❌ | 唯一标识，结果回传时用 |
| `reply_to` | object | ❌ | 结果回传目标 `{"redis_stream": "..."}` 或 `{"nng_url": "..."}` |

**从 dict 构造**：

```python
from task_engine.network.transport import RunRequest

req = RunRequest.from_dict({
    "class": "task_engine.tasks.network_task.NetworkTask",
    "kwargs": {"urls": ["https://example.com"], "simulate_flake": False},
    "request_id": "abc-123"
})
```

### RunResult Schema

| 字段 | 类型 | 说明 |
|------|------|------|
| `request_id` | str \| None | 对应请求 |
| `status` | str | `"done"` 或 `"error"` |
| `result` | any | `run_once()` 的返回值 |
| `error` | str | 异常消息（error 时） |
| `error_type` | str | 异常类名（error 时） |

### dispatch() 统一入口

```python
from task_engine.network.transport import dispatch, RunRequest, RunResult

result: RunResult = dispatch(req)
# 内部：load_task_class → cls(**kwargs) → instance.run_once() → RunResult
```

### 三种 Transport 入口对照

| 入口 | 消息来源 | 配置 | 可靠性 | 适用场景 |
|------|---------|------|--------|---------|
| **HTTP** | APIServer POST `/api/v1/run` | 纯 stdlib | 同步请求-响应 | 内部 API 调用、前端按钮触发 |
| **Redis Stream** | `task_engine:run_requests` Consumer Group | `pip install redis` | 可恢复、at-least-once（XREADGROUP + XACK） | 可靠任务、结果缓冲、跨进程/跨服务解耦、离线补收 |
| **NNG PULL / SUB** | PULL / SUB socket | `pip install pynng` | 均无持久化；PULL 仅有传输背压，SUB 无 ACK | 低延迟 P2P、最新快照、高频广播、允许丢失的快路径 |

长期选型约束见[长期设计目标与开发准则](design-guidelines.md)：实时通信使用 NNG；数据保存与可靠投递使用 Redis Stream；长期任务状态保留 SQLite；全量历史行情进入专门归档存储。

---

## 7. APIServer REST API 契约

APIServer 提供 **11 个端点**，分为两类语义：

### 语义 A — 长期服务管理

`services` 列表里的 ThreadService 实例会在后台持续运行（周期性 run_once）。

| 方法 | 路径 | 说明 | 错误码 |
|------|------|------|--------|
| GET | `/api/v1/services` | 列出所有运行中服务 | — |
| GET | `/api/v1/services/{name}` | 查询单个服务状态 + last_result | 404 不存在 |
| POST | `/api/v1/services` | 动态注册并启动一个预定义任务类 | **201** 创建成功, 400 参数错误, 401 鉴权失败, 409 同名已存在 |
| POST | `/api/v1/services/{name}/pause` | 暂停服务（鉴权） | 200/404/401 |
| POST | `/api/v1/services/{name}/resume` | 恢复服务（鉴权） | 200/404/401 |
| POST | `/api/v1/services/{name}/terminate` | 停止并移除（鉴权） | 200/404/401 |
| DELETE | `/api/v1/services/{name}` | 等价于 terminate | 200/404/401 |

### 语义 B — 一次性请求-响应

请求后执行 run_once() 一次（不进入长期运行列表），异步返回 task_id，客户端轮询查结果。

| 方法 | 路径 | 说明 | 错误码 |
|------|------|------|--------|
| POST | `/api/v1/run` | 异步执行一次 run_once，返回 task_id | 400/404/202 |
| GET | `/api/v1/run/{task_id}` | 查询一次性任务的执行结果 | 404 不存在 |

### 其他

| 方法 | 路径 | 说明 |
|------|------|------|
| GET | `/api/v1/task-types` | 列出引擎可用的所有 ThreadService 子类 |
| GET | `/api/v1/tasks` | TaskManager 列出最近一次性任务（默认不含终态） |
| GET | `/api/v1/tasks/{task_id}` | 查询一次性任务的状态/结果 |
| GET | `/api/v1/` 或 `/api` | API 发现入口（列出所有端点） |

---

### 请求/响应示例（curl 可直接执行）

假设 examples/demo.py 已启动，APIServer 在 `http://127.0.0.1:8766`。

**① 注册一个 NetworkTask 服务**

```bash
curl -s -X POST http://127.0.0.1:8766/api/v1/services \
    -H 'Content-Type: application/json' \
    -d '{
        "class": "task_engine.tasks.network_task.NetworkTask",
        "name": "demo-network",
        "kwargs": {"urls": ["https://example.com"], "simulate_flake": false}
      }' | python3 -m json.tool
```

```json
{
  "status": "started",
  "name": "demo-network",
  "class": "task_engine.tasks.network_task.NetworkTask",
  "services_count": 9
}
```

**② 执行一次性 CounterTask.run_once()**

```bash
curl -s -X POST http://127.0.0.1:8766/api/v1/run \
    -H 'Content-Type: application/json' \
    -d '{"class": "task_engine.tasks.counter_task.CounterTask",
         "kwargs": {"counter_name": "quick-test"}}' | python3 -m json.tool
```

```json
{
  "task_id": "a1b2c3d4-...",
  "status": "pending",
  "label": "class:CounterTask",
  "hint": "GET /api/v1/run/{task_id} for result"
}
```

**③ 查询执行结果**

```bash
curl -s http://127.0.0.1:8766/api/v1/run/a1b2c3d4-... | python3 -m json.tool
```

```json
{
  "task_id": "a1b2c3d4-...",
  "label": "class:CounterTask",
  "status": "done",
  "result": null,
  "error": null,
  "started_at": "2026-12-01T10:30:00Z",
  "finished_at": "2026-12-01T10:30:00Z"
}
```

**④ 列出所有运行中服务**

```bash
curl -s http://127.0.0.1:8766/api/v1/services | python3 -m json.tool
```

**⑤ 列出可用任务类型**

```bash
curl -s http://127.0.0.1:8766/api/v1/task-types | python3 -m json.tool
```

**⑥ 删除（停止并移除）一个服务**

```bash
curl -s -X DELETE http://127.0.0.1:8766/api/v1/services/demo-network
```

### 幂等性与安全边界

- **幂等**：`POST /api/v1/services` 按 `name` 幂等，重复提交同名返回 **HTTP 409**
- **Payload 上限**：1MB（`_MAX_PAYLOAD = 1_048_576`）
- **输入验证**：JSON 必须可解析；`kwargs` 必须是 object 类型
- **任务执行错误 ≠ HTTP 错误**：`run_once()` 抛异常返回 **HTTP 200** + `result.error` 字段；只有 API 层错误（malformed JSON / 未知类）才返回 4xx
- **安全边界**：只允许注册 **预加载模块里的 ThreadService 子类**（`preload_modules=["task_engine.tasks"]`）；不支持任意代码执行

### 7.1 APIServer 鉴权（Phase 3 新增）

Phase 3 为 **所有 state-changing 端点**（POST / DELETE）增加了鉴权保护。

**需要鉴权的端点**：

| 方法 | 路径 | 语义 |
|------|------|------|
| POST | `/api/v1/services` | 动态注册服务 |
| DELETE | `/api/v1/services/{name}` | 停止移除服务 |
| POST | `/api/v1/run` | 一次性执行 |

**不需要鉴权的端点**：所有 GET 端点（读操作）、`/api/v1/task-types`、根路径 `/api/v1/`

**鉴权头**（二选一）：

| Header | 格式 |
|--------|------|
| `X-API-Token` | `X-API-Token: <token>` |
| `Authorization` | `Authorization: Bearer <token>` |

**无鉴权响应**：
```json
HTTP/1.1 401 Unauthorized
{"error": "authentication required"}
```

**构造器配置**：
```python
APIServer(
    auth_token="my-secret-token",   # 空字符串 → 跳过鉴权（开发态兼容）
    preload_modules=["task_engine.tasks"],
    services={},
)
```

**安全边界**：动态 import allowlist 机制 — 即使通过鉴权，也**只允许注册 `preload_modules` 里的 ThreadService 子类**。攻击者拿到 token 也无法注册任意 Python 类执行任意代码。

---

## 8. 从 stock_services 正式版迁移对照

task_engine 是 stock_services 任务引擎的**独立可运行副本**，核心逻辑完全一致，只是剥离了 MySQL/Redis/Tushare 等外部依赖。

### 核心文件对照表

| 能力 | task_engine（sample） | stock_services（正式版） |
|------|----------------------|-------------------------|
| ThreadService 基类 | `core/base.py` | `stock_services/services/base.py` |
| 自动发现 + 反射注入 | `core/registry.py` | `stock_services/services/registry.py` |
| HealthServer 监控 | `network/http/health.py` | `stock_services/health.py` |
| APIServer REST 管理 | `network/http/api_server.py` | `stock_services/api_server.py`（如有） |
| Transport 消息驱动 | `network/transport.py` | `stock_services/core/transport.py`（如有） |
| 引擎入口 runner | `run.py` | `stock_services/runner.py` |
| 配置 | 无（sample 硬编码） | `stock_services/config.py` |
| DB 封装 | 无 | `stock_services/db.py`（SQLAlchemy） |
| Redis 封装 | 无 | `stock_services/redis_store.py` |

### 依赖注入对照表

| 注入项 | task_engine（sample） | stock_services（正式版） | 说明 |
|--------|----------------------|-------------------------|------|
| `weather_api` | ✅ sample 用 `_MockWeatherAPI()` | — | sample 专属，演示依赖注入 |
| `db` | ❌ | ✅ SQLAlchemy Database | 正式版持久化依赖 |
| `snapshots` | ❌ | ✅ Redis SnapshotStore | L2 行情快照存储 |
| `outputs` | ❌ | ✅ Redis OutputStore | 策略输出缓存 |
| `calendar` | ❌ | ✅ TradingCalendar | 交易时段判断 |
| `settings` | ❌ | ✅ Settings 单例 | frozen dataclass，从 config.toml 加载 |

正式版 runner 构造方式：
```python
construct_service(
    descriptor,
    db=db,
    snapshots=snapshots,
    outputs=outputs,
    calendar=calendar,
    settings=settings,
)
```

### 迁移检查清单

| 操作 | 注意事项 |
|------|---------|
| 从 sample → 正式版 | ① `run.py` 换成正式版 `runner.py`；② deps 池加 db/snapshots/outputs/calendar/settings；③ 任务类 `__init__` 显式声明需要的额外依赖 |
| 从正式版 → sample | ① 把 `stock_services/services/base.py` 里的 ThreadService 核心逻辑抽出来；② 任务类 `__init__` 里去掉 db/snapshots/outputs/calendar/settings 参数（或用 `**kwargs`）；③ 配置逻辑移到外部 |
| 新增任务 | sample 版：丢 .py 进 `tasks/` + 设 `name` 类属性 ✅；正式版：额外在 `__init__` 里声明需要哪些 deps |

### 8.1 runner_new.py — Phase 3 组装版入口

> ⚠️ **历史章节**：`runner_new.py` 已不在本仓库。当前唯一的生产入口是
> `python -m task_engine.run`（包模式）或 `python run.py`（脚本模式），
> 依赖注入走 `core/registry.py` 与 `config/engine.json`。本节仅保留当时的
> 演进背景，不要照此部署。

`runner_new.py` 是 Phase 1-2 演进出来的**临时但完整**的引擎组装入口，用于验证 stock_services 正式版的完整依赖链路。它在 sample `run.py` 的基础上增加了：NngControlTask 控制面、Redis/MySQL 依赖注入、配置加载、bridge.py 路径 B。

**启动流程**：

```
runner_new.py main()
  → argparse 解析 --auth-token / --health-port / ...
  → SS_CTRL_TOKEN env fallback
  → discover_stock_services() 扫描 stock_services/services/
  → 构造依赖池: db, redis_store, snapshots, outputs, calendar, settings
  → NngControlTask(task_manager=None)         # 先构造控制面
  → construct_service 每个任务 → 注入 deps
  → TaskManager(services=[...])               # 再构造管理器
  → ctrl._task_manager = tm                   # ← 反向注入控制面
  → HealthServer(services, nng_ctrl=ctrl, redis_client=redis_store)
  → APIServer(services, auth_token=auth_token)
  → tm.start_all() + HealthServer.start() + APIServer.start()
  → SIGTERM/Ctrl+C → tm.stop_all() + ctrl.stop() + graceful shutdown
```

**auth_token 传递路径**：

```bash
# 方式 1：CLI 参数（优先）
python runner_new.py --auth-token "my-prod-token"

# 方式 2：环境变量（fallback）
export SS_CTRL_TOKEN="my-prod-token"
python runner_new.py

# 方式 3：空串 → 跳过鉴权（开发态）
python runner_new.py --auth-token ""
```

**反向注入模式** — NngControlTask 构造时还没有 TaskManager：

```python
# Phase 3 组装顺序
ctrl = NngControlTask(task_manager=None, auth_token=auth_token)
# ... discover + construct all services ...
tm = TaskManager(services=constructed_services)
ctrl._task_manager = tm    # ← 反向注入，dispatch() 才能工作
```

这是因为 NngControlTask 需要 TaskManager 的 `pause_all()` / `resume_all()` / `list_services()` 方法，但 TaskManager 又需要注入 Services，所以形成一个"先造壳 → 后注入"的循环依赖解。

---

## 9. 测试矩阵与测试方法

### 4 套测试套件覆盖范围

| 测试文件 | 覆盖范围 | 运行方式 |
|---------|---------|---------|
| `tests/test_engine_smoke.py` | **8 项冒烟**：服务发现、CLI 输出、反射注入、ThreadService 默认参数、生命周期、HealthServer 4 端点、run.py --once、compileall + import 签名 | `make test` 或 `python tests/test_engine_smoke.py` |
| `tests/test_engine_comprehensive.py` | **5 种任务综合 + 全引擎并发**：NetworkTask（mock HTTP server）、FileIOTask、TimedTask、LongRunningTask（子进程隔离验证）、ImageTask（纯 stdlib PNG 验证）、全引擎并发（discover → construct → start → 验证 alive → stop） | `python tests/test_engine_comprehensive.py` |
| `tests/test_api_server.py` | **APIServer 端点测试**：POST/GET/DELETE services、一次性 run、task-types 枚举、幂等 409、错误码 | `python tests/test_api_server.py` |
| `tests/test_transport.py` | **Transport 层测试**：RunRequest/RunResult from_dict/to_dict、dispatch 成功/ClassNotFound/BadKwargs/异常 | `python tests/test_transport.py` |

### 快速验证

```bash
# 1. 冒烟测试（必过）
make test
# 预期：8/8 PASSED

# 2. 跑一轮 engine + examples/demo.py
python run.py --once
# 预期：所有服务启动 → 日志输出 → 最终 status JSON

# 3. 启动 demo + 另开终端 curl API
python examples/demo.py           # 终端 1
curl http://127.0.0.1:8765/status   # 终端 2
# 预期：返回 alive=true + runs>0 的状态 JSON

# 4. compileall 验证语法
python -m compileall core/ tasks/
```

### 9.5 使用教程案例（tests/examples.py）

除了 demo.py（端到端验证脚本）和 smoke_test_round3.py（压力冒烟）之外，
`task_engine/tests/examples.py` 是**面向开发者的自包含可运行教程** — 7 个独立函数，
覆盖任务引擎全部核心场景，每个函数带详细中文注释和 print 输出分隔符。

#### 运行方式

```bash
# 一次性跑全部 7 个案例（推荐第一次这样跑）
cd /opt/plugins
PYTHONPATH=. python task_engine/tests/examples.py

# 单独运行某个案例（复制 import 进自己脚本）
python -c "
import sys; sys.path.insert(0, '/opt/plugins')
from task_engine.tests.examples import case_1_basic_thread_service
case_1_basic_thread_service()
"
```

**依赖说明**: 案例 1-6 纯 task_engine 内核，**不需要 MySQL/Redis**，任何能 import task_engine 的环境都能跑。
案例 7（runner_new.py 完整组装）需要有 MySQL + Redis + pynng。

#### 7 个案例覆盖

| # | 函数 | 场景 | 关键技术 |
|---|------|------|---------|
| 1 | `case_1_basic_thread_service` | ThreadService 最小模板 | run_once / idle_seconds / start / stop / snapshot |
| 2 | `case_2_api_server_run_once` | APIServer POST /api/v1/run 异步调度 | task_id + polling /api/v1/run/{id} |
| 3 | `case_3_health_server_monitoring` | HealthServer 四端点监控 | /status /ready /metrics 4 组指标 |
| 4 | `case_4_error_retry_and_backoff` | 指数退避 + 成功恢复 | consecutive_errors / max_backoff_seconds / error_count 清零 |
| 5 | `case_5_transport_dispatch` | Transport dispatch 统一入口 | RunRequest Schema / 动态 import allowlist / RunResult |
| 6 | `case_6_batch_concurrent_services` | 批量并发 ThreadService | discover_stock_services / 10 workers × 5s TPS |
| 7 | `case_7_runner_new_integration` | runner_new.py 完整组装 | bridge.py 路径 B + auth_token 鉴权 + SIGTERM 2.7s 优雅退出 |

#### 典型输出

```
============================================================
  📋 案例执行汇总
============================================================
  ✅ case_1_basic_thread_service              → OK
  ✅ case_2_api_server_run_once               → OK
  ✅ case_3_health_server_monitoring          → OK
  ✅ case_4_error_retry_and_backoff           → OK
  ✅ case_5_transport_dispatch                → OK
  ✅ case_6_batch_concurrent_services         → OK
  ✅ case_7_runner_new_integration            → OK

  7/7 passed  →  🎉 ALL PASS
```

#### 与其他测试脚本的关系

| 脚本 | 定位 | 覆盖 | 是否需要 MySQL/Redis |
|------|------|------|----------------------|
| `examples/demo.py --verify` | 官方回归门禁 | 12 条既定路径 | ✅ 需要 |
| `tests/examples.py` | **开发者教程** | 7 场景 + 详细注释 | 案例 7 才需要 |
| `smoke_test_round3.py` | 压力冒烟 + 安全验证 | 19 检查项 + TPS + auth_token | ✅ 需要 |
| `tests/test_task_manager.py` | TaskManager 状态机 | 9 组迁移 + 并发 + PUB + cleanup | ✅ 核心门禁 |
| `tests/test_consumers_and_tasks.py` | Consumer + 8 种任务类型 | 32 项 mock + 真实 ThreadService run_once | ✅ 核心门禁 |

#### 新手推荐路径

1. **先跑 `examples.py`** — 0 依赖即可上手，熟悉 ThreadService/HealthServer/APIServer 三件套
2. **再跑 `examples/demo.py --verify`** — 看官方端到端路径怎么连 MySQL/Redis/NNG
3. **最后跑 `smoke_test_round3.py`** — 准备部署前的压力/安全/长稳验证

---

## 10. 故障排查 / 最佳实践 / 常见陷阱

### 故障排查

| 现象 | 排查 |
|------|------|
| 服务启动后很快退出 | 看日志有没有 `run_once failed` — 可能是异常没 catch 导致连续错误 → 指数退避但线程没挂；检查 daemon 线程是否仍 alive |
| `discover_services()` 返回空 | ① tasks/ 下文件有没有 `name = "xxx"` 类属性；② 类是不是 ThreadService 的直接子类；③ 有没有 import 错误（包名不对） |
| 任务启动但不执行 | `curl /ready` 看服务是不是 alive；`curl /status` 看 runs/errors；如果 errors 在涨 → 指数退避中 |
| APIServer 503 | 至少有一个服务 `alive=false`，`/ready` 才会 503 |
| NNG / Redis Consumer 没启用 | 检查 `pip install redis` / `pip install pynng`；Consumer 类属性 `name=""` 会被 discover_services 跳过 |
| NNG REP 返回 AUTH_FAILED | 检查 `SS_CTRL_TOKEN` 环境变量或 `runner_new.py --auth-token` CLI 参数 — token 不匹配或未设置 |
| `/ready` checks.redis=false | 直接 kill Redis 看是否真 TCP PING 失败（不是假阳性缓存检查）；`_RedisStore.ping()` 走真实 socket，2s timeout |
| `runner_new.py` 启动后没 alive | 检查 TradingCalendar `work_windows` 格式 — 必须是 `'start/end'` 格式（如 `'09:30/15:00'`），非此格式会导致 calendar 初始化失败 |
| `idle_seconds returned negative` | 子类覆盖的 `idle_seconds()` 返回了负数（bug），引擎已 clamp 到 0.1s 防 tight loop — 修子类逻辑 |

### 调试技巧

```bash
# 实时看健康状态
watch -n 1 'curl -s http://127.0.0.1:8765/status | python3 -m json.tool'

# 快速测试 Transport dispatch 单次执行
python3 -c "
from task_engine.network.transport import dispatch, RunRequest
r = dispatch(RunRequest.from_dict({
    'class': 'task_engine.tasks.counter_task.CounterTask',
    'kwargs': {}
}))
print(r.to_dict())
"

# 测试 construct_service 参数匹配
python3 -c "
from task_engine import construct_service, discover_services
from task_engine.tasks.weather_task import _MockWeatherAPI
deps = {'weather_api': _MockWeatherAPI()}
for d in discover_services():
    print(f'{d.name}: {d.cls.__init__.__code__.co_varnames}')
"
```

### 最佳实践

1. **daemon vs Process 选择**：IO 密集（网络/文件/API）用 ThreadService；CPU 密集（计算/图像处理）必须 `multiprocessing.Process`，否则阻塞其他线程
2. **Transaction 时段判断**：覆盖 `idle_seconds()` — 交易时段内高频轮询，夜间返回大值减少唤醒
3. **文件锁处理**：跨平台兼容用 `msvcrt` (Windows) / `fcntl` (Unix)；单进程单实例不需要锁
4. **异常粒度**：`run_once()` 里 catch 住可预期的异常后 log + return，让引擎统计；不可恢复的异常让它自然抛出走指数退避
5. **覆盖 stop()**：需要清理线程池 / socket / 文件句柄时覆盖 `stop()`，先做清理再 `super().stop()`
6. **last_result**：每次 run_once 结束都设 `self.last_result = {...}` — HealthServer 和 APIServer 都会读到，方便监控

### 常见陷阱

| 问题 | 答 |
|------|----|
| 新增任务要改 run.py 吗？ | **不需要**。丢 .py 进 tasks/ + 设 name 类属性就行，discover_services 自动扫 |
| 多任务同名？ | registry 按 name 去重，先发现的保留；按文件名排序保证稳定 |
| run_once() 卡住不返回？ | daemon + stop_timeout=10s，进程照退。要彻底解决：用 `job_timeout_seconds` + threading.Timer |
| 依赖没声明但 deps 池里有？ | construct_service **只传构造器签名显式声明的参数**，不声明就硬塞不进去 |
| NNG/Redis Consumer 为什么 discover_services 找不到？ | 类属性 `name=""` 被跳过了，需要显式构造并传 `name="xxx_consumer"` |
| 加 config.toml 支持？ | 写 `load_config()` 读 TOML，构造时通过 `settings` 参数注入（正式版是 frozen dataclass） |
| 任务类型要新增大规模并行？ | Transport 层天然支持 — HTTP / Redis Stream / NNG 都是可水平扩展的入口 |

---

## 附录 A: ThreadService 构造器参数速查表

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `name` | str | `""`（类属性） | 服务标识；日志/监控/HealthServer key |
| `stop_timeout` | float | `10.0` | stop() 最长等多久（秒） |
| `max_backoff_seconds` | float | `30.0` | 连续错误指数退避上限（秒） |
| `recovery_on_success` | bool | `True` | 成功执行后清零连续错误计数 |

## 附录 B: APIServer 端点速查表

| 方法 | 路径 | 功能 | 错误码 |
|------|------|------|--------|
| GET | `/api/v1/services` | 列出运行中服务 | — |
| GET | `/api/v1/services/{name}` | 查单个服务状态 | 404 |
| POST | `/api/v1/services` | 动态注册启动 | 400/409 |
| DELETE | `/api/v1/services/{name}` | 停止移除 | 404 |
| POST | `/api/v1/run` | 一次性执行（异步，返回 task_id） | 400/404/202 |
| GET | `/api/v1/run/{task_id}` | 查一次性任务结果 | 404 |
| GET | `/api/v1/task-types` | 列出可用 ThreadService 子类 | — |

## 附录 C: HealthServer 端点速查表

| 方法 | 路径 | 功能 | HTTP 状态 |
|------|------|------|----------|
| GET | `/health` | 依赖连通性 | 200 |
| GET | `/status` | 所有服务 alive/runs/errors | 200 |
| GET | `/ready` | 综合就绪探针（process/services/nng/redis 四项） | 200（就绪）/ 503（未就绪） |
| GET | `/metrics` | Prometheus exposition 4 组指标 | 200 |

## 附录 D: Transport Schema 速查表

**RunRequest（入站）**

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `class` | str | ✅ | 完整类路径 `"pkg.mod.ClassName"` |
| `kwargs` | object | ❌ | 构造器参数，默认 `{}` |
| `request_id` | str | ❌ | 结果回传标识 |
| `reply_to` | object | ❌ | 结果回传目标 |

**RunResult（出站）**

| 字段 | 类型 | 说明 |
|------|------|------|
| `request_id` | str \| None | 对应请求 |
| `status` | str | `"done"` 或 `"error"` |
| `result` | any | `run_once()` 返回值 |
| `error` | str | 异常消息（error 时） |
| `error_type` | str | 异常类名（error 时） |

---

## 📝 开发日志 / Changelog

本文档记录 task_engine 模块的重要变更。**每次 core/ 或 Makefile 有 breaking change 时必须追加一条。**

### [2026-12-22] 目录结构重构（八类模块）

**触发**：`core/` 同时放着纯逻辑与 HTTP 协议实现，入口脚本散落在仓库根，文档与 Spec 混放，
新增文件时归属只能靠猜。按“核心 / 网络 / 文档 / 测试 / 脚本 / 任务实例 / 适配器 / 业务”八类重排。

| 变更 | 说明 |
|------|------|
| `core/api_server.py` → `network/http/api_server.py` | HTTP 接口归入网络层 |
| `core/health.py` → `network/http/health.py` | 健康 / 就绪 / 指标端点归入网络层 |
| `core/sse.py` → `network/http/sse.py` | SSE 帧输出归入网络层 |
| `core/transport.py` → `network/transport.py` | 协议无关执行入口独立成 `network/` |
| `adapter/` → `adapters/` | 适配器目录统一复数命名，logger 同步 `task_engine.adapters` |
| `demo.py` / `usecases.py` → `examples/` | 可运行示例集中，避免与测试混放 |
| `monitor.py` → `scripts/monitor.py` | 运维脚本集中 |
| `deploy/` → `scripts/deploy/` | 部署模板随脚本目录 |
| `specs/` → `docs/specs/` | 设计与报告归档随文档目录 |
| 新增 `docs/STRUCTURE.md` | 目录职责、依赖方向与新增文件落位规范 |
| 兼容性 | 不保留旧导入路径 shim；全仓引用（代码 / Makefile / 文档 / CI）同步更新 |
| 架构守护 | `test_core_purity.py` 扫描范围从 `core/` 扩到 `core/` + `network/` |

**影响**：`from task_engine.core.api_server|health|sse|transport import ...` 与
`task_engine.adapter` 失效，改用 `task_engine.network.*` 与 `task_engine.adapters.*`；
顶层 `from task_engine import APIServer, HealthServer, dispatch` 保持不变。

### [2026-12-21] 核心与业务分层重构

**触发**：`core/` 中混入行情/交易标识，新增业务类型必须改核心代码，无法满足“核心通用 + 业务扩展”的交付标准。

| 变更 | 说明 |
|------|------|
| `core/events.py` | 重写为通用事件总线：主题、单调 `seq`、重放、`conflate_key` 合并、显式 `Gap`；删除所有 tick/订单语义 |
| `core/extensions.py` | 新增 `Extension` 契约、`ExtensionContext`、`RouteRegistry`、`load_extensions` |
| `core/sse.py` | 新增通用 SSE 输出工具，业务 handler 自己持有循环 |
| `core/api_server.py` | 删除交易路由与 SSE 硬编码；新增扩展路由兜底（鉴权后、404 前） |
| `business/trading/` | 交易业务整体迁入，含规则模型、评估、Redis 行情、订单执行与 API |
| `run.py` | CLI 支持 `--extension module[:Class]`；扩展先加载再完整解析参数 |
| `tests/` | 新增 `test_events.py`、`test_extensions.py`、`test_core_purity.py`、`test_business_trading.py` |
| 依赖边界 | 核心仍只用 stdlib；交易扩展按需依赖 `redis`，核心不引入 |

**影响**：`task_engine.core.events` 的旧 tick/order 辅助函数移除；交易接口改为通过扩展启用。其余核心 API（ThreadService / APIServer / Transport）保持兼容。

### [2026-12-02] pynng 0.9.0 兼容性修复

**触发**：pip install pynng 0.9.0 后 nng_consumer.py import 失败、recv 签名变化、异常类名变化。

**改动点**（仅限 `tasks/nng_consumer.py`）：

| 变更 | 说明 |
|------|------|
| Import 三层 fallback | `try import pynng → try import nng → None`。pynng ≥ 0.9.0 模块名变了 |
| 移除 `recv(timeout=ms)` | pynng 0.9.0 的 recv 签名是 `recv(block=True)`，超时提前在 `__init__` 用 `sock.recv_timeout = ms` 设置 |
| 自适应 Timeout 异常 | `getattr(nng, "Timeout", getattr(nng, "SocketTimeout", TimeoutError))` — 新 pynng.exceptions.Timeout 不是标准 TimeoutError 子类 |

**影响**：向后兼容 pynng < 0.9.0 和原版 nngpy。零外部 API 变化。

### [2026-12-02] 接口易用性改进 + 测试分层

**触发**：新开发者上手需要猜 import 路径、last_result 跨线程无锁、测试文件命名混乱。

**改动点**：

| 文件 | 变更 |
|------|------|
| `__init__.py` | 新增顶层导出 APIServer / RunRequest / RunResult / dispatch — 一行 `from task_engine import APIServer, dispatch` |
| `core/base.py` | `snapshot()` 纳入 `last_result` — 统一用 `_metrics_lock` 加锁保护，消除 HealthServer / APIServer 直接读字段的竞态 |
| `core/api_server.py` | 读 `svc.last_result` 改为从 `svc.snapshot()` 安全取 |
| `core/health.py` | `services: list[Any]` → `list[ThreadService]`；补类 docstring |
| `Makefile` | 新增 `compileall` + `test-all` 目标（7 套件一键回归） |
| `README.md` | 文件树 "3 个 .py" → "5 个 .py" |
| `tests/` | Integration 测试重命名加 `test_integration_` 前缀；cross_platform 脚本移到 `scripts/`；产物移到 `tests/artifacts/` |

### [2026-12-01] 初始完整教程（本文件）

- 覆盖 12 章 + 4 个附录（936 行）
- 建立三份文档的定位分工
- 建立 Task Engine 测试矩阵（7 套件 / 66+ tests）

### [2026-12-02] Phase 3 安全 + 弹性修复

**触发**：runner_new.py 投入生产验证发现的安全缺陷和边缘 case。

| 编号 | 变更 | 说明 |
|------|------|------|
| SE-CRIT-001 | NngControlTask + APIServer `auth_token` | 默认空串跳过鉴权，生产态通过 `--auth-token` 或 `SS_CTRL_TOKEN` 环境变量注入 |
| SE-HIGH-001 | `str(exc)` 屏蔽 | NngControlTask dispatch 内部异常只返回 `INTERNAL_ERROR` 代码，禁止泄露堆栈/消息 |
| LO-HIGH-001 | `snapshot()` last_result `copy.deepcopy` | 防 HealthServer/APIServer 读快照时与 `run_once()` 写 last_result 竞态 |
| LO-HIGH-002 | `idle_seconds() >= 0` guard | 子类返回负数时 `error_count++` + warn + clamp 0.1s（100ms 防 tight loop） |
| — | `_RedisStore.ping()` 真实 TCP PING | 2s timeout + auto reset，不再是假阳性缓存检查 |
| — | HealthServer `/metrics` + `/ready` 四项扩展 | 手写 Prometheus exposition；/ready 检查 process/services/nng/redis |
| — | runner_new.py `--auth-token` + `SS_CTRL_TOKEN` env | CLI 参数优先，env 变量 fallback，空串开发态跳过鉴权 |
