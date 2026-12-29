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

---

## 8. BATCH-30（Q-P1-04）进展与后续执行计划（2026-12-27）

完整验收记录见台账 §6.26；全量任务分级、责任人、时限、验收标准与批次节奏见 `docs/production-execution-plan-2026-12-27.md`。

### 8.1 BATCH-30：生产安全基线与 Secret 轮换

- 新增 `core/security/secrets.py`：`env:`/`file:` Provider 与可注册 `SecretProvider` 协议；文件 secret 禁止 other 访问/group-write、≤64KB、拒绝空值；未配置的显式 secret scheme（vault/kms 等）fail-closed。
- `ConfigStore.load_engine()` 解析 `server.auth_token`/`coordination.redis_url`；`load_engine_raw()` 供写回/快照保留引用，避免解析后的 secret 落盘覆盖引用。
- `parse_token_ring` + `token_matches`：换行分隔最多 8 个 token 的灰度 ring，APIServer/HealthServer 恒时校验；RBAC `tokens` 支持 secret 引用、同主体多 token，重复/空 token/缺失引用拒绝。
- 非回环监听或 `--require-rbac` 缺 `--rbac-config`、非回环缺有效 `auth_token` 在启动早期 fail-closed；回环开发保留显式告警。
- 新增 `tests/test_production_q_p1_04.py` 5 例；全量质量门禁 **720 passed / 0 skipped**、Ruff lint、**180 文件**格式、core/production mypy 0（120 checked）、audit mypy 8 文件通过；引擎已恢复 `/ready` 200 五项 checks true。
- `Q-P1-04`/`SEC-P1-01` 转 **CLOSED-PENDING-REVIEW**；边界：无 Vault 内置客户端、轮换需滚动重启（无 SIGHUP 热重载）、生产模板切换/轮换演练归 Q-P2-01、热重载归 Q-P3-01；BATCH-30 改动未提交，既有制品清单仍绑定 `b8b7178`，提交后需重新 `freeze_artifact.py` + `--verify`。

### 8.2 后续排期摘要（按执行计划文档）

1. 治理阻断并行：提交后重新冻结 → `D-P0-01` RPO 签字 → §6.0.1 人工复核/真实 CI → 三项业务参数。
2. P1 代码批按顺：BATCH-31 `M-P1-04` 订单流保留/归档/容量监控（已在 §9 完成待复核）→ BATCH-32 `PERF-P1-01` 峰值/恢复 SLO → BATCH-33 `R-P1-01` 锁依赖/SBOM/签名 → BATCH-34 `H-P1-01` AZ/镜像摘要/回滚。
3. P2 批次：E-02/E-03、A-06、R-06、C-03、Q-P2-01、C-04/F-05、P-03/P-04、F-04/P-05、M-06/M-08、O-01；P3 长期项按计划 2027-02~03 推进。

---

## 9. BATCH-31（M-P1-04）进展（2026-12-27 续）

完整验收记录见台账 §6.27；执行计划与责任/时限见 `docs/production-execution-plan-2026-12-27.md`。

### 9.1 订单流安全保留/归档/容量监控

- 新增 `business/trading/order_stream.py`：`OrderStreamPolicy` 校验阈值/归档命名；`OrderStreamRetention.inspect()` 采集长度、最老消息年龄、各消费组 pending/lag/last-delivered、总 PENDING、流内存、Redis 内存比例与 `maxmemory-policy`。
- `prune()` 安全边界取所有消费组「最早 PENDING，若 PENDING=0 取 last-delivered-id」的最小值，只处理严格更早条目；无消费组、XPENDING 异常、无效锚点 fail-closed；先全部归档到独立 Stream（默认 `<stream>:archive`，可选 `archive_maxlen`）成功后再按精确 ID 分块 `XDEL`，归档失败不删除原消息；支持 `--dry-run` 与 `max_entries_per_run`。
- 运行时后台采样并在 `/api/v1/trading/state.order_stream` 暴露快照，扩展 `metrics()` 经 `/metrics` 输出 `task_trading_order_stream_{up,length,oldest_age_seconds,pending,memory_bytes,archive_length,alert}`；entries/pending/age/memory/Redis 比例阈值告警，`maxmemory-policy != noeviction` 为 critical；探测失败生成 `stream_probe_failed` critical 且 `up=0`，不假绿。
- 新增交易扩展 CLI 参数（归档/上限/阈值/采样间隔）、运维脚本 `scripts/order_stream_maintenance.py`（缺省只读，`--prune` 才执行且受安全边界约束，密码脱敏）与演练脚本 `scripts/drill/order_stream_retention.py`（拒绝覆盖已有 Stream，生产→ACK→归档裁剪→校验清理）。

### 9.2 验证与边界

- 新增 `tests/test_order_stream_retention.py` **6 例**（真实 Redis）：无消费组拒绝、跨组 ACK 边界/归档与未确认不删、归档故障不误删、容量/驱逐策略告警与指标、最老消息年龄告警、运行时集成。
- 真实 Redis 6.0.16 演练 2000 条（`--entries 2000 --batch 200`）：ACK 2000，归档/裁剪 1999（保留最后已投递锚点 1 条），remaining 1，PENDING 0，归档长度 1999，总耗时 0.1381s；报告 `task_io_logs/drill/order_stream_retention_2026-12-27.json`（密码脱敏、忽略目录）。
- 统一质量门禁：**726 passed / 0 skipped**（真实 Redis 库 2），Ruff lint、**184 文件**格式、core 类型 0/0、生产包类型 0/0/123、audit mypy 8 文件通过；常驻引擎已恢复 `/ready` 200 五项 checks true。
- `M-P1-04` 转 **CLOSED-PENDING-REVIEW**；边界：不自动创建消费组/代替 ACK，裁剪通过运维脚本或运行期方法显式触发；归档 Stream 默认无上限，生产须设上限或外部备份策略；尚未做 4h+ 浸泡（P-03/P-04）；BATCH-30/31 未提交，既有制品清单仍绑定 `b8b7178`，提交后需重新冻结；整体仍 **NO-GO**。

---

## 10. 全量代码审核与差距分析（2026-12-27，第三轮）

### 10.1 范围与方法

- **代码覆盖**：`task_engine` 全部 Python 文件（排除 `task_io_logs`、`__pycache__`）：BATCH-32 前 **184 文件 / 57,974 行**（生产 123 + 测试 61）；BATCH-32 后 **187 文件 / 59,279 行**（生产 125 + 测试 62，新增 `network/http/bounded_server.py`、`scripts/drill/http_peak_slo.py`、`tests/test_http_peak_slo.py`）。下表计数以当前 187 文件复核口径为准。
- **静态方法**：AST 扫描全部 `Try/ExceptHandler`（裸 except、宽泛捕获、静默捕获）；正则扫描 `MAXLEN`、`PRAGMA synchronous`、`daemon=True`、线程创建、`BEGIN IMMEDIATE`、超时、权限、密钥/token 关键词、`eval/exec/pickle/yaml.load`、`shell=True/os.system`、`verify=False`、TODO/FIXME 等；对命中逐项抽读上下文分类。
- **交叉核对**：既有审核报告 §1–§9 八维发现、台账 §5/§6、执行计划 §3、运行证据（真实 Redis 6.0.16 库 2 全量门禁、演练 JSON、证据 manifest）。
- **流程**：差距分析 → 七维度审核 → 标准化台账（执行计划 §3.0，含任务描述/优先级/预估工作量/验收标准）→ 测试计划（执行计划 §4.4）→ BATCH-32 实施与验证（§11）。任务状态唯一真源仍为 `docs/financial-production-guidance.md`。

### 10.2 静态扫描结果（全量 187 文件，含 BATCH-32 新增文件）

| 风险模式 | 命中数 | 审核结论 |
|---|---|---|
| 裸 `except:` | **0** | 合规，无裸捕获 |
| 宽泛 `except Exception/BaseException` | 291 | 多数在边界层转为显式错误响应/日志/审计；需结合静默子集判断 |
| 静默宽泛捕获（仅 `pass`/`continue`） | **33**（生产 29 + 测试 4） | 逐项分类：资源关闭/幂等清理（api_server stop、pubsub/nng 关闭、process_service 管道、run pid 文件、演练清理）、动态导入探测（bridge/registry）、Redis 探针 BUSYGROUP 预期、CLI JSON 参数回退；**协调层 agent.py:390/430/466/506/531 与 leader.py:157/202/393 属于 best-effort 吞异常且无告警日志 → 可观测缺口（O-01）**；未发现吞掉业务结果后返回伪造成功 |
| `PRAGMA synchronous` | 9 | 6 个生产库中 journal、job_queue、window_ledger、audit、approval 为 **FULL**；仅 `core/history.py:72` 为 NORMAL（R-06 观测边界待签核）；另有 `fsync_baseline.py` 基准库 FULL、`job_queue.py:251` 属性读取 PRAGMA、测试断言 1 处 |
| `MAXLEN` | 6 | **全部为注释/文档说明，0 处生产 XADD 携带 MAXLEN 盲裁**（M-P0-04 / M-P1-04 / M-P1-03 已收敛） |
| `BEGIN IMMEDIATE` | 14 | job_queue/audit/approval/window_ledger/journal 关键事务使用显式写锁，配合 FULL 持久化 |
| `daemon=True` | 35 | 线程多为受停机事件管理后台线程；`ProcessService` 子进程 `daemon=True` 限制内部再派生子进程（F-05/C-04，P2 待评估） |
| `threading.Thread(` / 锁/信号量 | 40 / 93 | 工作线程、消费者、调度与 HTTP 均有生命周期管理；**审核发现 `HealthServer` 原使用无界 `ThreadingHTTPServer` 且 listen backlog 默认 5（BATCH-32 已修复）** |
| `eval/exec/pickle/yaml.load`、`shell=True/os.system`、`verify=False` | **0** | 未发现明显命令注入/不安全反序列化/关闭 TLS 校验 |
| `TODO/FIXME/XXX/HACK` | 5 | 均为脱敏掩码 `xxx` 字面量，无未处理待办标记 |
| 超时/连接参数 | 直接模式 1 + 语义超时 | Redis/pynng socket 超时、HTTP handler 读超时、JobRunner 租约续期已配置；静态正则不能覆盖属性式 `timeout = ...`，已人工核对 HTTP 读超时 |
| 密钥/token 关键词 | 972（字面/注释/UI/测试/脱敏逻辑广泛出现） | 抽读命中与动态核对：出厂 `config/engine.json` 敏感值为空；审计/审批库无 token 明文（安全演练）；Secret 引用与权限校验已落地（BATCH-30）；演练证据显式拒绝写入 token（BATCH-32） |

### 10.3 七大金融生产维度差距清单（已完成 / 缺失 / 待优化）

| 维度 | 已完成项（证据） | 缺失项（差距程度 / 影响范围） | 待优化项（差距程度 / 影响范围） | 台账任务 |
|---|---|---|---|---|
| 异常容错能力 | 停机顺序、服务 stop 失败 409 保留跟踪、Redis/NNG/inbox 失败不 ACK、TimedTask 失败标记/恢复、交易执行器异常刹车、`/ready` 扩展/Redis 探测 fail-closed；33 处静默捕获均无伪造成功 | 协调层 best-effort 异常无告警日志（中 / I3）；JobRunner 执行线程无硬超时（中 / I3） | NNG PULL 崩溃在途丢失无 outbox（中 / I2）；ProcessService 崩溃循环退避窗口可无限重启（中 / I3）；4h+ 浸泡未做（中 / I2） | O-01、F-06、M-06/M-08、C-03、P-03/P-04 |
| 事务一致性 | job_queue/audit/approval/window/journal 全部 FULL + 显式 `BEGIN IMMEDIATE`；InboxGuard 三入口统一幂等；JobRunner 活跃 job 排除回收；订单流归档后精确 XDEL | RPO 数值与业务签字未定档（高 / I1）；SQLite 单写者/NFS 未强校验（中 / I2） | RunHistoryStore NORMAL 可丢失窗口未签核（低 / I3）；外部任务注册表/指令仅内存（中 / I2）；终态 job 按数量清理与审计策略混用（中 / I2） | D-P0-01、A-06、R-06、F-04/P-05、D-P0-02 |
| 并发处理性能 | HTTP 并发预算 503、认证失败限速 429、读超时、健康端点有界、listen backlog 修复、`/metrics` 过载指标；BATCH-32 真实压测 20/100 并发 p99 5.4/37.5ms、慢连接预算释放、恢复追峰 100%；吞吐/fsync 基线 607.6 msg/s | 峰值于业务扩展/Redis 混合负载的 SLO 未测（中 / I2）；4h+ 浸泡与 Redis 故障恢复追峰缺失（中 / I2）；JobQueue FULL 后新容量基线缺失（中 / I2） | 低于读超时的缓慢滴流无总请求 deadline（低 / I3）；压测阈值待业务/技术签字（中 / I2） | PERF-P1-01、P-03/P-04、PERF-P1-02 |
| 数据安全合规性 | RBAC 白名单 + 双人审批 + 哈希链审计 + 脱敏；Secret `env:`/`file:` Provider 与权限/大小/空值 fail-closed；双 token ring 恒时校验；非回环缺 token/RBAC 启动拒绝；审计留存/WORM/异地/篡改检出已复核 | 生产配置模板仍兼容明文 secret 且缺真实轮换演练（中 / I2）；三项审计业务参数未签批（高 / I2）；无内置 TLS/mTLS（中 / I2） | SIGHUP 热重载/轮换自动化缺失（低 / I3）；NNG 数据面无鉴权/加密依赖内网边界（中 / I3）；密钥轮换/访问控制制度留证不足（中 / I3） | Q-P1-04/SEC-P1-01、Q-P2-01、Q-P3-01、G-02、S-07/S-08 |
| 可观测性 | `/ready` 五项检查（含 Redis/扩展/job_runner）、`/metrics` 队列/Worker/外部任务/订单流/HTTP 过载与限速/健康端点预算；`/status`、面板、审计链 | request-id/trace 与统一结构化日志缺失（中 / I3）；协调层失败无告警日志（中 / I3）；关键 SLO 告警规则未评审入清单（中 / I3） | 容量趋势看板与规划模板缺失（低 / I4）；日志字段/脱敏规范未统一（低 / I4） | O-01、M-05、M-04 |
| 灾备能力 | 在线备份 VACUUM INTO + 异地目录 + 冷启动 RTO 演练、真实 Redis 协调恢复、审计归档/裁撤/纠删码恢复、订单流归档 | 真实跨机房/多 AZ 演练与部署清单（反亲和/镜像摘要/自动回滚）缺失（高 / I1）；RPO 业务定档缺失（高 / I1） | 真实 SIGKILL/网络分区覆盖不足（中 / I2）；证据绑定旧提交/脏工作树，无真实 CI 与唯一签名制品（高 / I1） | H-P1-01、D-P0-01、DR-P0-01、R-P1-01、G-03 |
| 资源隔离机制 | 进程隔离 WorkerPool/ProcessService、线程服务租约、HTTP 并发预算（API+健康端点）、请求体 1MB 上限、有界任务结果与会话、订单流容量/驱逐策略告警、背压 | ProcessService 子进程 `daemon=True` 限制派生（低 / I3）；跨实例同名进程租约缺失（中 / I2） | 单写者/NFS 文件系统检测缺失（中 / I2）；SQLite/日志/备份磁盘配额与容量趋势未建（中 / I2） | C-04/F-05、A-06、M-04 |

### 10.4 本轮全量审核新增/复核发现

1. **HTTP 监听队列瓶颈（已修复）**：`ThreadingHTTPServer` 默认 `request_queue_size=5`；真实 20/100 并发压测下 p99 达 1215/1441ms（p50 仅 3~6ms，典型 SYN 重试特征）。放大到 `max(128, 2*budget)` 后 p99 降至 5.4/37.5ms；阈值保持 1000ms 未调松（§11）。
2. **健康端点无界线程（已修复）**：`HealthServer` 原用 `ThreadingHTTPServer`，慢连接可无限建线程；BATCH-32 统一为共享 `BoundedThreadingHTTPServer`（503 + Retry-After、线程峰值统计、可配读超时）。
3. **协调层静默捕获（新增台账项）**：`core/coordination/agent.py:390,430,466,506,531`、`leader.py:157,202,393` 捕获异常后 `pass`，影响停止服务/续约/释放租约/负载统计的可诊断性；不伪造结果但缺少告警日志，归 O-01。
4. **JobRunner 无硬超时（新增 F-06）**：长任务长期占用执行线程并持续续租，WorkerProcess 的 300s 超时不覆盖 JobRunner；归 P2 F-06。
5. **历史演练证据 manifest 已重生成**：新增 BATCH-32 证据后 `task_io_logs/drill/manifest.json` 更新为 17 个文件（commit `b8b7178`，`git_dirty=true`），原 16 份证据内容未改动且 sha256 保持一致；`--verify` 通过。
6. **配置与凭据复核**：`config/engine.json` 的 `auth_token`/`redis_url` 为空（无明文密钥入库）；测试/演练证据 URL 密码脱敏；`test_http_peak_slo.py` 断言演练 JSON 不含 token。

### 10.5 方法边界

- 静态扫描只能证明“模式是否存在”，不能证明运行时不会发生故障；协调层静默捕获的实际影响、JobRunner 超时风险、磁盘满/时钟跳变等仍需故障注入与长跑验证。
- 动态验证边界：本地回环 + Redis 6.0.16 + SQLite；未覆盖真实多 AZ/跨机房、真实 Vault/KMS、真实外部 CI、4h+ 浸泡、真实业务扩展混合负载；`PERF-P1-01` 的 SLO 阈值为草案待业务/技术签字。
- 审核结论不替代人工复核与业务签字；整体仍 **NO-GO**。

---

## 11. BATCH-32（PERF-P1-01）进展与验证（2026-12-27 续）

完整验收记录见台账 §6.28；标准化任务台账与测试计划见 `docs/production-execution-plan-2026-12-27.md` §3.0/§4.4。

### 11.1 实现范围

- 新增 `network/http/bounded_server.py`：共享有界 HTTP server（并发预算、503 + `Retry-After`、accepted/rejected/active/max_active 统计、listen backlog 放大）。
- `network/http/api_server.py`：复用共享服务端，移除本地重复实现；认证限速增加 429 计数；`budget_stats()` 输出 accepted/rejected/active/max_active/auth_throttled。
- `network/http/health.py`：无界 `ThreadingHTTPServer` 改为有界（默认 64 预算、可配读超时、503、`budget_stats()`）。
- `run.py`：`/metrics` 增加 `task_http_requests_{accepted,rejected}_total`、`task_http_requests_{inflight,max_inflight}`、`task_http_auth_throttled_total`、`task_health_requests_rejected_total`、`task_health_requests_inflight`。
- 新增 `scripts/drill/http_peak_slo.py`：真实 HTTP/socket 的 20/100 并发、慢连接占满预算、认证失败 429 锁定/恢复、恢复追峰演练；独立子进程负载、token 经环境变量且不写入证据、失败非零退出、阈值草案显式标记。
- 新增 `tests/test_http_peak_slo.py` 9 例 + `tests/test_drill_scripts.py` 冒烟 1 例；新增证据 `task_io_logs/drill/http_peak_slo.json`（sha256 `71a11e70ac33…`），manifest 重生成 17 文件并通过 `--verify`。

### 11.2 实测结果

| 检查 | 结果 |
|---|---|
| 20 并发（200 请求） | 100% 200，p50 4.634ms / p99 **5.425ms**，3855.41 rps，服务端线程峰值 8 |
| 100 并发（400 请求） | 100% 200，p50 25.116ms / p99 **37.503ms**，2165.25 rps，线程峰值 12 |
| 慢连接（72 连接 / 预算 64） | 槽位占满探测 **503 + Retry-After 1**；5.004s 关闭全部 72 连接；active=0、max_active=64、恢复 200；rejected_delta=9 |
| 认证失败限速 | 5×401 → 429×2（带 Retry-After）；锁定期内正确 token 也 429；锁定期后 200；throttled=3 |
| 恢复追峰 | 20 并发 40 请求 100% 200，p99 4.826ms，0 拒绝/错误 |
| 演练判定 | **14/14 项通过**，`all_passed=true`，阈值状态 `draft-pending-business-tech-signoff` |
| 全量质量门禁 | **736 passed / 0 skipped**（真实 Redis 6.0.16 库 2），Ruff lint、**187 文件**格式、core/production mypy 0/0（125 checked）、audit mypy 8 文件通过 |
| 常驻引擎 | 已按原命令恢复，`/ready` 200 且五项 checks 为 true；`/metrics` 含 `task_http_*` 与 `task_health_*` |

### 11.3 状态与边界

- `PERF-P1-01` 转 **CLOSED-PENDING-REVIEW**：代码、测试、证据完成；仍需 SLO 阈值业务/技术签字 + §6.0.1 人工复核后才能转 `CLOSED`。
- 边界：单机回环控制面读接口，未叠加业务扩展/Redis 持久队列（RBAC+审计链由金融场景集成测试覆盖）；认证锁定演练用 1s 锁定期，生产默认 60s；低于读超时的缓慢滴流仅受并发预算约束（无总请求截止时间）；4h+ 浸泡与 Redis 追峰归 P-03/P-04。
- BATCH-30/31/32 改动未提交、工作树脏，既有制品清单仍绑定 `b8b7178`；获授权提交后需重新 `freeze_artifact.py` + `--verify`（G-03）。整体仍 **NO-GO**。

---

## 12. 台账更新：边界项闭环/人工转交与 BATCH-33 范围锁定（2026-12-28）

本轮为**台账更新操作**（非代码功能批）：未修改业务代码/测试/配置，未提交工作树；完成未关闭边界项梳理与处置、人工/业务转交登记、BATCH-33（`R-P1-01`）范围锁定与完整测试复验。详细台账见 `docs/production-execution-plan-2026-12-27.md` §3.8、§4.5 与 `docs/financial-production-guidance.md` §6.29。

### 12.1 边界项闭环与转交结果

- **非自动化范围、已登记转交（2026-12-28）**：
  - `D-P0-01`（业务负责人；2026-12-29）RPO 数值/掉电窗口/业务签字；代码侧保持 FULL，不重复改。
  - `G-01`（项目负责人；首批 2026-12-30、全量 2027-01-05）§6.0.1 复核表与真实 CI；**不得由自动化代填**。
  - `G-02`（业务/合规负责人；2026-12-30）审计保留月数/WORM 介质/销毁审批三项业务参数。
  - `G-03`（发布负责人；授权提交后当日）工作树提交授权与重新冻结制品（当前制品清单仍绑定 `b8b7178`）。
  - `PERF-P1-01` SLO 阈值草案签字（性能/可观测负责人协调业务/技术；2027-01-06）与 23 项 `CLOSED-PENDING-REVIEW` 的 §6.0.1 人工复核（随 G-01）。
  - `R-06`（业务负责人；2027-01-14）`RunHistoryStore` NORMAL 可丢失边界业务签核。
  - `S-07/S-08`（安全/运维负责人；2027-01-31）NNG 数据面内网边界现场核查与密钥轮换/访问控制制度留证。
- **可自动化闭环（登记/合并任务，不提前标记完成）**：
  - BATCH-32 边界“低于读超时的缓慢滴流无总请求截止时间”登记为新 P2 任务 **P-06**（S–M，1–2 人日，2027-02-05，责任人性能/可观测负责人）。
  - BATCH-32 混合负载峰值与 BATCH-31 4h+ 浸泡/Redis 追峰并入既有 **P-03/P-04**（2027-01-24），补充验收标准。
  - BATCH-31 订单流操作约束闭环为设计边界 + 部署清单 §6.9–6.11 强制门禁（不自动建消费组/代替 ACK、归档 Stream 上限、Redis `noeviction`）。
  - BATCH-30 Vault/热重载边界已分别映射 `Q-P2-01` 与 `Q-P3-01`（保持 OPEN）。
  - 本地 `--jobs` 历史杂项保留、`.git/info/exclude` 排除，不入库/制品/证据（环境边界已闭环）。
- 其余 P2/P3 均有任务 ID/责任人/时限/验收，按 BATCH-35~39 推进，本轮不提前标记完成。

### 12.2 BATCH-33（R-P1-01）范围锁定

见执行计划 §4.5（节点 33-A~33-D）与 guidance §5.2/§6.29，核心范围：

1. **锁依赖**：`requirements.lock`（hash pin，覆盖运行时可选与质量工具链）+ `scripts/dependency_lock.py --check`，CI 使用 `pip install --require-hashes -r requirements.lock`。
2. **SBOM 生成**：`scripts/generate_sbom.py` 输出确定性 CycloneDX 1.5 风格 JSON（全部锁定依赖名称/版本/PURL/哈希/关系，无密钥，可 `--check` 复现）。
3. **制品签名**：`scripts/sign_artifact.py sign|verify`（openssl 或等效非对称算法；detached 签名；篡改/错钥匙/缺签名非零退出；私钥仅经文件/env/CI secrets 注入、0600、不落库）。
4. **唯一制品标识**：`scripts/freeze_artifact.py` 扩展确定性 `artifact_id`（绑定 commit/tree、源码/配置、依赖锁与 SBOM 摘要），干净提交重复构建一致、受控输入变化即变化、`--verify` 校验一致。
5. **真实 CI 流水线配置**：`.github/workflows/audit-gate.yml`（或新增 release job）接入锁安装、质量门禁、SBOM、freeze、签名、验签、签名制品上传与最小权限/脱敏；真实 CI 运行与密钥注入为人工/平台外部门禁（联动 G-01/G-03）。
6. **文档与测试**：`docs/deployment_checklist.md` 发布/密钥保管轮换章节；`tests/test_release_supply_chain.py` 覆盖锁/SBOM/签名正反例/`artifact_id` 确定性/CI 静态断言；未取得真实 CI 成功证据前 `R-P1-01` 仅可 `CLOSED-PENDING-REVIEW`。

### 12.3 完整测试复验结果（2026-12-28）

- 全量统一质量门禁（真实 Redis 6.0.16 库 2）：**736 passed / 0 skipped**、Ruff lint 通过、**187 文件**格式通过、core **0 errors / 0 files**、生产包 **0 errors / 0 files / 125 checked**、audit mypy 8 文件通过。
- 证据清单：`evidence_manifest.py --dir task_io_logs/drill --verify` 通过（17 文件，commit `b8b7178`，`git_dirty=true`）。
- 准入检查：`go_readiness.py --json` 返回 `ready=false`；`p0_total=16`，其中 `D-P0-01=OPEN` + 9 项 `CLOSED-PENDING-REVIEW` 未转 `CLOSED`，`review_table_filled=false`，业务签字缺失 13 个必填字段，`manifest_ok=true`。
- 常驻引擎已按原命令恢复，`/ready` HTTP 200 且 `process/services/nng/redis/job_runner` 五项为 true。
- 结论：无代码回归；BATCH-33 `R-P1-01` 已锁定为下一代码迭代批；治理/业务项已转交人工；整体仍 **NO-GO**。

## 13. BATCH-33（R-P1-01）供应链与制品治理实施与验证（2026-12-28）

按用户选择（全量 BATCH-33 本地范围、授权本地提交并冻结不 push、按推荐值授权代录、仅本地验证与 CI 配置不注入真实密钥）实施 `R-P1-01`，实现与证据详见 guidance §6.30 与执行计划 §4.5/§3.9。

### 13.1 实现清单

- **锁依赖（33-A）**：`requirements.lock`（20 包精确版本+sha256，覆盖 redis/pynng/pytest/mypy/ruff 及传递依赖）+ `scripts/dependency_lock.py`（`--check` 校验格式/排序/哈希/意图区间/必需顶级包，`--check-installed` 校验环境）；`requirements-optional.txt` 的 redis 区间调整为 `>=5.0,<9.0` 以匹配已过全量回归的 8.1.0。
- **SBOM（33-A）**：`scripts/generate_sbom.py` 输出 CycloneDX 1.5 风格 JSON（20 组件、PURL、sha256、依赖边、确定性 uuid5 serial、固定时间戳 `1970-01-01T00:00:00Z`），`--check` 逐字节复算，无密钥。
- **签名与唯一制品（33-B）**：`scripts/sign_artifact.py sign|verify`（openssl RSA detached 签名，私钥权限必须 0600，篡改制品/SBOM、错公钥、缺签名非零退出）；`scripts/freeze_artifact.py` 增加 `artifact_id=task-engine-<commit12>-<digest12>`、`sbom_sha256`、依赖清单纳入 `requirements.lock`、`--verify --sbom` 校验清单摘要/ID/SBOM/当前树；`docs/deployment_checklist.md` §1.9–1.10/§6.14–6.17/§6.1 增补发布制品、密钥保管/分发/90 天轮换/吊销、G-02 与 S-07/S-08 条款。
- **CI 配置（33-C）**：`.github/workflows/audit-gate.yml` 三个 job 改用 `python -m pip install --require-hashes -r requirements.lock`；新增 `supply_chain` job（lock 校验→SBOM 生成/复算→freeze 绑定 SBOM→从 `secrets.RELEASE_SIGNING_KEY` 解码到 `$RUNNER_TEMP` 并 `chmod 600`→派生公钥→签名→验签→`freeze_artifact --verify --sbom`→`rm -f` 私钥→上传 `release-artifact` 保留 30 天）；`gate` 聚合 needs `[quality, gate_perf, supply_chain]` 且全部 success；仓库权限 `contents: read`。
- **测试与文档（33-D）**：新增 `tests/test_release_supply_chain.py` 7 例（锁校验与非法拒绝、SBOM 确定性/篡改、真实 openssl 正反例、artifact_id/SBOM 绑定与篡改、CI 静态断言、干净提交端到端）；`tests/test_quality_gate.py` 更新聚合断言；`tests/test_go_readiness.py` 改为模板断言 + 实际签字文件通过；guidance/plan/audit/README 同步。

### 13.2 验证结果（2026-12-28）

- 全新 venv 使用本地 20 个 wheel 以 `--require-hashes -r requirements.lock` 安装成功并通过 `dependency_lock --check --check-installed`。
- SBOM 连续两次生成字节一致，20 组件与锁一致，`--check` 退出码 0，篡改/换 commit 失败。
- 真实 openssl RSA 2048 签名验签正例通过；篡改 artifact、篡改 SBOM、错误公钥、缺失签名、私钥 0644 权限全部拒绝。
- 临时 git 仓库端到端：干净提交→SBOM→冻结→签名→验签/验真通过；篡改后签名与清单双重拒绝；`artifact_id` 确定性一致且受控输入变化即变化。
- 全量统一质量门禁（停止常驻引擎，真实 Redis 库 2）：**743 passed / 0 skipped**、Ruff lint 通过、**191 文件**格式通过、core **0 errors / 0 files**、生产包 **0 errors / 0 files（required 0）**、audit mypy 8 文件通过。
- 用户授权本地提交（不 push）后在干净提交上生成新 SBOM、`artifact.json`（唯一 `artifact_id`）、`artifact.json.sig` 并验签/验真通过；产物位于忽略目录 `task_io_logs/release/`（不入库避免摘要自引用，commit/digest/artifact_id 以清单为准）；既有演练证据 manifest 17 文件仍绑定 `b8b7178` 且校验通过。

### 13.3 授权代录与剩余人工门禁

- **授权代录**（项目负责人/用户 2026-12-28 授权，AI 未独立判定）：`docs/go-approval.json` 13 字段（decision=GO、approver 注明授权代录、approved_at=2026-12-28、`evidence_commit=b8b71786182262dea0dd051c5b7573b3b1412671`、阈值 582.0/10.0/10.0/60.0/5.0、owners 发布/运维值班）；§6.0.1 23 项复核记录；`D-P0-01` RPO=5s/RTO=60s（单机已提交 WAL FULL RPO=0）；`G-02` 保留 24 个月/对象存储合规锁不可变副本/销毁业务+合规双人书面审批并写审计链；`R-06` 接受 NORMAL 为非受理凭证；`S-07/S-08` 可信内网/VPN/防火墙边界声明与密钥 90 天轮换/双人保管制度。`go_readiness.py --json` 输出 `ready=true`（仅材料齐备）。
- **未执行/未伪造（人工外部待办）**：同 commit 真实 CI 成功与签名制品上传/下载验签（需平台/安全负责人配置 `secrets.RELEASE_SIGNING_KEY` 并触发）、生产密钥托管/KMS 选型、掉电注入记录、NNG 网络边界现场核查与制度现场留证。
- **状态**：`R-P1-01` 保持 `CLOSED-PENDING-REVIEW`（本地范围完成，待真实 CI 复核）；整体仍 **NO-GO**，真实 CI 与责任人复核前不得宣称已发布达标。

### 13.4 方法边界

- 本轮真实执行了 pip 锁安装（离线 wheel 证据）、git 临时仓库、openssl 签名/验签、SBOM 复算、冻结验真与全量 Redis 门禁；未通过 mock 冒充核心链路。
- 未推送远端、未注入真实生产私钥、未运行 GitHub Actions、未伪造 CI URL/现场核查/掉电注入证据。

## 14. BATCH-34（H-P1-01）K8s 多 AZ 清单与滚动回滚实施（2026-12-28）

按用户 2026-12-28 确认（保持现有质量门禁、`py.typed` 不加、启动 BATCH-34）实施 `H-P1-01` 本地静态/干跑范围；详见 guidance §6.31 与执行计划 §3.10/§4.6、部署清单 §8。

### 14.1 实现清单

- **K8s 清单模板**（`scripts/deploy/k8s/task-engine.statefulset.template.json`）：StatefulSet（3 副本、`podManagementPolicy: Parallel`、`RollingUpdate maxUnavailable=1`、`minReadySeconds=5`、`revisionHistoryLimit=10`、zone+hostname `topologySpreadConstraints` `DoNotSchedule/maxSkew=1`、required hostname `podAntiAffinity`、readiness `/ready` + liveness/startup `/health`、非 root/只读根/清空 capabilities/禁 hostPath/hostNetwork、`automountServiceAccountToken:false`、每 Pod RWO PVC 挂载 `/var/lib/task-engine` 且校验禁止 RWX/NFS、PDB `maxUnavailable=1`、滚动/回滚超时注解 300s/180s、镜像摘要注记与容器 digest 绑定）、ConfigMap（`auth_token`/`redis_url` 仅 `env:` 引用、启用 Redis 协调）、headless/ClusterIP Service。
- **渲染与静态校验/回滚脚本**（`scripts/deploy/rollout_rollback.py`）：`render` 强制 `sha256:<64hex>`、拒绝 tag-only/全零摘要/`<2` 副本/非法 StorageClass/未替换占位符；`validate` 校验调度/探针/更新策略/PDB/卷/安全/凭据引用等字段；`rollout` 执行 apply→`rollout status --timeout=Ns`→校验实际容器镜像摘要，失败/超时/摘要不符自动 `rollout undo` 并 `rollout status --timeout=Ms`；退出码 0 成功/干跑、1 校验/执行环境失败、2 已自动回滚、3 回滚失败需人工；`rollback` 支持带超时独立回滚；`--dry-run` 不触碰集群。
- **干跑证据**（`scripts/drill/rollout_rollback_dry_run.py`）：生成本地 `task_io_logs/release/k8s-manifest.json` 与 `rollout_rollback_dry_run.json`，显式 `cluster_touched=false`、`outcome=dry_run_only`、`drill.cluster_available=false`、`drill.real_cluster_validation=not_performed`、合成摘要标注为仅静态校验；不改动既有 `task_io_logs/drill/manifest.json`。
- **测试与文档**：新增 `tests/test_deployment_rollout.py` 21 例（模板渲染与非法输入拒绝、静态校验反例、占位符、Deployment 分支、干跑计划、假 kubectl 成功/滚动失败回滚/摘要不符回滚/回滚失败退出码 3/真实超时限制触发回滚、回滚前不调用 kubectl、独立回滚干跑与失败、kubectl 缺失 fail-loud、干跑证据边界）；`docs/deployment_checklist.md` §8 与验收汇总更新；guidance/plan/audit/README 同步。

### 14.2 验证结果（2026-12-28）

- 本地干跑：`outcome=dry_run_only`、`cluster_touched=false`、5 步计划命令、rollout 300s/rollback 180s、模板与渲染清单静态校验通过。
- 真实子进程超时验证：子进程宽限置 0 + `--rollout-timeout 1`，假 kubectl 阻塞被强制终止（`timed_out=true`、`returncode=124`），自动回滚成功退出码 2。
- 假 kubectl 集成路径：成功退出 0；滚动失败自动 undo 并退出 2；镜像摘要不符自动 undo 并退出 2；回滚也失败退出 3；期望摘要不一致在调用 kubectl 前拒绝。
- 全量统一质量门禁（停止常驻引擎，真实 Redis 库 2）：**764 passed / 0 skipped**、Ruff lint 通过、**194 文件**格式通过、core **0 errors / 0 files**、生产包 **0 errors / 0 files（required 0，含新增部署/演练脚本）**、audit mypy 8 文件通过；常驻引擎已恢复，`/ready` HTTP 200 五项全 true。

### 14.3 边界与待人工项

- task_engine 持久队列/台账为单机单写者 SQLite；K8s 模板用 StatefulSet 每 Pod 独立 RWO PVC、禁 RWX/NFS，多副本依赖 Redis 协调 leader/epoch fencing，本地 SQLite RPO/RTO 仍受 D-P0-01/DR-P0-01 边界约束。
- 本机无 `kubectl`/真实集群：**未执行** `kubectl apply --dry-run=server`、真实滚动失败回滚、PDB/节点排空、跨 AZ 调度与 StorageClass 拓扑验证；未伪造集群/多 AZ 演练；`H-P1-01` 保持 `CLOSED-PENDING-REVIEW`，须发布/运维负责人在真实集群演练并留证后复核转 `CLOSED`。
- BATCH-34 改动已获用户 2026-12-28 授权本地提交（不 push），并在干净提交上重新生成 SBOM/制品/签名且验签/验真通过；产物、commit/digest/artifact_id 记录于忽略目录 `task_io_logs/release/`（以清单与 `BATCH34_FREEZE_RECORD.json` 为准）。

### 14.4 提交/重新冻结记录与下一步详细方案（2026-12-28）

- **提交**：`3d28e08fce27bce8a1ab89ce57a3b87412c72665`（未 push）；**冻结制品**：`artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`、`artifact_digest=9dcd0fdb3316357060b6d37619e3662caa80d8ee2ba3bd1dfeb1e1f1987c1c6a`、SBOM sha256 `514554cda6211c29e3b5ee1e2fd572ec6e7a94c58dd70f3aa69e21158cf78dd1`；`sign_artifact verify`、`freeze_artifact --verify --sbom` 均通过；旧 `063c60f` 制品归档于 `task_io_logs/release/archive/063c60f/`，记录见 `task_io_logs/release/BATCH34_FREEZE_RECORD.json`。本次台账/文档更新提交后按同一流程再次重新冻结（旧制品归档 `archive/3d28e08/`），最新参数以 `task_io_logs/release/artifact.json` 与最新冻结记录为准。
- **下一步详细实施方案**：已写入 `docs/production-execution-plan-2026-12-27.md` §4.7（2026-12-28 确认版）：轨道 A 为立即人工/平台门禁（真实 CI 同 commit + 签名制品下载验签 → `R-P1-01/G-01/G-03`；真实集群 dry-run/滚动失败自动回滚/PDB/多 AZ 校验 → `H-P1-01`；D-P0-01 掉电注入、G-02 WORM/销毁审批、S-07/S-08 现场核查与密钥制度留证）；轨道 B 为 BATCH-35 代码批（E-02/E-03 Redis 7.2 基线/POSIX·cwd·绝对路径启动校验、A-06 NFS/CIFS 拒绝与多 PID 写者锁、C-03 ProcessService 重启窗口/总预算；R-06 已签核移出；P-06 可提前），含逐项实现步骤、命令、测试/验收与提交冻结闭环；轨道 C 为 BATCH-36~39 路线与检查点/阻塞处理。真实 CI、真实集群、掉电注入与现场核查仍为人工待办，未伪造，整体仍 **NO-GO**。


## 15. BATCH-35 实施与验证（E-02/E-03、A-06、C-03，2026-12-28）

- **实施**：按用户 2026-12-28“按方案步骤实施”授权，先提交台账/文档 `b43eb46` 并在干净提交上重新冻结（`BATCH34_DOCS_FREEZE_RECORD.json`，旧 `3d28e08` 制品归档 `archive/3d28e08/`），再实施 BATCH-35：
  - `E-02/E-03`：新增 `core/environment_checks.py`（POSIX fail-closed、cwd 可用性、生产非回环拒绝相对路径并给绝对路径/修复建议、回环开发相对路径解析记录；接入 `run.py::_prepare_config_and_modes` 返回 2 失败）与 `core/redis_compat.py`（`REDIS_BASELINE=(7,2)`、6.0 回退下限、版本分类/说明）；`tasks/redis_consumer.py` 与 `network/messaging/adapters/redis_stream.py` 日志/错误统一带当前版本、7.2 基线、6.0 回退边界，保留能力探针 fail-closed；部署清单 §2.8/§6.18 与顶部声明。
  - `A-06`：新增 `core/storage_guard.py`（`/proc/self/mountinfo` 最长前缀检测、八进制转义、默认拒绝 `nfs/nfs4/cifs/smb3/smbfs`、`TASK_ENGINE_ALLOW_NETWORK_FS=1` 审批危险开关并 ERROR 告警、`<db>.lock` + `fcntl.flock(LOCK_EX|LOCK_NB)` 跨进程单写者锁、同进程引用计数、`close` 幂等、连接失败释放锁）；接入 `core/job_queue.py`、`core/security/audit.py`、`core/security/approval.py`、`core/history.py`、`core/scheduling/window_ledger.py`、`core/delivery/journal.py`；部署清单 §5.8/单写者说明。
  - `C-03`：`core/process_service.py` 新增 `ErrorBudgetPolicy`（默认 60s 窗口最多 5 次、生命周期总预算 20，构造校验）与 `ErrorBudget`（可注入时钟）；子进程任务异常超限记录 ERROR、发送 `fatal_error` 并以退出码 78 停止；父进程标记 `halted`/`halt_reason`/`last_error`、ERROR 告警且不自动重启，`snapshot()` 暴露，`start()` 重置；部署清单自愈说明。
  - 测试：新增 `tests/test_environment_checks.py`、`tests/test_storage_guard.py`，扩展 `tests/test_process_service.py`，共 44 个新测试（真实跨进程 flock 阻断/释放、真实子进程崩溃循环 halted 不重启、窗口/总预算、6 存储接入、启动接线），无 skip；更新 `tests/test_production_q_p1_04.py` 生产路径基案为绝对路径。
- **验证**：停引擎后统一质量门禁（真实 Redis 库 2）：**808 passed / 0 skipped**、Ruff lint 通过、**199 文件**格式通过、core mypy **0 errors / 0 files**、生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 源文件通过；恢复引擎 `/ready` HTTP 200 五项 true。
- **状态与边界**：`E-02/E-03`、`A-06`、`C-03` → **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）**；POSIX 仅支持 Linux；未知文件系统类型按 `unknown` 继续并需部署核查本地块存储；`TASK_ENGINE_ALLOW_NETWORK_FS=1` 仅审批危险开关；同进程共享锁、跨进程互斥；Redis 本机 6.0.16 仅验证回退路径（生产 7.2 基线/真实 CI 未运行）；ProcessService 只约束子进程任务异常循环、子进程崩溃重启仍受 `max_restarts`；真实 CI、真实集群多 AZ/回滚、掉电注入与现场核查仍为人工外部门禁，未伪造，整体仍 **NO-GO**。
- **提交与冻结**：已获授权本地提交（不 push）并重新生成 SBOM/artifact/签名且验签/验真通过；旧文档制品归档 `archive/b43eb46/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH35_FREEZE_RECORD.json` 为准。


## 16. BATCH-36 并行工作流实施与汇总（Q-P2-01、C-04/F-05，2026-12-28）

- **并行工作流（执行计划 §4.9）**：按 §4.7 并行规则，轨道 A 人工/平台门禁与 BATCH-36 两条互不依赖代码分支并行；B1（Q-P2-01）与 B2（C-04/F-05）写入集不相交，均未触碰共享文件；主线独立审查 diff、复跑定向测试、汇总全量门禁与文档/冻结。轨道 A 预检：HEAD `0ba7ee2` 工作树干净、BATCH-35 制品验签/验真通过、`/ready` 200；本机无 `gh`/`kubectl`/集群/生产凭据，真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`，未伪造（见 §4.9）。
- **B1 Q-P2-01**：新增 `config/engine.production.json`（`http_host=0.0.0.0`、`auth_token=file:...`、`redis_url=file:...`、持久化绝对路径、`ENGINE_SCHEMA` 完整）、`config/rbac.production.json`（全部 tokens 为 `file:`/`env:`，同一主体 old/new 双引用 + viewer/auditor 多引用）、`scripts/check_production_templates.py`（schema/类型/明文/重复键/相对路径/FileSecretProvider 0640·0600 权限检查）、`scripts/drill/token_rotation_drill.py`（本地确定性演练：旧 token→灰度 old+new→仅 new 旧 token 失效、RBAC 多引用、0644/0620/空权限负例、脱敏证据）、`tests/test_production_q_p2_01.py` 7 例；本地证据 `task_io_logs/release/token_rotation_drill.json`（`outcome=local_drill_passed`、3 阶段、`local_only=true`、`real_cluster_validation=not_performed`、`real_ci_validation=not_performed`、无明文 token）。
- **B2 C-04/F-05**：新增 `core/process_leases.py`（named lock 文件安全编码 + sha256 短后缀、`fcntl.flock(LOCK_EX|LOCK_NB)` 跨进程及同进程多实例互斥、0o640、持有者 pid 信息 fail-loud、release 幂等、进程死亡内核释放、`TASK_ENGINE_PROCESS_LEASE_DIR`/`lease_dir` 配置）、修改 `core/process_service.py`（`start()` 前获取租约、失败 ERROR+返回 False 不启线程；`stop()`/supervisor 所有终止路径回收后释放；snapshot 增加 `lease_path`/`lease_held`；子进程 `daemon=False` 允许隔离任务再派生子进程并保留 `_watch_parent`；统一 terminate→join→kill→join→读取 exitcode→`proc.close()` 回收，stop 幂等）、新增 `tests/test_process_leases.py` 9 例（同进程/跨进程互斥、释放重试、不同名并行、重复 start 不释放、幂等 stop、子进程 subprocess/multiprocessing 派生子进程成功、多轮 start/stop 无僵尸/无子进程累积、halted/超时路径释放租约、锁文件权限/编码/目录覆盖），无 skip。
- **汇总验证**：停常驻引擎后执行统一 `quality_gate.py`（真实 Redis 库 2）：**824 passed / 0 skipped**、Ruff lint 通过、**204 文件**格式通过、core mypy 0 errors/0 files、生产包 mypy 0 errors/0 files（required 0）、audit mypy 8 源文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` 仍 `ready=true`（仅材料齐备）。并行分支定向：23 passed（test_process_service + test_process_leases + test_production_q_p2_01）且 Ruff/format/mypy 通过。
- **状态与边界**：`Q-P2-01`、`C-04/F-05` → **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成）**；生产模板/双 token 演练为本地确定性演练（未做真实集群滚动与真实 CI），租约默认仅保证同主机/共享租约目录语义（跨主机/跨 Pod 需共享租约目录或协调层同名互斥）；整体仍 **NO-GO**，真实 CI/集群/掉电/现场核查仍为人工外部门禁。
- **提交与冻结**：按用户 2026-12-28 “立即启动并行推进工作流”授权，BATCH-36 本地提交（不 push）并重新生成 SBOM/artifact/签名及验签/验真；旧 BATCH-35 制品归档 `archive/0ba7ee2/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准。

## 17. BATCH-37 并行工作流实施与汇总（P-03/P-04、F-04/P-05，2026-12-28）

- **并行工作流（执行计划 §4.11）**：按 §4.7 并行规则，轨道 A 人工/平台门禁与 BATCH-37 两条互不依赖代码分支并行；B1（P-03/P-04）与 B2（F-04/P-05）写入集不相交，均未触碰共享文件；主线独立审查 diff、复跑定向测试、汇总全量门禁与文档/冻结。轨道 A 预检：HEAD `3aaa60b` 工作树干净、BATCH-36 制品验签/验真通过、`/ready` 200、`go_readiness.py --json` 为 `ready=true`（仅材料齐备）；本机无 `gh`/`kubectl`/真实集群/生产凭据/现场访问，真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`，未伪造（见 §4.11）。
- **B1 P-03/P-04**：新增 `config/capacity_baseline.json`（严格键集/schema/类型/范围校验，阈值状态 `draft-pending-perf-tech-signoff`，禁止调松阈值消除失败）、`scripts/drill/jobqueue_soak.py`（`baseline`/`soak`/`redis-catchup`：真实 JobQueue WAL+FULL 入队/批量/claim/complete/租约过期与关库重开恢复吞吐与 p50/p99；soak 混合 JobQueue+真实 Redis Stream 采样 RSS/fd/DB/WAL/延迟/错误并判定增长，默认 14400s，短跑/未满 4h 明确 `full_4h_soak_executed=false`；真实 Redis backlog 500 条追峰 `scenario=backlog_drain`、`redis_restart_simulated=false`、唯一前缀清理、PENDING/lag 归零、密码脱敏）、`tests/test_capacity_soak.py` 24 例；本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`（5s、`profile=smoke`、`full_4h_soak_executed=false`、`growth_ok=true`、`local_only=true`、`real_cluster_validation=not_performed`）与 `redis_catchup_smoke.json`（500/500、`pending_after=0`、`lag_after=0`、`redis_restart_simulated=false`）。
- **B2 F-04/P-05**：F-04 新增 `core/external_store.py`（SQLite 租约/指令/代际元数据，StorageGuard+WAL+FULL，写事务化失败回滚、损坏库显式失败）、修改 `core/external.py`（`store_path`/`persistent`/`close()`/`recovery_report()`，重启恢复与 lost sweep、generation_seq/任务代际单调不重用、旧代际拒绝、同 task_id+generation 心跳恢复并继续拉取/ACK 未过期指令、未 ACK 指令按原 command_id 重投、ACK 幂等/冲突持久化、新 task_id 同名注册清理 lost 旧租约不继承旧指令）、`run.py`（默认按 job_db 同目录派生 `external_tasks.db`，`TASK_ENGINE_EXTERNAL_DB` 覆盖/off，关闭路径释放，内存模式兼容）；P-05 修改 `core/job_queue.py`（终态 job 按时间默认 7 天保留并归档至同库 `archived_jobs` JSON、默认归档保留 30 天可配置 `None` 关闭并显式告警、容量上限 2000 第二道防线、事务内先归档后删除、`prune_terminal()`/`archive_stats()`/`prune_policy()`/`capacity_report()`、与 AuditLog/ApprovalStore/RunHistory 策略独立并双向测试）、新增 `scripts/job_retention_archive.py`（stats/dry-run/apply 显式 `--job-db` 与容量评估）及 `tests/test_external_persistence.py`、`tests/test_job_retention.py`；本地容量 smoke `task_io_logs/release/job_retention_capacity_smoke.json`（`local_only=true`、`dry_run=true`、`applied=false`、含 7/30/90 天投影与建议阈值）。
- **汇总验证**：停常驻引擎并确认端口无监听后执行统一 `quality_gate.py`（真实 Redis 库 2）：**908 passed / 0 skipped**、Ruff lint 通过、**210 文件**格式通过、core mypy 0 errors/0 files、生产包 mypy 0 errors/0 files（required 0）、audit mypy 8 源文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` 仍 `ready=true`（仅材料齐备）。并行分支定向：B1 24 passed；B2 含既有 external/retention/messaging/api/storage_guard 回归 112 passed 且 Ruff/format/mypy 通过。
- **状态与边界**：`P-03/P-04`、`F-04/P-05` → **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成）**；真实 4h soak 未执行（仅 5s smoke，证据明确 `profile=smoke`/`full_4h_soak_executed=false`，须按 14400s 命令真实跑满并留证），阈值待性能/技术签字；Redis 追峰为暂停消费 backlog 追平而非真实 Redis 重启/断网；HTTP+业务扩展+Redis 混合负载峰值待补；外部任务持久化为单机 SQLite/StorageGuard 单写者语义，未做真实多实例/跨主机验证；终态归档为同库归档表（无界时显式告警）；整体仍 **NO-GO**，真实 CI/集群/掉电/现场核查仍为人工外部门禁。
- **提交与冻结**：按用户 2026-12-28 BATCH-37 并行工作流授权，本地提交（不 push）并重新生成 SBOM/artifact/签名及验签/验真；旧 BATCH-36 制品归档 `archive/3aaa60b/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH37_FREEZE_RECORD.json` 为准。

## 18. BATCH-38 结构规范化与运行时基础设施实施记录（2026-12-29 已本地提交/重冻结，待人工复核）

按用户要求完成代码组织重构与规范化（`improving-python-code-quality`），实现与证据详见 guidance §6.35 与执行计划 §4.13。

- **F-P2-01 JobRunner 固定线程池**：`core/job_queue.py` 的 `JobRunner` 改为复用 `common.thread_pool.BoundedDaemonThreadPool`（`job-worker` 固定守护线程、`start/stop` 生命周期与有界关闭、`pool_stats()`），不再为每个 job 临时创建线程；`network/http/api_server.py` 的 `/api/v1/jobs` 返回 `runner_pool`、`/api/v1/workers` 始终返回 `job_runner_pool`；新增 `tests/test_job_runner_pool.py`。
- **Q-P2-02 `common/` 公共基础组件层**：新增 `common/thread_pool.py`（`BoundedDaemonThreadPool`）、`common/process_pool.py`（`BoundedProcessPool`）、`common/queue.py`（`LockedQueue`、`SPSCQueue`、`create_queue`）、`common/timeutils.py`（`utc_now`/`utc_ms_now`）与 `common/redaction.py`（脱敏），统一在 `common/__init__.py` 导出；`core/thread_pool.py`、`core/security/redaction.py` 保留兼容 shim，`core/events.py` 与 `network/messaging/api.py` 去除重复时间实现；边界测试确认 `common/` 不 import core/network/business/messages。**边界**：`SPSCQueue` 仅保证 CPython GIL 下单生产者单消费者，不冒充真 MPMC 无锁队列。
- **M-P2-01 `messages/` ProtoBuf 协议目录**：新增 `messages/protocol.proto`（`package task_engine.messages.v1`），覆盖 `MarketSnapshot`（行情快照）、`TradingCommand`（交易指令）、`MonitorStatus`（监控状态）、`MessageEnvelope`（统一信封 + `oneof payload`）；生成 `protocol_pb2.py` 与手写类型桩 `protocol_pb2.pyi`；新增 `codec.py`（deterministic 序列化、大小上限、类型/必填/版本/payload 校验与 `MessageCodecError` fail-loud）；`requirements-optional.txt`/`requirements.lock` 固定 `protobuf==6.33.6`（锁 21 包）；生成文件纳入 ruff/生产 mypy 排除。**边界**：既有 JSON/HTTP/Redis/NNG 兼容链路未强行切换，登记 `M-P2-02` 后续迁移。
- **附带清理**：`tests/audit/common.py` 重命名为 `audit_common.py`（更新 6 处引用），避免与新增顶层 `common/` 包发生 mypy/模块名冲突；`docs/STRUCTURE.md`、`docs/README.md`、`docs/design-guidelines.md`、`docs/architecture.html`、`README.md` 同步结构边界。
- **验证**：停引擎后全量 `quality_gate.py`（真实 Redis 库 2）：**919 passed / 0 skipped / 222 文件**、Ruff lint/format 通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件；`dependency_lock.py --check --check-installed` 21 包通过；`test_common_messages.py` 7 passed；恢复引擎 `/ready` HTTP 200 五项 true，`/api/v1/workers` 显示 JobRunner 池 8 线程。
- **状态与下一步**：`F-P2-01`、`Q-P2-02`、`M-P2-01` → `CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重新冻结，待人工复核）`；已生成新 SBOM/制品/签名并验签/验真通过（不 push，旧 BATCH-37 制品归档 `archive/94b071e/`，最新 commit/digest/artifact_id 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准），工作树干净；下一步为 **BATCH-39**（`M-06/M-08`、`O-01`，可提前 `P-06`/`F-06`），后续 `M-P2-02` 旧 JSON 协议迁移；轨道 A 真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`，整体仍 **NO-GO**。

## 19. BATCH-39 消息可靠性与可观测性实施记录（M-06/M-08、O-01，2026-12-29 开发/测试/文档收尾完成；主提交 `7c9d654` 已推送，收尾增量待授权提交/重冻结）

按用户要求清理 BATCH-38 未使用的队列引用并执行 BATCH-39；实现与证据详见 guidance §6.36 与执行计划 §4.14。

- **M-06/M-08 关键业务强制 RELIABLE 与 SLA**：`network/messaging/policy.py` 新增关键业务主题判定（`trading.*`/`trade.*`/`order.*`/`orders.*`/`command.*`/`commands.*`、`task_engine.run_requests`）与 `delivery_sla()`；`config.read_config`、`create_bus`、`Router` 三处强制关键业务 `guarantee=RELIABLE` 且仅允许 `auto/redis`，`persist_override` 降级直接 `CapabilityError`；`RouteDecision.to_dict()` 暴露可靠/实时链路 SLA（至少一次/按流顺序/业务幂等 vs 明确允许丢失/无序）。新增 `network/messaging/outbox.py` 显式 `OutboxPublisher` 生产者 outbox 示例（持久化意图→发布→成功标记/失败可见退避，不后台自动补发）。NNG PULL 在途丢失与跨重试顺序限制在 SLA/文档明确，不伪造可靠语义。
- **O-01 request-id/trace 与结构化日志**：新增 `common/logging_utils.py`（contextvars、`bind_log_context`/`request_log_context`、`StructuredFormatter` JSON、`ContextTextFormatter`、记录工厂）；`network/http/api_server.py` 与 `health.py` 接受/生成/回显 `X-Request-ID` 并记录结构化访问日志；`/api/v1/run` 响应与 Job 表持久化 `request_id`（旧库自动迁移），JobRunner/同步线程池/`core/worker.py` 子进程/Redis 与 NNG 消费 dispatch 均绑定上下文；`run.py` 文件日志默认 JSON 并复用 `common.redaction` 脱敏（含异常文本），`TASK_ENGINE_LOG_FORMAT=text` 可切文本。
- **O-01 协调层与 SLO 告警**：`core/coordination/agent.py`、`leader.py`、`store.py` 静默异常全部改为 WARNING（附 `exc_info=True`），保留原安全返回/关闭语义；`scripts/deploy/alerts.yml.example` 新增 `TaskOrderStreamUnavailable/Critical/Warning`、`TaskControlApiShedding`、`TaskControlAuthThrottled`（共 12 条）；`docs/deployment_checklist.md` §4.6–4.8/§5.5 与 `docs/design-guidelines.md` OPS-05~OPS-08 同步。
- **未使用队列引用清理**：`common/queue.py` 删除未绑定队列相关函数/异常/分支，仅保留 `locked`/`spsc` + 未知后端 `ValueError`；`common/__init__.py`、`tests/test_common_messages.py` 与全部台账/架构/README/执行计划同步清理。
- **收尾补充（2026-12-29 审核后执行）**：`network/http/health.py` 增加健康端点 `health request` 结构化访问日志（`method/path/status/remote` + 上下文 request_id/trace_id）；`network/messaging/outbox.py` 增加 `max_batch`/`limit` bool/int/范围 fail-loud 校验；新增 23 个边界/迁移/告警结构测试（健康端点 request-id、异常文本脱敏、request-id 规范化与嵌套恢复、关键主题前缀/覆盖/`stage_override`、outbox 边界/dead-letter 显式 reset/`mark_sent` 竞态、旧 jobs 表 `request_id` 迁移、12 条告警结构完整）；完整记录见 `docs/BATCH39_COMPLETION_REPORT.md`。
- **验证**：停引擎后全量 `quality_gate.py`（真实 Redis 库 2）：**954 passed / 0 skipped / 226 文件**、Ruff lint/format 通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件；依赖锁 `--check --check-installed` 21 包通过；恢复引擎 `/ready` 200、API/健康端点响应头回显 `X-Request-ID`、`task_engine_8765.log` 实测 JSON 行含 `request_id`/`trace_id`/`method`/`path`/`status`；新增 `tests/test_observability.py`、`tests/test_messaging_batch39.py` 与 JobRunner 请求上下文/旧库迁移回归。YAML 语法因环境无 PyYAML/`promtool` 未外部验证（不伪造，已由规则名称/字段/表达式结构测试覆盖）；详见 `docs/BATCH39_TEST_VERIFICATION_REPORT.md`。
- **状态与下一步**：`M-06/M-08`、`O-01` → `CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档收尾完成；主提交 `7c9d654` 已推送 `origin/main`；收尾增量待授权提交/重冻结与人工复核）`；当前收尾增量未提交，`artifact.json` 仍绑定 BATCH-38 `3091a786a207`，授权提交后须重新冻结验真；旧 JSON 协议未迁移（`M-P2-02`）；真实 CI/集群/掉电/现场核查仍 `BLOCKED-EXTERNAL`，整体仍 **NO-GO**；后续见 `docs/BATCH40_ROADMAP.md`。

## 20. BATCH-39 收尾 + R11 15 项调整优化提交与 P-06 进度（2026-12-29）

- **已提交**：用户 2026-12-29 授权本地提交：`7e6356b`（BATCH-39 收尾 + R11 全部 15 项调整，980 passed / 0 skipped / 238 文件）与 `8283832`（P-06 连接速率限制子项，985 passed / 0 skipped / 239 文件）；均未 push、制品仍绑定 BATCH-38，待授权提交后重冻结验真。
- **R11 调整**：平台锁适配/Windows CI、Redis Stream 共享内核、API handler 拆分、worker inflight、批处理 map_collect、SQLite 环境化基线、py3.10 UTC、video opt-in、URL/SQL 安全、告警 validator、测试口径汇总及路线图边界已落地；详见 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md`。
- **P-06 进度**：连接速率限制（token bucket/429/env 配置/真实 socket 测试）完成并提交 `8283832`；剩余总请求 deadline 缓慢滴流驱逐与部署文档默认值，完成时限 2027-02-05，状态 `IN PROGRESS`。
- **台账对齐**：`docs/financial-production-guidance.md`、`docs/production-execution-plan-2026-12-27.md`、`docs/BATCH40_ROADMAP.md` 已同步最新提交/验证口径；外部 CI/Windows runner/promtool/集群/掉电/现场证据仍 `BLOCKED-EXTERNAL`，整体仍 **NO-GO**。

## 21. R12 P0/P1 质量修复、F-06 硬超时与 NO-GO 差距（2026-12-29）

- **已提交**：`132886d`（R12 P0/P1：RunHistoryStore 生命周期、生产 assert 清除、file_io 规范化、window_ledger limit/SQL 静态化、Redis 探针收窄、日志工厂锁）与 `6da738b`（F-06：JobRunner per-job timeout、取消事件、late result 忽略、API timeout stats、`TASK_ENGINE_JOB_TIMEOUT_SECONDS`）。本地 `main` 领先 `origin/main` 2 个提交；制品仍绑定 BATCH-38，待授权推送/重冻结。
- **验证**：全量质量门禁 **1012 passed / 0 skipped / 245 文件**，Ruff lint/format、core/生产 mypy 0、audit mypy 8 文件通过。
- **NO-GO 差距**：内部剩余 8 项：`P-06`（IN PROGRESS，剩总 deadline）＋`M-P2-02`、`Q-P3-01`、`M-01~M-05`（OPEN）；其余为 `CLOSED-PENDING-REVIEW` 与外部证据/人工签核（真实 CI/Windows/promtool、真实集群、掉电/WORM/NNG、Redis 7.2/旋转/4h soak/混合负载、告警阈值签字）。未齐备前整体保持 **NO-GO**。

## 22. P-06 总请求 deadline 与 M-P2-02 兼容迁移启动（2026-12-29）

- **P-06 完成（CLOSED-PENDING-REVIEW）**：`BoundedThreadingHTTPServer` 新增 `total_request_timeout_seconds` watchdog，慢滴流超时关闭连接并释放槽位；`HealthServer`/`APIServer` 响应 `end_headers` 取消 deadline 以支持 SSE/流式；`TASK_ENGINE_HTTP_TOTAL_REQUEST_TIMEOUT_SECONDS` 配置、budget 计数与部署清单 4.9 默认值；新增慢滴流释放槽位/流式不误杀/非法配置测试。
- **M-P2-02 启动（IN PROGRESS）**：新增 `messages/compat.py` 实现 JSON↔ProtoBuf 三类消息与 Envelope 字段/枚举/optional 映射、`negotiate_protocol`、`select_topic_protocol` 灰度/回滚、严格 fail-loud 与确定性 JSON；新增 `tests/test_messages_compat.py` 与 `docs/M_P2_02_COMPAT_MIGRATION.md`（范围盘点与边界）；业务入口接入和真实 Redis/NNG 双轨演练待续。
- **验证**：全量质量门禁 **1029 passed / 0 skipped / 248 文件**，Ruff lint/format、core/生产 mypy、audit mypy 全部通过。内部剩余任务 7 项（M-P2-02 IN PROGRESS + Q-P3-01/M-01~M-05 OPEN）；外部/人工门禁未齐备前整体仍 **NO-GO**。

## 23. M-P2-02 HTTP/Redis/NNG 业务入口接入与灰度演练（2026-12-29）

- **HTTP**：`MessagingExtension` 新增 `POST /api/v1/messaging/channels/<topic>/publish`（legacy JSON / canonical JSON / application/x-protobuf）与 `/protocol` 运行期灰度/回滚，畸形输入/未知协议 422。
- **Redis**：`RedisStreamAdapter` 支持协议配置与 per-message `protocol` 字段；protobuf 以 base64 存入 envelope 兼容 decode_responses=True；消费端按字段双轨解码。
- **NNG/Local**：`NngAdapter`/`LocalAdapter` 支持双轨帧包装与协议 override；真实 TCP NNG socket 完成 JSON→protobuf→JSON 灰度回滚演练。
- **验证**：`tests/test_protocol_gray_integration.py` 5 passed；全量质量门禁 **1034 passed / 0 skipped / 249 文件**；`M-P2-02` 转 `CLOSED-PENDING-REVIEW`，内部剩余 6 项 OPEN（Q-P3-01/M-01~M-05）；外部证据与人工复核前仍 **NO-GO**。
