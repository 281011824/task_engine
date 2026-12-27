# task_engine 金融生产审核报告与完整待办清单（2026-12-27，BATCH-27）

> 结论：**NO-GO（不满足金融生产上线前置）**。
> 范围：`task_engine` 的 `core/`、`network/`、`tasks/`、`adapters/`、`business/`、`config/`、`scaffold/`、`run.py`、`cli.py`、脚本、测试与现有设计/台账/计划文档。
> 方法：静态代码审核（八维度）+ 质量门禁实测（真实 Redis 6.0.16 库 2）+ 文档/台账/排期交叉核对。
> 本文与 `docs/financial-production-guidance.md`（唯一台账）配套；状态变更已回写台账 §0.2/§5/§6.23/§10。

---

## 1. 执行摘要

1. **开发级 P0 阻塞已完成一轮修复**：本批发现并修复 7 组 P0 缺陷（见 §5），新增 26 个回归用例；统一质量门禁最终实测通过（真实 Redis、无金融 skip）。
2. **仍为 NO-GO 的原因**：
   - `D-P0-01` 的 RPO 数值定档与业务签字仍未完成；
   - 新增 P0 均处于 `CLOSED-PENDING-REVIEW`，尚未按台账 §6.0.1 人工复核；
   - P1 仍有多项未关闭：生产类型债/制品冻结（Q-P1-03、R-P1-01）、Secret 后端与轮换（SEC-P1-01）、HTTP 限速/超时/峰值压测（PERF-P1-01 仅 PARTIAL）、AZ 反亲和与自动回滚（H-P1-01）、`/ready` 依赖健康（O-P1-02）、ProcessService 双启动/停机顺序（L-P1-03）；
   - 工作树未提交、无唯一发布制品、无同一 commit 的真实 CI 通过与人工复核证据。
3. **文档纠偏**：此前台账/README/部署清单存在与代码不一致的声明（例如 job queue `NORMAL` 被写成 `FULL`、NNG inbox 未接线、结果流仍写 `maxlen=10000`），本批已修代码并同步文档。

### 1.1 最终实测基线（BATCH-27 工作树）

| 检查 | 命令/口径 | 结果 |
|---|---|---|
| 统一质量门禁 | `TASK_ENGINE_TEST_REDIS_URL=... quality_gate.py` | **696 passed / 0 failed / 0 skipped** |
| Ruff lint | `ruff check task_engine` | 通过 |
| Ruff format | `ruff format --check task_engine` | **175 files** 通过 |
| core 类型门禁 | `scripts/type_gate.py` | **0 errors / 0 files**（baseline `{}`） |
| audit mypy | `python -m mypy` | 8 files 通过 |
| 生产包类型实测 | `mypy task_engine --exclude tests --exclude scaffold/templates --follow-imports=silent` | **207 errors / 17 files / 118 checked**（`run.py` 155） |
| 源码锚点 | `git rev-parse HEAD` | `49bc5f3`；本批改动未提交，工作树非干净 |
| 演练证据 | `manifest.json` | 仍绑定 `882e9ab`；本批未新增/重写证据 |

> 说明：历史台账“330 errors / 33 files”与本文“207/17”命令范围不同，比对新旧数字前必须先对齐命令；本批未新增生产类型错误、未修改 baseline。

---

## 2. 八维度系统审核发现

等级口径：P0=阻断金融生产；P1=高优先级工程/运维风险；P2=持续改进；P3=长期优化。状态：已修复=本批改代码并有回归；待办=未修复。

### 2.1 功能设计合理性

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| F-01 | TimedTask 只计算到期并登记窗口触发，**没有内置业务执行钩子/失败标记路径**；backfill 窗口只登记 `applied`，真实业务是否补执行取决于调用方 | `tasks/timed_task.py` 的 `_should_execute`/`run_once` | P1 | 待办（M-P1-03） |
| F-02 | TimedTask `stop()` 原实现先关窗口台账再停线程，在途 `run_once` 会访问已关闭连接；stop 后重启不再打开台账，静默退化为“不登记台账”；崩溃遗留 pending/failed 窗口永不补处理 | `tasks/timed_task.py` | P0 | **已修复**（F-P0-03） |
| F-03 | 服务 `POST /terminate` 与 `DELETE /services/{name}` 原实现先摘表再 stop，并固定返回 200 成功；stop 超时后存活线程被隐藏，/ready 仍绿、运维被误导 | `network/http/api_server.py` | P0 | **已修复**（L-P0-03） |
| F-04 | 外部任务注册表与控制指令仅进程内存，重启丢失租约与指令历史；无硬取消 API（one-shot job/在途线程无法强杀） | `core/external.py`、`core/base.py`、`core/job_queue.py` | P2 | 待办 |
| F-05 | ProcessService 子进程 `daemon=True`，任务无法再派生子进程；未纳入同名进程内租约，重启退避窗口重复 `start()` 可能产生两个 supervisor | `core/process_service.py` | P1 | 待办（L-P1-03） |
| F-06 | JobRunner 执行线程无硬超时（WorkerProcess 才有 300s），长任务长期占用管理器线程并持续续租 | `core/job_queue.py` | P2 | 待办（文档/路由约束） |

### 2.2 架构设计健壮性

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| A-01 | `JobQueueStore` 实际 `synchronous=NORMAL`，台账却声明代码侧已 FULL；已接受入队事务掉电可能丢失 | `core/job_queue.py` | P0 | **已修复**（D-P0-01 纠偏） |
| A-02 | JobRunner 续租短暂失败/丢失后，本地 `recover_expired` 会把同一活跃 job 重新置 pending 并再次 claim，造成同进程重复执行副作用 | `core/job_queue.py` JobRunner | P0 | **已修复**（D-P0-02） |
| A-03 | 服务终止摘表竞态使存活实例脱离 /ready 与面板监控（同上 L-P0-03） | `network/http/api_server.py` | P0 | **已修复** |
| A-04 | `/ready` 未在运行期探测配置 Redis 连接存活与扩展健康；Redis 断连后消费者线程仍存活，就绪仍可能为真 | `run.py` `_start_http`、`network/http/health.py` | P1 | 待办（O-P1-02） |
| A-05 | `_shutdown` 先停扩展再停服务/HTTP：在途服务或请求可能访问已停止的扩展（如交易 runtime/消息总线） | `run.py` `_shutdown` | P1 | 待办（L-P1-03） |
| A-06 | SQLite 单写者仅靠部署约定与文档；代码未强制检测 NFS/多实例写同一库，协调模式外的双实例仍可能双写 | `docs/deployment_checklist.md`、`core/job_queue.py` | P2 | 待办（启动检查/锁文件） |
| A-07 | 未关闭 P0 之外的协调/灾备依赖人工复核；无真实跨机房/AZ 演练 | `docs/financial-production-guidance.md` §5 | P1 | 待办（H-P1-01/DR-P0-01 复核） |

### 2.3 消息协议设计规范性

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| M-01 | `RedisConsumerTask._write_result` / `_dead_letter` 仍用 `XADD MAXLEN` 近似裁剪：慢/离线消费端可能静默丢结果或死信 | `tasks/redis_consumer.py` | P0 | **已修复**（M-P0-04） |
| M-02 | Redis 6.0 无 `XAUTOCLAIM` 时旧实现以 debug 吞掉异常；consumer 名每次随机，旧 PENDING 消息永远无人回收 | `tasks/redis_consumer.py` | P0 | **已修复**（XPENDING+XCLAIM 回退；两者不可用则启动失败） |
| M-03 | `RedisConsumerTask.stop()` 先排空 ACK 并关 Redis 再停线程，存在并发丢 ACK/使用已关闭连接竞态；NNG stop 同样先关 socket/台账 | `tasks/redis_consumer.py`、`tasks/nng_consumer.py` | P0 | **已修复**（先停线程再收尾） |
| M-04 | NNG 入口在 `run.py` 未注入 inbox 台账，M-P0-03 所称“三入口统一”实际缺 NNG 入口；重投会重复副作用 | `run.py` `_attach_remote_consumers` | P0 | **已修复**（M-P0-05，默认 `task_io_logs/nng_ingest.db`） |
| M-05 | `RedisStreamAdapter._detect_capabilities` 仅凭“非 unknown command”即判支持，NOPERM/连接错误/NOGROUP 都会 fail-open；安全裁剪边界只看当前 group，多 group 时会删掉其他组未确认消息 | `network/messaging/adapters/redis_stream.py` | P0 | **已修复**（任何探针异常 fail-closed；全部 group 取最小边界） |
| M-06 | NNG PULL 崩溃丢失在途消息无生产者 outbox；实时语义接受但业务不可恢复 | `tasks/nng_consumer.py`、设计准则 MSG-02 | P2 | 待办（业务 outbox 或改 RELIABLE） |
| M-07 | Redis 结果流/死信流默认无上限后需要运维保留/归档策略，否则长期增长 | `tasks/redis_consumer.py`、`business/trading/executor.py` | P1/P2 | 待办（M-P1-04 + 运维策略） |
| M-08 | 消息顺序跨重试/多实例不保证；业务必须依赖 `request_id`/幂等键；at-least-once 边界文档已声明 | `tasks/redis_consumer.py`、`core/delivery/inbox_guard.py` | P2 | 已声明，持续验证 |

### 2.4 引擎核心机制设计

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| C-01 | 持久队列持久性与租约回收重复执行（A-01/A-02） | `core/job_queue.py` | P0 | **已修复** |
| C-02 | 调度崩溃 pending 窗口不恢复、台账 stop 竞态（F-02） | `tasks/timed_task.py` | P0 | **已修复** |
| C-03 | Worker ready 后重启计数清零，崩溃循环会无限重启（仅 2s 退避） | `core/process_service.py` | P2 | 待办 |
| C-04 | 进程内同名租约只覆盖 ThreadService；ProcessService 与外部任务换新 ID 不在覆盖内 | `core/base.py`、`core/process_service.py` | P1/P2 | 待办（L-P1-03） |
| C-05 | 交易执行器线程 `_run` 原无异常边界：`_publish`/`mark_sent` 异常会杀死发送线程且不触发刹车；停机限速等待期间仍可能发单；订单流 `XADD MAXLEN` 盲裁剪 | `business/trading/executor.py` | P0 | **已修复**（L-P0-03）；订单流保留策略仍待办（M-P1-04） |
| C-06 | 审计超长 detail 截断产生非法 JSON，`events()` 解析直接抛错；旧非法记录查询不可用 | `core/security/audit.py` | P0 | **已修复**（合法信封 + `_invalid_json` 哨兵） |

### 2.5 性能指标设计

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| P-01 | HTTP 控制面使用无限线程 ThreadingHTTPServer，无连接上限、读取超时、限速与峰值降级；慢客户端可长期占用线程 | `network/http/api_server.py` | P1 | **PARTIAL**（已修非法/负数 Content-Length、非 UTF-8；限速/超时/压测待办 PERF-P1-01） |
| P-02 | `SecurityGate` 默认 `audit_reads=True`，每个 GET（面板 1s 轮询）都触发 FULL fsync 审计写，读多时放大 I/O 与审计体积 | `core/security/gate.py`、`run.py` | P1/P2 | 待办（O-P1-02） |
| P-03 | JobQueue 升为 `synchronous=FULL` 后入队吞吐下降，尚无新的容量基线/批量入队评估 | `core/job_queue.py` | P1/P2 | 待办（重跑压测） |
| P-04 | 已有吞吐基准集中在单机 4 并发 Redis 场景；缺少长时间浸泡、资源漂移、故障恢复追峰 SLO 证据 | `docs/financial-production-guidance.md` §10 | P2 | 待办 |
| P-05 | 队列容量采用 `max_queue + 64` 精度、终态 job 按数量清理，非按时间/审计保留策略 | `core/job_queue.py`、`core/history.py` | P2 | 待办 |

### 2.6 生产环境兼容性

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| E-01 | 依赖未锁版本/无 SBOM/签名/唯一制品；`requirements.txt` 缺失，CI 安装宽范围版本 | 仓库根、`.github/workflows` | P1 | 待办（R-P1-01 OPEN） |
| E-02 | 本地/测试 Redis 6.0.16：任务入口已兼容回退，但 `network/messaging` RELIABLE 订阅仍硬性要求 >=6.2；生产需统一 Redis 7.2 并验证 | `network/messaging/adapters/redis_stream.py` | P1 | 待办（部署标准 + 版本升级） |
| E-03 |/daemon fork、systemd、`/proc` 等 POSIX 专属；配置/日志/DB 默认相对 cwd，路径依赖启动目录 | `run.py`、`config/store.py` | P2 | 待办（部署文档/绝对路径检查） |
| E-04 | Secret 仍为 0640 明文（engine.json token/Redis 密码），无后端/轮换 | `config/engine.json`、`core/config` | P1 | 待办（SEC-P1-01 PARTIAL） |
| E-05 | 无 AZ 反亲和、镜像摘要验真、滚动失败自动回滚；回滚阈值仅文档约定 | 部署清单/台账 | P1 | 待办（H-P1-01 OPEN） |
| E-06 | 工作树未提交、历史证据与源码提交不一致；无 CI 运行/required 证据 | git 状态、台账 §6.22 | P1 | 待办（Q-P1-03/R-P1-01） |

### 2.7 异常容错能力

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| R-01 | 服务 stop 超时被返回成功并隐藏（F-03） | `network/http/api_server.py` | P0 | **已修复** |
| R-02 | Redis/NNG/TimedTask 停机顺序竞态（M-03/F-02） | `tasks/*.py` | P0 | **已修复** |
| R-03 | 交易执行器线程异常静默死亡/停放发单（C-05） | `business/trading/executor.py` | P0 | **已修复** |
| R-04 | `_read_json` 原对非整数/负数 Content-Length 未处理（可能读取异常或阻塞），非法 UTF-8 未捕获导致线程异常 | `network/http/api_server.py` | P1 | **已修复**（非法长度 400 + 关闭连接；解码错误 400） |
| R-05 | 审计截断非法 JSON 导致审计查询失败（C-06） | `core/security/audit.py` | P0 | **已修复** |
| R-06 | `RunHistoryStore` 使用 `NORMAL`，掉电丢观测历史（非任务受理凭证）未在业务验收中明确 | `core/history.py` | P2 | 待办（文档/业务确认） |
| R-07 | 磁盘满/时钟跳变/网络分区的部分演练依赖注入或 mock（SIGKILL 仍为 mock），真实故障域覆盖不足 | 台账 §10 | P1/P2 | 待办（H-P1-01/DR 演练） |

### 2.8 安全合规性

| 编号 | 发现与风险 | 证据 | 等级 | 状态 |
|---|---|---|---|---|
| S-01 | RBAC 写路由表遗漏 `/api/v1/run`、`/api/v1/services`、jobs 重试/调优先级、discover、messaging override，启用 RBAC 时合法运维操作被 403 | `core/security/rbac.py` | P0 | **已修复**（S-P0-02） |
| S-02 | 单 token 模式只对 `/api/v1/` 前缀鉴权，非 `/api/v1` 扩展 POST 可绕过；现已写请求统一鉴权 | `network/http/api_server.py` | P0 | **已修复**（S-P0-02） |
| S-03 | 审计 detail 截断生成非法 JSON（C-06） | `core/security/audit.py` | P0 | **已修复** |
| S-04 | 无 Secret 后端/轮换；token 明文存在于配置文件与进程内存映射；无内建 TLS/mTLS | `config/engine.json`、`core/security/gate.py` | P1 | 待办（SEC-P1-01） |
| S-05 | 默认配置不强制 RBAC（仅告警，回环单 token 兼容）；生产 profile 需显式配置 RBAC/审批/审计 | `run.py` | P1 | 待办（部署强制/启动告警升级） |
| S-06 | HTTP 无速率限制，暴力 token/审批攻击可无限尝试；审计读默认写放大 | `network/http/api_server.py` | P1 | 待办（PERF-P1-01 / O-P1-02） |
| S-07 | NNG 数据面无鉴权/加密（可信内网限定）；依赖 VPN/SSH 或防火墙边界 | 设计准则 OPS-03、README | P2 | 已声明，部署核查 |
| S-08 | 审计归档/WORM/哈希链已复核（S-P1-02 CLOSED），但 production key 轮换/访问控制仍需制度与证据 | 台账 §6.0.1 | P2 | 待办（运维制度） |

---

## 3. 文档 / 台账 / 计划交叉核对差异

| # | 文档声明 | 实际/发现 | 处置 |
|---|---|---|---|
| 1 | 台账 §0.2/§5.1 称 `D-P0-01` 代码侧已 `synchronous=FULL` | `core/job_queue.py` 实际 `PRAGMA synchronous=NORMAL` | 代码改为 FULL + `durability` 属性查询真实 PRAGMA；更新台账/部署清单；D-P0-01 仍 OPEN 等业务 RPO 签字 |
| 2 | 台账 M-P0-03/§6.14 称 Redis/NNG/订阅三入口共用 InboxGuard，NNG 入口已闭环 | `run.py` 构造 NngConsumerTask 未传 `journal_path`，NNG 入口实际无去重；且 NNG stop 顺序有竞态 | 新增 `--nng-ingest-journal` 默认台账、启动失败即退出、stop 顺序修正；通道跨重启去重回归；README/设计准则更新 |
| 3 | README 称 Redis 结果流 `maxlen=10000` | 与 DATA-02“未确认不可裁”冲突，且慢消费会丢结果 | 代码默认不携带 MAXLEN；README 改为显式配置 + 归档策略 |
| 4 | 部署清单称队列 `synchronous=NORMAL` 并接受掉电丢失 | 与台账 D-P0-01“代码已 FULL”自相矛盾 | 统一为 FULL；明确 `RunHistoryStore` 仍是 NORMAL 的观测边界；保留 RPO 业务签字要求 |
| 5 | 台账 §2 八维基线仍写“inbox 未接入真实消费链路” | 后续 BATCH 已整改但仍留旧描述 | 加审核注记，声明 §2 为 BATCH-2B 历史快照，当前以 §0.2/§5 与本文为准 |
| 6 | 台账基线测试 670 passed / 174 文件格式 / 生产包 330 errors/33 files | BATCH-27 实测 696 passed / 175 文件格式；生产包按本报告命令为 207 errors/17 files | 更新 §0.1/§6.23/§10 与 `docs/README.md`，并注明命令范围不同 |
| 7 | 历史证据 `manifest.json` 绑定 `882e9ab`；源码已到 `49bc5f3` 且工作树含未提交改动 | 无干净提交/唯一制品/真 CI | 明确写入报告与台账；不重写历史证据、不宣称已绑定 |
| 8 | 工作树存在未跟踪 `--jobs` 文件 | 历史批次已提及的基准输出残留 | 保留未动，提醒发布前清理/归档到证据目录 |

---

## 4. 分级待办任务清单（P0–P3）

> 工作量口径：S ≤ 1 人日，M = 2–4 人日，L = 5–10 人日，XL > 10 人日（含联调/演练/文档）。时间为建议目标节点，以 2026-12-27 为基准；P0 变更必须先经人工复核。

### 4.1 P0（金融生产阻断）

| 优先级 | ID | 问题与判定依据 | 预期工作量 | 完成时间节点 | 具体可落地改进建议 | 当前状态 |
|---|---|---|---|---|---|---|
| P0 | D-P0-01 | 已入队任务/资金相关台账 RPO 未定档；单机 FULL 已修复但缺掉电窗口量化与业务签字 | S（代码已完成，0.5 人日 + 业务会议） | 2026-12-29 | 业务书面确认 RPO：单机已提交事务=0 丢失、备份/异地 RPO 数值；做一次掉电注入演练记录窗口；按 §6.0.1 填复核记录并关闭 | **OPEN** |
| P0 | D-P0-02 | JobRunner 续租失败/租约过期时本地重回收活跃 job 会重复执行副作用 | 已完成（M，含回归） | 2026-12-29（复核） | 合并复核；补充多实例场景下 stale lease 结果丢弃/告警的运维说明 | CLOSED-PENDING-REVIEW |
| P0 | M-P0-04 | Redis 结果/死信 MAXLEN 盲裁剪、6.0 PENDING 静默不回收、stop 竞态、能力探针 fail-open、多 group 裁剪边界错误 | 已完成（L，含回归） | 2026-12-29（复核） | 复核后把结果流保留策略转 M-P1-04（显式容量/归档）；生产统一 Redis 7.2 后复测 XAUTOCLAIM 路径 | CLOSED-PENDING-REVIEW |
| P0 | M-P0-05 | NNG 入口未接 inbox 台账，重投重复副作用 | 已完成（S，含回归） | 2026-12-29（复核） | 复核真实 pynng 重投证据；确认默认台账路径磁盘/备份纳入部署清单 | CLOSED-PENDING-REVIEW |
| P0 | S-P0-02 | RBAC 写路由遗漏、非 `/api/v1` 扩展写绕过、审计 detail 非法 JSON | 已完成（M，含回归） | 2026-12-29（复核） | 复核全部写路由矩阵；把“新增路由必须补 action_for”加入代码审查清单/CI 检查 | CLOSED-PENDING-REVIEW |
| P0 | L-P0-03 | 控制面 terminate/delete 假成功隐藏线程；交易执行器线程静默死亡/停放发单/订单流裁剪 | 已完成（M，含回归） | 2026-12-29（复核） | 复核交易执行器故障注入与停机演练；明确订单流保留方案归 M-P1-04 | CLOSED-PENDING-REVIEW |
| P0 | F-P0-03 | TimedTask stop 关台账竞态、重启丢台账、崩溃 pending 不恢复 | 已完成（M，含回归） | 2026-12-29（复核） | 复核崩溃恢复演练；将业务执行钩子/失败标记纳入 M-P1-03 | CLOSED-PENDING-REVIEW |
| P0 | D-P0-01 纠偏 | 台账与代码不一致（NORMAL 写 FULL） | 已完成（S） | 已修正 | 已回写台账/部署清单；后续以 PRAGMA 实测为准 | 已修复（并入 D-P0-01） |

### 4.2 P1（高优先级工程与运维风险）

| 优先级 | ID | 问题与判定依据 | 预期工作量 | 完成时间节点 | 具体可落地改进建议 | 当前状态 |
|---|---|---|---|---|---|---|
| P1 | Q-P1-03 | 生产包类型债（实测 207 errors/17 files，`run.py` 155）+ 运行配置/制品冻结未完成 | L（6–8 人日） | 2027-01-08 | 按文件预算 ratchet：先拆 `run.py` 巨型函数并加 `TypedDict`/Protocol；新增错误门禁；配置目录与版本冻结脚本输出 sha256；CI 绑定唯一制品 | IN PROGRESS |
| P1 | R-P1-01 | 无锁依赖、SBOM、签名、唯一发布制品；工作树证据难绑定 | L（5–8 人日） | 2027-01-12 | 生成锁文件（hash pin）、SBOM（cyclonedx）、clean worktree 构建、制品 sha256 + 签名、证据 manifest 指向同一 commit/制品；发布前 `git status --porcelain` 必须为空（清理 `--jobs`） | OPEN |
| P1 | H-P1-01 | 无 AZ 反亲和、镜像摘要验真、失败滚动自动回滚 | L（5–8 人日） | 2027-01-15 | K8s topologySpreadConstraints/anti-affinity、readiness 门禁与 `maxUnavailable`、镜像 digest 固定、滚动超时自动回滚演练并留证据 | OPEN |
| P1 | PERF-P1-01 | HTTP 连接/请求预算、读取超时、限速、峰值降级压测缺失（Content-Length 已修） | M（3–4 人日） | 2027-01-05 | 设最大线程/连接数、socket 读取超时、请求体读取截止时间、按主体/路由令牌桶 429 + `Retry-After`；做 20/100 并发失败鉴权与峰值恢复压测，验证 429 与 p99 | PARTIAL |
| P1 | SEC-P1-01 | Secret 明文 0640，无后端/轮换；默认不强制 RBAC | M–L（4–7 人日） | 2027-01-10 | 抽象 SecretProvider（文件/env/vault），`engine.json` 不再存明文；轮换流程与双 token 灰度；生产启动缺少 RBAC 配置时 fail-closed（保留开发回环显式告警） | PARTIAL |
| P1 | O-P1-02 | `/ready` 未探测已配置 Redis 与扩展健康；`audit_reads` 默认放大 FULL fsync | M（2–3 人日） | 2027-01-03 | HealthServer 注入 redis ping 与扩展健康回调（失败即 503），补故障注入回归；面板读审计默认关闭或采样/降级为异步缓冲（保持写审计 FULL），做读压测 | OPEN |
| P1 | L-P1-03 | ProcessService 退避窗口重复 start() 双 supervisor；扩展先于服务停止的顺序风险 | M（3–4 人日） | 2027-01-06 | 给 ProcessService 加同名租约/启动幂等状态机；调整关闭顺序为 API→服务→扩展→存储；补双启动与停机顺序回归 | OPEN |
| P1 | M-P1-03 | TimedTask 无业务执行钩子/失败标记；backfill 未真正补执行 | M（3–4 人日） | 2027-01-07 | 引入显式 `execute_window(window_id)` 钩子 + 异常 `fail_window` + backfill 逐个调用；提供跨重启/失败重试/幂等测试模板给脚手架 | OPEN |
| P1 | M-P1-04 | 交易实盘订单流取消 MAXLEN 后无界增长，无消费 ACK/归档/监控 | M–L（4–6 人日） | 2027-01-12 | 设计订单流消费组 ACK + 安全 XTRIM 或独立归档；Redis 配置 noeviction + 内存告警；压测长跑验证；在此之前部署监控告警并限制 dry-run 默认 | OPEN |
| P1 | Q-P1-02 / 复核项 | `PERF-P1-02`、`S-P0-01`、`DR-P0-01`、`M-P0-03`、`L-P1-01/02`、`C-P1-01`、`O-P1-01` 等 CLOSED-PENDING-REVIEW 与 BATCH-27 新 P0 均未人工复核 | S（每项 0.5 人日） | 2026-12-29 起分批 | 按 §6.0.1 逐项填复核人/日期/证据 sha256/结论；同 commit 发起 PR 或手动 dispatch 取得真实 CI run URL | 待复核 |
| P1 | 业务参数 | 审计保留月数、WORM 介质、销毁审批流三项业务参数未批准 | S（业务会议） | 2026-12-30 | 与业务/合规签批并回写台账 §6.0.1 | 待批准 |

### 4.3 P2（持续质量改进）

| 优先级 | ID | 问题与判定依据 | 预期工作量 | 完成时间节点 | 具体可落地改进建议 |
|---|---|---|---|---|---|
| P2 | C-03 | Worker ready 后清零重启计数，崩溃循环无限重启 | M（2–3 人日） | 2027-01-20 | 改为时间窗口（如 10 分钟内最多 N 次）+ 总预算，超限停止并告警，补崩溃循环测试 |
| P2 | A-06 | SQLite 单写者/NFS 未强校验 | S（1 人日） | 2027-01-18 | 启动时检查文件系统类型/锁文件，检测到 NFS/CIFS 或多 PID 写者拒绝启动并给修复建议 |
| P2 | R-06 | `RunHistoryStore` NORMAL 观测丢失边界未签字 | S（0.5 人日） | 2027-01-18 | 文档明确其为非受理凭证；如需审计级历史改 FULL 或独立存储，并纳入容量评估 |
| P2 | P-03/P-04 | JobQueue FULL 吞吐变化无新基线；缺 4h+ 浸泡/故障恢复追峰 | M–L（4–6 人日） | 2027-01-25 | 重跑入队/claim 压测并记录阈值；设计 4h soak（RSS/fd/DB 增长）与 Redis 故障恢复压测，纳入发布前证据 |
| P2 | F-04/P-05 | 外部注册表/指令内存态、终态 job 数量清理与审计保留混用 | M（3–4 人日） | 2027-01-28 | 明确外部任务重启补偿契约；终态 job 改按时间保留并归档；与审计保留策略解耦 |
| P2 | C-04/F-05 | ProcessService 同名租约与派生子进程限制 | M（2–3 人日） | 2027-01-22 | 与 L-P1-03 合并：租约 + 可选 `daemon=False` 评估，补资源回收与僵尸测试 |
| P2 | M-06/M-08 | NNG 崩溃在途丢失无 outbox；跨重试顺序不保证 | M（3–4 人日） | 2027-01-27 | 关键业务强制 RELIABLE Redis；为允许丢失的实时链路写明 SLA；补生产者 outbox 可选能力评估/示例 |
| P2 | O-01 | 可观测性缺 request-id/trace 与统一结构化日志 | M（3–4 人日） | 2027-01-30 | HTTP/任务日志注入 request_id，补关键 SLO 指标与告警规则评审；审计脱敏回归 |
| P2 | E-02/E-03 | Redis 版本标准与 POSIX/路径依赖 | S–M（1–2 人日） | 2027-01-16 | 部署基线固定 Redis 7.2；启动脚本校验 cwd/绝对路径；文档列明 POSIX 限制 |

### 4.4 P3（长期优化）

| 优先级 | ID | 事项 | 预期工作量 | 完成时间节点 | 建议 |
|---|---|---|---|---|---|
| P3 | M-01 | 公共 API docstring/类型覆盖与死代码清理 | M（3–4 人日） | 2027-02-15 | 结合 Q-P1-03 类型收敛，优先公共契约；清理历史示例/未引用模块 |
| P3 | M-02 | CLI/面板部署复现与单命令环境自检 | S–M（2–3 人日） | 2027-02-20 | 增加 `doctor` 自检（依赖/端口/权限/Redis/磁盘/配置）与清晰修复建议 |
| P3 | M-03 | 依赖与技术栈升级节奏、跨平台评估 | M（3–4 人日） | 2027-03-10 | 锁文件/SBOM 后启用自动更新与漏洞巡检；评估非 POSIX 支持成本 |
| P3 | M-04 | 混沌/演练常态化与容量趋势看板 | L（5–8 人日） | 2027-03-31 | AZ/网络分区/时钟跳变/磁盘满/恢复演练纳入季度计划，输出可复核证据 |
| P3 | M-05 | 结构化观测与容量规划模板 | M（2–4 人日） | 2027-03-20 | 统一日志字段/脱敏审计、容量趋势面板与发布评审模板 |

---

## 5. P0 阶段已实施内容（BATCH-27）

### 5.1 代码改动

| 文件 | 改动 |
|---|---|
| `core/job_queue.py` | `PRAGMA synchronous=FULL` + `durability` 实测属性；`recover_expired(exclude_ids=...)` 排除本地活跃 job；`JobRunner.lease_stats()` 与续租失败/丢失 ERROR 日志 |
| `core/security/rbac.py` | 补齐 POST `/api/v1/run`、`/api/v1/services`、`/api/v1/jobs/`、`/api/v1/discover`、`/api/v1/messaging` 写策略 |
| `core/security/audit.py` | 超长 detail 以合法 JSON 信封落库；`events()` 对历史非法 JSON 显式 `_invalid_json` 哨兵，不破坏哈希链校验 |
| `network/http/api_server.py` | 写请求统一鉴权（含非 `/api/v1` 路由）；`Content-Length` 非法/负数与非法 UTF-8 返回 400 并关闭连接；terminate/delete 先 stop 确认存活，超时 409 且保留注册表 |
| `network/messaging/adapters/redis_stream.py` | 能力探针先建探测组、任何异常 fail-closed；安全裁剪边界对全部消费组取最小 |
| `tasks/redis_consumer.py` | 结果/死信默认无 `MAXLEN`（可显式配置正上限）；Redis 6.0 XPENDING+XCLAIM 回退与能力探测 fail-closed；`init_error`/`reclaim_mode` 快照；stop 先停线程再 ACK/回收/关连接 |
| `tasks/nng_consumer.py` | stop 先停线程再关 socket/台账 |
| `run.py` | 新增 `--nng-ingest-journal`（默认启用）并 fail-closed；Redis 启动错误暴露具体 `init_error` |
| `tasks/timed_task.py` | stop 先停线程且超时保留台账；start 重开台账并恢复 pending/failed 窗口；deadline 过期标 skipped |
| `business/trading/executor.py` | 执行循环异常捕获→刹车且线程存活；停机等待可中断且停放后取消；订单流默认无 `MAXLEN`；Redis connect timeout |
| `tests/test_production_p0_audit.py` | 新增 26 个审核回归用例 |
| `README.md`、`docs/deployment_checklist.md`、`docs/design-guidelines.md`、`docs/README.md`、`docs/financial-production-guidance.md` | 同步 CLI、队列持久性、结果/死信保留、NNG inbox、多 group 边界、测试基线与审核状态 |

### 5.2 最终验证结果

- 全量质量门禁：**696 passed / 0 failed / 0 skipped**（真实 Redis 库 2），Ruff lint、175 文件格式、core 类型 0/0、audit mypy 8 文件全通过。
- 本批回归专项：`tests/test_production_p0_audit.py` 26 passed。
- 生产包 mypy：207 errors / 17 files（本批未新增、未改 baseline）。
- 运行中的常驻引擎已按原命令恢复：`python cli.py run --http-port 8765 --api-port 8766 --daemon`，`/ready` 返回 200。

### 5.3 未完成与明确边界

1. 本批改动**未提交、未推送**，不计为已发布版本；`--jobs` 未跟踪文件保留。
2. 新增 P0 均为 `CLOSED-PENDING-REVIEW`，必须按台账 §6.0.1 人工复核；`D-P0-01` 保持 OPEN，等待业务 RPO 签字。
3. 未重跑/重写演练 JSON；历史 `manifest.json` 仍绑定 `882e9ab`。
4. 订单流长期保留（M-P1-04）、TimedTask 业务钩子（M-P1-03）、ProcessService 双启动/停机顺序（L-P1-03）、`/ready` 依赖探测与审计读放大（O-P1-02）、HTTP 限速超时（PERF-P1-01）、Secret 后端（SEC-P1-01）、类型债与制品（Q-P1-03/R-P1-01）、AZ/回滚（H-P1-01）仍需按 §4 排期实施。

---

## 6. BATCH-28 P1 迭代进展（2026-12-27 续）

本节更新 §1.1 基线之后的 P1 执行结果；完整验收记录见台账 §6.24，当前唯一真源仍为 `docs/financial-production-guidance.md` §0.2/§5/§6.24。

### 6.1 已完成并待复核（CLOSED-PENDING-REVIEW）

| ID | 完成内容 | 回归证据 |
|---|---|---|
| O-P1-02 | `/ready` 接入已配置 Redis ping、扩展 `healthy/ready` 与 `JobRunner.alive`；`SecurityGate` 豁免 `/api/v1/panel/` 轮询读审计，敏感读继续审计 | `test_production_p1_batch28.py`：额外检查 false/抛异常、面板读不审计但服务读审计 |
| L-P1-03 | `ProcessService.start()` 监督线程存活即拒绝重复启动（覆盖重启退避窗口）并清理孤儿 child；`run.py` 停机顺序改为 Leader/Agent → 服务 → worker → health → API → 扩展 → 存储 | 重复 start 回归；生命周期/停机测试与复核 |
| M-P1-03 | `TimedTask.execute_window(window_id)` 业务钩子；backfill/有效窗口均在 `complete_window` 前执行业务，异常 `fail_window` 并上抛，返回值写 `business_result`，重启恢复 pending/failed | 3 个回归：backfill+有效、失败标记/恢复、已 applied 不重复执行 |

### 6.2 PERF-P1-01 代码项完成（仍 PARTIAL）

- APIServer 新增 `_BoundedThreadingHTTPServer` 并发预算（默认 64，超限 503 + `Retry-After: 1`，`budget_stats()` 暴露拒绝计数）、按 IP 认证失败限速（默认 5 次/60s 锁 60s，429 + `Retry-After`，成功认证清零）、Handler 读超时 5s；`security_drill.py` 调整阈值隔离前序场景后，20 次失败鉴权实测触发 429，`test_drill_scripts.py` 断言更新为 `rate_limit_present is True` 且无 no-rate-limit gap。
- 仍待：峰值与恢复追峰 SLO 数值定档、并发/限速阈值调优与压测证据。

### 6.3 最新验证与未关闭项

- 全量质量门禁：**706 passed / 0 skipped**（真实 Redis 6.0.16 库 2），Ruff lint、**176 文件**格式、core 类型 **0/0**、audit mypy 8 文件通过；生产包 mypy 实测 **208 errors / 17 files**（`run.py` 154），baseline 未改。
- 常驻引擎已恢复，`/ready` 输出新增 `job_runner` 检查且为 true。
- 仍未关闭 P1：`Q-P1-03`（IN PROGRESS）、`R-P1-01`、`H-P1-01`、`SEC-P1-01`（PARTIAL）、`PERF-P1-01`（峰值 SLO 部分）、`M-P1-04`；BATCH-27 P0 与 BATCH-28 P1 均待 §6.0.1 人工复核；`D-P0-01` 仍等业务 RPO 签字；整体 **NO-GO**。

---

## 7. BATCH-29 Q-P1-03 进展（2026-12-27 续）

完整验收记录见台账 §6.25；本节记录代码类型债与制品冻结能力的变化。

### 7.1 生产类型债清零并进入强制门禁

- 生产包（排除 `task_engine/tests`、`task_engine/scaffold/templates`，`--follow-imports=silent`，`--python-version 3.10`）mypy 从 **208 errors / 17 files** 收敛到 **0 errors / 0 files / 119 checked**，未新增/修改 `type_baseline.json`。
- 主要修复：`run.py` `_EngineState` 声明完整参数与运行期资源类型并收窄 None；`api_server.py`/`health.py`/`redis_consumer.py`/`bridge.py`/`config/store.py`/`cli.py`/示例与演练脚本按真实契约补齐类型与边界校验（ack `outcome` 非字符串显式 400、ImageProc 局部结果字典、Redis response/XRANGE 空结果处理等），正常路径语义不变。
- `scripts/type_gate.py --production` 要求生产包 0 错误且无 baseline；`scripts/quality_gate.py` 新增 `production type gate`；`Makefile type-gate` 同时跑 core+生产。

### 7.2 运行配置/制品冻结工具

- 新增 `scripts/freeze_artifact.py`：只允许干净工作树（脏树退出 1 且不写输出）；清单绑定 `git_commit`/`git_tree`、全部受控源码 sha256、运行配置（`engine.json` + `tasks/*.json`，排除运行期生成的 `registry.json`）sha256 与脱敏视图、依赖清单哈希，并计算确定性 `artifact_digest`；`--verify` 校验当前检出/配置与清单、摘要一致性。
- 脱敏复用 `core.security.redaction`，清单不包含 token/密码；实现阶段脏工作树实测拒绝生成。按用户明确授权提交 BATCH-27/28/29 后，在干净提交上生成 `task_io_logs/release/artifact.json` 并 `--verify` 通过（清单路径被 `.gitignore` 忽略、不入库，具体 commit/digest 以 git 与清单文件为准）。

### 7.3 验证与边界

- 新增回归：`tests/test_artifact_freeze.py` 5 例、`tests/test_type_gate.py` 3 例、`tests/test_quality_gate.py` 1 例；全量质量门禁 **715 passed / 0 skipped**（真实 Redis 库 2），Ruff lint、**178 文件**格式、core 0/0、生产包 0/0/119、audit mypy 8 文件通过。
- 常驻引擎已恢复，`/ready` 200 且五项 checks 为 true。
- `Q-P1-03` 转 **CLOSED-PENDING-REVIEW**：代码项完成，BATCH-27/28/29 已提交为干净提交并生成/验证实际制品清单，待 §6.0.1 人工复核；`R-P1-01` 的锁依赖/SBOM/签名、`H-P1-01`、`SEC-P1-01`、`M-P1-04`、`PERF-P1-01` 峰值 SLO、`D-P0-01` 与 BATCH-27/28/29 人工复核仍未关闭；整体 **NO-GO**。
