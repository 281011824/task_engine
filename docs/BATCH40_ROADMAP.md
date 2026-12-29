# 后续执行路线图（BATCH-39 收尾后）

> 日期：2026-12-29
> 前置：BATCH-39 必需开发任务 `M-06/M-08`、`O-01` 已开发/测试/文档收尾完成；R11 15 项调整优化后全量复验 **1034 passed / 0 skipped / 249 文件**（详见 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md`）；主提交 `7c9d654` 已推送 `origin/main`；本轮调整增量待授权提交/重冻结；整体仍 **NO-GO**。

## 1. 阶段 0：BATCH-39 发布收尾（获得授权后立即执行）

| 步骤 | 工作内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 0.1 | 审核 diff（health 访问日志、outbox 边界校验、新增 23 测试、文档/三报告）并提交收尾增量 | 项目负责人 + 发布负责人（需用户明确授权） | 授权后当日 | 工作树干净；commit 仅含本次收尾改动；不 force push |
| 0.2 | 在干净提交上重生成 SBOM、`artifact.json` 并签名验真 | 发布负责人 | 0.1 后当日 | `generate_sbom.py --commit $(git rev-parse HEAD)`；`freeze_artifact.py --sbom ...`；`freeze_artifact.py --verify ... --sbom ...`；`sign_artifact.py verify ...` 全部通过；新 `artifact_id` 绑定新 commit；记录 `BATCH39_FREEZE_RECORD.json`（归档旧 BATCH-38 制品） |
| 0.3 | 人工复核 BATCH-39 边界/验收并签核 | 架构/可观测负责人 | 2026-12-30 | 复核 `CLOSED-PENDING-REVIEW` → `CLOSED` 或登记整改；确认 SLA/outbox 边界与告警阈值 |
| 0.4 | 外部门禁补齐（持续并行） | 平台/运维/安全/业务负责人 | 2027-01~03（按原节点） | 同 commit 真实 CI 成功（含 Windows portable job、`promtool check rules`、完整依赖 0 skip）+ 签名制品上传验签；真实集群多 AZ/回滚/PDB；掉电注入；WORM/销毁审批；NNG 现场核查；未完成前保持 NO-GO |
| 0.5 | **最小可交付集合（放行前必须齐备）** | 项目/发布负责人 | 获得授权后、任何放行评审前 | ① 收尾增量已提交且工作树干净；② 同 commit 完整依赖门禁（Redis/NNG/ProtoBuf）`0 skipped` + Ruff/mypy/审计通过；③ 新 SBOM/制品/签名并 `--verify --sbom` + 验签通过；④ `validate_alerts.py --require-promtool` 与 12 条告警评审记录；⑤ 外部门禁证据与签核齐备。**不得仅凭代码审计报告或单次测试数字放行** |

## 2. BATCH-40：协议兼容与可运维性批（建议窗口 2027-02-01 ~ 02-12）

### 2.1 `M-P2-02` 既有 JSON 协议向 `messages/` ProtoBuf 兼容迁移（责任人：架构/消息负责人；完成时限：2027-02-10）

| 步骤 | 内容 | 验收标准 |
|---|---|---|
| 1 | 盘点 HTTP/Redis/NNG/扩展路由中的消息结构，列出与 `messages/protocol.proto` 的字段映射与不可迁移边界 | 映射清单文档化；每个入口标注保留/迁移/废弃决策 |
| 2 | 增加编解码适配层（JSON ↔ ProtoBuf）与版本/能力协商字段，旧 JSON 入口保持兼容 | 新老客户端可并存；未知版本/能力 fail-loud，不静默降级 |
| 3 | 双轨 golden 回归：同一业务事件经 JSON 与 ProtoBuf 产生语义一致结果；Redis/NNG/HTTP 用真实组件测试 | golden 用例覆盖三类消息与 Envelope、失败/畸形/超限输入；全量门禁零 skip |
| 4 | 灰度方案与回滚开关（按 topic/消费者逐步切换），文档/部署说明同步 | 切换与回滚可操作；旧入口未移除前不破坏现有客户端；指标/日志可区分新旧协议 |

### 2.2 P3 工程项（责任人按台账 §3.0）

| 任务 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| `Q-P3-01` | Secret 轮换自动化/SIGHUP 热重载或明确滚动重启手册 + 轮换指标/审计 | 安全/平台负责人 | 2027-02-28 | 轮换可观测、失败显式；不中断或明确维护窗 |
| `M-01` | 公共 API docstring/类型覆盖与死代码清理 | 核心研发负责人 | 2027-02-15 | 公开契约有类型/docstring；行为不变；门禁通过 |
| `M-02` | `doctor` 单命令环境自检（依赖/端口/权限/Redis/磁盘/配置/secret 引用） | 平台/发布负责人 | 2027-02-20 | 缺失项给出修复建议并非零退出；测试覆盖失败路径 |
| `M-03` | 依赖/技术栈升级节奏与跨平台评估 | 平台/发布负责人 | 2027-03-10 | 基于锁/SBOM 的巡检节奏；升级/回滚流程 |
| `M-04` | 混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板 | 运维/QA 负责人 | 2027-03-31 | 季度演练计划与可复核证据；容量趋势面板 |
| `M-05` | 结构化观测与容量规划模板 | 可观测负责人 | 2027-03-20 | 统一字段/脱敏审计/容量模板评审通过 |

## 3. 可提前插入的独立 P2 任务（不作为 BATCH-39 阻断项）

| 任务 | 内容 | 责任人 | 时间节点 | 验收标准 | 建议优化方案 |
|---|---|---|---|---|---|
| `P-06` | HTTP 慢连接总请求 deadline/连接速率限制 | 性能/可观测负责人 | 2027-02-05 | 可配置请求总 deadline 提前驱逐释放槽位；连接速率限制；单元+真实 socket 测试且默认 p99 不退化；部署文档默认值 | **CLOSED-PENDING-REVIEW（2026-12-29）**：连接速率限制 `8283832` + 总请求 deadline（`TASK_ENGINE_HTTP_TOTAL_TIMEOUT_SECONDS`）已落地，真实 socket 测试通过；待人工复核。**BATCH-41 `R12-P2-4` 已补过期唤醒兜底（CLOSED-PENDING-REVIEW；Windows 待真实 Runner 复验）**，详见 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md` |
| `F-06` | JobRunner 执行线程硬超时/取消与失败标记 | 核心研发负责人 | 2027-01-27 | 明确长任务路由约束或硬超时/取消语义；超时/取消回归；失败可见、租约不悬挂 | **CLOSED-PENDING-REVIEW（2026-12-29，提交 `6da738b`）**：per-job timeout watchdog 标记失败并释放调度槽、late result/failure 忽略、`current_job_cancel_event()` 协作取消事件、`timeout_stats` API 快照、`TASK_ENGINE_JOB_TIMEOUT_SECONDS`；阻塞线程无法强杀，长任务需协作检查或迁移进程隔离 |

## 4. 横向优化建议（按优先级）

1. **发布治理自动化**：在 CI release job 强制 `promtool check rules`、`freeze_artifact.py --verify --sbom`、签名验签与 `go_readiness.py`；把本报告 §1.3 验证命令固化为发布前检查脚本。
2. **告警规则真实性**：把 12 条告警的阈值/指标名用真实 Prometheus 规则单测与演练验证，补齐 `TaskOrderStreamUnavailable` 等监控项的真实故障注入证据。
3. **Outbox 运行化**：在交易域评估将 `OutboxPublisher` 接入受控定时 flush + outbox 指标（pending/dead/age/attempts）与告警；保持显式补偿决策，不引入静默自动重放。
4. **request-id 全覆盖**：检查 SSE/扩展路由/外部任务控制指令的 `X-Request-ID` 透传与日志脱敏，统一 `trace_id` 跨服务传递约定。
5. **日志与隐私**：持续回归异常文本/嵌套字段脱敏；评估高基数日志字段与轮转保留策略，避免结构化日志放大磁盘压力。
6. **可靠性边界透明化**：在路由快照/文档中继续明确 RELIABLE（至少一次/按流顺序/业务幂等）与 REALTIME（允许丢失/无序）差异；业务消费者必须实现 `message_id` 幂等。

## 5. 路线图门禁与暂停条件

- 每个批次必须先停常驻引擎跑全量 `quality_gate.py`（完整依赖环境零 skip）→ 启动引擎验证 `/ready` 200 → 更新台账/报告 → 获授权提交后重冻结验真；未获授权不擅自 commit/push。
- 任何 SLO 失败、类型/lint 门禁失败、敏感信息明文、制品验真失败均阻断批次；不得通过放宽阈值或跳过测试消除失败。
- 轨道 A 外部证据未齐备前，无论代码批次进展如何，整体发布结论保持 **NO-GO**。
- **集群队列演进阈值（替代“永不引入 Redis 集群/Celery”的绝对禁令）**：当前阶段不引入集群队列/外部框架；当出现以下任一条件时触发 ADR 评估（而非永久排除）：① 单机 SQLite 写入/认领吞吐连续 7 天峰值超过同硬件基线 70%，或写锁/busy P99 延迟 >500ms；② 需要多实例同时写同一任务库或跨 AZ 自动故障切换；③ 任务队列深度/延迟超过既定 SLO 且优化 SQLite/分发器仍无法满足；④ 审计/合规要求独立队列集群与隔离。评估需附 `scripts/bench_jobqueue_sqlite.py` 环境化基线、容量演练与迁移回滚方案。

## 6. 筛选服务（ScreeningService）独立设计边界（对应 R11 C3/C4）

BoundedProcessPool 本轮已补充安全批处理入口（`map_collect`：逐项错误收集、整体超时 mark incomplete 并取消未完成任务、显式 complete 标志及测试）。**ScreeningService 属于新业务服务设计，不在缺少业务矩阵口径时擅自写入生产调度路径**；启动前需补齐：

- **接口契约**：输入 `traders × matrix`、输出命中项/布尔矩阵/耗时；纯函数矩阵判定层可单测，禁止把业务规则散落在进程池包装中。
- **并发与状态**：常驻矩阵实例与双缓冲切换需明确快照版本/原子切换/旧快照回收；一次任务执行内矩阵不可变，避免数据竞争。
- **进程边界**：矩阵可序列化；子进程不得再嵌套创建进程池；取消/超时/worker 崩溃必须显式上报且不静默丢弃；背压/批量上限可配置。
- **验收**：20 traders × 5 layers 场景目标 `<100ms` 仅作为特定硬件基线目标，需与 `scripts/bench_jobqueue_sqlite.py` 同思路记录环境；补齐多进程/取消/背压/错误隔离测试与容量压测后再接入 API/worker。

## 7. 横向定位与对比证据边界（对应 R11 §9 调整）

- 与 Celery/ARQ/Taskiq 的对比仅用于识别“易用性/生态/上手成本”差距方向；非同一环境、同一负载的对比表和主观评分**不得作为技术路线选型依据**。
- 选型或替换框架前必须提供：可复现 benchmark（硬件/版本/并发/负载脚本）、故障恢复演练、迁移/回滚成本评估、维护成本与团队熟悉度评审；由架构评审签字，不由单份审计报告决定。
- 当前产品化优先级仍是降低 61 参数/21 端点的心智负担（文档决策树、默认最小权限、模式自描述），而非盲目替换执行内核。

## 8. 2026-12-29 NO-GO 剩余差距与执行顺序

- **内部可执行剩余任务 6 项**：`P-06`（CLOSED-PENDING-REVIEW：连接限速 + 总请求 deadline + 部署默认值已完成，待复核）；`M-P2-02`（CLOSED-PENDING-REVIEW：HTTP/Redis/NNG 入口接入与灰度回滚演练完成，2027-02-10）；`Q-P3-01`（2027-02-28）；`M-01`（2027-02-15）、`M-02`（2027-02-20）、`M-03`（2027-03-10）、`M-04`（2027-03-31）、`M-05`（2027-03-20）。`F-06` 已本地完成转 `CLOSED-PENDING-REVIEW`；R12 P0/P1 已提交 `132886d`。
- **人工复核/外部证据（无法用代码批次替代）**：同 commit 真实 CI 成功与签名制品上传验签（含 Windows portable job、promtool）；真实集群多 AZ/PDB/滚动失败回滚；掉电注入与 WORM/销毁审批留证；NNG 现场核查；真实 Redis 7.2/密钥旋转演练/4h soak 与混合负载峰值；12 条告警阈值负责人签字；各 `CLOSED-PENDING-REVIEW` 任务人工复核。
- **执行顺序**：① 推送当前提交并按授权重冻结/验真；② P-06 已完成转 `CLOSED-PENDING-REVIEW`；③ `M-P2-02` 已转 `CLOSED-PENDING-REVIEW`（真实 HTTP/Redis/NNG 灰度/回滚演练完成）；④ 按到期日推进 `M-01/M-02/M-03/M-04/M-05/Q-P3-01` 与外部证据并行；外部证据齐备且人工签核前整体保持 **NO-GO**。

## 9. 2026-12-29 M-P2-02 接入与灰度演练记录

- 代码：`messages/compat.py` 桥接函数；HTTP `POST /api/v1/messaging/channels/<topic>/publish` 与 `/protocol` 运行期灰度/回滚；`RedisStreamAdapter`/`NngAdapter`/`LocalAdapter` 支持 `protocol` + `protocol_overrides` 与运行时 override；配置 `read_config`/`create_bus` 校验并透传。
- 演练（`tests/test_protocol_gray_integration.py` 5 passed）：真实 HTTP server 双轨请求与 422；真实 Redis 6.0.16 JSON→protobuf.v1→JSON 混合写入与逐条解码；真实 TCP NNG socket 灰度/回滚接收；LocalAdapter 同步验证。
- 边界：Redis 6.0.16 无 XAUTOCLAIM，完整消费组接管语义需生产 Redis 7.2/集群演练；外部现场与人工复核未完成，整体仍 NO-GO。

## 10. BATCH-41 插入批（质量与安全默认值收口，2026-12-29）

- 台账依据：R12 审核遗留 `R12-P1-1`（巨型嵌套 Handler 拆分）、`R12-P2-2`（Ruff 扩展规则）、`R12-P2-3`（残余健壮性）、R11 直接采纳项 `R11-F11`（生产/K8s 模板 `allow_engine_control` 默认 false）、`R11-N1`（systemd `StartLimit*`），以及豆包审核筛选采纳的 `R12-P2-4`（deadline 过期唤醒兜底）。
- 顺序与状态：BATCH-41 先于 BATCH-40 剩余 P3 执行；**2026-12-29 已实施/验证完成并转 `CLOSED-PENDING-REVIEW`（1048 passed / 0 skipped / 254 文件；未提交待人工复核）**；均已更新 guidance §6.38、执行计划 §3.11/§4.15、本文件与 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`。
- 豆包审核其余条目（证据目录统一/manifest 入库/依赖 skip 归一/`release_check.py`/Windows 类型）登记为下一迭代候选，不在本轮混改。
