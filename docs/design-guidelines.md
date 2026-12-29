# 长期设计目标与开发准则

> 状态：生效
> 生效日期：2026-12-26
> 适用范围：`task_engine/` 核心、网络入口、任务、业务扩展、脚手架及 `packages/` 衍生项目。
> 文档定位：通信、可靠投递、持久化与归档设计的规范真源。文中的“必须”“禁止”是开发与评审门禁，不是可选建议。

## 1. 长期目标

后续设计按以下优先级取舍：

1. **正确性优先**：不得把“已发送”误当成“已接收”，把“已接收”误当成“已执行”，或把“已执行”误当成“已持久化”。
2. **职责分离**：实时通信、可靠投递、长期任务状态、历史归档分别由适合的组件承担，禁止一个组件隐式承担所有语义。
3. **权威数据唯一**：每类数据必须声明唯一权威存储；缓存、消息副本和实时快照不得悄悄升级成第二份真源。
4. **失败可见**：依赖不可用、写入失败、消息丢弃、队列积压和归档滞后必须显式暴露，禁止静默降级或伪造成功。
5. **简单且可恢复**：优先复用现有 NNG、Redis 和 SQLite，不为假想需求增加中间件；任何可靠语义都必须有崩溃恢复方案。
6. **可验证**：新链路必须能通过重复投递、进程崩溃、消费者离线、慢消费者和存储重启测试，而不是只靠正常路径演示。

## 2. 组件职责与保证边界

| 组件 | 在本系统中的职责 | 提供的语义 | 明确不提供 |
|---|---|---|---|
| `common/` | 零业务基础组件层：线程池、进程池、有锁/SPSC 队列、时间、脱敏 | 仅 stdlib、可复用、显式失败 | 业务语义、第三方依赖、反向依赖 core/network/business/messages |
| `messages/` | 跨模块/跨进程协议单一真源 | ProtoBuf schema、确定性编解码与 fail-loud 校验 | 业务处理、持久化、传输实现；既有 JSON 链路迁移待 M-P2-02 |
| EventBus | 同进程低延迟事件分发 | 进程内 pub/sub、有界历史 | 跨进程、持久化、可靠重放 |
| NNG PUB/SUB | 全行情、特征、筛选中间结果等实时快照 | 直连分发、主题过滤、大消息压缩 | 持久化、业务 ACK、离线补收、历史重放 |
| NNG PUSH/PULL | 远程任务快路径、点对点传输 | 传输背压、直接连接 | 持久化、业务 ACK、崩溃恢复 |
| NNG REQ/REP | 实时控制与同步请求/响应 | 同步回复、低延迟控制 | 控制事实的长期保存；权威状态仍需独立存储 |
| Redis Pub/Sub | 协调唤醒、best-effort 通知 | 即时广播 | 持久化、离线补收、可靠任务队列 |
| Redis Stream | 消息数据保存、可靠投递、短期结果与审计缓冲 | Consumer Group、PENDING、XACK、按 ID 补读、可配置保留 | 永久归档、天然 exactly-once、无配置的数据安全 |
| SQLite job_queue / history | 一次性任务与运行历史的长期权威状态 | 入队落盘、租约、重试、死信、查询、备份 | 跨机共享队列、高并发多写者 |
| 专门归档存储 | 全量历史行情和大规模分析数据 | 分区、保留、压缩、查询与恢复 | 实时 Socket 通信；仍需 NNG/Redis 等采集通道 |

核心决策：

- **实时通信继续选 NNG。**
- **消息数据保存与可靠投递选 Redis Stream。**
- **长期任务状态保留 SQLite。**
- **全量历史行情使用专门归档存储**，按数据量、查询和恢复要求选择 Parquet、ClickHouse 或其他合适实现。

## 3. 场景选择准则

### 3.1 使用 NNG 的场景

满足以下全部条件时，默认使用 NNG：

- 更关心低延迟和最新状态，而不是每一条历史消息；
- 丢失旧快照可以被下一秒的新快照替代；
- 消费者离线期间不需要补收，或可以从权威存储重新构建状态；
- 远程任务调用方明确接受进程崩溃时在途任务丢失。

典型场景：`market.tick`、`market.feature`、实时筛选中间结果、状态广播、远程控制快路径。

禁止把以下需求放进“纯 NNG 链路”：任务不得丢失、结果必须审计、消费者离线必须补收、历史必须完整重放。

### 3.2 使用 Redis Stream 的场景

出现以下任一要求时，必须使用 Redis Stream 或其他显式持久队列，不得只走 NNG 或 Redis Pub/Sub：

- 任务提交不允许静默丢失；
- 结果、筛选信号或审计消息需要可靠传递；
- 多消费者需要独立消费进度；
- 消费者重启或离线后需要补收；
- 需要 PENDING、重试、autoclaim、死信和按消息 ID 排查；
- 生产者与消费者需要跨进程、跨服务解耦。

Redis Stream 只承担**有界热缓冲和投递语义**。业务结果需要长期保存时，仍须写入其权威业务存储。

### 3.3 使用 SQLite 的场景

以下状态继续以 SQLite 为权威存储：

- 一次性任务的 pending/running/succeeded/dead 状态；
- 租约、lease token、attempts、重试和死信；
- 任务结果与错误的长期查询；
- 运行历史与本地恢复信息。

禁止因为 Redis 已启用，就在 Redis 中复制一套可独立修改的任务状态真源。Redis 可以作为入口、通知或短期缓存，但最终状态归属必须明确。

### 3.4 使用专门归档存储的场景

全量 tick、逐笔、K 线及用于复盘分析的大规模数据必须进入专门归档存储。每个数据集必须定义：

- 分区与排序键；
- 保留周期与容量上限；
- 写入吞吐和查询方式；
- 备份、恢复、RPO/RTO；
- 与实时消息序号或事件 ID 的对应关系。

NNG 和 Redis 可以承担采集与缓冲，但不得被当作永久行情归档。

## 4. 强制性开发规则

### 4.1 通信与消息边界

- **MSG-01 数据先分类**：新增链路必须先写明数据类别、权威存储、允许丢失条件和保留周期，再选择 NNG 或 Redis。
- **MSG-02 NNG 不作为存储**：不得用 Socket 缓冲、最后一次发布值或 `last_result` 代替持久化。
- **MSG-03 背压不等于可靠**：NNG PULL 的背压只约束传输，不代表进程崩溃后可恢复。
- **MSG-04 Pub/Sub 不作可靠队列**：Redis Pub/Sub 与 NNG PUB/SUB 都只能用于允许丢失的通知或快照。
- **MSG-05 所有队列必须有界**：必须声明消息大小上限、队列长度、保留策略和慢消费者行为；禁止无界内存增长。
- **MSG-06 大消息优先传引用**：超过热路径合理大小的数据，优先把正文放权威存储，消息中传事件 ID、版本和引用；避免长期占用 Redis 内存。
- **MSG-07 业务只依赖统一消息契约**：新的异步业务链路通过 `network/messaging.MessageBus` 发布和订阅，不得直接判断 NNG / Redis 后端。AUTO 只读取声明式 `ChannelPolicy.guarantee / scope`，禁止按 topic 名称、payload、当前负载或故障状态猜测通路。
- **MSG-08 手动切换不得跨语义降级**：RELIABLE 只能选择 Redis Stream；REALTIME AUTO 选择 NNG，也可显式选择 Redis。`local` 仅保留既有进程内项目兼容，AUTO 永不选择它。运行中的覆盖只持久化暂存并在重启后生效，禁止发布端与订阅端在线切换到不同代际。
- **MSG-09 专用接口不强行统一**：同步控制、`RunRequest / RunResult`、交易下单、SSE 推送及长期任务状态保持各自专用契约，不为了形式统一塞进通用消息接口。
- **MSG-10 跨模块协议统一在 `messages/`**：新增或修改跨模块/跨进程消息结构（行情快照、交易指令、监控状态、统一信封及后续协议）必须先在 `messages/protocol.proto` 定义，再重新生成绑定并同步类型桩；编解码必须 deterministic、有大小上限、非法数据显式失败（`MessageCodecError`），禁止在业务模块复制协议定义。现有 JSON/HTTP/Redis/NNG 兼容链路在 `M-P2-02` 迁移完成前保持兼容，但不得再新增独立 JSON 协议变体；`messages/` 的 `protobuf` 为可选依赖，`core/` 与 `common/` 保持 stdlib-only。

### 4.2 可靠投递与 ACK

标准可靠链路必须遵守以下顺序：

```text
XADD
  → XREADGROUP
  → dispatch / 业务处理
  → 结果、状态或业务副作用达到定义的可靠提交点
  → XACK
```

- **REL-01 ACK 最后执行**：结果或状态尚未可靠写入时禁止 ACK。ACK 失败必须记录并依赖 PENDING 恢复，不得静默吞掉。
- **REL-02 at-least-once**：执行和恢复默认可能重复，业务必须按 `request_id`、事件 ID 或其他稳定键去重；副作用必须幂等。
- **REL-03 错误分类**：坏消息、永久业务错误和临时依赖故障必须有不同处理；临时故障不得未重试就直接死信，永久错误不得无限重投。
- **REL-04 PENDING 可恢复**：消费组必须定期检查并回收超时 PENDING，定义最大尝试次数、autoclaim 间隔和死信保留策略。
- **REL-05 不宣称 exactly-once**：没有端到端去重、原子提交和故障证据时，文档与接口不得宣称 exactly-once 或零丢失。
- **REL-06 持久幂等台账**：业务意图、outbox 与消费去重必须落在本地持久台账（`core/delivery/`），稳定键由业务提供且重发时不变；重启前未发布的意图只允许显式复位，不得自动补发（是否重发属于业务决策）。台账写入使用 `synchronous=FULL`，不套用 job queue 的 NORMAL 取舍。

### 4.3 持久化与完整留存

- **DATA-01 权威存储唯一**：每类任务状态、业务结果和行情数据必须有一个明确的写入真源；其他副本必须标注为缓存、消息或快照。
- **DATA-02 Redis 保留受控**：Stream 的保留必须以“未确认不可删”为前提：发布不得用 `XADD MAXLEN` 盲裁剪，`maxlen` 只作为容量水位，达到水位且无法安全回收已确认区间时显式背压。仅允许用 `XTRIM MINID` 删除严格早于最早未确认 ID 的条目，并明确 AOF/RDB、内存上限和 eviction 行为；未评估的自动裁剪不得被宣称为完整历史。
- **DATA-03 SQLite 单写者**：保持单机单写者约束，不放到 NFS/共享盘；继续执行 WAL checkpoint、一致性备份和损坏 fail-loud。
- **DATA-04 完整行情先留痕**：要求完整留存时，生产者必须先写权威归档或可靠 Stream，并附加单调序号/事件 ID，再通过 NNG 分发；消费者必须能识别缺口并补拉。
- **DATA-05 双写不得假装原子**：实时通道与归档同时写入时，必须明确失败顺序、补偿和一致性检查，不能把两次独立写入描述成原子事务。

### 4.4 可用性、安全与观测

- **OPS-01 失败可见**：NNG、Redis、SQLite 或归档不可用时，启动或就绪检查必须暴露失败；禁止退化成“进程仍在跑但消息已不通”。
- **OPS-02 指标覆盖链路**：至少观测发布/接收/丢弃/解码错误、消息大小、Stream 深度、PENDING、重试、死信、ACK 失败、SQLite 写入失败和归档滞后。
- **OPS-03 网络安全**：NNG 数据面限可信内网，跨公网使用 VPN/SSH 隧道；控制面必须鉴权。Redis 使用密码/ACL，跨不可信网络启用 TLS 或其他加密通道。
- **OPS-04 生命周期完整**：任务停止时必须关闭 Socket、Redis 连接、文件和归档写入器；不得遗留隐藏线程、子进程或未刷盘缓冲。
- **OPS-05 request-id/trace-id 贯通**：HTTP 入口接受合法的 `X-Request-ID`（缺失/非法时生成 32 位新 ID）并在响应头回显；任务入队持久化 `request_id` 并在 JobRunner/线程池/子进程执行时恢复上下文；Redis/NNG 消费按消息 `request_id` 绑定。日志必须携带 `request_id`/`trace_id`，跨进程边界显式传递，不依赖线程本地偶然传播。
- **OPS-06 结构化脱敏日志**：生产文件日志默认单行 JSON（`TASK_ENGINE_LOG_FORMAT=text` 可切文本），字段含 `asctime/level/logger/thread/request_id/trace_id/message` 与显式结构化 `extra`；所有字段与异常文本复用 `common.redaction` 脱敏，禁止明文 `Authorization`/`token`/`password`/cookie/连接串密码。
- **OPS-07 协调层失败可见**：`core/coordination/` 不得 `except Exception: pass` 或静默降级；关键失败至少 `WARNING`（附 `exc_info=True`）并保留原有安全返回/关闭语义，禁止因日志缺失导致脑裂/租约异常不可诊断。
- **OPS-08 关键 SLO 告警入部署清单**：交易订单流（不可用/critical/warning）、控制面过载拒绝、认证失败限速等告警规则在 `scripts/deploy/alerts.yml.example` 维护，并经交易/可观测负责人评审后写入 `docs/deployment_checklist.md`；阈值不得为“消警”而放宽。
- **OPS-05~08 细化模板**：统一日志字段/禁止字段/脱敏、12 条告警指标映射与缺口、容量规划输入与评审栏统一见 `docs/observability-and-capacity-template.md`；演练节奏、证据命名与结论模板见 `docs/drill-cadence.md`；本地容量汇总见 `scripts/capacity_report.py`。本文件不再复制会漂移的字段列表。

## 5. 标准设计模式

### 5.1 只要求最新快照

```text
ticker → NNG market.tick → feature → NNG market.feature → stock_screen
```

该模式允许丢旧帧，不需要 Redis Stream。现有模拟行情 demo 属于此模式，继续有效。

### 5.2 要求完整历史

```text
ticker → 权威归档或可靠 Stream（写序号/事件 ID）
       → NNG 实时分发
       → 下游缺口检测与补拉
```

归档失败必须显式反映到生产端状态；不得继续以“实时发布成功”冒充完整采集成功。

### 5.3 可靠任务与结果

```text
生产者 → Redis Stream 请求
       → Consumer Group
       → dispatch
       → 业务结果/状态可靠写入
       → XACK

临时失败 → PENDING / 重试 / autoclaim
永久失败 → 死信 + 明确错误状态
```

## 6. 设计评审与验收门禁

新增或修改消息链路前，设计文档必须回答：

- [ ] 数据属于实时快照、可靠消息、长期任务状态还是历史归档？
- [ ] 唯一权威存储是什么，保留多久，最大消息和队列多大？
- [ ] 哪些阶段允许丢失，哪些阶段允许重复，如何去重？
- [ ] ACK 发生在哪个可靠提交点之后？
- [ ] 消费者离线、进程崩溃、Redis/NNG 重启和慢消费者分别如何恢复？
- [ ] 指标、日志、健康检查和死信是否足以定位“消息在哪一段消失”？
- [ ] 跨模块/跨进程消息协议是否在 `messages/protocol.proto` 定义并通过 `codec` 校验（或明确走旧 JSON 兼容窗口并登记迁移项）？
- [ ] README、架构图和相关教程是否同步更新？

至少覆盖以下测试：

1. dispatch 前崩溃、dispatch 后但 ACK 前崩溃；
2. 结果写入失败，验证不会错误 ACK；
3. 同一消息重复投递，验证幂等；
4. 消费者离线后恢复，验证补收或明确丢弃；
5. 慢消费者和队列达到上限，验证背压与告警；
6. Redis/SQLite/归档重启或不可用，验证 fail-loud 与恢复；
7. 要求完整行情时，验证序号缺口可检测、可补拉。

## 7. 当前实现差距与变更管理

- `RedisConsumerTask` 已在结果 `XADD`、死信 `XADD` 或 `XACK` 失败时保留 PENDING 并显式报错，不再误 ACK；结果流与死信流默认不携带 `MAXLEN`（避免未消费结果被盲裁剪，显式上限才由配置开启）；陈旧 PENDING 在 Redis 6.0 走 XPENDING+XCLAIM 等价回收，能力探测失败即启动失败；`network/messaging` 可靠订阅同样执行“handler 业务提交点 → XACK”，并以故障注入测试守护。
- `RedisConsumerTask` / `NngConsumerTask` 配置了 inbox 台账（`journal_path` / `--redis-ingest-journal`、`--nng-ingest-journal`，两者默认均启用）时，确认顺序为“执行 → 结果快照落台账 → 写结果流/回传 → XACK”；重投命中 `applied` 只重放结果不重复执行，台账不可用时不 ACK。崩溃在“副作用已发生、尚未登记已应用”之间仍可能再执行一次，属于 at-least-once 的诚实边界，任务须自带幂等键。
- 统一 `MessageBus` 已提供声明式 AUTO / 手动路由、NNG 实时适配、Redis Stream 可靠适配、路由解释、健康与审计；`/messaging` 和 `/api/v1/messaging*` 提供控制观测。可靠消息仍按 at-least-once 处理，业务必须用稳定 `message_id` 做幂等。
- 现有 NNG 行情 demo 是“最新快照”链路，不要求每帧保存，不违反本准则；若需求变为完整行情留存，必须增加权威归档和缺口恢复，不得只调大 NNG 缓冲。
- **2026-12-29 BATCH-39 落点（开发/测试/文档收尾完成；主提交 `7c9d654` 已推送，收尾增量待授权提交/重冻结）**：`M-06/M-08` 对 `trading.*`/`trade.*`/`task_engine.run_requests` 等关键业务主题在配置读取、`create_bus` 与 `Router` 三处强制 `RELIABLE` 且仅允许 `auto/redis`，手动覆盖降级直接 `CapabilityError`；`RouteDecision`/`explain` 暴露 `delivery_sla`（RELIABLE at-least-once/按流顺序/业务幂等；REALTIME 明确允许丢失与无序）；新增 `network/messaging/outbox.py` 显式生产者 outbox 示例（持久化意图→发布→成功标记/失败退避可见，不后台自动补发）；NNG PULL 在途丢失与跨重试顺序限制在 SLA 与文档中明确。`O-01` 新增 `common/logging_utils.py`（contextvars request_id/trace_id、结构化 JSON/文本格式、脱敏、异常文本脱敏）；HTTP 响应回显 `X-Request-ID` 并记录结构化访问日志；任务入队持久化 `request_id`，JobRunner/同步线程池/子进程执行绑定上下文；Redis/NNG 消费按消息 request_id 绑定；`core/coordination/` 静默异常全部改为 WARNING/ERROR 可见告警；`alerts.yml.example` 新增订单流 3 条 + 控制面过载/认证限速 2 条告警并写入部署清单 §4.6–4.8。整体仍 **NO-GO**，真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`。
- **2026-12-29 BATCH-38 落点（已按用户授权本地提交并重新冻结，待人工复核）**：新增 `common/` 零业务基础组件层（`thread_pool`/`process_pool`/`queue`/`timeutils`/`redaction`，仅 stdlib，不反向依赖 core/network/business/messages）；新增 `messages/protocol.proto` + 生成绑定/类型桩 + `codec.py`（`MarketSnapshot`/`TradingCommand`/`MonitorStatus`/`MessageEnvelope`，deterministic 与 `MessageCodecError` fail-loud）；JobRunner 复用固定有界线程池；`protobuf==6.33.6` 仅作为 `messages/` 可选依赖纳入锁文件（21 包）。边界：`SPSCQueue` 仅保证 CPython GIL 下单生产者单消费者，不冒充真 MPMC 无锁队列；现有 JSON/HTTP/Redis/NNG 协议尚未迁移到 ProtoBuf（登记 `M-P2-02`）；真实 CI/集群/掉电/现场核查仍未完成，整体仍 **NO-GO**。
- 任何例外都必须写入设计 Spec，说明为什么不能采用默认载体、可能丢失或重复的范围、恢复方案和验收测试。未经评审不得通过配置开关、兼容 shim 或静默 fallback 绕过本准则。
