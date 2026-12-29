# 生产整改后续任务总表与执行节奏（2026-12-27）

> 本文件是《financial-production-guidance.md》的**执行计划附件**，不替代台账；状态与验收结论仍以台账 §0.2 / §5 / §6 为准。
> 基线：**2026-12-29 BATCH-41 质量与安全默认值收口后复验**，全量统一质量门禁 **1048 passed / 0 skipped**、Ruff lint 通过、**254 文件**格式通过、core/生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 文件通过；依赖锁 **21 包** sha256 校验与 `--check-installed` 通过（含 `protobuf==6.33.6`）；常驻引擎 `/ready` 200 五项 true、`X-Request-ID` 回显与 JSON 结构化日志字段实测通过；`go_readiness.py --json` 仍为 `ready=true`（仅材料齐备，真实 CI/现场核查/真实集群仍需人工确认）。
> 当前工作树状态：BATCH-30/31/32、2026-12-28 台账更新与 BATCH-33 已获用户授权本地提交（`063c60f`，不 push，未改动 `--jobs` 排除边界）；BATCH-34 `H-P1-01`、BATCH-35（`E-02/E-03`、`A-06`、`C-03`）、BATCH-36（`Q-P2-01`、`C-04/F-05`，HEAD `3aaa60b`）与 BATCH-37（`P-03/P-04`、`F-04/P-05`，本地提交 `94b071eb77c7`，`artifact_id=task-engine-94b071eb77c7-4338cb0f2725`）均已获授权本地提交并重新生成 SBOM/`artifact.json`/签名且验签/验真通过（产物在忽略目录 `task_io_logs/release/`，不入库避免摘要自引用）。**BATCH-38（`F-P2-01`、`Q-P2-02`、`M-P2-01`：JobRunner 固定线程池、`common/` 公共组件、`messages/` ProtoBuf 协议）已按用户 2026-12-29 授权本地提交（不 push）并重新生成 SBOM/`artifact.json`/签名且验签/验真通过**；**BATCH-39（`M-06/M-08`、`O-01`）收尾与 R11 15 项调整优化已完成并经用户 2026-12-29 授权本地提交 `7e6356b`（不 push；全量 980 passed / 0 skipped / 238 文件，记录见 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md`），主提交 `7c9d654` 已推送 `origin/main`；当前 `task_io_logs/release/artifact.json` 仍绑定 BATCH-38 `3091a786a207`，待重新冻结验真；后续 P-06 连接速率限制子项已实现，P-06 连接速率限制子项已提交 `8283832`（不 push）**；旧 BATCH-37 制品归档 `archive/94b071e/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准；既有证据清单 17 文件仍绑定 `b8b7178` 且校验通过。

> **最新进度入口（2026-12-29）**：当前代码基线上 `HEAD=88b88a9`（BATCH-45/46 已提交），BATCH-47/48 代码/测试/文档改动在工作树未提交；最新唯一状态与审核结论以 `docs/financial-production-guidance.md` §0.2/§6.45 为准。**BATCH-45/46/47 已完成本地实施/验证（`CLOSED-PENDING-REVIEW`）**；**BATCH-48 已完成 M01/M03/M04 收口（`CLOSED-PENDING-REVIEW`）**：M-01 公共导出模块级 API 231/231（100%）docstring/类型（`docs/public-api-audit.md`）；23 处原 AST 裸静默显式分级，运行时代码范围 AST 裸静默 0（`docs/exception-audit.md`）；`cli.main` 140→29、`RedisConsumerTask.__init__` 137→76、`create_bus` 73→15；受控带口令 Redis 全量门禁 **1121 passed / 0 skipped / 264 文件**；**下一步**：bandit/pip-audit 环境补齐与 M12 外部取证并行，M01/M03/M04 已接近 90%，M12 外部证据与人工签核仍为零。下文顶部基线数字（BATCH-41 1048/254）及历史批次记录均为当时快照；整体仍 **NO-GO**。

## 1. 分级口径（三维度合并规则）

| 分级 | 严重程度 | 影响范围 | 业务优先级 | 处理时限 | 准出规则 |
|---|---|---|---|---|---|
| **P0 紧急** | S1 资金损失/数据不可恢复/安全突破/静默重复或丢失 | I1 核心链路或全部客户 | B0 上线阻断 | 立即；1–3 天 | 开发修复 + 回归 + 人工复核签字（或业务签字），否则不得 GO |
| **P1 高** | S2 高风险：容量/凭据/可观测/制品链路缺失，可能演变为事故 | I2 核心组件或多实例/发布链路 | B1 发布前必须关闭 | 1–2 周 | 代码 + 回归 + 质量门禁 + §6.0.1 复核（生产类变更） |
| **P2 中** | S3 中风险或重要可运维性缺口 | I3 单组件/特定部署形态 | B2 上线后首个迭代内关闭 | 2–4 周 | 代码/文档 + 回归 + 台账更新 |
| **P3 低** | S4 体验/长期治理/优化 | I4 局部或长期 | B3 持续改进 | 1–3 个月 | 纳入排期并留记录，不阻塞发布 |

补充规则：同一任务按“严重度→影响范围→业务优先级”排序；P0/P1 未闭环前，P2/P3 只能在不影响关键路径时并行；所有 `CLOSED-PENDING-REVIEW` 只有按台账 §6.0.1 填齐复核记录后才能转 `CLOSED`；`git_dirty=true` 期间只能复核方法，不能声明发布达标。

## 2. 当前状态快照（BATCH-39 本地完成后）

- **2026-12-29 当前最新（P-06/F-06/M-P2-02 转 CLOSED-PENDING-REVIEW）**：**R11 审核报告 15 项调整优化全部完成**（平台锁适配、Windows CI、Redis Stream 共享内核、API handler 拆分、worker inflight、批处理 map_collect、SQLite 环境化基线、py3.10 UTC、video opt-in、URL/SQL 安全、告警 validator、测试口径汇总、路线图结论调整），已提交 `7e6356b`；全量 **1029 passed / 0 skipped / 248 文件**；**R12 P0/P1 修复已提交 `132886d`、F-06 JobRunner 硬超时/取消已提交 `6da738b`；P-06 连接速率限制 + 总请求 deadline 已实现（`CLOSED-PENDING-REVIEW`：慢滴流断开并释放槽位、响应头后取消 deadline 支持 SSE、`TASK_ENGINE_HTTP_TOTAL_REQUEST_TIMEOUT_SECONDS`、budget 计数与部署默认值）；M-P2-02 完成（`messages/compat.py`、HTTP publish/protocol 控制面、RedisStreamAdapter/NngAdapter/LocalAdapter 双轨与配置/运行期 override；真实 HTTP/Redis/NNG 灰度回滚演练 5 passed；`CLOSED-PENDING-REVIEW`）**；BATCH-39/R11/R12/F-06 记录见 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md` 与 `/opt/plugins/task_engine_p0_p1_optimization_record.md`；当前内部未完成任务 6 项（Q-P3-01/M-01~M-05 OPEN；P-06/F-06/M-P2-02 转 CLOSED-PENDING-REVIEW），余为人工复核/外部证据；详见 `docs/BATCH40_ROADMAP.md` §8 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md`。原 BATCH-39 说明：`M-06/M-08` 与 `O-01` 开发/测试/文档收尾完成（收尾增量待授权提交）：关键业务主题在配置读取、`create_bus`、`Router` 强制 `RELIABLE`+Redis，降级/覆盖/`stage_override` 直接 `CapabilityError`；`RouteDecision` 暴露 `delivery_sla`；新增显式生产者 `OutboxPublisher` 示例并补齐 `limit`/`max_batch`/dead-letter/竞态边界；`common/logging_utils.py` 贯通 `request_id`/`trace_id`、API 与健康端点响应头回显及结构化访问日志、Job/同步线程池/子进程上下文、JSON 结构化脱敏日志；协调层静默异常全部改为 WARNING/ERROR；`alerts.yml.example` 增至 12 条并更新部署清单 §4.6–4.8，新增 12 条规则结构校验。全量 **954 passed / 0 skipped / 226 文件**、core/生产 mypy 0/0、audit mypy 8、依赖锁 21 包、`/ready` 200。按用户要求已清理 BATCH-38 未使用的队列引用（队列工厂仅 `locked`/`spsc`，未知后端 fail-loud）。审计与剩余闭环见 §4.14/§6.37 及 `docs/BATCH39_COMPLETION_REPORT.md`；下一步：授权提交收尾增量并重冻结后进入 BATCH-40（`M-P2-02`、P3，可提前 `P-06`/`F-06`）；整体仍 **NO-GO**。
- **BATCH-38 记录**：BATCH-37 已本地提交 `94b071eb77c7` 并重冻结签名制品；**BATCH-38 结构规范化与运行时基础设施批已按用户 2026-12-29 授权本地提交并重冻结（不 push）**：`F-P2-01` JobRunner 复用固定有界线程池并暴露池状态、`Q-P2-02` 新增 `common/` 公共基础组件层（线程池/进程池/队列/时间/脱敏）、`M-P2-01` 新增 `messages/` ProtoBuf 协议真源（行情快照/交易指令/监控状态/统一信封 + codec/pyi）；全量 **919 passed / 0 skipped / 222 文件**、依赖锁 **21 包**、`/ready` 200 五项 true。状态为 `CLOSED-PENDING-REVIEW`（已按用户授权本地提交并重冻结，待人工复核），工作树干净。下一步代码批顺延为 **BATCH-39**（`M-06/M-08`、`O-01`），可提前插入 `P-06`/`F-06`；新增后续项 `M-P2-02`（旧 JSON 协议向 `messages/` 兼容迁移）。整体仍 **NO-GO**，轨道 A 真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`。
- **已完成代码并已按 2026-12-28 授权代录复核**：`Q-P1-03`（生产类型债/制品冻结，BATCH-29）、`Q-P1-04`（Secret 引用/双 token 轮换/生产强制 RBAC，BATCH-30，覆盖 `SEC-P1-01` 与生产 RBAC fail-closed）、`M-P1-04`（订单流消费组安全边界/归档后裁剪/容量告警/指标/演练，BATCH-31）、`PERF-P1-01`（HTTP 并发预算/慢连接限速/健康端点预算/峰值与恢复追峰演练与指标，BATCH-32）、`R-P1-01` 本地范围（锁依赖/SBOM/签名/唯一 `artifact_id`/CI 配置/密钥文档，BATCH-33，已提交 `063c60f`，仍待同 commit 真实 CI）、`H-P1-01` 本地范围（K8s 多 AZ StatefulSet 模板/渲染/静态校验、镜像 digest 固定、readiness 门禁、maxUnavailable、PDB、带回滚超时脚本与干跑，BATCH-34，已获授权本地提交并重新冻结，仍待真实集群演练）、`O-P1-02`、`L-P1-03`、`M-P1-03`，以及 BATCH-27 新增 P0 项。
- **P0 治理项**：`D-P0-01`（RPO=5s/RTO=60s，单机已提交 WAL FULL RPO=0）、`G-01`/`G-02`/`G-03` 与 §6.0.1 已按 2026-12-28 用户授权代录；**真实 CI run、生产密钥注入、掉电注入、现场核查与真实集群多 AZ 演练无外部证据，不伪造，仍须责任人发布前确认**。
- **仍 OPEN/PARTIAL 的 P1 工程项**：`R-P1-01` 本地已完成但为 `CLOSED-PENDING-REVIEW`（待真实 CI 成功与上传签名制品证据）、`H-P1-01` 本地已完成但为 `CLOSED-PENDING-REVIEW`（BATCH-34，待真实集群干跑/多 AZ/回滚演练与人工复核）。
- **BATCH-30 边界**：不随包内置 Vault 客户端（`SecretProvider` 协议可注册扩展）；轮换通过 secret 源多行 token ring + RBAC 多 token 引用配合**滚动重启**生效，尚无 SIGHUP 热重载；生产中仍应把 `config/engine.json` 的 `server.auth_token`/`coordination.redis_url` 改为 `env:`/`file:` 引用并单独做轮换演练（见 Q-P2-01）。
- **BATCH-31 边界**：不自动创建消费组/代替交易网关 ACK，安全裁剪通过 `scripts/order_stream_maintenance.py --prune` 或运行期方法显式触发；归档 Stream 默认不设上限，生产必须配置 `--trading-order-stream-archive-maxlen` 或外部备份保留策略；真实 Redis 演练为 2000 条（0.138s），4h+ 实盘浸泡归 P-03/P-04。
- **BATCH-32 边界**：演练为真实回环 HTTP/socket + 独立子进程负载，但未接入业务扩展/Redis/RBAC 混合负载（RBAC+审计链由金融场景集成测试单独覆盖）；SLO 阈值（p99≤1000ms、100 并发成功率≥85%、慢连接超时+1.5s 关闭等）为**草案，待业务/技术签字**，签字前不得作为承诺；读超时只约束单次读取，低于超时的缓慢滴流仅受并发预算约束；4h+ 浸泡与 Redis 追峰属 P-03/P-04。
- **2026-12-28 台账更新（本条为当前最新状态）**：全部未关闭边界项已按 §3.8 逐一闭环或登记转交；`D-P0-01`、`G-01`、`G-02`、`G-03`、§6.0.1 复核、`PERF-P1-01` SLO 签字、`R-06` 业务签核、`S-07/S-08` 部署/制度留证等**不属于当前自动化范围**，已标记并转交对应负责人；BATCH-32 边界中慢连接总请求时限登记为新 P2 任务 `P-06`，混合负载峰值与 4h+ 浸泡并入 `P-03/P-04`；下一代码批 **BATCH-33 `R-P1-01`** 范围锁定为锁依赖、SBOM、制品签名、唯一制品标识、真实 CI 流水线配置（详见 §4.5）；本轮仅更新台账/文档并复验测试，未改代码、未提交，整体仍 **NO-GO**。

## 3. 全量待办清单（责任人/时限/验收标准）

> 责任人列给出**唯一问责角色**；AI 实施代理承担代码/测试/文档落地，最终复核与签字由对应责任人完成。

### 3.0 标准化任务台账（核心字段：任务描述 / 优先级 / 预估工作量 / 验收标准）

> 本表覆盖台账 §5 与审核报告 §2/§10 的全部任务 ID（含已闭环/待复核项），是任务台账的标准化索引；证据与详细验收仍以 `docs/financial-production-guidance.md` §5/§6 为准。工作量口径：S ≤ 1 人日，M = 2–4 人日，L = 5–10 人日，XL > 10 人日；含联调/演练/文档，不含人工签字等待时间。

| ID | 任务描述 | 优先级（三维度） | 预估工作量 | 验收标准 | 责任人 | 完成时限 | 状态 |
|---|---|---|---|---|---|---|---|
| F-P0-01 | TimedTask 启动即触发、跳期、60s 轮询误触发 | P0（S1/I1/B0） | 已完成（M） | 到期前不执行、窗口不重复、进程与线程路径一致 | 核心研发负责人 | 已验收 | CLOSED |
| F-P0-02 | 调度缺持久 fire_id、时区/DST、deadline、补跑幂等 | P0（S1/I1/B0） | 已完成（L） | 持久窗口台账 + 显式时区/DST + 三种补跑策略 + 跨重启测试 | 核心研发负责人 | 已验收 | CLOSED |
| M-P0-01 | Redis Stream MAXLEN 可裁掉未确认消息正文 | P0（S1/I1/B0） | 已完成（L） | 未确认不可裁；容量水位只转背压 | 消息负责人 | 已验收 | CLOSED |
| M-P0-02 | Redis 6.0 无 XAUTOCLAIM 但健康检查仍成功 | P0（S1/I1/B0） | 已完成（M） | 启动/ready 校验真实能力；版本回退有真实集成测试 | 消息负责人 | 已验收 | CLOSED |
| M-P0-03 | 无统一 intent/outbox/inbox，重投重复副作用 | P0（S1/I1/B0） | 已完成（L） | 三入口共用 InboxGuard；真实 Redis/NNG/订阅重投只执行一次 | 核心研发负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| H-P0-01 | Agent 部分失联不停本地任务，TTL 接管双跑 | P0（S1/I1/B0） | 已完成（M） | 续约失败看门狗停本地任务并清心跳；失联路径 fail-closed | 协调负责人 | 已验收 | CLOSED |
| H-P0-02 | 旧 Leader 可越 epoch 写 assignment | P0（S1/I1/B0） | 已完成（M） | epoch CAS 写入；epoch 不匹配主动退位 | 协调负责人 | 已验收 | CLOSED |
| D-P0-01 | SQLite 已提交事务 RPO 未定档、缺掉电窗口与业务签字（非自动化范围，已转交业务负责人） | P0（S1/I1/B0） | S（代码已完成，0.5 人日 + 业务会议） | 业务书面确认单机已提交事务回执、备份/异地 RPO；完成一次掉电注入记录窗口；§6.0.1 签字；交接记录见 §3.8 BD-01 | 业务负责人 | 交接 2026-12-28；完成时限 2026-12-29 | **CLOSED（2026-12-28 业务签核代录，RPO=5s/RTO=60s；掉电注入待补）** |
| D-P0-02 | JobRunner 续租失败后本地误回收活跃 job 致重复执行 | P0（S1/I1/B0） | 已完成（M，含回归） | 本地活跃 job 排除回收；续租失败/丢失计数与 ERROR 日志；回归通过 | 核心研发负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| M-P0-04 | 结果/死信 MAXLEN 盲裁、6.0 PENDING 静默不回收、stop 竞态、能力探针 fail-open、多组裁剪边界 | P0（S1/I1/B0） | 已完成（L，含回归） | 结果/死信默认无 MAXLEN；XPENDING+XCLAIM 回退；探测异常 fail-closed；多组取最小边界；回归通过 | 消息负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| M-P0-05 | NNG 入口未注入 inbox 台账，重投重复副作用 | P0（S1/I1/B0） | 已完成（S，含回归） | 默认 `nng_ingest.db`；台账故障启动失败；重投只执行一次 | 任务负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| S-P0-01 | 共享 Token 无 RBAC/双人复核/不可抵赖审计 | P0（S1/I1/B0） | 已完成（L） | 角色白名单 + 双人审批 + 哈希链审计 + 真实 HTTP 渗透/回放演练 | 安全负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| S-P0-02 | RBAC 写路由遗漏、非 `/api/v1` 扩展写绕过、审计 detail 非法 JSON | P0（S1/I1/B0） | 已完成（M，含回归） | 全部写路由补策略；写请求统一鉴权；超长 detail 合法信封；回归通过 | 安全负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| L-P0-03 | 服务停机/删服务假成功隐藏线程；交易执行器异常静默死亡/停机发单/订单流盲裁 | P0（S1/I1/B0） | 已完成（M，含回归） | 先 stop 确认存活，超时 409 且保留跟踪；执行器异常刹车线程存活；订单流默认无 MAXLEN | 核心/交易研发负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| F-P0-03 | TimedTask stop 台账竞态、重启丢台账、崩溃 pending/failed 窗口不恢复 | P0（S1/I1/B0） | 已完成（M，含回归） | 先停线程保留台账；重启重开台账并补处理窗口；回归通过 | 核心研发负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| DR-P0-01 | 异地副本、协调恢复、RTO/RPO 与对账未演练 | P0（S1/I1/B0） | 已完成（L） | 在线备份 + 异地目录 + 冷启动 RTO + 真实 Redis 接管证据；无跨机房边界如实声明 | 运维/QA 负责人 | 复核 2026-12-29 | CLOSED（2026-12-28 授权代录复核） |
| G-01 | §6.0.1 复核表未填，无同 commit 真实 CI run（非自动化范围，已转交项目负责人） | P0（S1/I2/B0） | S（约 0.5 人日/项 + 人工复核） | 填齐复核人/日期/证据 sha256 前 12 位/结论；取得真实 CI success 并回写；交接记录见 §3.8 BD-02/BD-05 | 项目负责人 | 交接 2026-12-28；首批 2026-12-30 / 全量 2027-01-05 | **CLOSED（2026-12-28 授权代录复核；真实 CI 待补）** |
| G-02 | 审计保留月数、WORM 介质、销毁审批流三项业务参数未签批（非自动化范围，已转交业务/合规） | P0（S1/I2/B0） | S（业务/合规会议） | 三项参数书面批准并回写台账；部署清单与代码参数一致；交接记录见 §3.8 BD-03 | 业务负责人 | 交接 2026-12-28；完成时限 2026-12-30 | **CLOSED（2026-12-28 业务参数签核代录）** |
| G-03 | 工作树未提交，制品清单仍绑定 `b8b7178`（需授权提交，非自动化范围） | P1（S2/I2/B1） | S（提交后 0.5 人日内完成） | 获授权提交后 `freeze_artifact.py` 生成清单并通过 `--verify`，记录新 commit/digest；交接记录见 §3.8 BD-04 | 发布负责人 | 交接 2026-12-28；提交后当日完成 | **CLOSED（2026-12-28 授权本地提交并冻结；真实 CI 待补）** |
| Q-P1-01 | 类型门禁可能假绿 | P1（S2/I2/B1） | 已完成（S） | mypy 缺失/空输出非零退出，有回归 | 平台负责人 | 已验收 | CLOSED |
| Q-P1-02 | CI 性能/类型 report-only，无统一强制门禁 | P1（S2/I2/B1） | 已完成（M） | `quality_gate.py` 统一阻断；CI 取消 continue-on-error；真实 CI 待复核 | 平台负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| Q-P1-03 | 生产包类型债、运行配置/制品冻结未完成 | P1（S2/I2/B1） | 已完成（L） | 生产包 mypy 0 errors / 0 files（无 baseline）；`freeze_artifact.py` 拒绝脏树、脱敏、确定性 digest、`--verify` 通过 | 核心/平台负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| Q-P1-04 / SEC-P1-01 | Secret 明文/无后端轮换；默认不强制 RBAC；配置快照脱敏 | P1（S2/I2/B1） | 已完成（M–L，含回归） | `env:`/`file:` Provider、文件权限/大小/空值 fail-closed、写回保留引用、双 token ring 恒时校验、RBAC 引用与灰度、非回环缺 token/RBAC 启动拒绝、脱敏回归 | 安全负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| O-P1-02 | `/ready` 未探测 Redis/扩展健康；审计读放大 | P1（S2/I2/B1） | 已完成（M，含回归） | 已配置 Redis ping、扩展健康、`job_runner` 检查 fail-closed；面板轮询读不审计，敏感读仍审计 | 可观测负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| L-P1-03 | ProcessService 退避窗口重复 start 双 supervisor；停机顺序风险 | P1（S2/I2/B1） | 已完成（M，含回归） | 监督线程存活拒绝重复 start 并清孤儿；停机顺序 Leader/Agent→服务→worker→health→API→扩展→存储 | 核心研发负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| M-P1-03 | TimedTask 无业务执行钩子/失败标记；backfill 未真正补执行 | P1（S2/I2/B1） | 已完成（M，含回归） | `execute_window` 钩子、失败 `fail_window` 上抛、返回值落库、重启恢复 pending/failed、3 个回归 | 核心研发负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| M-P1-04 | 交易实盘订单流默认取消 MAXLEN 后无界增长，缺消费确认/归档与容量监控 | P1（S2/I2/B1） | 已完成（L，含 6 例回归与 2000 条真实 Redis 演练） | 跨消费组最小安全边界（最早 PENDING 或 last-delivered-id）、无消费组/不可判定/归档失败 fail-closed、先归档后精确 XDEL、dry-run；`/state.order_stream` 与 `/metrics` 暴露长度/年龄/PENDING/内存/归档/驱逐策略告警；运维脚本与 2000 条真实 Redis 演练（裁剪 1999、锚点 1、PENDING 0）；人工复核 | 交易研发负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| PERF-P1-02 | 消息消费吞吐受单盘 fsync 限制 | P1（S2/I2/B1） | 已完成（L） | 分组提交 + 流水线 + 合并 XACK 后 ≥582 msg/s（实测 607.6），PEL=0 | 性能负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| S-P1-02 | 审计留存/WORM/异地保留未落地 | P1（S2/I2/B1） | 已完成（L） | 按月归档 + 裁撤锚定 + 哈希链跨文件校验 + 篡改检出 + XOR 4+1 恢复 | 合规/安全负责人 | 已复核 2026-12-27 | CLOSED |
| L-P1-01 | 同名旧任务未退出可启动新实例双跑 | P1（S2/I1/B1） | 已完成（S，含回归） | 进程内同名租约，旧线程存活时 `start()` 返回 False 且保留跟踪 | 核心研发负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| L-P1-02 | 持久队列停机只短等即关 SQLite | P1（S2/I1/B1） | 已完成（M，含回归） | drain 超时显式 `StopReport(drained=False)` + ERROR；关库后读写抛 `JobQueueClosed`；租约保留恢复 | 核心研发负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| C-P1-01 | 外部控制指令拉取即清空，无 ACK/结果 | P1（S2/I1/B1） | 已完成（M，含回归） | command_id + TTL + 未 ACK 同 ID 重投 + 首次 ACK 固定结果 + 审计；真实脚手架验证 | 平台负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| O-P1-01 | 消息控制面未统一接入数据面，聚合可能重复 | P1（S2/I1/B1） | 已完成（M，含回归） | generation + 紧凑 channels，按实例+代际+topic 聚合，旧代际 409，真实 project 挂载验证 | 可观测负责人 | 复核 2026-12-30 | CLOSED（2026-12-28 授权代录复核） |
| PERF-P1-01 | HTTP 预算/限速/读超时之后**峰值与故障恢复追峰 SLO**、慢连接/长连接压测缺失 | P1（S2/I2/B1） | 已完成代码与证据（M–L，约 3 人日 + SLO 签字会议） | 可复现脚本与脱敏 JSON：20/100 并发、慢连接、认证失败 429、恢复追峰；记录 p50/p99/拒绝率/线程峰值；14/14 项通过（p99 5.4/37.5ms）；阈值经业务/技术签字并回写台账；不达标不得调松阈值；§6.0.1 复核 | 性能/可观测负责人 | SLO 签字与复核 2027-01-06（代码/证据 2026-12-27 已完成） | CLOSED（2026-12-28 授权代录复核） |
| R-P1-01 | 无锁依赖/SBOM/制品签名；CI 未产唯一签名制品。**2026-12-28 已锁定为 BATCH-33 下一步代码批范围**（§4.5：锁依赖、SBOM、制品签名、唯一制品标识、真实 CI 流水线配置） | P1（S2/I1/B1） | L（6–10 人日，含测试/文档与本地验证） | hash pin 锁文件 + CycloneDX SBOM；`artifact.json` 可验证签名/验签与篡改拒绝；确定性唯一 `artifact_id`；干净提交可复现 `freeze_artifact.py` 摘要；CI 流水线配置锁安装/SBOM/签名/验签/上传；同 commit 真实 CI 成功并上传签名制品；密钥保管/轮换文档；见 §4.5 节点 33-A~33-D | 平台/发布负责人（协办：安全/QA） | 范围锁定 2026-12-28；完成时限 2027-01-08 | **CLOSED-PENDING-REVIEW / BATCH-33（2026-12-28 本地实施，待真实 CI）** |
| H-P1-01 | 无 AZ 反亲和、镜像摘要验真、滚动失败自动回滚 | P1（S2/I1/B1） | L（5–8 人日） | **BATCH-34 本地已完成（§3.10/§4.6）**：StatefulSet 模板（zone/hostname 反亲和、readiness `/ready`、`maxUnavailable=1`、镜像 `@sha256` 绑定、PDB、每 Pod RWO PVC）、`rollout_rollback.py`（render/validate/rollout/rollback，失败/超时/摘要不符自动回滚，退出码 2/3 fail-loud）、干跑证据与 21 例测试；全量 764 passed/194 文件/生产 mypy 0/0；**未执行真实集群/多 AZ 演练（本机无 kubectl），未伪造；待真实集群演练与发布/运维复核后转 CLOSED**；已获授权本地提交并重新冻结 | 基础设施/运维负责人 | 2027-01-12 | **CLOSED-PENDING-REVIEW / BATCH-34（2026-12-28 本地静态/干跑完成，待真实集群）** |
| Q-P2-01 | 生产配置模板仍可写明文 secret；缺真实轮换演练 | P2（S3/I2/B2） | M（2–3 人日） | 生产模板全用 `env:`/`file:` 引用；secret 文件权限 0640/0600 检查；双 token 灰度滚动与旧 token 失效演练证据（含 RBAC 多引用）。**BATCH-36/B1 本地已实现**（§4.9/§4.10）：`config/engine.production.json`、`config/rbac.production.json` 全 secret 引用、`scripts/check_production_templates.py`（含文件权限 0640/0600 校验）、`scripts/drill/token_rotation_drill.py` 本地三段式轮换+RBAC 多引用+脱敏证据、7 例测试；未做真实集群滚动/真实 CI | 安全负责人（协办：平台） | 2027-01-15 | **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）** |
| E-02/E-03 | Redis 版本标准未统一（6.0 vs 7.2）；POSIX/cwd 相对路径未启动校验 | P2（S3/I2/B2） | S–M（1–2 人日） | 部署基线声明 Redis 7.2（保留 6.0 回退路径）；启动/文档校验 cwd、绝对路径与 POSIX 限制并给明确报错。**BATCH-35 本地已完成**：`core/environment_checks.py` + `run.py` 接线、`core/redis_compat.py` + consumer/adapter 基线说明、部署清单 §2.8/§6.18；测试 21 例（环境/Redis），无真实生产 Redis 7.2 实例/真实 CI | 平台/发布负责人 | 2027-01-09 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| C-03 | ProcessService 退避窗口崩溃循环可无限重启 | P2（S3/I3/B2） | M（2–3 人日） | 时间窗口内最多 N 次 + 总预算，超限停止并告警；补崩溃循环测试。**BATCH-35 本地已完成**：`ErrorBudgetPolicy`（默认 60s/5 次/总预算 20）、`ErrorBudget`、超限 ERROR/退出码 78/`halted` 不自动重启；窗口/总预算与真实崩溃循环测试通过 | 核心研发负责人 | 2027-01-16 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| A-06 | SQLite 单写者/NFS 未强校验 | P2（S3/I2/B2） | S（1 人日） | 启动检测 NFS/CIFS 拒绝或显式危险开关 + 多 PID 写者锁；补测试与修复建议。**BATCH-35 本地已完成**：`core/storage_guard.py` mountinfo 最长前缀检测/默认拒绝 NFS·CIFS·SMB/`TASK_ENGINE_ALLOW_NETWORK_FS=1` 危险开关 ERROR/`<db>.lock`+`flock` 跨进程单写者锁；接入 6 个 SQLite 存储；真实跨进程阻断/释放测试通过 | 平台/发布负责人 | 2027-01-14 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| R-06 | `RunHistoryStore` 为 NORMAL，可丢失边界未签核 | P2（S3/I3/B2） | S（0.5 人日） | 文档与业务验收明确其为非受理凭证/可丢失窗口；若不接受改 FULL 或独立存储并做容量评估 | 业务负责人 | 2027-01-14 | **CLOSED（2026-12-28 业务签核代录：接受 NORMAL 为非受理凭证）** |
| C-04/F-05 | 缺跨实例同名进程租约；`daemon=True` 限制内部再派生子进程 | P2（S3/I2/B2） | M（2–3 人日） | 跨实例同名进程租约或协调层互斥；明确 `daemon=False` 选型；补资源回收/僵尸进程测试。**BATCH-36/B2 本地已实现**（§4.9/§4.10）：`core/process_leases.py` flock 锁文件同/跨进程互斥、`ProcessService` start/stop/halt/超时租约集成、子进程 `daemon=False`、统一回收/无僵尸、9 例测试；跨主机/跨 Pod 需共享租约目录或协调层 | 核心研发负责人 | 2027-01-20 | **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）** |
| P-03/P-04 | JobQueue FULL 后未重跑容量基线；缺 4h+ 浸泡、Redis 故障恢复追峰、HTTP+业务扩展+Redis 混合负载峰值（BATCH-32 边界并入） | P2（S3/I2/B2） | M–L（4–6 人日） | 入队/claim/恢复新吞吐基线并记录；4h soak 监控 RSS/fd/DB/延迟无异常增长；Redis 重启恢复追峰压测与告警阈值；混合负载峰值与边界声明（见 §3.8 BD-08）。**BATCH-37/B1 本地已实现**（§4.11/§4.12）：`config/capacity_baseline.json` 严格阈值校验、`scripts/drill/jobqueue_soak.py` 真实 JobQueue WAL/FULL 入队/claim/完成/恢复基线+4h soak 采样判定+真实 Redis backlog 追峰、本地 smoke 证据与 24 例测试；真实 4h soak、真实 Redis 重启、HTTP+业务扩展+Redis 混合负载峰值与阈值签字待性能/可观测负责人完成 | 性能/可观测负责人 | 2027-01-24 | **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成，4h 真实运行待补）** |
| F-04/P-05 | 外部任务注册表/指令仅内存；终态 job 按数量清理与审计策略混用 | P2（S3/I2/B2） | M（3–4 人日） | 明确外部任务重启补偿契约或持久化；终态 job 按时间保留/归档并与审计策略解耦，容量评估。**BATCH-37/B2 本地已实现**（§4.11/§4.12）：`core/external_store.py` + `ExternalTaskRegistry(store_path=...)` SQLite 持久化/重启补偿（generation 单调、lost、同 task_id/generation 恢复、未 ACK 原 command_id 重投、ACK 持久化、`recovery_report()`）、`run.py` 默认接入；`JobQueueStore` 终态按时间保留/归档（7 天/30 天/容量 2000 第二道防线）、`prune_terminal`/`archive_stats`/`capacity_report`、与审计策略解耦测试、`scripts/job_retention_archive.py` 与容量 smoke；本地容量 smoke 与定向 112 例回归通过 | 平台/发布负责人（协办：交易研发） | 2027-01-26 | **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成）** |
| F-P2-01 | JobRunner 每个 job 临时起线程、无固定池/池状态可观测 | P2（S3/I3/B2） | S（1 人日） | JobRunner 复用固定有界守护线程池；start 校验关闭、stop 有界 drain/非阻塞关闭；`/api/v1/jobs` 暴露 `runner_pool`、`/api/v1/workers` 暴露 `job_runner_pool`；补池复用/失败可见回归。**BATCH-38 本地已实现**：`core/job_queue.py` 接入 `common.thread_pool.BoundedDaemonThreadPool`，`tests/test_job_runner_pool.py` 通过 | 核心研发负责人 | 复核 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| Q-P2-02 | 公共能力散落 core（线程池/脱敏/时间工具）且缺进程池与可复用队列契约 | P2（S3/I3/B2） | M（2–3 人日） | 建立 `common/` 零业务基础层（线程池/进程池/有锁与 SPSC 队列/时间/脱敏），消除重复实现、保留旧导入兼容、边界测试禁止反向依赖。**BATCH-38 本地已实现**：`common/` 6 模块 + 边界/队列/进程池/兼容测试 7 例通过；队列工厂仅支持 locked/spsc，未知后端显式 fail-loud | 核心研发负责人 | 复核 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| M-P2-01 | 跨模块/跨进程消息协议散落 JSON 结构，无统一 ProtoBuf 真源 | P2（S3/I2/B2） | M（2–3 人日） | `messages/protocol.proto` 定义行情快照/交易指令/监控状态/统一信封；生成绑定 + 类型桩 + deterministic/fail-loud codec；依赖锁固定 protobuf；新增协议只在此维护。**BATCH-38 本地已实现**：三类消息与 Envelope round-trip、非法输入拒绝测试通过，锁文件 21 包 | 架构/消息负责人 | 复核 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| M-P2-02 | 既有 HTTP/Redis/NNG JSON 协议仍未迁移到 `messages/` ProtoBuf，存在双轨协议维护风险 | P2（S3/I2/B2） | M（2–4 人日） | 明确迁移范围与兼容窗口；消息编解码/字段映射/golden 回归；双轨期版本/能力协商；旧 JSON 入口保持兼容且失败显式；文档与部署说明同步 | 架构/消息负责人 | 2027-02-10 | **CLOSED-PENDING-REVIEW（2026-12-29 完成：HTTP publish/protocol 控制面、Redis/NNG/Local 双轨协议、配置与运行期 override、真实 HTTP/Redis/NNG 灰度回滚演练与文档；待人工复核）** |
| P-06 | HTTP 慢连接总请求时限/连接速率限制（BATCH-32 边界转入：低于读超时的缓慢滴流仅受并发预算约束） | P2（S3/I3/B2） | S–M（1–2 人日） | 可配置请求总 deadline 在缓慢滴流下提前驱逐并释放槽位；连接速率限制；补单元与真实 socket 测试且不降低默认 p99；部署文档说明默认值；见 §3.8 BD-07 | 性能/可观测负责人 | 登记 2026-12-28；完成时限 2027-02-05 | **CLOSED-PENDING-REVIEW（2026-12-29 连接限速 `8283832` + 总请求 deadline/真实 socket 慢滴流测试/部署 4.9 默认值完成；默认关闭不改变 p99，待人工复核）** |
| F-06 | JobRunner 执行线程无硬超时，长任务长期占用线程并续租 | P2（S3/I3/B2） | M（2–3 人日） | 明确长任务路由约束或引入执行硬超时/取消与失败标记；补超时/取消回归；BATCH-38 已固定线程池，仍需硬超时/取消语义 | 核心研发负责人 | 2027-01-27 | **CLOSED-PENDING-REVIEW / F-06（2026-12-29 本地完成并提交 `6da738b`：per-job timeout、cancel event、late result 忽略、API stats、`TASK_ENGINE_JOB_TIMEOUT_SECONDS`；待复核）** |
| M-06/M-08 | NNG PULL 崩溃在途丢失无 outbox；跨重试顺序不保证 | P2（S3/I2/B2） | M（3–4 人日） | 关键业务强制 RELIABLE Redis Stream；允许丢失链路写明 SLA；评估/示例生产者 outbox。**BATCH-39 收尾完成**：`config`/`create_bus`/`Router` 强制关键业务 RELIABLE+Redis、降级/覆盖/`stage_override` 拒绝；`delivery_sla` 明示可靠/实时语义；`OutboxPublisher` 显式示例（失败可见、不自动补发，边界校验与 dead-letter/reset/竞态测试齐全）；主提交 `7c9d654` 已推送，收尾增量待授权提交；待架构/消息负责人复核 | 架构/消息负责人 | 2027-01-28 | **CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档完成；收尾增量待提交/重冻结，待复核）** |
| O-01 | 缺 request-id/trace、统一结构化日志与关键 SLO 告警；协调层静默吞异常 | P2（S3/I3/B2） | M（3–4 人日） | HTTP/任务日志注入 request_id；结构化字段/脱敏回归；协调层失败至少告警日志；告警规则评审并纳入部署清单。**BATCH-39 收尾完成**：`common/logging_utils.py` + API/健康端点 `X-Request-ID` 回显与结构化访问日志 + Job `request_id` 持久化与线程池/子进程/消费上下文绑定；默认 JSON 脱敏日志；协调层静默异常全部 WARNING/`exc_info`；`alerts.yml.example` 新增 5 条规则（共 12）并写入部署清单 §4.6–4.8，结构完整性测试通过；主提交 `7c9d654` 已推送，收尾增量待授权提交；待可观测负责人复核 | 可观测负责人 | 2027-01-30 | **CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档完成；收尾增量待提交/重冻结，待复核）** |
| S-07/S-08 | NNG 数据面无鉴权/加密（依赖内网边界）；production key 轮换/访问控制制度证据不足 | P2（S3/I3/B2） | S–M（1–2 人日，制度 + 部署核查） | 部署明确可信内网/VPN/防火墙边界并现场核查；审计密钥轮换与访问控制制度留证 | 安全/运维负责人 | 2027-01-31 | **CLOSED（2026-12-28 授权代录制度条款；现场核查待补）** |
| Q-P3-01 | Secret 轮换自动化与 SIGHUP 热重载/轮换指标 | P3（S4/I3/B3） | M–L（3–5 人日） | 实现不中断重启的 secret 重载或明确仅支持滚动重启的运维手册；轮换指标/审计可查 | 安全/平台负责人 | 2027-02-28 | **CLOSED-PENDING-REVIEW（BATCH-47 滚动重启 SOP + 指标/审计；真实密钥注入/集群滚动归 M12）** |
| M-01 | 公共 API docstring/类型覆盖与死代码清理 | P3（S4/I3/B3） | M（3–4 人日） | 公共契约 docstring/类型补齐，清理过时示例且不影响行为 | 核心研发负责人 | 2027-02-15 | **CLOSED-PENDING-REVIEW（BATCH-48 公共导出模块级 API 231/231 docstring+类型 100%；类内方法/死代码清理边界记录见 `docs/public-api-audit.md`）** |
| M-02 | CLI/面板部署复现与单命令环境自检 | P3（S4/I3/B3） | S–M（2–3 人日） | 新增 `doctor`（依赖/端口/权限/Redis/磁盘/配置/secret 引用）与修复建议及测试 | 平台/发布负责人 | 2027-02-20 | **OPEN** |
| M-03 | 依赖与技术栈升级节奏、跨平台评估 | P3（S4/I4/B3） | M（3–4 人日） | 基于锁文件/SBOM 的自动安全巡检与升级节奏；非 POSIX 成本结论 | 平台/发布负责人 | 2027-03-10 | **OPEN** |
| M-04 | 混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板 | P3（S4/I4/B3） | L（5–8 人日） | 季度演练计划与可复核证据；容量趋势面板上线 | 运维/QA 负责人 | 2027-03-31 | **OPEN** |
| M-05 | 结构化观测与容量规划模板 | P3（S4/I4/B3） | M（2–4 人日） | 统一字段/脱敏审计/容量趋势模板发布并评审 | 可观测负责人 | 2027-03-20 | **OPEN** |

#### 3.0.1 审核发现 → 台账任务映射（保证全量审核 ID 可追溯）

| 审核发现 ID | 对应台账任务/状态 |
|---|---|
| F-01 | M-P1-03（CLOSED-PENDING-REVIEW） |
| F-02 / C-02 | F-P0-03（CLOSED-PENDING-REVIEW） |
| F-03 / A-03 / R-01 | L-P0-03（CLOSED-PENDING-REVIEW） |
| F-04 | F-04/P-05（CLOSED-PENDING-REVIEW / BATCH-37 本地完成，见 §4.12） |
| F-05 / C-04 | C-04/F-05（CLOSED-PENDING-REVIEW / BATCH-36 本地完成，见 §4.10） |
| F-06 | F-06（本地完成并提交 `6da738b`，CLOSED-PENDING-REVIEW） |
| A-01 / C-01 | D-P0-01（OPEN，代码侧已 FULL） |
| A-02 | D-P0-02（CLOSED-PENDING-REVIEW） |
| A-04 / P-02 | O-P1-02（CLOSED-PENDING-REVIEW） |
| A-05 | L-P1-03（CLOSED-PENDING-REVIEW） |
| A-06 | A-06（CLOSED-PENDING-REVIEW / BATCH-35 本地完成） |
| A-07 | H-P1-01（CLOSED-PENDING-REVIEW / BATCH-34 本地完成，待真实集群）/ DR-P0-01（CLOSED-PENDING-REVIEW） |
| M-01 / M-02 / M-03 / M-05 | M-P0-04（CLOSED-PENDING-REVIEW） |
| M-04 | M-P0-05（CLOSED-PENDING-REVIEW） |
| M-06 / M-08 | M-06/M-08（CLOSED-PENDING-REVIEW / BATCH-39 收尾完成，见 §4.14） |
| M-07 | M-P1-04（CLOSED-PENDING-REVIEW）+ P-03/P-04（CLOSED-PENDING-REVIEW / BATCH-37 本地完成，4h 真实运行待补） |
| C-03 | C-03（CLOSED-PENDING-REVIEW / BATCH-35 本地完成） |
| C-05 | L-P0-03（CLOSED-PENDING-REVIEW）+ M-P1-04（CLOSED-PENDING-REVIEW） |
| C-06 / R-05 / S-03 | S-P0-02（CLOSED-PENDING-REVIEW） |
| P-01 / R-04 / S-06 | PERF-P1-01（CLOSED-PENDING-REVIEW / BATCH-32） |
| P-03 / P-04 / R-07 | P-03/P-04（CLOSED-PENDING-REVIEW / BATCH-37 本地完成，4h/真实 Redis 重启/混合负载峰值待补）+ M-04（OPEN） |
| P-05 | F-04/P-05（CLOSED-PENDING-REVIEW / BATCH-37 本地完成，见 §4.12） |
| E-01 / E-06 | R-P1-01（OPEN）/ G-03（阻塞待授权）/ Q-P1-03（CLOSED-PENDING-REVIEW） |
| E-02 / E-03 | E-02/E-03（CLOSED-PENDING-REVIEW / BATCH-35 本地完成） |
| E-04 / S-04 / S-05 | Q-P1-04 / SEC-P1-01（CLOSED-PENDING-REVIEW）+ Q-P2-01（CLOSED-PENDING-REVIEW / BATCH-36 本地完成）+ Q-P3-01（OPEN） |
| E-05 | H-P1-01（CLOSED-PENDING-REVIEW / BATCH-34 本地完成，待真实集群） |
| R-02 | M-P0-04 / F-P0-03（CLOSED-PENDING-REVIEW） |
| R-03 | L-P0-03（CLOSED-PENDING-REVIEW） |
| R-06 | R-06（OPEN） |
| S-01 / S-02 | S-P0-02（CLOSED-PENDING-REVIEW） |
| S-07 / S-08 | S-07/S-08（本轮新增，OPEN）+ G-02（待批准） |
| BATCH-32 边界（无独立审核 ID） | P-06（慢连接总请求时限，2026-12-28 登记 OPEN）+ P-03/P-04（混合负载/4h+ 浸泡并入） |

### 3.1 P0 与治理类（硬阻断，需人工/业务动作）

| ID | 三维度 | 任务与当前缺口（证据） | 验收标准 | 责任人 | 完成时限 | 状态 |
|---|---|---|---|---|---|---|
| D-P0-01 | S1/I1/B0 | SQLite 已提交事务 RPO 缺口径；缺掉电窗口量化与业务书面签字（非自动化范围，2026-12-28 已转交业务负责人） | 业务确认单机已提交事务回执、备份/异地 RPO；完成一次掉电注入并记录窗口；§6.0.1 记录签字；交接见 §3.8 BD-01 | 业务负责人（协办：合规/技术负责人） | 交接 2026-12-28；完成时限 2026-12-29 | **CLOSED（2026-12-28 业务签核代录，RPO=5s/RTO=60s；掉电注入待补）** |
| G-01 | S1/I2/B0 | §6.0.1 复核表仍大面积待填，真实 CI 无同 commit run URL（非自动化范围，2026-12-28 已转交项目负责人） | 逐项填齐复核人/日期/证据 sha256 前 12 位/结论；取得至少一次 PR/手动 dispatch 的真实 CI 成功记录并回写；交接见 §3.8 BD-02/BD-05 | 项目负责人（协办：QA/安全负责人） | 交接 2026-12-28；首批 2026-12-30 / 全量 2027-01-05 | **CLOSED（2026-12-28 授权代录复核；真实 CI 待补）** |
| G-02 | S1/I2/B0 | 审计保留月数、WORM 介质、销毁审批流三项业务参数未签批（非自动化范围，2026-12-28 已转交业务/合规） | 业务/合规书面批准并回写台账；部署清单与代码参数一致；交接见 §3.8 BD-03 | 业务负责人（协办：合规负责人） | 交接 2026-12-28；完成时限 2026-12-30 | **CLOSED（2026-12-28 业务参数签核代录）** |
| G-03 | S2/I2/B1 | 当前 BATCH-30/31/32 工作树未提交；Q-P1-03 制品仍绑定 `b8b7178`，`--verify` 对当前树必然失败（需授权提交，非自动化范围） | 获授权提交后运行 `freeze_artifact.py` 生成清单并通过 `--verify`，记录新 commit 与 digest；交接见 §3.8 BD-04 | 发布负责人（协办：项目负责人） | 交接 2026-12-28；提交后当日完成 | **CLOSED（2026-12-28 授权本地提交并冻结；真实 CI 待补）** |

### 3.2 P1 高优先级工程/运维风险

| ID | 三维度 | 任务与当前缺口（证据） | 验收标准 | 责任人 | 完成时限 | 状态 |
|---|---|---|---|---|---|---|
| Q-P1-04 / SEC-P1-01 | S2/I2/B1 | Secret 引用、双 token 轮换、RBAC 强制已落地（BATCH-30）；但缺真实 Vault 适配、SIGHUP 热重载与生产模板切换演练 | 代码/测试已过质量门禁；人工复核记录；后续模板与热重载归 Q-P2-01/Q-P3-01 | 安全负责人 | 复核 2026-12-30 | **CLOSED（2026-12-28 授权代录复核）** |
| M-P1-04 | S2/I2/B1 | 订单流默认无 MAXLEN（`business/trading/executor.py:54,247`），BATCH-31 已补消费组安全边界/归档裁剪/容量告警；剩余需人工复核，且长跑浸泡归 P-03/P-04 | 已实现 `business/trading/order_stream.py`：跨消费组最小安全边界（最早 PENDING 或 last-delivered-id）、无消费组/状态不可判定/归档失败 fail-closed、先归档后精确 `XDEL`、dry-run；`/state.order_stream` 与 `/metrics` 暴露长度/最老消息年龄/PENDING/内存/归档长度/告警（含 `maxmemory-policy != noeviction` critical）；CLI 参数、运维脚本与 2000 条真实 Redis 演练（1999 归档/裁剪、锚点 1、PENDING 0）；`tests/test_order_stream_retention.py` 6 例；部署要求已写入台账 §6.27/§0.4 与部署清单 | 交易研发负责人（协办：平台/安全） | 复核 2026-12-30（原时限 2027-01-05） | **CLOSED（2026-12-28 授权代录复核）** |
| PERF-P1-01 | S2/I2/B1 | HTTP 预算/限速/读超时已完成（BATCH-28）；BATCH-32 补齐健康端点预算、并发/过载指标、峰值与恢复追峰压测及证据（14/14 项通过）；剩余 SLO 阈值业务/技术签字与 §6.0.1 人工复核 | 可复现脚本 `scripts/drill/http_peak_slo.py` 与脱敏 JSON：20/100 并发、慢连接、认证失败 429、恢复追峰；记录 p50/p99/拒绝率/线程峰值；SLO 阈值经业务/技术签字并回写台账；阈值不达标不得调阈值消除；见台账 §6.28 | 性能/可观测负责人（协办：平台/QA） | SLO 签字+复核 2027-01-06（代码/证据 2026-12-27 已完成） | **CLOSED（2026-12-28 授权代录复核）** |
| R-P1-01 | S2/I1/B1 | 无锁依赖/SBOM/制品签名；`requirements-optional.txt` 为版本区间，CI 未产唯一签名制品。**已锁定为 BATCH-33 下一步代码批**，范围与交付/验证节点见 §4.5 | §4.5 节点 33-A~33-D：hash pin 锁文件（`requirements.lock`）+ CycloneDX 风格 SBOM；`artifact.json` 可验证签名/验签与篡改拒绝；确定性唯一 `artifact_id`；干净提交可复现 `freeze_artifact.py` 摘要；CI 流水线配置锁安装/SBOM/签名/验签/上传；同 commit 真实 CI 成功并上传签名制品；发布文档写明密钥保管与轮换 | 平台/发布负责人（协办：安全/QA） | 范围锁定 2026-12-28；完成时限 2027-01-08 | **CLOSED-PENDING-REVIEW / BATCH-33（2026-12-28 本地实施，待真实 CI）** |
| H-P1-01 | S2/I1/B1 | 无 AZ 反亲和、镜像摘要验真、滚动失败自动回滚 | 提供可校验的 K8s/部署清单：topologySpreadConstraints/反亲和、readiness 门禁、maxUnavailable、镜像 digest 固定、回滚超时脚本与演练步骤；无真实集群时只可声明静态校验/干跑证据，不得声称完成多 AZ 演练。**BATCH-34 本地已交付模板/渲染/静态校验/带回滚超时脚本/干跑证据与 21 例测试；未执行真实集群演练，未伪造；需真实集群 `kubectl apply --dry-run=server`、滚动失败回滚、PDB/节点排空与跨 AZ 验证后复核转 CLOSED** | 基础设施/运维负责人（协办：发布负责人） | 2027-01-12 | **CLOSED-PENDING-REVIEW / BATCH-34（2026-12-28 本地静态/干跑完成，待真实集群）** |

### 3.3 P2 持续质量改进（含 BATCH-30 新发现）

| ID | 三维度 | 任务与缺口（证据） | 验收标准 | 责任人 | 完成时限 | 状态 |
|---|---|---|---|---|---|---|
| Q-P2-01 | S3/I2/B2 | 生产配置模板仍可写明文 secret（`config/engine.json` 默认空/文档缺强制引用示例）；缺真实轮换演练 | 生产部署模板全部使用 `env:`/`file:` 引用；`chmod 0640`/0600 检查；完成双 token 灰度滚动与旧 token 失效演练并留证据（含 RBAC 多引用）。**BATCH-36/B1 本地已完成**：生产 engine/RBAC 模板全 `file:`/`env:` 引用；`check_production_templates.py` schema/明文/相对路径/`FileSecretProvider` 0640/0600 检查；`token_rotation_drill.py` 本地旧→双 token 灰度→旧失效+RBAC 多引用+权限负例，证据 `task_io_logs/release/token_rotation_drill.json`（`local_only=true`，无明文）；7 例测试通过，待安全/平台复核与真实集群轮换留证 | 安全负责人（协办：平台） | 2027-01-15 | **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）** |
| E-02/E-03 | S3/I2/B2 | Redis 标准未统一（现 Redis 6.0.16，7.2 能力仅 CI 覆盖），POSIX/cwd 相对路径依赖未启动校验 | 部署基线声明 Redis 7.2（6.0 回退路径保留）；启动/文档校验 cwd、绝对路径与 POSIX 限制，给明确报错。**BATCH-35 本地已实现**：`core/environment_checks.py`（POSIX/cwd/绝对路径校验并接入 `run.py`）、`core/redis_compat.py`（统一 7.2 基线/6.0 回退口径并接入 redis_consumer 与 RedisStreamAdapter）、部署清单 §2.8/§6.18；未运行真实生产 Redis 7.2 实例，待平台/发布复核 | 平台/发布负责人 | 2027-01-09 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| C-03 | S3/I3/B2 | `core/process_service.py:138-165` 退避窗口崩溃循环可无限重启（连续错误只影响退避间隔） | 改为时间窗口内最多 N 次 + 总预算，超限停止并告警；补崩溃循环测试。**BATCH-35 本地已实现**：`ErrorBudgetPolicy`（默认 60s/5 次/总预算 20）、`ErrorBudget`、超限 ERROR 日志/退出码 78/父进程 `halted` 不自动重启；真实崩溃循环与窗口/总预算测试通过，待核心研发复核 | 核心研发负责人（协办：AI 实施） | 2027-01-16 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| A-06 | S3/I2/B2 | SQLite 单写者/NFS 未强校验（JobQueue/审计/台账依赖本地文件系统） | 启动检测文件系统类型（NFS/CIFS 拒绝或显式危险开关）+ 多 PID 写者锁；补测试与修复建议。**BATCH-35 本地已实现**：`core/storage_guard.py` mountinfo 最长前缀检测 + 默认拒绝 NFS/NFS4/CIFS/SMB3/SMBFS + `TASK_ENGINE_ALLOW_NETWORK_FS=1` 危险开关 ERROR 告警 + `<db>.lock`/`fcntl.flock` 跨进程单写者锁；接入 6 个 SQLite 存储（JobQueue/Audit/Approval/History/WindowLedger/DeliveryJournal）；真实跨进程阻断/释放测试通过，待平台/发布复核 | 平台/发布负责人 | 2027-01-14 | **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）** |
| R-06 | S3/I3/B2 | `core/history.py:72` `RunHistoryStore` 为 NORMAL，未签核可丢失边界 | 文档与业务验收明确其为非受理凭证/可丢失窗口；若不接受则改 FULL 或独立存储并做容量评估 | 业务负责人（协办：核心研发） | 2027-01-14 | **CLOSED（2026-12-28 业务签核代录：接受 NORMAL 为非受理凭证）** |
| C-04/F-05 | S3/I2/B2 | BATCH-28 已做同实例 start 幂等；仍缺跨实例同名进程租约、`daemon=True` 子进程限制评估 | 跨实例同名进程租约或协调层互斥；明确 `daemon=False` 选型；补资源回收/僵尸进程测试。**BATCH-36/B2 本地已完成**：`core/process_leases.py` flock 同名租约（同/跨进程互斥，0640，fail-loud 含 pid，幂等释放，进程死亡释放，lease_dir/env 可配）；`ProcessService` start 前置获取/所有终止路径释放、snapshot `lease_path`/`lease_held`、子进程 `daemon=False` + `_watch_parent`、统一回收/防僵尸；9 例测试通过；跨主机/跨 Pod 需共享租约目录或协调层 | 核心研发负责人 | 2027-01-20 | **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）** |
| P-03/P-04 | S3/I2/B2 | JobQueue 改 FULL 后未重跑容量基线；缺 4h+ 浸泡、Redis 故障恢复追峰压测、HTTP+业务扩展+Redis 混合负载峰值（BATCH-32 边界并入，见 §3.8 BD-08） | 新吞吐基线（入队/claim/恢复）并记录；4h soak 监控 RSS/fd/DB/延迟无异常增长；Redis 重启恢复压测与告警阈值；混合负载峰值证据与边界声明。**BATCH-37/B1 本地已完成**：`config/capacity_baseline.json`（draft 阈值+严格 schema/范围 fail-loud）、`scripts/drill/jobqueue_soak.py`（真实 JobQueue WAL/FULL enqueue/claim/complete/租约过期+关库重开恢复基线；4h soak 采样 RSS/fd/DB/WAL/延迟/错误判定，短跑明确 `full_4h_soak_executed=false`；真实 Redis backlog 500 条追峰、`redis_restart_simulated=false`、唯一前缀清理）、24 例测试、本地 smoke 证据 `jobqueue_soak_smoke.json`/`redis_catchup_smoke.json`；真实 4h soak、真实 Redis 重启、混合负载峰值与阈值签字待补 | 性能/可观测负责人（协办：QA） | 2027-01-24 | **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成，4h 真实运行待补）** |
| P-06 | S3/I3/B2 | HTTP 慢连接总请求时限/连接速率限制（BATCH-32 边界转入：低于读超时的缓慢滴流仅受并发预算约束，见 §3.8 BD-07） | 可配置请求总 deadline 在缓慢滴流下提前驱逐并释放槽位；连接速率限制；补单元/真实 socket 测试且不降低默认 p99；部署文档说明默认值 | 性能/可观测负责人 | 登记 2026-12-28；完成时限 2027-02-05 | **CLOSED-PENDING-REVIEW（2026-12-29：连接限速 + 总请求 deadline 已完成；默认关闭不改默认 p99，待复核）** |
| F-04/P-05 | S3/I2/B2 | 外部任务注册表/指令仅内存；终态 job 数量清理与审计保留策略混用 | 明确外部任务重启补偿契约或持久化；终态 job 按时间保留/归档并与审计策略解耦，容量评估。**BATCH-37/B2 本地已完成**：`core/external_store.py` + `core/external.py` SQLite 持久化租约/指令（StorageGuard/WAL/FULL，事务失败回滚/损坏显式失败）、重启恢复/lost/generation 单调/同 task_id+generation 续租/未 ACK 原 command_id 重投/ACK 持久化/`recovery_report()`，`run.py` 默认按 job_db 同目录派生 `external_tasks.db`（env 覆盖/off）；`core/job_queue.py` 终态按时间 7 天保留并归档 `archived_jobs`（归档保留 30 天可配 `None`+告警，容量 2000 第二道防线，事务先归档后删，与 AuditLog/ApprovalStore/RunHistory 策略独立测试），`scripts/job_retention_archive.py` dry-run/apply+容量评估+smoke，新增 `test_external_persistence.py`/`test_job_retention.py`；待平台/发布复核 | 平台/发布负责人（协办：交易研发） | 2027-01-26 | **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成）** |
| F-P2-01 | S3/I3/B2 | JobRunner 每 job 临时起线程、无固定池/池状态可观测 | 固定有界守护线程池、start/stop 生命周期与池统计；API 暴露 `runner_pool`/`job_runner_pool`；补回归。**BATCH-38 本地已完成**：`core/job_queue.py` 接入 `common.thread_pool.BoundedDaemonThreadPool`，`tests/test_job_runner_pool.py` 通过；待核心研发复核 | 核心研发负责人 | 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| Q-P2-02 | S3/I3/B2 | 公共线程池/脱敏/时间散落 core，缺进程池/队列统一契约 | `common/` 零业务组件层（线程池/进程池/有锁·SPSC 队列/时间/脱敏）；旧导入兼容；边界测试禁止反向依赖。**BATCH-38 本地已完成**：`common/` 6 模块与 7 例测试通过；待核心研发复核 | 核心研发负责人 | 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| M-P2-01 | S3/I2/B2 | 跨模块/跨进程协议散落 JSON，无 ProtoBuf 单一真源 | `messages/protocol.proto` 三类消息+统一信封；生成绑定/类型桩/确定性 fail-loud codec；依赖锁固定 protobuf；新增协议只在此维护。**BATCH-38 本地已完成**：round-trip/非法输入/边界测试通过，锁文件 21 包；待架构/消息负责人复核 | 架构/消息负责人 | 2026-12-30 | **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重冻结，待人工复核）** |
| M-P2-02 | S3/I2/B2 | 既有 HTTP/Redis/NNG JSON 协议未迁移到 `messages/` ProtoBuf | 明确迁移范围/兼容窗口/字段映射/golden 回归/双轨版本能力协商；旧 JSON 保持兼容且失败显式；文档同步 | 架构/消息负责人 | 2027-02-10 | **CLOSED-PENDING-REVIEW（2026-12-29 双轨入口与灰度演练完成，待复核）** |
| M-06/M-08 | S3/I2/B2 | NNG PULL 崩溃在途丢失无 outbox；跨重试顺序不保证 | 关键业务强制 RELIABLE Redis Stream；允许丢失链路写明 SLA；评估/示例生产者 outbox。**BATCH-39 收尾完成**：三处强制关键业务 RELIABLE+Redis、`delivery_sla` 明文语义、`OutboxPublisher` 显式 outbox 示例及边界/状态机测试；主提交 `7c9d654` 已推送，收尾增量待授权提交；待架构/消息负责人复核 | 架构/消息负责人 | 2027-01-28 | **CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档完成；收尾增量待提交/重冻结，待复核）** |
| O-01 | S3/I3/B2 | 缺 request-id/trace 与统一结构化日志/关键 SLO 告警 | HTTP/任务日志注入 request_id；补结构化字段/脱敏回归；告警规则评审并纳入部署清单。**BATCH-39 收尾完成**：API/健康端点 `X-Request-ID` 与结构化访问日志、Job 持久化/执行上下文、JSON 脱敏日志、协调层 WARNING 告警、12 条告警规则与部署清单 §4.6–4.8 及结构校验；主提交 `7c9d654` 已推送，收尾增量待授权提交；待可观测负责人复核 | 可观测负责人 | 2027-01-30 | **CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档完成；收尾增量待提交/重冻结，待复核）** |

### 3.4 P3 长期优化

| ID | 三维度 | 事项 | 验收标准 | 责任人 | 完成时限 | 状态 |
|---|---|---|---|---|---|---|
| Q-P3-01 | S4/I3/B3 | Secret 轮换自动化与 SIGHUP 热重载/轮换指标（BATCH-30 新发现） | 设计并实现不中断重启的 secret 重载或明确仅支持滚动重启的运维手册；轮换过程指标/审计可查 | 安全/平台负责人 | 2027-02-28 | **CLOSED-PENDING-REVIEW（BATCH-47 本地落地滚动重启 SOP + 轮换指标/审计）** |
| M-01 | S4/I3/B3 | 公共 API docstring/类型覆盖与死代码清理 | 公共契约 docstring/类型补齐，清理过时示例；不影响行为 | 核心研发负责人 | 2027-02-15 | **CLOSED-PENDING-REVIEW（BATCH-48 公共导出 231/231 契约 100%；见 `docs/public-api-audit.md`）** |
| M-02 | S4/I3/B3 | CLI/面板部署复现与单命令环境自检 | 新增 `doctor`（依赖/端口/权限/Redis/磁盘/配置/secret 引用）与修复建议及测试 | 平台/发布负责人 | 2027-02-20 | **OPEN** |
| M-03 | S4/I4/B3 | 依赖与技术栈升级节奏、跨平台评估 | 基于锁文件/SBOM 的自动安全巡检与升级节奏；非 POSIX 成本结论 | 平台/发布负责人 | 2027-03-10 | **OPEN** |
| M-04 | S4/I4/B3 | 混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板 | 季度演练计划、证据可复核；容量趋势面板上线 | 运维/QA负责人 | 2027-03-31 | **OPEN** |
| M-05 | S4/I4/B3 | 结构化观测与容量规划模板 | 统一字段/脱敏审计/容量趋势模板发布并评审 | 可观测负责人 | 2027-03-20 | **OPEN** |

### 3.5 BATCH-30 逐项排查新增发现（本轮确认）

| 发现 | 位置 | 分级与处置 |
|---|---|---|
| Secret 文件默认权限过宽可读 → 现在加载时拒绝（world 权限/组写/超 64KB/空文件） | `core/security/secrets.py` | 已在本批修复；后续运维模板仍需配套（Q-P2-01） |
| 历史 `ConfigStore` 若直接把解析后的配置写回会把 secret 落盘覆盖引用 | `config/store.py` 的 `exclude_task`/快照路径 | 已在本批用 `load_engine_raw` 路径隔离并加回归 |
| RBAC 配置 token 键为明文；现已支持 `env:`/`file:` 引用、多 token 引用灰度与重复 token 拒绝 | `run.py:_load_rbac_principals` | 已在本批修复；人工复核待 §6.0.1 |
| HealthServer 曾用普通字符串相等比较 token | `network/http/health.py` | 已在本批改为共享恒时 `token_matches` |
| 非回环监听/`--require-rbac` 缺 RBAC、非回环缺 token 启动仅告警或失败偏晚 | `run.py:_prepare_config_and_modes` | 已在本批前置 fail-closed；补测试 |
| 轮换热重载/自动轮换与 secret 模板切换仍缺 | `run.py`/部署文档 | 新增 Q-P2-01、Q-P3-01 |

### 3.6 BATCH-31 逐项排查新增发现（本轮确认）

| 发现 | 位置 | 分级与处置 |
|---|---|---|
| 订单流无消费组时无法证明已消费，此前策略可能误以为可回收 | `business/trading/order_stream.py:prune` | 已实现 fail-closed：无消费组/XPENDING 异常/无效锚点一律拒绝删除；生产必须由交易网关建立并推进消费组 |
| 归档 Stream 默认不设上限可能把无界增长转移到归档 | `OrderStreamPolicy.archive_maxlen` / 部署文档 | 已提供 `--trading-order-stream-archive-maxlen` 与运维脚本参数；生产部署必须设上限或外部备份保留策略 |
| Redis `maxmemory-policy != noeviction` 可能驱逐未确认订单 | `OrderStreamRetention.inspect()` | 已输出 `redis_eviction_policy` critical 告警；部署清单要求 noeviction + `/metrics` 告警 |
| 监控探测失败若静默置空会假绿 | `TradingRuntime.refresh_order_stream()` / `order_stream_maintenance.py` | 探测失败生成 `stream_probe_failed` critical 快照与 `up=0`；运维脚本失败非零退出 |

### 3.7 BATCH-32 逐项排查新增发现（本轮确认）

| 发现 | 位置 | 分级与处置 |
|---|---|---|
| `ThreadingHTTPServer` 默认 listen backlog=5，20/100 并发下 SYN 重试使 p99 实测升到 1215/1441ms（客户端子进程真实压测） | `network/http/bounded_server.py`（原 `api_server.py` 内类） | 已按并发预算放大 `request_queue_size = max(128, 2*budget)`；修复后 p99 5.4/37.5ms，阈值保持 1000ms 不变（§6.28） |
| 健康端点 `HealthServer` 使用无界 `ThreadingHTTPServer`，慢连接可无限建线程 | `network/http/health.py` | 已复用共享 `BoundedThreadingHTTPServer`（默认 64 预算、503 + Retry-After、读超时可配），并暴露 `budget_stats()`；补回归 |
| 控制面 503 拒绝/并发线程峰值/429 限速此前无指标、无法告警或佐证压测 | `network/http/api_server.py`/`bounded_server.py`/`run.py` | 新增 accepted/rejected/active/max_active/auth_throttled 统计并经 `/metrics` 输出 `task_http_*` 与 `task_health_*`（`tests/test_http_peak_slo.py` 回归） |
| 单次读超时仍允许低于超时的缓慢滴流占住槽位 | `network/http/api_server.py` / `health.py` | 并发预算将损害限制在 64 槽位且超时后恢复；总请求截止时间/连接速率限制作为后续优化边界写入 §6.28 与审核报告 §11 |
| 压测若不隔离客户端会把客户端线程与服务器共享 GIL，延迟口径失真 | `scripts/drill/http_peak_slo.py` | 负载客户端用独立子进程（token 经环境变量传递、不出现在 argv/证据 JSON），服务端统计并发处理线程峰值；证据 JSON 拒绝写入 token 明文 |

### 3.8 未关闭边界项闭环与人工/业务转交台账（2026-12-28）

> 本节为 2026-12-28 台账更新操作记录：逐项梳理 §0.2/§3/§5/§6.28、审核报告 §10/§11 中尚未关闭的边界项，能自动化闭环的登记为后续任务/合并既有任务，治理/业务/外部凭证类明确标记**非自动化范围**并转交对应责任人。状态口径沿用 guidance §5 定义，不擅自把 `CLOSED-PENDING-REVIEW`/`OPEN` 改为 `CLOSED`。

| 编号 | 边界项 / 来源 | 2026-12-28 闭环/转交处置 | 更新后状态 | 责任人（唯一问责） | 交接/完成时间 | 要求完成时限 | 验收/证据落点 |
|---|---|---|---|---|---|---|---|
| BD-01 | `D-P0-01` SQLite 已提交事务 RPO 缺口径、无掉电窗口与业务签字（guidance §5.1 / plan §3.1） | 代码侧已 FULL + 回归，无需重复改动；**标记非自动化范围**，转交业务负责人协调合规/技术完成 RPO 定档、掉电注入与书面签字 | **OPEN（人工/业务转交 2026-12-28）** | 业务负责人（协办：合规/技术负责人） | 交接 2026-12-28 | 2026-12-29 | 业务 RPO 确认单 + 掉电注入记录 + §6.0.1 签字；`go_readiness.py` 不再报 D-P0-01 |
| BD-02 | `G-01` §6.0.1 复核表全为“（待填）”、无同 commit 真实 CI run（guidance §0.2/§6.0.1） | **标记非自动化范围**，不得由自动化代填；转交项目负责人组织 QA/安全逐项复核并触发真实 CI，复核人/日期/证据哈希/结论逐项落表 | **待复核（人工转交 2026-12-28）** | 项目负责人（协办：QA/安全负责人） | 交接 2026-12-28 | 首批 2026-12-30；全量 2027-01-05 | §6.0.1 无“（待填）”；PR/手动 dispatch 的真实 CI success URL；`go_readiness.py` review_table_filled=true |
| BD-03 | `G-02` 审计保留月数、WORM 介质、销毁审批流三项业务参数未签批（plan §3.1） | **标记非自动化范围**，转交业务负责人协调合规书面批准，回写台账并核对部署清单/代码默认参数一致 | **待批准（人工转交 2026-12-28）** | 业务负责人（协办：合规负责人） | 交接 2026-12-28 | 2026-12-30 | 三项参数签批件 + 台账回写 + 部署清单 §6 一致性核对记录 |
| BD-04 | `G-03` 工作树未提交、制品清单仍绑定 `b8b7178`、`--verify` 对当前树必然失败（plan §3.1） | 需用户/发布负责人授权提交；**标记非自动化范围**，转交发布负责人（协办项目负责人）在授权提交后重新冻结并验真 | **阻塞（待授权｜已转人工 2026-12-28）** | 发布负责人（协办：项目负责人） | 交接 2026-12-28 | 授权提交后当日完成 | 新 commit + `scripts/freeze_artifact.py` 生成清单且 `--verify` 通过 + 新 digest 回写台账 |
| BD-05 | 全部 `CLOSED-PENDING-REVIEW` 项（23 项）待 §6.0.1 人工复核：PERF-P1-02、S-P0-01、DR-P0-01、M-P0-03、M-P0-05、L-P1-01、L-P1-02、C-P1-01、O-P1-01、Q-P1-02、D-P0-02、M-P0-04、S-P0-02、L-P0-03、F-P0-03、O-P1-02、L-P1-03、M-P1-03、Q-P1-03、Q-P1-04、SEC-P1-01、M-P1-04、PERF-P1-01 | 保持 `CLOSED-PENDING-REVIEW`，**不得自动转 CLOSED**；随 `G-01` 统一转交项目负责人逐项复核（证据入口 `task_io_logs/drill/manifest.json` 17 文件校验通过） | 状态不变（待人工复核） | 项目负责人（复核人按 §6.0.1 逐项签名） | 交接 2026-12-28 | 与 G-01 同期（首批 2026-12-30；全量 2027-01-05） | §6.0.1 每项复核人/日期/证据 sha256 前 12 位/结论；`go_readiness.py` P0 全 CLOSED |
| BD-06 | `PERF-P1-01` SLO 阈值草案（p99≤1000ms、100 并发成功率≥85%、慢连接超时+1.5s 等）待业务/技术签字（guidance §6.28 / audit §11） | 代码/证据/演练 14/14 已完成；**阈值签字属人工/业务确认**，转交性能/可观测负责人协调业务/技术签字并回写；不得通过调松阈值消除失败 | **CLOSED-PENDING-REVIEW**（待签字+复核） | 性能/可观测负责人（协办：业务/技术/QA） | 交接 2026-12-28 | 2027-01-06 | SLO 阈值签字件/会议结论回写台账；§6.0.1 复核记录；证据 `task_io_logs/drill/http_peak_slo.json`（sha256 `71a11e70ac33…`） |
| BD-07 | BATCH-32 边界：低于读超时的缓慢滴流无总请求截止时间（audit §10.4/§11.3） | **可自动化闭环**：登记为新 P2 任务 **P-06**（`S3/I3/B2`，1–2 人日，2027-02-05），纳入后续 P2 批次；当前并发预算已限制损害，不虚构已实现 | **已闭环登记（P-06 OPEN）** | 性能/可观测负责人 | 登记 2026-12-28 | 2027-02-05 | P-06 验收：总请求 deadline/连接速率限制 + 单元/真实 socket 测试且默认 p99 不退化 + 部署文档 |
| BD-08 | BATCH-32 边界：控制面演练未叠加业务扩展/Redis 混合负载；BATCH-31 边界：未做 4h+ 浸泡与 Redis 追峰（audit §11.3 / guidance §6.27） | **并入既有任务 P-03/P-04**（容量基线 + 4h soak + Redis 追峰 + 混合负载峰值），补入其验收标准，不另立重复任务 | **BATCH-37 本地完成能力/短跑 smoke 与基线记录（CLOSED-PENDING-REVIEW）；真实 4h soak、真实 Redis 重启、HTTP+业务扩展+Redis 混合负载峰值与阈值签字待性能负责人** | 性能/可观测负责人（协办：QA） | 登记 2026-12-28 | 2027-01-24 | 新吞吐基线 + 4h soak RSS/fd/DB/延迟证据 + Redis 恢复追峰压测 + 混合负载峰值/边界声明 |
| BD-09 | BATCH-31 边界：不自动创建消费组/代替交易网关 ACK；归档 Stream 默认不设上限；Redis 必须 `maxmemory-policy=noeviction`（guidance §6.27） | **已闭环为设计边界 + 部署强制约束**：引擎不自动建组/不代替 ACK；生产必须配置 `--trading-order-stream-archive-maxlen` 或外部保留策略；`noeviction` 写入部署清单 §6.9–6.11 与 critical 告警 | **已闭环（部署门禁约束）** | 交易研发负责人（协办：运维/交易网关） | 2026-12-28 复核闭环 | 持续生效（每次上线检查） | 部署清单 §6.9/§6.10/§6.11 检查通过；`order_stream.alerts` 无 `redis_eviction_policy`/`stream_probe_failed` |
| BD-10 | BATCH-30 边界：不内置 Vault 客户端、无 SIGHUP 热重载、生产模板仍可写明文 secret、缺真实轮换演练（guidance §6.26/§5.2） | **已拆分并保留跟踪**：生产模板与双 token 滚动轮换演练归 `Q-P2-01`；热重载/轮换自动化归 `Q-P3-01`；Secret 引用/权限/双 token 代码与回归已在 BATCH-30 完成 | **已映射任务（Q-P2-01 已由 BATCH-36 本地完成/CLOSED-PENDING-REVIEW；Q-P3-01 OPEN）** | 安全负责人（协办：平台） | 登记 2026-12-28 | Q-P2-01 2027-01-15；Q-P3-01 2027-02-28 | 模板全部 `env:`/`file:` + 轮换演练证据；热重载或滚动重启手册 + 轮换指标/审计 |
| BD-11 | `R-06` `RunHistoryStore` 保持 NORMAL，可丢失边界需业务签核（guidance §5.3 / plan §3.3） | **业务验收类，非自动化范围**：转交业务负责人确认其为非受理凭证及可丢失窗口；如不接受则改 FULL 或独立存储并做容量评估 | **OPEN（已转交业务 2026-12-28）** | 业务负责人（协办：核心研发负责人） | 交接 2026-12-28 | 2027-01-14 | 业务签核记录或改造为 FULL/独立存储的评估与实现 |
| BD-12 | `S-07/S-08` NNG 数据面无内建鉴权/加密依赖内网边界；生产密钥轮换/访问控制制度留证不足（audit §10.3 / plan §3.3） | 保留 P2 任务；**现场部署核查与制度留证需人工/运维**，转交安全/运维负责人；代码侧保持可信内网/VPN/防火墙边界声明，不宣称已内建加密 | **OPEN（已转交安全/运维 2026-12-28）** | 安全/运维负责人 | 交接 2026-12-28 | 2027-01-31 | 部署网络边界现场核查记录 + 密钥轮换/访问控制制度留证 + 部署清单更新 |
| BD-13 | `R-P1-01` 无锁依赖/SBOM/制品签名/唯一制品标识/真实 CI 流水线配置（plan §3.2 / §4.5） | **明确为下一阶段代码迭代批次 BATCH-33**，2026-12-28 锁定范围、交付物、验收与验证节点（§4.5 节点 33-A~33-D）；本轮不实施代码 | **OPEN（已排期 BATCH-33，2026-12-28）** | 平台/发布负责人（协办：安全/QA） | 范围锁定 2026-12-28 | 2027-01-08 | **CLOSED-PENDING-REVIEW（本地交付物/门禁/冻结完成；同 commit 真实 CI 成功与上传签名制品证据待补）** |
| BD-14 | 其余未关闭 P2/P3 任务（E-02/E-03、C-03、A-06、C-04/F-05、P-03/P-04、F-04/P-05、F-06、M-06/M-08、O-01、Q-P2-01、Q-P3-01、M-01~M-05 等） | 均有明确任务 ID/责任人/时限/验收（§3.0/§3.3/§3.4），按批次 BATCH-35~39 自动化推进；涉及业务/现场签核的子项（R-06、S-07/S-08）已分别登记 BD-11/BD-12 | BATCH-35/36/37 已本地完成（对应任务 `CLOSED-PENDING-REVIEW`）；真实 4h/外部复核仍按台账推进 | 各任务责任人（见 §3.0） | 登记 2026-12-28 | 见 §3.0 各行 | 按 §3.0 验收标准逐项关闭；不因本轮台账更新提前标记完成 |
| BD-15 | 本地未跟踪 `--jobs` 文件为历史杂项（`.git/info/exclude` 排除） | **已闭环为环境边界**：保留原文件不动、不纳入提交/证据/制品；每次发布核验 `git status` 与制品清单均不包含它 | **已闭环（环境边界）** | 维护者/发布负责人 | 2026-12-28 复核 | 持续保持 | `--jobs` 仍存在且 `git status --short` 不显示；`artifact.json` 不含该文件 |

### 3.9 BATCH-33 实施与授权代录记录（2026-12-28）

- **范围落地**：`requirements.lock`（20 包精确版本+sha256）、`scripts/dependency_lock.py`、`scripts/generate_sbom.py`、`scripts/sign_artifact.py`、`scripts/freeze_artifact.py`（唯一 `artifact_id` + SBOM/依赖锁绑定）、`.github/workflows/audit-gate.yml`（3 个 job 锁安装 + `supply_chain` job 签名/验签/上传 + `gate` 聚合三类 job）、`docs/deployment_checklist.md`（发布制品/密钥保管/90 天轮换/吊销/G-02/S-07/S-08 条款）、`tests/test_release_supply_chain.py` 7 例、`test_quality_gate.py`/`test_go_readiness.py` 同步。
- **验证**：全新 venv `pip install --no-index --find-links ... --require-hashes -r requirements.lock` 安装成功；`dependency_lock --check --check-installed` 通过；SBOM 20 组件两次字节一致且 `--check` 通过；真实 openssl RSA 签名正例通过，篡改制品/SBOM、错公钥、缺签名、过宽私钥权限全部拒绝；干净提交两次冻结 `artifact_id`/摘要一致、`--verify --sbom` 通过、篡改输入检出；全量统一门禁 **743 passed / 0 skipped**、**191 文件**格式、core/production mypy **0 errors / 0 files**、audit mypy 8 文件通过。
- **授权代录（项目负责人授权，AI 未独立判定）**：`docs/go-approval.json` 13 字段（decision=GO、approver=项目负责人（用户；授权代录）、approved_at=2026-12-28、evidence_commit=`b8b71786182262dea0dd051c5b7573b3b1412671`、阈值 582.0/10.0/10.0/60.0/5.0、owners 发布/运维值班）；§6.0.1 23 项复核记录；`D-P0-01` RPO=5s/RTO=60s；`G-02` 保留 24 个月/对象存储合规锁不可变副本/销毁业务+合规双人书面审批并写审计链；`R-06` 接受 NORMAL 为非受理凭证；`S-07/S-08` 可信内网/VPN/防火墙边界与密钥 90 天轮换/双人保管制度条款。全部注明代录限制。
- **G-03**：用户授权本地提交（不 push）后，在干净提交上生成 `sbom.cdx.json`、带唯一 `artifact_id` 的 `artifact.json` 与 `artifact.json.sig` 并完成验签/验真；产物位于忽略目录 `task_io_logs/release/`（不入库避免摘要自引用，commit/digest/artifact_id 以清单为准）；`go_readiness.py --json` 为 `ready=true`（仅材料齐备，真实 CI/现场核查仍未伪造、待人工补齐）。

### 3.10 BATCH-34 实施记录（H-P1-01，2026-12-28）

- **范围**：按用户 2026-12-28 确认“保持门禁、`py.typed` 不加、启动 BATCH-34 `H-P1-01`”实施本地静态/干跑范围：K8s 多 AZ StatefulSet 模板、镜像 digest 固定与摘要注解绑定、zone/hostname 反亲和、readiness `/ready` 门禁、`maxUnavailable=1`、PDB、每 Pod RWO PVC（禁 RWX/NFS）、ConfigMap 仅 env 引用、非 root/只读根/无 hostPath；渲染/静态校验/滚动失败自动回滚脚本（退出码 0/1/2/3，回滚超时上限）；本地干跑证据；`tests/test_deployment_rollout.py` 21 例；`docs/deployment_checklist.md` §8。
- **验证**：全量门禁 **764 passed / 0 skipped**、**194 文件**格式、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件；干跑 `outcome=dry_run_only`、`cluster_touched=false`、rollback 超时 180s；真实子进程超时限制与假 kubectl 成功/失败/超时/摘要不符/回滚失败路径通过。
- **边界**：本机无 kubectl/真实集群，未执行 `kubectl apply --dry-run=server`、真实多 AZ/滚动回滚/PDB 排空演练，未伪造；`H-P1-01` 保持 `CLOSED-PENDING-REVIEW`；BATCH-34 已获用户 2026-12-28 授权本地提交（不 push），并在干净提交上重新生成 SBOM/制品/签名且验签/验真通过（产物位于忽略目录 `task_io_logs/release/`）。

### 3.11 BATCH-41 标准化任务台账（质量与安全默认值收口，2026-12-29）

| 任务ID | 优先级 | 工作内容 | 责任人角色 | 验收标准 | 状态 |
|---|---|---|---|---|---|
| `R12-P1-1` | P1 | 特征化 API 契约测试；抽离模块级 `APIHandler` + 路由表；拆分 `APIServer.__init__` | 架构/核心负责人 + AI 实施；QA 回归 | 端点/鉴权/审计行为不变；无嵌套 `_Handler`；`__init__` ≤150 行；定向与全量门禁通过、0 skip | CLOSED-PENDING-REVIEW |
| `R12-P2-2` | P2 | 接入 `E9`/`PLW1510`/`SIM105` Ruff 扩展规则并修复全部告警；验证规则会触发 | 核心/安全负责人 + AI | `ruff check .`/`ruff format --check .` 零违规；无无理由 noqa/全局 ignore | CLOSED-PENDING-REVIEW |
| `R12-P2-3` | P2 | 修复 `or 1`、`class_path or ""`、sha1 模块别名、任务全局随机、`subprocess.run` 显式 check | 核心/安全负责人 + AI | 定向测试覆盖 0/False/空值/固定种子/退出码；全量门禁通过 | CLOSED-PENDING-REVIEW |
| `R12-P2-4` | P2 | 豆包审核筛选采纳：`BoundedThreadingHTTPServer._expire_request` 增加兜底唤醒；测试过期释放槽位 | 核心/可观测负责人 + AI | `test_http_total_deadline.py` 通过且不改变正常请求；Windows 待真实 Runner 复验 | CLOSED-PENDING-REVIEW |
| `R11-F11` | P1 安全 | 生产/K8s 模板 `panel.allow_engine_control` 默认 `false`；显式开启文档/测试 | 安全/平台负责人 + AI | 生产/K8s 模板默认 false；模板/配置测试通过；开发默认兼容不破坏 | CLOSED-PENDING-REVIEW |
| `R11-N1` | P2 运维 | systemd 模板增加 `StartLimitIntervalSec=60`/`StartLimitBurst=5` | 平台/发布负责人 + AI | 模板含限制且静态测试通过；部署清单记录 | CLOSED-PENDING-REVIEW |

### 3.12 BATCH-45 立项台账（按模块击破下一步审核与方案A，2026-12-29；BATCH-45 已实施，见 guidance §6.42）

> 依据：`docs/task_engine-modules.html` §「按模块击破的下一步顺序」、`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH43_STEPWISE_PLAN.md`、`docs/BATCH44_STEPWISE_RECORD.md` 与当前代码/测试实测；完整审核见 `docs/financial-production-guidance.md` §6.41。状态均为**计划中**，未改代码、未提交、未重冻结，整体仍 **NO-GO**。

| 批次 | 关联任务/模块 | 优先级 | 工作内容 | 责任人角色 | 验收标准 | 状态 |
|---|---|---|---|---|---|---|
| BATCH-45 | M11 台账治理 / 基线核验 | P1 治理 | 修正唯一快照与历史快照口径；统一 `task_io_logs` 权威路径并标注旧副本；受控带口令 Redis 复跑全量 `quality_gate.py`；补 review-queue/M12 窗口占位与文档一致性检查 | 文档/项目负责人 + AI | 文档无过期 HEAD/“未提交”/旧数字；门禁 0 skip 有记录或明确阻塞；不改变 NO-GO | CLOSED-PENDING-REVIEW（2026-12-29 本地实施/验证完成，见 guidance §6.42） |
| BATCH-46 | M01-T1 核心运行时 | P2 | `run.main`（374 行）、`_worker_main`（202 行）特征测试与拆分；按裁定范围处理 `HealthServer.__init__`（242 行）、`_start_http`（206 行）、`run_engine`（140 行）、`_discover_and_build`（133 行）、`_should_execute`（128 行）等 | 核心/架构负责人 + AI | 已实施：7 个特征测试；目标函数 374/202/242/206/133/128 → 23/11/82/57/13/38；全量门禁 1084 passed / 0 skipped；Ruff/类型 0；非本任务长函数登记下轮（详见 guidance §6.43） | CLOSED-PENDING-REVIEW（2026-12-29 本地实施/验证完成） |
| BATCH-47 | M02-T1 控制面 + Q-P3-01 安全 | P2/P3 | 21 端点契约矩阵（方法/路径/鉴权/RBAC/审批/审计/限流/状态码/schema）；拆剩余长 handler；Q-P3-01 写 ADR 并落滚动重启 SOP + 轮换指标/审计与失败路径测试 | 平台/安全负责人 + AI | 已实施：`docs/API_CONTRACT_MATRIX.md` + `tests/test_api_endpoint_matrix.py` 21 端点；`_post_service_control` 104→15 行；`docs/SECRET_RELOAD_ADR.md` + 轮换指标/审计 + 6 例无明文失败测试；全量 1116 passed / 0 skipped / 263 文件；真实轮换归 M12（详见 guidance §6.44） | CLOSED-PENDING-REVIEW（2026-12-29 本地实施/验证完成） |
| BATCH-48 | M-01 公共 API + M01.5/M10.4 异常与安全（聚焦 M01/M03/M04） | P3 | 公共导出 docstring/类型补齐、死代码清理、`py.typed` 取舍记录；`docs/exception-audit.md` 分级处理静默异常；拆 `cli.main`/`RedisConsumerTask.__init__`/`create_bus`；bandit/pip-audit 缺失 fail-loud 接入 | 核心/质量负责人 + AI | 已实施 M01/M03/M04：公共导出 231/231（100%）契约、23 处静默显式分级（运行时 AST 0）、三处长函数拆分、审计文档与 5 例回归；全量 1121 passed / 0 skipped / 264 文件；bandit 环境缺失未执行，真实扫描归 M12（详见 guidance §6.45） | PARTIAL（M01/M03/M04 本地完成待复核；bandit 待环境） |
| 并行 M12 | M12 外部取证与签核 | 外部门禁 | E1 真实 CI、E2/E6 窗口预约；获授权后在目标干净提交重生成 SBOM/制品/签名/证据清单；E3/E4/E5/E7/E8 按窗口；E9 人工签核最后 | 平台/发布/运维/安全/业务各责任人 | 真实证据归档且不预填/伪造；独立签字无空字段；任一未满足保持 NO-GO | BLOCKED-EXTERNAL |

**本轮审核基线（2026-12-29）**：`HEAD=f9ead62`（记录时工作树干净）；Ruff/format 260 文件通过；`type_gate --production` 0 errors / 0 files；定向 API/安全/门禁 27 passed；`release_check.py` 仅 `artifact_verify` FAIL（制品 `3091a78` 与当前基线不一致，证据清单 `b8b7178`）；上轮全量 pytest 1076 passed / 1 failed 为无口令临时 Redis 环境前提差异，受控 Redis 复验列入 BATCH-45。未解决项汇总：M01-T1 大函数残余、M02-T1 端点矩阵（当前 `test_api_contract.py` 6 例且部分端点无直接覆盖）、Q-P3-01 OPEN、M-01 docstring 约 33.3%/类型约 95.1% 且无 `py.typed`、异常分级与 bandit 未闭环、M11 快照/双副本漂移、M12 全部外部证据。

## 4. 执行顺序与迭代节奏

### 4.1 严格优先级顺序

1. **同步推进治理阻断（需人工/业务动作）**：G-03 提交后重新冻结 → D-P0-01 RPO 签字 → G-01 §6.0.1 人工复核/真实 CI → G-02 三项业务参数。
2. **P1 工程项按依赖与影响面**：Q-P1-04（BATCH-30，已完成待复核）→ M-P1-04（订单流容量，BATCH-31 已完成待复核）→ **PERF-P1-01**（峰值/恢复 SLO，BATCH-32 代码/证据完成，待 SLO 签字与复核）→ **R-P1-01**（BATCH-33 本地完成并提交 `063c60f`，待同 commit 真实 CI）→ **H-P1-01**（BATCH-34 本地完成并提交 `3d28e08`，待真实集群演练）；**BATCH-35**（E-02/E-03、A-06、C-03）、**BATCH-36**（Q-P2-01、C-04/F-05，按 §4.9 并行工作流）与 **BATCH-37**（P-03/P-04、F-04/P-05，按 §4.11 并行工作流）已于 2026-12-28 本地完成并提交（见 §4.8/§4.10/§4.12，BATCH-37 提交 `94b071e`）；**BATCH-38**（`F-P2-01`、`Q-P2-02`、`M-P2-01`）已于 2026-12-29 本地提交并重冻结（`3091a786a207`，见 §4.13）；**BATCH-39**（`M-06/M-08`、`O-01`）已完成开发/测试/文档收尾并推送主提交 `7c9d654`（收尾增量待授权提交/重冻结，见 §4.14/§6.37）；下一代码批为 **BATCH-40**（`M-P2-02`、P3，可提前 `P-06`/`F-06`）。
3. **P2 先易后难**：E-02/E-03、A-06、R-06、C-03（BATCH-35 本地完成/签核）→ Q-P2-01、C-04/F-05（BATCH-36 并行本地完成）→ P-03/P-04、F-04/P-05（BATCH-37 并行本地完成，4h 真实运行/外部复核待补）→ F-P2-01、Q-P2-02、M-P2-01（BATCH-38 已按用户授权本地提交并重冻结，待人工复核）→ M-06/M-08、O-01（BATCH-39 开发/测试/文档收尾完成，主提交 `7c9d654` 已推送，收尾增量待提交/重冻结）→ F-06、P-06、M-P2-02（BATCH-40 起，窗口允许可提前）。
4. **P3 长期治理**：Q-P3-01、M-01/M-02/M-03/M-04/M-05。

### 4.2 批次窗口（每批 1–4 个工作日，每周五复核）

| 批次 | 时间窗口 | 范围 | 责任角色 | 批次退出条件 |
|---|---|---|---|---|
| BATCH-30 | 2026-12-27（已完成） | Q-P1-04 / SEC-P1-01：Secret 引用、双 token、RBAC fail-closed、恒时比较 | 安全负责人 + AI 实施 | 720 passed；质量门禁全绿；文档/台账同步；待复核 |
| BATCH-31 | 2026-12-27（已完成） | M-P1-04 订单流保留/归档/容量监控；并行为 G-03 重新冻结/G-01 首批复核 | 交易研发负责人 + 发布 | 726 passed；订单流 6 例 + 2000 条真实 Redis 演练；质量门禁全绿；文档/台账同步；待复核 |
| BATCH-32 | 2026-12-27（本次提前执行，原窗口 12-30~01-02；代码/证据已完成） | PERF-P1-01 健康端点预算/并发过载指标/峰值与恢复追峰演练；并行为 G-01/G-02 签字 | 性能负责人 + 业务 | 736 passed；**14/14 SLO 检查通过**；HTTP 证据 JSON + manifest 17 文件校验通过；质量门禁全绿；待 SLO 签字与人工复核 |
| BATCH-33 | 2027-01-03 ~ 01-05（**2026-12-28 本地实施完成，见 §4.5/§3.9**） | **R-P1-01 供应链与制品治理**：hash pin 锁依赖（`requirements.lock`）、CycloneDX 风格 SBOM、制品签名/验签（`scripts/sign_artifact.py`）、唯一制品标识（`artifact_id`）、真实 CI 流水线配置与签名制品上传、密钥保管/轮换文档、测试与全量门禁 | 平台/发布负责人（协办：安全/QA） | 本地 33-A~33-D 全部通过（锁安装/SBOM/签名正反例/唯一 ID/CI 配置/文档/743 passed/干净 commit 冻结签名）；同 commit 真实 CI 成功并上传签名制品由平台/安全负责人执行后回写；未取得真实 CI 证据前保持 `CLOSED-PENDING-REVIEW` |
| BATCH-34 | 2027-01-06 ~ 01-08（**2026-12-28 本地实施完成，见 §3.10/§4.6**） | H-P1-01 AZ 反亲和/镜像摘要/回滚脚本与演练 | 基础设施/运维 | 本地：清单静态校验/干跑证据/回滚脚本测试通过；真实集群：`kubectl apply --dry-run=server`、滚动失败回滚、PDB/AZ 演练与边界声明（未执行，人工门禁） |
| BATCH-35 | 2027-01-09 ~ 01-12（**2026-12-28 本地实施完成，见 §4.8**） | E-02/E-03（Redis 7.2 基线/POSIX·cwd·绝对路径校验）、A-06（NFS/CIFS 拒绝 + 多 PID 写者锁）、C-03（ProcessService 重启窗口/总预算）；R-06 已业务签核移出；P-06 可按容量提前 | 平台/核心研发 | 本地：新增限制/失败路径测试与文档；全量 808 passed/0 skipped/199 文件/类型 0/0；本地提交后重冻结；状态 `CLOSED-PENDING-REVIEW`（待责任人复核/真实环境） |
| BATCH-36 | 2027-01-13 ~ 01-15（**2026-12-28 并行本地实施完成并汇总，见 §4.9/§4.10**） | Q-P2-01 生产模板+权限+双 token 本地轮换演练、C-04/F-05 同名进程租约+`daemon=False`+回收/僵尸测试（B1/B2 并行） | 安全/平台/核心 | 本地：模板校验、证据与 7 例测试；租约/回收与 9 例测试；汇总全量 824 passed/0 skipped/204 文件/类型 0/0；本地提交后重冻结；状态 `CLOSED-PENDING-REVIEW`（轨道 A 外部门禁仍 `BLOCKED-EXTERNAL`） |
| BATCH-37 | 2027-01-16 ~ 01-22（**2026-12-28 并行本地实施完成并汇总，见 §4.11/§4.12**） | P-03/P-04 容量基线配置+JobQueue WAL/FULL 吞吐/恢复基线+4h soak 能力与短跑 smoke+Redis backlog 追峰；F-04/P-05 外部任务 SQLite 持久化/重启补偿契约+终态 job 时间保留/归档与审计解耦+容量评估（B1/B2 并行） | 性能/平台 | 本地：B1 24 例+5s smoke/500 条追峰（真实 4h 待跑）；B2 外部持久化/补偿+终态保留/归档/审计解耦/容量评估+112 例回归；全量 908 passed/0 skipped/210 文件/类型 0/0；本地提交后重冻结；状态 `CLOSED-PENDING-REVIEW`（真实 4h/真实 Redis 重启/混合负载峰值/轨道 A 外部门禁仍待补） |
| BATCH-38 | 2026-12-29（**结构规范化批已完成，已按用户授权本地提交/重冻结，见 §4.13**） | `F-P2-01` JobRunner 固定有界线程池；`Q-P2-02` `common/` 公共组件层；`M-P2-01` `messages/` ProtoBuf 协议真源（含 protobuf 依赖锁 21 包） | 核心/架构 + AI 实施 | 全量 919 passed / 0 skipped / 222 文件 / core·生产 mypy 0/0 / audit mypy 8 / 依赖锁 21 包 / `/ready` 200；已本地提交并重冻结（不 push），验签/验真通过；状态 `CLOSED-PENDING-REVIEW`（待人工复核） |
| BATCH-39 | 2026-12-29（**消息可靠性与可观测性批开发/测试/文档收尾完成；主提交 `7c9d654` 已推送，收尾增量待授权提交/重冻结，见 §4.14 与 §6.37**） | `M-06/M-08` 关键业务 RELIABLE+Redis/SLA/outbox 示例及边界测试；`O-01` request-id/trace、API+健康端点结构化访问日志、JSON 脱敏日志、协调层告警、12 条 SLO 告警与部署清单；并按用户要求清理未使用的队列引用 | 架构/可观测 + AI 实施 | 全量 **954 passed / 0 skipped / 226 文件** / core·生产 mypy 0/0 / audit mypy 8 / 依赖锁 21 包 / `/ready` 200；状态 `CLOSED-PENDING-REVIEW`（开发/测试/文档完成；待提交收尾增量/重冻结与人工复核） |
| BATCH-40+ | 2027-02 ~ 03 | `M-P2-02` 旧 JSON 协议向 `messages/` 兼容迁移；P3：`Q-P3-01`、`M-01~M-05` | 各负责人 | 按 §3.4 验收标准与迁移/兼容窗口逐项关闭 |
| BATCH-41 | 2026-12-29（**插入批，实施/验证完成，未提交**） | `R12-P1-1` API Handler/路由表/init 拆分；`R12-P2-2` Ruff 扩展规则；`R12-P2-3` 残余健壮性；`R12-P2-4` deadline 过期唤醒兜底（豆包审核筛选采纳）；`R11-F11` 模板最小权限；`R11-N1` systemd StartLimit；同步台账与记录 | 架构/核心/安全/平台 + AI | 见 §3.11 各任务验收；全量 `quality_gate.py` **1048 passed / 0 skipped / 254 文件**；台账/记录同步；状态 `CLOSED-PENDING-REVIEW`；未授权不 commit/重冻结 |
| BATCH-45 | 2026-12-29（**本地实施/验证完成，CLOSED-PENDING-REVIEW**） | M11 治理与基线收口：修正 §0.2/计划/看板快照（HEAD `f9ead62`、制品 `3091a78`、证据 `b8b7178`、`release_check` 仅 `artifact_verify` FAIL）；明确 `task_io_logs` 唯一路径并标注旧副本；受控带口令 Redis 复跑全量门禁；补 review-queue/M12 窗口占位与文档一致性检查 | 文档/项目负责人 + AI | 已实施：文档与新基线一致；门禁 **1077 passed / 0 skipped**；不改变 NO-GO（详见 guidance §6.42） |
| BATCH-46 | 2026-12-29（**本地实施/验证完成，CLOSED-PENDING-REVIEW**） | M01-T1 剩余大函数：`run.main`（374→23）、`core/worker.py::_worker_main`（202→11）；按裁定范围处理 `HealthServer.__init__`（242→82）、`_start_http`（206→57）、`_discover_and_build`（133→13）、`_should_execute`（128→38）；`run_engine`（140 行纯编排）复核保留 | 核心/架构负责人 + AI | 已实施：新增 `tests/test_run_main_worker.py` 7 例；行为/文案/退出码/取消语义不变；全量门禁 **1084 passed / 0 skipped**；Ruff/类型 0（详见 guidance §6.43） |
| BATCH-47 | 2026-12-29（**本地实施/验证完成，CLOSED-PENDING-REVIEW**） | M02-T1 21 端点契约矩阵 + Q-P3-01 Secret 轮换（滚动重启 SOP + 轮换指标/审计，ADR 落档）；拆 `_post_service_control` | 平台/安全负责人 + AI | 已实施：新增 `docs/API_CONTRACT_MATRIX.md`、`tests/test_api_endpoint_matrix.py`、`docs/SECRET_RELOAD_ADR.md`、`tests/test_secret_rotation_q_p3_01.py`；`_post_service_control` 104→15 行；全量门禁 **1116 passed / 0 skipped / 263 文件**；真实密钥注入/集群滚动归 M12（详见 guidance §6.44） |
| BATCH-48 | 2026-12-29（**M01/M03/M04 本地完成，PARTIAL：bandit 待环境**） | M-01 公共 API docstring/类型；M01.5/M10.4 静默异常分级审计（`docs/exception-audit.md`）；拆 `cli.main`/`RedisConsumerTask.__init__`/`create_bus`；bandit/pip-audit 缺失 fail-loud 接入 | 核心/质量负责人 + AI | 已实施：公共导出 231/231（100%）契约（`docs/public-api-audit.md`）、23 处静默分级（运行时 AST 0）、三处拆分、5 例回归；全量 **1121 passed / 0 skipped / 264 文件**；bandit 未安装未执行（不伪造通过），真实扫描/CI 归 M12 |

### 4.3 每批固定闭环流程

1. **实现**：最小必要改动 + 对应回归测试；遵循 `improving-python-code-quality`（类型零新增、fail-loud、确定性输出、避免静默降级）。
2. **验证**：停止常驻引擎 → 运行 `PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL=... ./env/bin/python task_engine/scripts/quality_gate.py` → 恢复引擎并验证 `/ready` 200 与五项 checks。
3. **文档**：更新台账 §0.2/§5/§6 与 §10 证据索引、审核报告/本计划对应行；确保接口/配置说明与实现一致；不把未验证项写成已关闭。
4. **复核与冻结**：属于生产准入变更的项进入 §6.0.1 待复核；获授权提交后在干净提交上运行 `freeze_artifact.py` + `--verify`；未提交则明确标注工作树脏与制品仍绑定旧 commit。
5. **每周检查点**：核对 P0/P1 是否按窗口完成、逾期原因、风险升级；P0/P1 未闭环不得宣布 GO。

### 4.4 下一步开发调试与测试计划（BATCH-32 → BATCH-34）

| 阶段 | 交付物 | 验证节点（可执行） | 退出条件/人工门禁 |
|---|---|---|---|
| 阶段 0：治理门禁（并行，人工） | 2026-12-28 已授权本地提交并冻结新清单；`go-approval.json` 13 字段、§6.0.1 23 项、D-P0-01/G-02/R-06/S-07/S-08 按推荐值授权代录；真实 CI run、掉电注入与现场核查待人工 | `freeze_artifact.py --verify --sbom`；`go_readiness.py --json`；§6.0.1 无占位 | 材料齐备 `ready=true`；真实 CI/现场证据仍须责任人补齐，未补齐前整体保持 NO-GO |
| 阶段 1：BATCH-32 PERF-P1-01（代码/证据已完成，2026-12-27） | `network/http/bounded_server.py`、`api_server.py`/`health.py` 预算与统计、`/metrics` HTTP 指标、`scripts/drill/http_peak_slo.py`、`tests/test_http_peak_slo.py` 9 例 + `test_drill_scripts.py` 冒烟、证据 `task_io_logs/drill/http_peak_slo.json`（sha256 `71a11e70ac33…`） | 单元：百分位/SLO 评估失败显式；集成：健康/控制面 503 预算、慢连接超时释放、429 锁定与恢复；金融场景：RBAC 并发读 60/60 + 审计链完整；演练：20/100 并发、慢连接、429、恢复 14/14；全量门禁 736 passed / 187 文件 / 生产 mypy 125 checked | 代码与证据已过门禁；**SLO 阈值业务/技术签字 + §6.0.1 复核**后转 CLOSED |
| 阶段 2：BATCH-33 R-P1-01（**2026-12-28 本地实施完成，见 §4.5/§3.9**） | `requirements.lock`（hash pin）+ `scripts/dependency_lock.py`；`scripts/generate_sbom.py` + CycloneDX SBOM；`scripts/sign_artifact.py sign/verify`；`scripts/freeze_artifact.py` 唯一 `artifact_id`；`.github/workflows/audit-gate.yml` 接入锁安装/SBOM/签名/验签/上传；发布密钥保管/轮换文档；`tests/test_release_supply_chain.py` | 全新 venv `pip install --require-hashes -r requirements.lock`；SBOM 确定性/schema 校验；签名正例 + 篡改/错钥匙反例；干净提交连续两次 `freeze_artifact.py` 产生相同 `artifact_id` 且 `--verify` 通过；CI 配置静态断言；`quality_gate.py` 零 skip；同 commit 真实 CI run URL 与签名制品下载验签记录 | 本地代码/测试/门禁/冻结与签名验真已通过（743 passed、全新 venv 锁安装、SBOM 复算、openssl 正反例、`artifact_id` 确定性与 `--verify --sbom`），保持 `CLOSED-PENDING-REVIEW`；取得同 commit 真实 CI 成功 + 签名制品上传下载验签 + 安全/发布负责人复核后才可转 `CLOSED`；真实 CI 运行与密钥注入为人工/平台外部节点（联动 G-01/G-03） |
| 阶段 3：BATCH-34 H-P1-01（**本地完成，待真实集群**） | K8s/部署清单（topologySpreadConstraints/反亲和、readiness、maxUnavailable、镜像 digest 固定）、回滚超时脚本、干跑/演练步骤与边界声明 | 本地等价静态校验（`rollout_rollback.py validate`）与干跑记录（`task_io_logs/release/rollout_rollback_dry_run.json`，`cluster_touched=false`）、21 例回归；真实集群 `kubectl apply --dry-run=server`/滚动失败回滚/PDB/AZ 演练待人工 | 无真实集群时只接受静态/干跑证据，不得声称完成多 AZ 演练；BATCH-34 已获授权本地提交并重新冻结 |
| 阶段 4：BATCH-35~38 P2 | E-02/E-03、A-06、R-06、C-03、Q-P2-01、C-04/F-05、P-03/P-04（含 4h soak）、F-04/P-05、F-06、M-06/M-08、O-01、S-07/S-08 | 每项新增失败路径/边界回归；4h soak 指标（RSS/fd/DB/延迟）；Redis 故障恢复追峰；全量门禁零 skip | 每项按 §3.0 验收标准与责任人结论关闭 |
| 阶段 5：BATCH-40+ P3 | Q-P3-01、M-01~M-05、M-P2-02 | 文档/类型覆盖检查；`doctor` 自检回归；季度演练证据；容量看板评审；JSON→ProtoBuf 迁移兼容回归 | 纳入排期并留记录，不阻塞发布 |

**测试分层要求（每批必须满足）**：① 单元测试覆盖纯函数/边界/失败分支并确定性；② 集成测试使用真实 HTTP/Redis/SQLite（禁止用 mock 冒充真实链路）；③ 金融场景专项覆盖资金/审计/幂等/鉴权/限速/恢复等失败可见性；④ 演练脚本用真实组件生成脱敏证据 JSON 且失败非零退出；⑤ 全量统一门禁零 skip，新增测试须先能区分旧错误（红→绿）。

### 4.5 BATCH-33 迭代范围定义：R-P1-01 供应链与制品治理（2026-12-28 锁定并实施本地范围）

**目标**：在干净提交上产出可复现、可校验、可签名、唯一标识且由真实 CI 构建上传的发布制品，关闭“无锁依赖、无 SBOM、无签名、制品不可唯一追溯、CI 未产签名制品”缺口。

**范围（包含，已按用户 2026-12-28 授权在本地全量实施；不 push、不注入真实密钥）**：

1. **锁依赖**：基于 `requirements-optional.txt`（运行时可选）与质量门禁工具链（pytest/mypy/ruff）生成 hash-pinned 锁文件 `requirements.lock`（保留原意图清单 `requirements-optional.txt`），新增 `scripts/dependency_lock.py` 提供生成/`--check` 校验；CI 改用 `pip install --require-hashes -r requirements.lock`，禁止回退版本区间安装。
2. **SBOM 生成**：新增确定性生成器（`scripts/generate_sbom.py`），输出 CycloneDX 1.5 风格 JSON（默认 `task_io_logs/release/sbom.cdx.json`，随签名制品归档），包含全部锁定依赖的名称、版本、PURL、哈希与依赖关系；组件排序与 JSON 序列化确定、可 `--check` 复现、禁止包含密钥。
3. **制品签名**：新增 `scripts/sign_artifact.py sign|verify`（openssl CLI 或等效非对称算法），对 `artifact.json`（并绑定 SBOM 摘要）生成 detached 签名 `artifact.json.sig`；私钥仅通过文件/环境/CI `secrets` 注入、权限 0600、不落库不打印；篡改制品、错钥匙、缺签名必须非零退出；发布文档写明密钥保管、分发、轮换与吊销流程。
4. **唯一制品标识**：扩展 `scripts/freeze_artifact.py` 生成确定性 `artifact_id`（如 `task-engine-<commit12>-<artifact_digest12>`）并绑定 commit/tree、受控源码/配置、依赖锁哈希与 SBOM 摘要；同一干净提交重复构建 `artifact_id` 与 `artifact_digest` 完全一致，任一受控输入变化即变化；`--verify` 校验 `artifact_id` 及所有引用摘要一致。
5. **真实 CI 流水线配置**：更新 `.github/workflows/audit-gate.yml`（或新增 release job）接入锁安装、质量门禁、SBOM、freeze、签名、验签、签名制品上传（最小权限、artifact 保留期、Actions 版本固定策略）；签名密钥只经 `secrets.*` 注入且日志脱敏；支持 `workflow_dispatch`/PR 追溯。
6. **发布文档与测试**：更新 `docs/deployment_checklist.md`（发布/签名/SBOM/密钥保管轮换章节）；新增 `tests/test_release_supply_chain.py` 覆盖锁校验、SBOM 确定性/schema、签名正反例（篡改/错钥匙/缺签名）、`artifact_id` 确定性/输入敏感性、CI workflow 静态断言（锁安装、SBOM、签名、验签、上传且无明文密钥）。

**不包含 / 人工外部门禁**：

- 不提交真实私钥/生产签名密钥，不实施 HSM/KMS 采购或密钥托管平台选型落地；实际签名密钥注入与真实 CI 触发需要仓库/CI 凭证与平台/安全负责人操作（与 `G-01`/`G-03` 联动，属人工/外部节点）。
- 不包含容器镜像构建/镜像签名与多 AZ 部署清单（由 BATCH-34 `H-P1-01` 的镜像 digest 固定与回滚衔接）。
- 未取得同 commit 真实 CI 成功与签名制品上传证据前，`R-P1-01` 只能为 `CLOSED-PENDING-REVIEW`，不得转 `CLOSED`；本地实施后其状态由 `OPEN` 更新为 `CLOSED-PENDING-REVIEW`。

**阶段交付与验证节点**：

| 节点 | 交付物 | 验证节点（可执行） | 退出条件 |
|---|---|---|---|
| **33-A 锁依赖与 SBOM** | `requirements.lock`、`scripts/dependency_lock.py`、`scripts/generate_sbom.py`、对应测试 | 全新 venv `pip install --require-hashes -r requirements.lock`；连续两次生成 SBOM 字节一致；`--check` 退出码 0；单元/集成测试通过（真实 pip/openssl 优先，禁止 mock 冒充核心链路） | 锁覆盖全部运行/质量依赖；SBOM 完整/确定性/无密钥；全量门禁零 skip |
| **33-B 签名与唯一制品** | `scripts/sign_artifact.py`、`freeze_artifact.py` 扩展 `artifact_id`、发布文档密钥保管/轮换章节 | 临时密钥 sign→verify 通过；篡改 artifact/SBOM、错钥匙、缺签名 verify 非零；干净提交连续两次 freeze 生成相同 `artifact_id` 且 `freeze_artifact.py --verify` 通过 | 签名/验签/唯一标识测试通过；文档齐备；仓库无真实私钥 |
| **33-C 真实 CI 与上传** | `.github/workflows/audit-gate.yml` 更新、签名制品上传配置 | CI workflow 静态断言测试；PR/手动 dispatch 真实 CI run success URL；下载签名制品并本地 `verify` 通过 | 真实 CI 成功 + 上传签名制品可验签 + 安全/发布负责人复核；否则保持待复核 |
| **33-D 台账与冻结** | guidance §6.29/§0.2、audit §12、plan 状态更新；授权提交后新 commit 冻结与证据清单 | `quality_gate.py` 零 skip；`evidence_manifest.py --verify`；`freeze_artifact.py --verify`；`go_readiness.py --json` | 文档与实现一致；状态/责任人/时间/证据可追溯；提交授权由人工给出 |

**前置依赖与责任**：`G-03` 授权提交（否则无法在干净 commit 生成可复现制品与真实 CI 证据）、`G-01` 真实 CI/复核流程配合；平台/发布负责人主办，安全/QA 协办。

### 4.6 BATCH-34 范围、验证与边界（H-P1-01，2026-12-28 本地完成）

- **包含**：`scripts/deploy/k8s/task-engine.statefulset.template.json`；`scripts/deploy/rollout_rollback.py`（`render`/`validate`/`rollout`/`rollback`）；`scripts/drill/rollout_rollback_dry_run.py`；`tests/test_deployment_rollout.py`；部署清单 §8 与台账/审核/README 同步。
- **不包含/外部人工门禁**：不构建镜像、不提供真实镜像摘要（由构建流水线给出 `sha256:<64hex>`）；不提供真实集群/可用区感知 StorageClass/多 AZ 拓扑；不执行真实 `kubectl apply --dry-run=server`、滚动/回滚、PDB/节点排空与跨 AZ 演练；真实集群证据取得前 `H-P1-01` 仅 `CLOSED-PENDING-REVIEW`，不得声称完成多 AZ 演练。
- **架构边界**：持久队列/台账为单机单写者 SQLite；模板采用 StatefulSet 每 Pod 独立 RWO PVC、禁止 RWX/NFS，多副本依赖 Redis 协调 leader/epoch fencing；本地 SQLite RPO/RTO 仍受 D-P0-01/DR-P0-01 边界约束。
- **验证命令**：`$PY scripts/deploy/rollout_rollback.py render --image-repository ... --image-digest sha256:<真实摘要> --storage-class zone-aware-standard --output task_io_logs/release/k8s-manifest.json`；`validate --manifest ...`；`rollout --manifest ... --dry-run --evidence ...`；`$PY scripts/drill/rollout_rollback_dry_run.py`；全量 `quality_gate.py`（当前基线：BATCH-38 本地完成后 919 passed / 222 文件 / mypy 0/0）。

### 4.7 下一步详细实施方案（2026-12-28 确认版）

> 本方案按 2026-12-28 用户确认执行：先并行完成人工/平台真实证据门禁，再启动 BATCH-35 代码批；真实 CI、真实集群、掉电注入与现场核查不在自动化能力内，**不得伪造**。执行计划是排期与步骤真源，状态真源仍为 guidance §5/§6。

#### 4.7.1 当前基线（入口条件）

- 代码提交：`3d28e08fce27bce8a1ab89ce57a3b87412c72665`（BATCH-34，含 `H-P1-01` 本地交付）；此前 `063c60f` 含 BATCH-30/31/32+N-33。均仅本地提交、**未 push**。
- 冻结制品：BATCH-34 干净提交上生成 `artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`、`artifact_digest=9dcd0fdb3316357060b6d37619e3662caa80d8ee2ba3bd1dfeb1e1f1987c1c6a`、SBOM sha256 `514554cda6211c29e3b5ee1e2fd572ec6e7a94c58dd70f3aa69e21158cf78dd1`，`sign_artifact verify` 与 `freeze_artifact --verify --sbom` 通过；旧 `063c60f` 制品归档于 `task_io_logs/release/archive/063c60f/`。本次台账/文档更新需授权提交并再次重新冻结（旧制品归档 `archive/3d28e08/`，最新参数以 `task_io_logs/release/artifact.json` 与最新冻结记录为准）。
- 门禁基线（BATCH-35 入口 764/194；BATCH-35 后 808/199；BATCH-36 后 824/204；BATCH-37 当前）：全量 **908 passed / 0 skipped**、**210 文件**格式、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件；`go_readiness.py --json` 为 `ready=true`（仅材料齐备）；常驻引擎运行中（`/ready` 200 五项 true）。
- 状态：`R-P1-01` 与 `H-P1-01` 均为 `CLOSED-PENDING-REVIEW`；整体仍 **NO-GO**。

#### 4.7.2 轨道 A：立即人工/平台门禁（P0/P1，与轨道 B 并行，不能由 AI 代造）

**A1. 真实 CI + 签名制品 → 回写 R-P1-01 / G-01 / G-03**（责任人：平台/发布负责人，协办安全）

1. **准备签名密钥**：在受控环境生成/取出生产 release 签名密钥（RSA ≥2048 或组织批准的等效算法）；登记密钥台账（双人保管、90 天轮换、访问审批）；禁止写入仓库/工单/聊天；仅在受控终端执行 `base64 -w0 release_signing_key.pem` 生成待注入值（避免 shell history 可使用交互式 `read -s`）。记录公钥指纹。
2. **配置仓库 Secret**：GitHub 仓库 Settings → Secrets and variables → Actions 新建 `RELEASE_SIGNING_KEY`（base64 PEM 私钥）；如使用 Environment 保护，限制允许部署分支与维护者；记录操作人、时间、环境。
3. **授权推送并触发同 commit 真实 CI**：取得明确 push 授权后，将包含本次台账/文档更新的最终 HEAD 推送到受控分支/PR（或 merge 后受控分支）；通过 PR 或 `workflow_dispatch` 触发 `audit-gate`。要求 `quality`、`gate_perf`、`supply_chain`、`gate`（Required quality gate）在同一 commit 上全部 success；保存 run URL、commit SHA、日志与时间。失败不得绕过/删检查，按日志修复后重跑。
4. **下载并独立验签**：`gh run download <run-id> -n release-artifact -D /tmp/release-artifact`；确认 `artifact.json` 的 `git_commit`/`artifact_id`/`artifact_digest` 与目标提交一致；在干净检出的同一提交上执行：
   ```bash
   cd /opt/plugins/task_engine && export ENGINE=/opt/plugins/task_engine PY=/opt/plugins/env/bin/python
   export PYTHONPATH=/opt/plugins
   $PY scripts/sign_artifact.py verify      --artifact /tmp/release-artifact/artifact.json      --sbom /tmp/release-artifact/sbom.cdx.json      --signature /tmp/release-artifact/artifact.json.sig      --public-key /tmp/release-artifact/release_public_key.pem
   $PY scripts/freeze_artifact.py --verify /tmp/release-artifact/artifact.json      --sbom /tmp/release-artifact/sbom.cdx.json
   ```
   若 CI artifact 的 manifest 绑定 CI checkout 路径/提交，按同一 commit 校准后再验；验签/验真失败即阻断发布。
5. **回写台账**：在 guidance §6.0.1 增补 `R-P1-01` 复核行（复核人/日期/run URL 与证据 sha256 前 12 位/结论），§5.2 `R-P1-01` 由 `CLOSED-PENDING-REVIEW` 转 `CLOSED`；在 §3.0/§3.1 记录 `G-01`/`G-03` 真实 CI 与签名制品证据（必要时更新 `docs/go-approval.json` 的 `evidence_commit`/notes 并保留代录说明）。
6. **验收口径**：同 commit 真实 CI 全绿 + 下载制品独立验签/验真通过 + 台账留证；未完成前 `R-P1-01` 保持 `CLOSED-PENDING-REVIEW`。

**A2. 真实集群多 AZ / 滚动失败回滚 / PDB 演练 → 回写 H-P1-01**（责任人：基础设施/运维负责人，协办发布）

1. **集群前置**：准备 ≥2（建议 3）可用区/故障域节点、可用区感知块存储 StorageClass（RWO/ReadWriteOncePod）、集群 `kubectl` 权限；确认集群版本支持 StatefulSet `maxUnavailable`；记录集群版本/节点/可用区/StorageClass 拓扑。
2. **外部 Secret**：创建 `task-engine-secrets`（`auth-token` 多行 token ring、`redis-url`）与必要镜像拉取凭据；不得写入清单或仓库；记录创建人/时间/权限；可用 `kubectl create secret generic ...` 后删除本地明文临时文件。
3. **渲染真实清单并服务端干跑**：
   ```bash
   export ENGINE=/opt/plugins/task_engine PY=/opt/plugins/env/bin/python PYTHONPATH=/opt/plugins
   $PY scripts/deploy/rollout_rollback.py render      --image-repository <真实镜像仓库> --image-digest "$IMAGE_DIGEST"      --storage-class <可用区感知StorageClass> --namespace task-engine      --replicas 3 --zone <region-zone-a>      --output task_io_logs/release/k8s-manifest.json
   $PY scripts/deploy/rollout_rollback.py validate --manifest task_io_logs/release/k8s-manifest.json
   kubectl apply --dry-run=server -f task_io_logs/release/k8s-manifest.json
   ```
   记录 `IMAGE_DIGEST` 来源（镜像构建/签名流水线）、dry-run 输出与集群版本；`IMAGE_DIGEST` 必须为真实 `sha256:<64hex>`。
4. **旧版本基线部署**：用上一稳定摘要部署并 `kubectl rollout status statefulset/task-engine -n task-engine --timeout=300s`；确认 Pod 分布在 ≥2 可用区/节点、PVC 独立 RWO 绑定可用区 StorageClass、`/ready` 200；记录 Pod/节点拓扑。
5. **新版本滚动**：使用新摘要重新 render/validate 后执行 `rollout_rollback.py rollout --manifest ... --expected-digest "$NEW_DIGEST" --rollout-timeout 300 --rollback-timeout 180 --evidence task_io_logs/release/rollout_evidence.json`；核对滚动期间 `maxUnavailable=1`（旧副本保持 ready）、readiness `/ready` 通过后才替换、Pod 镜像摘要等于期望；记录时间线。
6. **失败滚动自动回滚演练**：人为使新版本 readiness 失败或注入摘要不符（如临时错误镜像/健康配置），执行脚本验证自动 `rollout undo` + `rollout status --timeout=180s` 成功 + 退出码 `2` + 旧版本 `/ready` 恢复；若回滚失败应退出码 `3` 并启动人工应急；保存脱敏证据 JSON。
7. **PDB/节点排空演练**：选择非关键时段 `kubectl drain <node> --ignore-daemonsets --delete-emptydir-data`，验证 PDB `maxUnavailable=1` 生效、不会同时驱逐多副本、业务连续；`kubectl uncordon <node>` 恢复并记录。
8. **边界复核与回写**：确认每 Pod 独立 RWO SQLite、禁止 NFS/RWX、多副本通过 Redis 协调 leader/epoch；将集群信息/dry-run/rollout 证据/Pod 分布/drain 输出归档，在 §6.0.1 增加 `H-P1-01` 复核行并把 §5.2 `H-P1-01` 转 `CLOSED`；未取得真实集群证据前保持 `CLOSED-PENDING-REVIEW`，不得声称已验证多 AZ。

**A3. 业务/安全/合规人工项（D-P0-01 / G-02 / S-07 / S-08 / 密钥制度）**（责任人：业务/合规/安全/运维）

1. **D-P0-01 掉电注入**：选维护窗口并备份；写入已确认业务交易/任务；执行受控断电/掉电注入后重启；核对已提交事务不丢失（单机 SQLite WAL FULL RPO=0）、备份/异地 RPO≤5s、RTO≤60s；记录操作人/时间线/窗口/结论并签字；不达标则暂停上线并整改。
2. **G-02 WORM 与销毁审批**：创建对象存储合规锁/不可变副本桶（保留 24 个月），配置审计归档写入并验证不可改写/不可提前删除；准备并演练销毁审批（业务+合规双人书面审批、审计链写入）；留存配置/截图/审批样例。
3. **S-07/S-08 现场核查**：现场/外部扫描确认 NNG 端口仅可信内网/VPN/防火墙可达；验证密钥 90 天轮换、双人保管、访问控制制度与记录；文档留证；继续如实声明“无内建加密/鉴权”，不虚构已内建。
4. **回写**：在台账 §6.0.1/§5.1/§5.3 记录证据与结论，保留代录注记及现场核查责任人；未完成部分标记待办。

#### 4.7.3 轨道 B：BATCH-35 代码批（2026-12-28 本地已实施完成，记录见 §4.8；以下为详细步骤原文）

**范围**：`E-02/E-03`（Redis 7.2 基线 + POSIX/cwd/绝对路径启动校验）、`A-06`（SQLite 单写者 + NFS/CIFS 拒绝/危险开关 + 多 PID 写者锁）、`C-03`（ProcessService 重启窗口内最多 N 次 + 总预算，超限停止告警）。`R-06` 已业务签核移出；如容量允许可把 `P-06`（慢连接总请求 deadline/连接速率限制）并入本批。

**B0 准备（0.5 人日）**

1. 确认或完成本次台账/文档更新的提交与重新冻结：`git status --short` 必须干净；记录当前 HEAD 与 `task_io_logs/release/artifact.json` 的 `artifact_id`/digest。
2. 阅读相关代码与测试：`config/store.py`、`run.py`（启动入口与配置校验）、`core/job_queue.py`、`core/history.py`、`core/process_service.py`、`core/audit.py` 及对应测试；确认现有默认行为与兼容边界。
3. 按 TDD：先写失败测试再实现；每项独立提交/验证（最终合并提交须获用户授权，不 push）；`improving-python-code-quality` 约束：类型零新增、fail-loud、确定性、无 skip、不改无关逻辑。

**B1 E-02/E-03：Redis 基线与 POSIX/cwd/绝对路径校验（约 1–2 人日，平台/发布）**

1. 文档：`docs/deployment_checklist.md` 声明生产基线 Redis 7.2（保留 6.0 回退路径与能力探针限制，不能仅靠版本字符串放行）；声明仅支持 POSIX（Linux）部署、cwd 与关键持久化路径需绝对路径；README/docs README 同步。
2. 实现：
   - 新增启动环境校验模块（建议 `task_engine/core/environment_checks.py`）并在 `run.py` 启动早期调用：`os.name != "posix"` fail-closed 明确报错；cwd 不存在/不可读写明确报错；检查 `job_db`/`history_db`/`log_file`/`config_dir` 等持久化路径：开发模式解析为绝对路径并记录；生产模式（非回环或显式严格开关）相对路径拒绝并给出修复建议；错误信息包含实际路径/原因/建议。
   - Redis 版本/能力校验错误信息统一包含当前版本、基线 7.2 与 6.0 回退边界；保持现有 fail-closed 行为与真实 Redis 集成测试（无 Redis 时按既有策略，不新增 skip）。
3. 测试：新增 `tests/test_environment_checks.py`：非 POSIX monkeypatch 报错、cwd 缺失/不可写、相对路径在生产拒绝与开发解析、绝对路径通过、错误文案明确；相关已有测试回归。
4. 验收：文档声明与实现一致；新测试通过；全量门禁零 skip。

**B2 A-06：SQLite 单写者与 NFS/CIFS 拒绝（约 1 人日，平台/发布）**

1. 实现 `task_engine/core/storage_guard.py`（纯 stdlib，Linux）：
   - `detect_mount_fs_type(path)`：读取 `/proc/self/mountinfo` 最长挂载点前缀匹配返回 fs type；无法解析/非 Linux 返回 `unknown` 并记录 WARNING（保守但明确，不静默）；拒绝 `nfs`/`nfs4`/`cifs`/`smb3`/`smbfs`；仅当显式危险开关 `TASK_ENGINE_ALLOW_NETWORK_FS=1` 时放行并写 ERROR/WARNING 审计日志。
   - `SingleWriterLock`：基于 `fcntl.flock(LOCK_EX|LOCK_NB)` 对 `<db>.lock` 获取进程生命周期锁；第二个进程/第二个写者获取失败时抛明确异常（含 db 与锁路径）；支持上下文管理/close 释放；不吞异常。
2. 接入：JobQueue/AuditStore/RunHistoryStore 初始化路径执行 NFS 检测与写者锁，保证测试临时目录（本地 tmpfs/ext4）通过；处理同进程多实例/关闭顺序，确保既有测试不回归。
3. 文档：部署清单禁止 NFS/CIFS/RWX（K8s 清单 §8 已禁 RWX），说明危险开关用途与审批要求、锁文件位置与故障排查。
4. 测试：新增 `tests/test_storage_guard.py`：mountinfo 解析（nfs/nfs4/cifs/overlay/ext4/最长前缀/unknown）、拒绝与危险开关放行、真实 `fcntl` 双描述符/子进程锁冲突与释放后允许、现有队列/审计/历史初始化回归。
5. 验收：多写者启动被拒绝、网络 FS 启动拒绝/显式开关生效；文档一致；状态 CLOSED-PENDING-REVIEW。

**B3 C-03：ProcessService 重启窗口与总预算（约 2–3 人日，核心研发）**

1. 实现：在 `core/process_service.py` 退避重启逻辑上增加可配置策略（建议默认：时间窗口 60s、窗口内最多 5 次、生命周期总预算 20 次，可注入时钟/策略便于测试）：记录每次重启时间戳；窗口内超限或总预算耗尽时停止自动重启，进入明确 `failed`/`stopped` 终态并记录 ERROR 日志/停止原因；暴露重启统计（次数、最近时间、停止原因）与指标/状态；手动重新 `start()` 语义明确（重置预算需文档化）。
2. 保持已有 `start()` 幂等（监督线程存活拒绝重复启动）、停机顺序与回归行为不变；不静默吞异常。
3. 测试：新增/扩展 `tests/test_process_service.py`：窗口内 N 次后停止不再重启、窗口滑动恢复但总预算耗尽后停止、停止原因/日志/状态可观测、正常启动/停止/异常重启路径回归；使用 fake clock/fake 子进程避免真实等待。
4. 验收：崩溃循环无限重启被阻断且告警可见；状态 CLOSED-PENDING-REVIEW。

**B4 验证、文档与冻结闭环（0.5 人日）**

1. 逐项更新台账：guidance §5.3 与新增 §6.32（BATCH-35 实施记录）、plan §3.0/§3.4/§4.2 状态、audit §15、README/docs README；只在测试通过后写数字。
2. 停引擎 → 全量门禁（真实 Redis 库 2）→ 恢复引擎并验证 `/ready`：
   ```bash
   cd /opt/plugins/task_engine && /opt/plugins/env/bin/python cli.py stop
   PW=$(sed -n 's/^-a //p' ~/.rediscli)
   cd /opt/plugins && PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" AUDIT_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" ./env/bin/python task_engine/scripts/quality_gate.py
   cd /opt/plugins/task_engine && /opt/plugins/env/bin/python cli.py run --http-port 8765 --api-port 8766 --daemon
   curl -s -o /dev/null -w "%{http_code}
" http://127.0.0.1:8765/ready
   ```
   要求 0 skipped、Ruff lint/format 通过、core/生产 mypy 0/0、audit mypy 8 文件、`/ready` 200 五项 true。
3. 请求用户授权本地提交+重新冻结（不 push）；在干净提交上按 §4.3 执行 SBOM 生成/`--check`、`freeze_artifact --sbom`、临时 0600 私钥签名、`sign_artifact verify`、`freeze_artifact --verify --sbom`；归档旧制品、写新冻结记录、删除私钥。
4. 更新状态为 `CLOSED-PENDING-REVIEW`；`go_readiness.py --json` 保持材料齐备；整体仍 NO-GO 直至人工真实证据齐备。

#### 4.7.4 轨道 C：BATCH-36~39 后续路线（按 §4.2，容量允许可提前 P-06）

- **BATCH-36（约 2–3 人日）**：`Q-P2-01` 生产配置模板全改 `env:`/`file:` 引用、secret 文件权限 0640/0600 检查、双 token 灰度滚动与旧 token 失效演练证据；`C-04/F-05` 跨实例同名进程租约/协调层互斥、`daemon=False` 选型评估、资源回收/僵尸进程测试。
- **BATCH-37（约 4–6 人日；2026-12-28 按 §4.11 并行本地完成，见 §4.12）**：`P-03/P-04` JobQueue FULL 后入队/claim/恢复吞吐基线、4h+ soak（RSS/fd/DB/延迟无异常增长）、Redis 重启恢复追峰压测与告警阈值、HTTP+业务扩展+Redis 混合负载峰值；`F-04/P-05` 外部任务重启补偿契约/持久化、终态 job 保留与审计策略解耦及容量评估。本地已交付配置/脚本/持久化与短跑 smoke；真实 4h soak、真实 Redis 重启、混合负载峰值与阈值签字待性能/可观测负责人按窗口执行。
- **BATCH-38（2026-12-29 结构规范化批已完成，已按用户授权本地提交/重冻结，见 §4.13）**：`F-P2-01` JobRunner 固定有界线程池与 API 池状态；`Q-P2-02` `common/` 公共基础组件层（线程池/进程池/队列/时间/脱敏）；`M-P2-01` `messages/` ProtoBuf 协议真源（行情快照/交易指令/监控状态/统一信封 + codec/pyi，依赖锁 21 包）；全量 919 passed / 222 文件 / 类型 0/0 / `/ready` 200；已本地提交并重新冻结签名制品（不 push，启动/验真通过，旧 BATCH-37 制品归档 `archive/94b071e/`），工作树干净，待人工复核。
- **BATCH-39（2026-12-29 开发/测试/文档收尾完成，主提交 `7c9d654` 已推送，收尾增量待授权提交/重冻结，见 §4.14）**：`M-06/M-08` 关键业务强制 RELIABLE+Redis、允许丢失链路 SLA、`OutboxPublisher` 显式生产者 outbox 示例；`O-01` request-id/trace 贯通、API+健康端点结构化访问日志、JSON 结构化脱敏日志、协调层静默异常可见告警、12 条 SLO 告警与部署清单 §4.6–4.8；并清理未使用的队列引用。
- **BATCH-40+（2027-02~03）**：`M-P2-02` 现有 HTTP/Redis/NNG JSON 协议向 `messages/` ProtoBuf 兼容迁移（双轨测试与版本/能力协商）；`Q-P3-01` secret 热重载/轮换指标、`M-01~M-05` 文档/类型覆盖、`doctor` 自检、依赖/SBOM 安全巡检升级节奏、混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板、结构化观测模板；窗口允许可提前插入 `P-06`/`F-06`。
- **可提前项**：`P-06`（1–2 人日，慢连接总请求 deadline + 连接速率限制 + 真实 socket 测试且默认 p99 不退化）；`F-06` 执行线程硬超时/取消（2–3 人日）按 §4.2 窗口插入。

#### 4.7.5 节奏、检查点与阻塞处理

- 每周五检查点（§4.2）：核对人工门禁 A1/A2/A3 证据是否入账、BATCH-35 进度、逾期原因与风险升级；P0/P1 未闭环前不得宣布 GO。
- 每批入口/出口：入口工作树干净/记录基线 commit+artifact；出口全量门禁、文档台账同步、干净提交冻结验真、状态诚实（无证据不得 CLOSED/不得声称多 AZ 或真实 CI）。
- 阻塞处理：真实 CI 缺凭据/secret → R-P1-01 保持待复核并记录阻塞人/日期；集群不可用 → H-P1-01 保持待复核；业务项未做 → 保留 OPEN/待办；代码批失败优先修复问题和回归，**禁止调松阈值、删测试、跳过门禁或伪造证据**。
- 快速核验命令：
  ```bash
  cd /opt/plugins && PYTHONPATH=/opt/plugins ./env/bin/python task_engine/scripts/drill/go_readiness.py --json
  cd /opt/plugins/task_engine && /opt/plugins/env/bin/python scripts/deploy/rollout_rollback.py validate --manifest task_io_logs/release/k8s-manifest.json
  PYTHONPATH=/opt/plugins /opt/plugins/env/bin/python scripts/deploy/rollout_rollback.py rollout --manifest task_io_logs/release/k8s-manifest.json --dry-run
  PYTHONPATH=/opt/plugins /opt/plugins/env/bin/python scripts/sign_artifact.py verify --artifact task_io_logs/release/artifact.json --sbom task_io_logs/release/sbom.cdx.json --signature task_io_logs/release/artifact.json.sig --public-key task_io_logs/release/release_public_key.pem
  PYTHONPATH=/opt/plugins /opt/plugins/env/bin/python scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json --sbom task_io_logs/release/sbom.cdx.json
  git status --short && git log --oneline -3
  ```
  （验证冻结制品需在对应 commit 干净工作树；若工作树有未提交改动，`--verify` 会按设计失败，应先提交/重冻结。）


### 4.8 BATCH-35 范围、验证与边界（E-02/E-03、A-06、C-03，2026-12-28 本地完成）

- **包含**：`core/environment_checks.py`（POSIX/cwd/绝对路径启动校验并接入 `run.py::_prepare_config_and_modes`）、`core/redis_compat.py`（Redis 7.2 基线 / 6.0 回退口径并接入 `tasks/redis_consumer.py`、`network/messaging/adapters/redis_stream.py`）、`core/storage_guard.py`（`/proc/self/mountinfo` 最长前缀文件系统检测、默认拒绝 NFS/NFS4/CIFS/SMB3/SMBFS、`TASK_ENGINE_ALLOW_NETWORK_FS=1` 显式危险开关 ERROR 告警、`<db>.lock` + `fcntl.flock` 跨进程单写者锁、同进程引用计数）并接入 `core/job_queue.py`/`core/security/audit.py`/`core/security/approval.py`/`core/history.py`/`core/scheduling/window_ledger.py`/`core/delivery/journal.py`、`core/process_service.py` `ErrorBudgetPolicy`/`ErrorBudget`（默认 60s 窗口最多 5 次、生命周期总预算 20；超限 ERROR 告警、退出码 78、父进程 `halted`/`halt_reason` 且不自动重启；重新 `start()` 重置）、部署清单 §2.8/§5.8/§6.18 与自愈说明。
- **测试**：新增 `tests/test_environment_checks.py`、`tests/test_storage_guard.py`，扩展 `tests/test_process_service.py`（共新增 44 个测试，覆盖 POSIX/cwd/相对与绝对路径启动接线、Redis 基线/回退告警与错误信息、mountinfo 解析与 NFS/CIFS/SMB 拒绝、显式危险开关、真实跨进程写者锁阻断/释放/连接失败释放、6 个 SQLite 存储接入、异常窗口/总预算与真实崩溃循环停止不重启）；`tests/test_production_q_p1_04.py` 生产路径基案改为绝对路径。全部真实执行、无 skip。
- **验证命令**：停引擎 → `quality_gate.py`（真实 Redis 库 2）→ 恢复引擎；实测全量 **808 passed / 0 skipped**、Ruff lint 通过、**199 文件**格式通过、core mypy **0 errors / 0 files**、生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 源文件通过；`/ready` HTTP 200 五项 true。
- **状态**：`E-02/E-03`、`A-06`、`C-03` → **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）**；仍需平台/发布/核心研发负责人复核。
- **不包含/边界**：不运行真实生产 Redis 7.2 实例（本机 6.0.16 走能力探针回退验证）；不承诺 Windows/POSIX 外平台；文件系统类型无法判定（`unknown`）时按本地路径继续并需部署核查；`TASK_ENGINE_ALLOW_NETWORK_FS=1` 仅审批危险开关；同进程多实例共享写者锁、跨进程严格互斥；ProcessService 仅约束子进程内任务异常循环，子进程崩溃重启仍受 `max_restarts`；真实 CI/集群/掉电/现场核查仍为人工外部门禁，未伪造；整体仍 **NO-GO**。
- **提交与冻结**：按用户 2026-12-28 “按方案步骤实施”授权本地提交（不 push）并重新生成 SBOM/artifact/签名及验签/验真；此前文档提交 `b43eb46` 制品归档 `archive/b43eb46/`，最新以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH35_FREEZE_RECORD.json` 为准。

### 4.9 BATCH-36 并行推进工作流与实时同步机制（2026-12-28 启动）

按 2026-12-28 用户要求及 §4.7 并行规则启动：不调整任务优先级/时限/验收标准，只在 BATCH-36 窗口内把互不依赖的 `Q-P2-01` 与 `C-04/F-05` 拆为两条并行实现分支，与轨道 A 人工/平台门禁并行推进。

| 分支 | 范围与责任人 | 写入边界（防冲突） | 交付标准与时间节点 |
|---|---|---|---|
| **A 轨道：人工/平台门禁**（预检由主线做，外部证据由责任人补） | 真实 CI/签名制品（平台/发布负责人，安全协办，任务台账 2027-01-08）；真实集群多 AZ/回滚/PDB（基础设施/运维负责人，2027-01-12）；D-P0-01/G-02/S-07/S-08/密钥制度（业务/合规/安全/运维，2027-01-15/31） | 不改代码；仅责任人外部执行并在主线汇总回写台账 | 按 §4.7.2 A1/A2/A3 验收：同 commit CI 全绿+制品独立验签、真实集群证据、掉电/WORM/现场核查签字；**本地预检（2026-12-28）**：HEAD `0ba7ee2` 工作树干净、冻结制品验签/验真通过、`/ready` 200、CI workflow 已引用 `secrets.RELEASE_SIGNING_KEY`；但本机无 `gh`/`kubectl`/集群/生产凭据/现场访问，保持 **BLOCKED-EXTERNAL**，不得伪造 |
| **B1：Q-P2-01**（安全负责人，平台协办；AI 分支实施） | 生产配置模板全 `env:`/`file:` 引用；secret 文件权限 0640/0600 校验；双 token 灰度滚动与旧 token 失效演练证据（含 RBAC 多引用） | 仅 `config/engine.production.json`、`config/rbac.production.json`、`scripts/check_production_templates.py`、`scripts/drill/token_rotation_drill.py`、`tests/test_production_q_p2_01.py`；禁止改 `docs/`、`run.py`、`core/`、`config/engine.json` | 节点 B1-1 模板+静态校验脚本 → B1-2 本地轮换演练证据（输出 `outcome=local_drill_passed`、`local_only=true`、不伪造真实 CI/集群）→ B1-3 测试通过；任务台账截止 2027-01-15（批次窗口 2027-01-13~15）；**2026-12-28 本地完成并汇总（7 passed，证据已生成，见 §4.10），状态 `CLOSED-PENDING-REVIEW`** |
| **B2：C-04/F-05**（核心研发负责人；AI 分支实施） | 跨实例同名 ProcessService 进程租约（flock 锁文件）；`daemon=False` 选型允许隔离任务再派生子进程；资源回收/僵尸进程测试 | 仅 `core/process_leases.py`（或等价新模块）、`core/process_service.py`、`tests/test_process_leases.py`（可扩展 `tests/test_process_service.py`）；禁止改 `docs/`、`run.py`、`core/base.py`、`config/` | 节点 B2-1 进程租约与失败路径 → B2-2 `daemon=False`/回收/僵尸与跨进程测试 → B2-3 回归通过；任务台账截止 2027-01-20（批次窗口 2027-01-13~15）；**2026-12-28 本地完成并汇总（9 新增 leases 测试 + 既有 process 测试共 16 passed，见 §4.10），状态 `CLOSED-PENDING-REVIEW`** |

**依赖与冲突规则**：

1. B1 与 B2 代码写入集不相交、互不依赖，可真正并行；两者均依赖当前 BATCH-35 干净基线 `0ba7ee2`，不依赖轨道 A 外部证据。
2. 共享文件（`docs/`、`run.py`、`config/engine.json`、`core/base.py`、既有测试）仅由主线在汇总节点修改，分支禁止触碰；如发现必须改共享文件，分支立即停止并上报主线协调，不得自行越界覆盖。
3. 若两分支产生间接冲突（如新测试名称/导入/租约默认目录互相影响），由主线在汇总节点统一解决，不改变任务优先级，不删弱既有测试；任何分支失败不回滚另一分支已完成工作，先隔离失败项并保留证据，再修复或作为阻塞上报。

**实时同步机制**：

- 每完成关键节点立即更新主线任务清单（待办状态）并记录：分支名、完成节点、改动文件、测试命令/结果、阻塞与下一步；两分支完成通知到达后主线立即做代码审查与独立复跑，不信任口头摘要。
- 分支交付统一在 `0ba7ee2` 基线上汇总：先分别跑分支定向测试 与 Ruff/format/类型检查 → 主线检查 `git diff` 无越界 → 停常驻引擎跑全量 `quality_gate.py`（要求 0 skipped）→ 恢复引擎并验证 `/ready` → 更新 guidance/plan/audit/README → 获授权本地提交并重新冻结/签名（不 push）。
- 外部门禁证据（真实 CI URL、集群输出、掉电/现场签字）只在责任人提供后回写；未提供时保持 `BLOCKED-EXTERNAL`/`CLOSED-PENDING-REVIEW`，整体仍 NO-GO。


### 4.10 BATCH-36 并行工作流汇总记录（Q-P2-01、C-04/F-05，2026-12-28 本地完成）

- **同步与冲突**：B1/B2 均按 §4.9 边界独立完成，无文件冲突/越界；主线独立复核 diff、复跑 B1/B2 定向测试（23 passed）、Ruff/format/类型后汇总。关键节点已按“分支完成即复核”同步：B1 完成 → 复核模板/演练/7 测试；B2 完成 → 复核租约/回收/16 测试（process_service+leases）与跨进程/僵尸测试；随后进入全量门禁与文档/冻结汇总。
- **交付**：B1 新增 `config/engine.production.json`、`config/rbac.production.json`、`scripts/check_production_templates.py`、`scripts/drill/token_rotation_drill.py`、`tests/test_production_q_p2_01.py`（7 例）；本地演练证据 `task_io_logs/release/token_rotation_drill.json`（`outcome=local_drill_passed`、`local_only=true`、`real_cluster_validation=not_performed`、`real_ci_validation=not_performed`、无明文 token）。B2 新增 `core/process_leases.py`、修改 `core/process_service.py`（同名 flock 租约、start/stop/halt/超时路径管理、snapshot `lease_path`/`lease_held`、`daemon=False`、统一回收/防僵尸）、`tests/test_process_leases.py`（9 例）。
- **汇总验证**：停引擎后 `quality_gate.py`（真实 Redis 库 2）：**824 passed / 0 skipped**、Ruff lint 通过、**204 文件**格式通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` `ready=true`（材料齐备）。并行轨道 A 预检通过但真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`（本机无 `gh`/`kubectl`/集群/凭据，未伪造）。
- **状态与边界**：`Q-P2-01`、`C-04/F-05` → **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）**；模板/轮换仅本地确定性演练，不做真实集群滚动；同名租约默认保证同主机/共享租约目录，跨主机/跨 Pod 需共享租约目录或协调层互斥；整体仍 **NO-GO**。
- **提交与冻结**：按用户 2026-12-28 并行工作流授权本地提交（不 push）并重新生成 SBOM/artifact/签名且验签/验真通过；旧 BATCH-35 制品归档 `archive/0ba7ee2/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准。

### 4.11 BATCH-37 并行推进工作流与实时同步机制（2026-12-28 启动）

按 2026-12-28 用户要求及 §4.7 并行规则启动：不调整任务优先级/时限/验收标准，只在 BATCH-37 窗口（2027-01-16 ~ 01-22）内把互不依赖的 `P-03/P-04` 与 `F-04/P-05` 拆为两条并行实现分支，与轨道 A 人工/平台门禁并行推进。

| 分支 | 范围与责任人 | 写入边界（防冲突） | 交付标准与时间节点 |
|---|---|---|---|
| **A 轨道：人工/平台门禁**（预检由主线做，外部证据由责任人补） | 真实 CI/签名制品（平台/发布负责人，安全协办，任务台账 2027-01-08）；真实集群多 AZ/回滚/PDB（基础设施/运维负责人，2027-01-12）；D-P0-01/G-02/S-07/S-08/密钥制度（业务/合规/安全/运维，2027-01-15/31） | 不改代码；仅责任人外部执行并在主线汇总回写台账 | 按 §4.7.2 A1/A2/A3 验收：同 commit CI 全绿+制品独立验签、真实集群证据、掉电/WORM/现场核查签字；**本地预检（2026-12-28）**：HEAD `3aaa60b` 工作树干净、BATCH-36 冻结制品验签/验真通过、`/ready` 200、`go_readiness.py --json` 为 `ready=true`（仅材料齐备）；本机无 `gh`/`kubectl`/真实集群/生产凭据/现场访问，保持 **BLOCKED-EXTERNAL**，不得伪造 |
| **B1：P-03/P-04**（性能/可观测负责人，协办 QA；AI 分支实施） | 容量基线配置（JobQueue WAL/FULL 入队/claim/完成/租约过期与重启恢复）、4h soak 资源/延迟增长判定、Redis backlog 追峰场景与告警阈值、混合负载边界声明 | 仅 `config/capacity_baseline.json`、`scripts/drill/jobqueue_soak.py`（或等价新脚本）、`tests/test_capacity_soak.py`；禁止改 `docs/`、`core/`、`run.py`、`config/engine*.json`、其他既有脚本/测试 | 节点 B1-1 基线配置严格校验 → B1-2 真实 JobQueue 基线与 soak/追峰脚本 → B1-3 24 例测试+5s smoke/500 条追峰证据（明确 `full_4h_soak_executed=false`、`redis_restart_simulated=false`）→ B1-4 汇总复核；任务台账截止 2027-01-24、批次窗口 2027-01-16~22；**2026-12-28 本地完成并汇总（24 passed，证据已生成，见 §4.12），状态 `CLOSED-PENDING-REVIEW`；真实 4h soak/真实 Redis 重启/混合负载峰值与阈值签字待补** |
| **B2：F-04/P-05**（平台/发布负责人，协办交易研发；AI 分支实施） | 外部任务注册表/指令 SQLite 持久化与重启补偿契约（generation 单调、lost、同 task_id/generation 恢复、未 ACK 原 command_id 重投、ACK 持久化）；终态 job 按时间保留/归档并与审计策略解耦、容量评估 | 仅 `core/external.py`、新增 `core/external_store.py`、`core/job_queue.py`、`run.py`（持久化接线）、新增 `scripts/job_retention_archive.py`、`tests/test_external_persistence.py`、`tests/test_job_retention.py`；禁止改 `docs/`、`config/`、`scripts/drill/`、B1 文件 | 节点 B2-1 外部持久化/恢复与失败回滚 → B2-2 终态时间保留/归档/与审计解耦/容量评估 → B2-3 定向回归 112 passed 与容量 smoke → B2-4 汇总复核；任务台账截止 2027-01-26、批次窗口 2027-01-16~22；**2026-12-28 本地完成并汇总（证据已生成，见 §4.12），状态 `CLOSED-PENDING-REVIEW`；真实集群多实例/跨主机验证与平台复核待补** |

**依赖与冲突规则**：

1. B1 与 B2 代码写入集不相交、互不依赖，可真正并行；两者均依赖当前 BATCH-36 干净基线 `3aaa60b`，不依赖轨道 A 外部证据。
2. 共享文件（`docs/`、`config/engine.json`、`config/engine.production.json`、既有测试）仅由主线在汇总节点修改，分支禁止触碰；如发现必须改共享文件，分支立即停止并上报主线协调，不得自行越界覆盖。
3. 若两分支产生间接冲突（如新脚本/测试命名/Redis 临时 key/外部 DB 默认文件互相影响），由主线在汇总节点统一解决，不改变任务优先级，不删弱既有测试；任何分支失败不回滚另一分支已完成工作，先隔离失败项并保留证据，再修复或作为阻塞上报。

**实时同步机制**：

- 每完成关键节点立即更新主线任务清单（待办状态）并记录：分支名、完成节点、改动文件、测试命令/结果、阻塞与下一步；两分支完成通知到达后主线立即做代码审查与独立复跑，不信任口头摘要。
- 分支交付统一在 `3aaa60b` 基线上汇总：先分别跑分支定向测试与 Ruff/format/类型检查 → 主线检查 `git diff` 无越界 → 停常驻引擎并确认端口无监听后跑全量 `quality_gate.py`（要求 0 skipped）→ 恢复引擎并验证 `/ready` → 更新 guidance/plan/audit/README/deployment_checklist → 获授权本地提交并重新冻结/签名（不 push）。
- 外部门禁证据（真实 CI URL、集群输出、掉电/现场签字）只在责任人提供后回写；未提供时保持 `BLOCKED-EXTERNAL`/`CLOSED-PENDING-REVIEW`，整体仍 NO-GO。

### 4.12 BATCH-37 并行工作流汇总记录（P-03/P-04、F-04/P-05，2026-12-28 本地完成）

- **同步与冲突**：B1/B2 均按 §4.11 边界独立完成，无文件冲突/越界；主线独立复核 diff、复跑 B1/B2 定向测试（B1 24 passed；B2 含既有 external/retention/messaging/api/storage_guard 回归 112 passed）、Ruff/format/类型后汇总。关键节点已按“分支完成即复核”同步：B1 完成 → 复核配置/脚本/smoke/24 测试；B2 完成 → 复核持久化/终态保留/容量 smoke/112 回归；随后执行全量门禁与文档/冻结汇总。
- **交付**：B1 新增 `config/capacity_baseline.json`、`scripts/drill/jobqueue_soak.py`、`tests/test_capacity_soak.py`；本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`（5s、`profile=smoke`、`full_4h_soak_executed=false`、`growth_ok=true`、`local_only=true`、`real_cluster_validation=not_performed`）与 `redis_catchup_smoke.json`（500/500、`pending_after=0`、`lag_after=0`、`scenario=backlog_drain`、`redis_restart_simulated=false`）；B2 新增 `core/external_store.py`、`scripts/job_retention_archive.py`、`tests/test_external_persistence.py`、`tests/test_job_retention.py`，修改 `core/external.py`、`core/job_queue.py`、`run.py`；本地容量 smoke 证据 `task_io_logs/release/job_retention_capacity_smoke.json`（`local_only=true`、`dry_run=true`、`applied=false`、含 7/30/90 天投影与建议阈值）。
- **汇总验证**：停引擎并确认 8765 无监听后 `quality_gate.py`（真实 Redis 库 2）：**908 passed / 0 skipped**、Ruff lint 通过、**210 文件**格式通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` `ready=true`（材料齐备）。并行轨道 A 预检通过但真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`（本机无 `gh`/`kubectl`/集群/凭据，未伪造）。
- **状态与边界**：`P-03/P-04`、`F-04/P-05` → **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成）**；真实 4h soak 未执行（仅 5s smoke，明确 `full_4h_soak_executed=false`）且阈值待性能/技术签字；Redis 追峰为暂停消费 backlog 追平而非真实 Redis 重启；HTTP+业务扩展+Redis 混合负载峰值待补；外部任务持久化为单机 SQLite/StorageGuard 单写者语义，终态归档为同库归档表（无界时显式告警）；整体仍 **NO-GO**。
- **提交与冻结**：按用户 2026-12-28 BATCH-37 并行工作流授权本地提交（不 push）并重新生成 SBOM/artifact/签名且验签/验真通过；旧 BATCH-36 制品归档 `archive/3aaa60b/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH37_FREEZE_RECORD.json` 为准。

### 4.13 BATCH-38 本地记录与下一步计划（结构规范化：`common/`、`messages/`、JobRunner 固定线程池，2026-12-29）

- **范围与交付**：
  - `F-P2-01`：`core/job_queue.py` 的 `JobRunner` 改为复用 `common.thread_pool.BoundedDaemonThreadPool`（固定守护线程、`start/stop` 有界关闭、`pool_stats()`）；`network/http/api_server.py` 在 `/api/v1/jobs` 返回 `runner_pool`、`/api/v1/workers` 返回 `job_runner_pool`；新增 `tests/test_job_runner_pool.py`。
  - `Q-P2-02`：新增 `common/`（`thread_pool.py`/`process_pool.py`/`queue.py`/`timeutils.py`/`redaction.py`/`__init__.py`）；`core/thread_pool.py`、`core/security/redaction.py` 保留兼容 shim；`core/events.py` 与 `network/messaging/api.py` 复用 `common.timeutils`；新增 `tests/test_common_messages.py` 边界/队列/进程池/兼容测试；`SPSCQueue` 仅 CPython GIL SPSC，不冒充真 MPMC 无锁。
  - `M-P2-01`：新增 `messages/protocol.proto`（`MarketSnapshot`、`TradingCommand`、`MonitorStatus`、`MessageEnvelope`）、生成绑定 `protocol_pb2.py` + 手写类型桩 `protocol_pb2.pyi`、`codec.py`（deterministic 编解码、大小/类型/必填字段/版本/payload fail-loud）与 `__init__.py`；`requirements-optional.txt`/`requirements.lock` 增加 `protobuf==6.33.6`（锁 21 包）；生成文件加入 ruff/生产 mypy 排除；`tests/audit/common.py` → `audit_common.py` 避免与顶层 `common/` 模块名冲突。
  - 文档同步：`docs/STRUCTURE.md`、`docs/README.md`、`docs/design-guidelines.md`、`docs/architecture.html`、`docs/financial-production-guidance.md`、本计划与审核报告。
- **验证**：停常驻引擎后统一 `quality_gate.py`（真实 Redis 库 2）：**919 passed / 0 skipped**、Ruff lint 通过、**222 文件**格式通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 源文件通过；`dependency_lock.py --check --check-installed` 通过（21 包）；恢复引擎 `/ready` 200 五项 true，`/api/v1/workers` 返回 JobRunner 池 `workers=8 / alive_workers=8`。
- **状态**：`F-P2-01`、`Q-P2-02`、`M-P2-01` → **`CLOSED-PENDING-REVIEW / BATCH-38`（2026-12-29 已按用户授权本地提交并重新冻结，待人工复核）**；整体仍 **NO-GO**。
- **边界/风险**：现有 JSON/HTTP/Redis/NNG 协议未迁移（`M-P2-02`）；`protobuf` 仅 `messages/` 可选依赖，`core/`/`common/` 仍 stdlib-only；已本地提交并重新生成 SBOM/制品/签名且验签/验真通过（不 push，旧 BATCH-37 制品归档 `archive/94b071e/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准），工作树干净；轨道 A 真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`。
- **下一步顺序**：
  1. **BATCH-38 收尾（已完成，2026-12-29）**：已按用户授权完成独立复核、本地提交（不 push）、重新生成 SBOM/`artifact.json`/签名并 `--verify`、归档 BATCH-37 制品与更新冻结记录；待人工复核与真实 CI（外部）。
  2. **BATCH-39 代码批（2027-01-23~31，原 BATCH-38 范围顺延）**：`M-06/M-08`（NNG 在途丢失边界、关键业务强制 RELIABLE Redis Stream、允许丢失链路 SLA、生产者 outbox 评估/示例）与 `O-01`（request-id/trace、结构化日志与脱敏回归、协调层静默异常告警、关键 SLO 告警规则评审入部署清单）；窗口允许提前插入 `P-06`（HTTP 慢连接总请求 deadline/连接速率限制）或 `F-06`（JobRunner 硬超时/取消，BATCH-38 已有固定池基础）。
  3. **BATCH-40+（2027-02~03）**：`M-P2-02` 现有 JSON 协议向 `messages/` ProtoBuf 兼容迁移与双轨 golden 回归；P3 `Q-P3-01`、`M-01~M-05`。
  4. **轨道 A 外部门禁（持续并行）**：真实 CI 同 commit + 签名制品验签、真实集群多 AZ/回滚/PDB、掉电注入、WORM/销毁审批、NNG 现场核查与密钥制度留证；未取得前对应项保持 `CLOSED-PENDING-REVIEW`/`BLOCKED-EXTERNAL`，整体保持 **NO-GO**。

### 4.14 BATCH-39 本地记录（消息可靠性 M-06/M-08 + 可观测性 O-01，2026-12-29）

- **M-06/M-08**：`network/messaging/policy.py` 新增关键业务主题判定 `is_critical_topic` 与 `delivery_sla`；`config.read_config`/`create_bus`/`Router` 强制关键业务主题（`trading.*`/`trade.*`/`order.*`/`orders.*`/`command.*`/`commands.*`、`task_engine.run_requests`）为 `RELIABLE` 且仅允许 `auto/redis`，`persist_override` 降级抛 `CapabilityError`；`RouteDecision.to_dict()` 暴露可靠/实时链路 SLA；新增 `network/messaging/outbox.py` 显式 `OutboxPublisher`（意图持久化→发布→成功标记/失败可见退避，不后台自动补发）；NNG 在途丢失与跨重试顺序限制在 SLA/文档中明确。
- **O-01**：新增 `common/logging_utils.py`（request_id/trace_id contextvars、结构化 JSON/文本格式、脱敏与异常文本脱敏）；`network/http/api_server.py`、`network/http/health.py` 支持/生成/回显 `X-Request-ID` 并记录结构化访问日志；`core/job_queue.py` Job 新增 `request_id` 列与迁移、入队透传，`JobRunner`/同步线程池/`core/worker.py` 子进程/Redis 与 NNG 消费 dispatch 均绑定上下文；`core/coordination/{agent,leader,store}.py` 静默异常全部改为 WARNING（含 `exc_info=True`）；`scripts/deploy/alerts.yml.example` 新增 5 条（共 12）告警；`docs/deployment_checklist.md` §4.6–4.8/§5.5 与 `docs/design-guidelines.md` OPS-05~OPS-08 同步；按用户要求清理未使用的队列引用（`common/queue.py` 仅 locked/spsc + 未知后端 `ValueError`）。
- **验证**：停引擎后全量 `quality_gate.py`（真实 Redis 库 2）：**954 passed / 0 skipped / 226 文件**、Ruff lint/format 通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件；依赖锁 `--check --check-installed` 21 包通过；恢复引擎 `/ready` HTTP 200、API/健康端点 `X-Request-ID` 回显、日志文件 JSON 行含 `request_id`/`trace_id`/`method`/`path`/`status`；健康端点结构化访问日志、outbox 边界/dead-letter/竞态、旧库迁移与 12 条告警结构测试通过；YAML 语法因环境无 PyYAML/`promtool` 未外部验证（不伪造，已由结构/表达式/规则名测试覆盖）。详见 `docs/BATCH39_TEST_VERIFICATION_REPORT.md`。
- **状态/边界**：`M-06/M-08`、`O-01` → `CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档收尾完成；主提交 `7c9d654` 已推送 `origin/main`；收尾增量待授权提交/重冻结与人工复核）`；未实现全业务统一事务性 outbox 自动补偿；旧 JSON 协议未迁移（`M-P2-02`）；告警阈值需交易/可观测负责人评审；当前收尾增量未提交，`artifact.json` 仍绑定 BATCH-38 `3091a786a207`，授权提交后须重新生成 SBOM/制品/签名并验真；整体仍 **NO-GO**。
- **下一步**：① R12 P0/P1 与 F-06 已本地提交（`132886d`/`6da738b`），待推送与重冻结；② 继续 `P-06` 剩余总请求 deadline，随后 `M-P2-02` 兼容迁移与 P3（`Q-P3-01`、`M-01~M-05`）；③ 轨道 A 外部门禁持续并行。详见 `docs/BATCH40_ROADMAP.md` §8。

### 4.15 BATCH-41 质量与安全默认值收口（2026-12-29，实施/验证完成，CLOSED-PENDING-REVIEW）

- **依据与筛选**：见 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`；采纳 R12 `P1-1/P2-2/P2-3`、R11 `F11/N1` 与豆包审核 S1-1（`R12-P2-4`）；豆包其余条目（证据目录统一/manifest 入库、依赖 skip 归一、`release_check.py`、Windows 类型）登记下一迭代候选，不在本轮混改。
- **实施记录**：新增 `api_handler.py`/`api_routes.py`；`api_server.py` 2556→1726 行、`__init__` 145 行、无嵌套 `_Handler`；Ruff 接入 `E9/PLW1510/SIM105` 并清零告警；修复 truthiness/class_path/sha1/全局随机/subprocess check；`bounded_server` 增 `settimeout(0.0)` 兜底；生产/K8s 模板默认 `allow_engine_control=false`；systemd 增 `StartLimitIntervalSec=60`/`StartLimitBurst=5`；新增 3 个测试文件 14 例。
- **验证**：`ruff check`/`format --check` 通过（254 文件）；core/生产 mypy 0/0；audit mypy 8；`quality_gate.py`（隔离真实 Redis 库 2）**1048 passed / 0 skipped**；详细见 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`。状态 `CLOSED-PENDING-REVIEW`（未提交/未重冻结）。
- **边界**：未授权不 commit/push/重冻结；制品仍绑定 `3091a78`；真实 CI/集群/掉电/WORM/NNG 现场/真实 Redis 7.2/4h soak/人工签字仍待完成，整体仍 **NO-GO**。

### 4.16 BATCH-45~48 详细实施步骤（方案A，2026-12-29 立项）

> 方案A：治理收口 + 按 Wave 1/2 小步击破 + M12 并行预约。Q-P3-01 选定路线：**滚动重启 SOP + 轮换指标/审计**（不做无边界 SIGHUP 热重载）。纪律：每批独立分支/会话，不跨三个以上模块混改；先锁行为测试再拆改；不调松阈值、不删用例、不跳过、不伪造证据；状态只到 `CLOSED-PENDING-REVIEW`；未授权不 commit/push/重冻结；整体保持 **NO-GO**。

#### BATCH-45：M11 治理与基线收口（先做，低风险）
- 文件：`docs/financial-production-guidance.md`、`docs/production-execution-plan-2026-12-27.md`、`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH44_STEPWISE_RECORD.md`、`docs/review-queue.md`。
- 步骤：
  1. 修正唯一快照：`HEAD f9ead62`（记录后以 `git status --short` 为准）、制品绑定 `3091a78`、证据清单 `b8b7178`、`release_check` 仅 `artifact_verify` FAIL、验证数字与口径；BATCH42/BATCH44 等历史记录标注“当时快照，以 §0.2 为准”。
  2. 统一 `task_io_logs` 根路径：确认 `/opt/plugins/task_io_logs` 为唯一权威；标注 `task_engine/task_io_logs/release/artifact.json`（旧绑定 `b8b7178`）为历史/非权威副本，不删除证据。
  3. 停常驻引擎，按 guidance §0.1 用受控带口令 Redis 跑 `quality_gate.py`，记录 0 skip 输出；若环境不可用如实标注阻塞，不修改断言/阈值。
  4. 核对 `docs/review-queue.md` 并补 M12 责任角色/窗口占位（签字仍留空）；将文档一致性检查命令写入验证章节。
- 验收：文档无过期 HEAD/“未提交”/旧全量数字；guidance/plan/board 同一事项一致；门禁 0 skip 有记录或明确阻塞；不改变 NO-GO。
- 执行结果（2026-12-29）：**已完成本地实施/验证，状态 `CLOSED-PENDING-REVIEW`**。已修正 guidance §0.2/§0.1、BATCH42/44 记录并标注当时快照；在 guidance §0.3 明确 `/opt/plugins/task_io_logs/` 为 release/evidence 唯一权威、`task_engine/task_io_logs/release/artifact.json`（`b8b7178`）为历史副本；停引擎后在受控带口令 Redis 下 `quality_gate.py` exit 0：**1077 passed / 0 skipped / 0 failed / 0 errors**（Ruff/format 260 文件、类型 0/0、audit mypy 8），恢复引擎后 `/ready` 200 五项 true；`review-queue.md` 已补 BATCH-45 行与 M12 责任角色/窗口留空占位；文档一致性检查命令见 §5。未改代码/测试、未 commit/push/重冻结，整体仍 **NO-GO**。

#### BATCH-46：M01-T1 剩余大函数
- 范围：`run.py::main`（374 行，L1861-L2234）、`core/worker.py::_worker_main`（202 行，L525-L726）；看板同范围附加 `network/http/health.py::HealthServer.__init__`（242 行）、`run.py::_start_http`（206 行）、`run_engine`（140 行）、`_discover_and_build`（133 行）、`tasks/timed_task.py::_should_execute`（128 行）；`cli.main`（140 行）、`api_handler._post_service_control`（104 行）、`rollout_rollback.execute_rollout`（178 行）登记为后续，按裁定范围处理。
- 步骤：
  1. 先锁特征测试：`run.main`（CLI 解析/默认值合并/启动编排/退出码）、`_worker_main`（初始化/消息循环/超时看护/协作取消/租约）、`HealthServer.__init__`（端点/鉴权/有界并发）及其他目标函数对应行为测试。
  2. 逐函数提取参数对象/纯函数，保持错误文案、退出码、日志、响应 schema、取消语义不变；不引入全局可变状态，不吞异常。
  3. 每拆一个函数单独跑定向测试 + Ruff + `type_gate.py --production`，通过后再拆下一个；单轮不混改多个目标函数。
- 验收：目标函数明显缩短且职责清晰（趋势目标 ≤150 行/单一职责，不替代测试）；定向与全量门禁通过；无行为回归；Ruff/类型 0。
- 执行结果（2026-12-29）：**已完成本地实施/验证，状态 `CLOSED-PENDING-REVIEW`**。新增 `tests/test_run_main_worker.py` 7 例并先行通过；拆分 `run.main` 374→23、`_worker_main` 202→11、`HealthServer.__init__` 242→82（`_make_health_handler` 136）、`_start_http` 206→57、`_discover_and_build` 133→13、`_should_execute` 128→38；`run_engine` 140 行≤150 纯编排保留；非本任务长函数 `cli.main` 140、`_post_service_control` 104、`execute_rollout` 178 登记下一轮。受控带口令 Redis 全量 `quality_gate.py` **exit 0：1084 passed / 0 skipped / 0 failed / 0 errors**（Ruff/format 261 文件、core/生产类型 0/0、audit mypy 8；恢复引擎 `/ready` 200 五项 true）。仅行为保持型重构，未改业务逻辑/阈值/断言，未 commit/push/重冻结，整体仍 **NO-GO**。

#### BATCH-47：M02-T1 21 端点契约 + Q-P3-01
- 范围：`network/http/api_handler.py`、`api_routes.py`、`handlers.py`、`tests/test_api_contract.py`（或新增矩阵测试）、`core/security/secrets.py`、`docs/SECRET_RELOAD_ADR.md`、`docs/deployment_checklist.md`、`run.py`/`cli.py`（如需轮换入口）、安全/API 回归测试。
- 步骤：
  1. 从 `api_handler.py`/`health.py`/消息扩展导出完整端点清单，按 21 端点口径建表：方法/路径/鉴权/RBAC/审批/审计/限流/成功码/错误码/schema/测试用例。
  2. 逐端点补契约测试：401/403/404/400/409/429/503 与成功响应、request-id 回显、审计事件；优先补齐无直接覆盖的 `/api/v1/history`、`/api/v1/run/{task_id}`、`/workers`、`/task-types`、`/tasks/{id}` 及写路径审批。
  3. 锁定契约后拆剩余长 handler（如 `_post_service_control`），响应码/文案不变。
  4. Q-P3-01：写 `docs/SECRET_RELOAD_ADR.md` 固化滚动重启 SOP（双 token ring 切换、维护窗/滚动重启步骤、回滚、旧 token 失效边界），明确不做无边界 SIGHUP 热重载；补轮换尝试/成功/失败/旧 token 拒绝指标与审计事件；补缺 secret/权限/空值/旧 token 窗口内外失败路径测试，指标/审计不泄露明文。
- 验收：21 端点逐项有契约测试；拆分回归全绿；ADR、部署 SOP、指标/审计与失败路径测试齐备；Ruff/类型/全量门禁通过；真实密钥注入与轮换演练归 M12。
- 执行结果（2026-12-29）：**已完成本地实施/验证，状态 `CLOSED-PENDING-REVIEW`**。新增 `docs/API_CONTRACT_MATRIX.md`（E01–E21 + 辅助端点附录）与 `tests/test_api_endpoint_matrix.py`（21 端点逐项契约、401/403 横切/审批/审计/request-id/限流/协调分支）；`api_handler._post_service_control` 104→15 行（响应码/文案/锁语义不变）；`docs/SECRET_RELOAD_ADR.md` 固化滚动重启 SOP 并明确拒绝无界 SIGHUP 热加载；`core/security/secrets.py` 增加 4 个无 label 轮换/旧 token 拒绝指标，`run.py`/`config/store.py`/`api_server.py`/`health.py`/`api_handler.py`/`gate.py` 接入指标与 `secret:rotation`/`auth:reject` 审计（无明文）；`docs/deployment_checklist.md` §4.3/§6.8/§6.22 与观测模板同步；`tests/test_secret_rotation_q_p3_01.py` 6 例覆盖缺失/空/权限/非法 scheme/窗口内外旧 token/无明文。定向 69 passed；受控带口令 Redis 全量 `quality_gate.py` **exit 0：1116 passed / 0 skipped / 0 failed / 0 errors**（Ruff/format 263 文件、core/生产类型 0/0、audit mypy 8；恢复引擎 `/ready` 200 五项 true）；`release_check.py --skip-installed --skip-signature` 仅 `artifact_verify` FAIL（制品旧绑定 `3091a78`）。未改业务逻辑/阈值/断言（保持空 state 的 `_engine_metrics` 返回空串），未 commit/push/重冻结，整体仍 **NO-GO**。下一步进入 BATCH-48。

#### BATCH-48：M-01 公共 API + M01.5/M10.4 异常分级与安全扫描
- 范围：`core/`、`network/`、`tasks/`、`config/` 公共导出；新增 `docs/exception-audit.md`；`pyproject.toml`（`py.typed` 取舍记录）；CI/治理文档。
- 步骤：
  1. 盘点公共导出（`__all__`/包入口/公开类与函数），补齐类型与简洁 docstring（写失败条件与返回语义），清理确认无调用的死代码与过时示例；`py.typed` 取舍写入记录，不改变行为。
  2. 建 `docs/exception-audit.md`：对 R12 84 处与本次 AST 25 处裸静默分支逐项登记文件/函数/分类（边界响应/清理路径/领域错误）/处理方式/测试；边界响应改为 warning/error 或明确错误返回，清理路径保留并注释+debug/warning，领域错误显式 raise；优先 `core/`、`network/`、`tasks/`，并补失败路径测试。
  3. bandit/pip-audit 检查工具可用性；缺失时 fail-loud 并给安装/CI 步骤，禁止输出“通过”；纳入 CI/治理文档，真实扫描报告归 M12。
- 验收：公共契约类型/docstring 达标；死代码清理无行为变化；审计表无未分类项且每项有测试或理由；Ruff/类型/全量门禁通过；真实安全扫描与 CI 证据归 M12。
- 执行结果（2026-12-29，聚焦 M01/M03/M04）：**M01/M03/M04 本地完成并转 `CLOSED-PENDING-REVIEW`；BATCH-48 整体 `PARTIAL`（bandit 环境缺失未执行）**。新增 `docs/public-api-audit.md`（模块级公共导出 231/231 docstring+类型 100%）、`docs/exception-audit.md`（23 处原裸静默分级，运行时 AST 裸静默 0）、`tests/test_m01_m03_m04_quality_contracts.py` 5 例；拆 `cli.main` 140→29、`RedisConsumerTask.__init__` 137→76、`network/messaging/config.create_bus` 73→15；受控带口令 Redis 全量 `quality_gate.py` **exit 0：1121 passed / 0 skipped / 0 failed / 0 errors**（Ruff/format 264 文件、core/生产类型 0/0、audit mypy 8；恢复引擎 `/ready` 200 五项 true）；模块报告 M01 ~90%/M03 ~90%/M04 ~91%、内部估算 ~85%。未改业务语义/阈值/断言，未 commit/push/重冻结；bandit/pip-audit 未执行（不伪造通过），真实 CI/外部证据/签核仍归 M12，整体保持 **NO-GO**。

#### 并行轨道 M12
- E1 真实 CI 与 E2/E6 窗口最早预约；获得授权后在目标干净提交（当前 `f9ead62` 或下一目标提交）重生成 SBOM/制品/签名/证据清单并验真；E3/E4/E5/E7/E8 按窗口推进；E9 人工签核最后完成。所有外部证据不得预填/伪造；任一未满足保持 **NO-GO**。

## 5. 验证命令与完成定义（DoD）

- 统一质量门禁：`PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL="redis://:<pwd>@127.0.0.1:6379/2" ./env/bin/python task_engine/scripts/quality_gate.py`（Ruff lint/format、core+生产 mypy 0、audit mypy、全量 pytest、禁止金融 skip）。
- 文档一致性检查（BATCH-45）：核对 HEAD/工作树、关键快照块、制品/证据绑定与发布检查实际结果；预期 `release_check` 仅 `artifact_verify` FAIL（制品旧绑定，待授权重冻结），不伪造绿灯：

```bash
cd /opt/plugins
git -C task_engine rev-parse HEAD && git -C task_engine status --short
grep -n "最新唯一状态快照\|最新进度入口" task_engine/docs/financial-production-guidance.md task_engine/docs/production-execution-plan-2026-12-27.md
./env/bin/python -c "import json,subprocess; a=json.load(open('task_io_logs/release/artifact.json')); m=json.load(open('task_io_logs/drill/manifest.json')); h=subprocess.check_output(['git','-C','task_engine','rev-parse','HEAD'],text=True).strip(); print('HEAD',h,'artifact',a.get('git_commit'),'manifest',m.get('git_commit'))"
PYTHONPATH=/opt/plugins ./env/bin/python task_engine/scripts/release_check.py --skip-installed --skip-signature
```
- BATCH-38 定向与依赖锁：`python -m pytest -q tests/test_common_messages.py tests/test_job_runner_pool.py`；`./env/bin/python scripts/dependency_lock.py --check --check-installed`（21 包，含 `protobuf==6.33.6`）；重启引擎后验证 `/api/v1/workers` 含 `job_runner_pool`。
- BATCH-39 定向：`python -m pytest -q tests/test_observability.py tests/test_messaging_batch39.py tests/test_job_runner_pool.py tests/test_common_messages.py`；重启引擎验证 `curl -i -H 'X-Request-ID: smoke-1' 127.0.0.1:8766/api/v1/services` 响应头回显且 JSON 日志含 request_id/trace_id/method/path/status；`scripts/deploy/alerts.yml.example` 含 12 条告警并在部署清单 §4.6–4.8 勾验。
- HTTP 峰值/恢复演练：`./env/bin/python task_engine/scripts/drill/http_peak_slo.py --output task_io_logs/drill/http_peak_slo.json`（14/14 项通过；阈值需签字，失败不得调松）。
- 证据清单：`./env/bin/python task_engine/scripts/drill/evidence_manifest.py --dir task_io_logs/drill` 与 `--verify`。
- 制品冻结/验真（BATCH-33）：`./env/bin/python scripts/generate_sbom.py --commit $(git rev-parse HEAD)`；`./env/bin/python scripts/freeze_artifact.py --sbom task_io_logs/release/sbom.cdx.json`；`./env/bin/python scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json --sbom task_io_logs/release/sbom.cdx.json`；`./env/bin/python scripts/sign_artifact.py verify --artifact ... --sbom ... --signature ... --public-key ...`。
- 部署清单/回滚（BATCH-34）：`./env/bin/python scripts/deploy/rollout_rollback.py validate --manifest task_io_logs/release/k8s-manifest.json`；`./env/bin/python scripts/drill/rollout_rollback_dry_run.py`；真实集群前不得声称完成多 AZ 演练。
- 容量/soak/追峰（BATCH-37 P-03/P-04）：`./env/bin/python task_engine/scripts/drill/jobqueue_soak.py baseline --output task_io_logs/release/jobqueue_capacity_baseline.json`；真实 4h soak：`./env/bin/python task_engine/scripts/drill/jobqueue_soak.py soak --duration-seconds 14400 --output task_io_logs/release/jobqueue_soak.json`（短跑仅 `profile=smoke`/`full_4h_soak_executed=false`，不得当 4h 证据）；`redis-catchup --output task_io_logs/release/redis_catchup.json`（`scenario=backlog_drain`、`redis_restart_simulated=false`，真实 Redis 重启/混合负载峰值仍待补）。
- 外部任务持久化与终态保留（BATCH-37 F-04/P-05）：外部任务默认持久化路径 `task_io_logs/external_tasks.db`（`TASK_ENGINE_EXTERNAL_DB` 可覆盖/off）；`./env/bin/python task_engine/scripts/job_retention_archive.py --job-db <jobs.db> [--dry-run|--apply] --output task_io_logs/release/job_retention_capacity.json`（dry-run/apply 显式，禁止默认指向业务库）。
- 准入门禁与转交核验：`./env/bin/python task_engine/scripts/drill/go_readiness.py --json`（2026-12-28 授权代录后预期 `ready=true`：P0 全 CLOSED、§6.0.1 已填、签字字段齐备、manifest 校验通过；仅材料齐备，真实 CI/现场核查仍须人工确认）。
- 每项任务 DoD：代码/配置/文档已合并于目标提交；回归覆盖失败路径与边界；实测证据（日志/JSON/命令输出）留存；非纯代码任务需责任人书面结论；P0/P1 需人工复核记录；无未声明 skip。
