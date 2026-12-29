# task_engine 生产上线检查清单（单机）

> 适用：`/opt/plugins/task_engine`，Python 3.10+，POSIX（Linux）单机单写者部署；生产基线 Redis 7.2（6.0 回退路径需能力探针）。
> 入口：`python -m task_engine.run`（前台进程，由 systemd 托管）。
> 本文所有命令都可直接复制执行；`$ENGINE` 指仓库目录。

```bash
export ENGINE=/opt/plugins/task_engine
export PY=/opt/plugins/env/bin/python
export PYTHONPATH=/opt/plugins
cd $ENGINE
```

---

## 1. 代码与门禁（部署前必须全绿）

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 1.1 | Lint | `$PY -m ruff check .` | `All checks passed!` |
| 1.2 | 格式 | `$PY -m ruff format --check .` | 没有文件需要重排 |
| 1.3 | 统一质量门禁 | `TASK_ENGINE_TEST_REDIS_URL=... $PY scripts/quality_gate.py` | 退出码 0；lint、格式、类型与全量 pytest 全绿，金融/核心测试不得 skip |
| 1.4 | 类型门禁（core 零基线） | `$PY scripts/type_gate.py` | `mypy core: 0 errors / 0 files (baseline 0)`；任何新增错误均失败 |
| 1.5 | 生产包类型门禁 | `$PY scripts/type_gate.py --production` | `mypy task_engine: 0 errors / 0 files (required 0)`；排除 tests/scaffold/templates，无 baseline |
| 1.6 | 审计脚本类型 | `$PY -m mypy` | `Success: no issues found` |
| 1.7 | 语法编译 | `$PY -m compileall -q core network tasks run.py cli.py` | 无输出 |
| 1.8 | 制品/配置冻结（干净提交后） | `$PY scripts/generate_sbom.py --commit $(git rev-parse HEAD)`；`$PY scripts/freeze_artifact.py --sbom task_io_logs/release/sbom.cdx.json`；部署前 `$PY scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json --sbom task_io_logs/release/sbom.cdx.json` | 干净工作树生成唯一 `artifact_id` 与确定性 digest；`--verify` 通过；脏工作树必须拒绝（exit 1） |
| 1.9 | 依赖锁/SBOM 一致性 | `$PY scripts/dependency_lock.py --check --check-installed`；`$PY scripts/generate_sbom.py --check --commit $(git rev-parse HEAD)` | 锁为精确版本+sha256（`pip install --require-hashes -r requirements.lock` 可安装）；SBOM 复算字节一致且无密钥 |
| 1.10 | 制品签名/验签 | `$PY scripts/sign_artifact.py sign --artifact task_io_logs/release/artifact.json --sbom task_io_logs/release/sbom.cdx.json --key <0600私钥> --output task_io_logs/release/artifact.json.sig`；`verify` 用公钥 | 真实 openssl 正例通过；篡改制品/SBOM、错公钥、缺签名均非零退出；私钥不落库不打印 |
| 1.11 | 环境自检 doctor | 本地/CI：`PYTHONPATH=.. $PY cli.py doctor --skip-ports --json`；目标机启动前：`PYTHONPATH=.. $PY cli.py doctor --json`（加 `--skip-installed` 仅跳过已安装依赖核对） | 全部检查 `ok/warn` 退出码 0；任一 `fail` 退出码 1 并给出修复建议；不输出明文 secret；`--skip-ports` 仅用于 CI/端口未释放场景，生产启动前必须检查端口 |

> core 基线已收紧为 `scripts/type_baseline.json = {}`，不得用 `--update` 接纳新错误。生产包由 `type_gate.py --production` 强制 0 错误、不设 baseline；不得把 core/生产类型清零写成“已完成唯一制品绑定”。`freeze_artifact.py` 不落盘 token/密码等敏感值，只记录哈希与脱敏视图；当前仓库工作树未干净时不得生成实际制品清单。BATCH-33（`R-P1-01`）已在本地落地锁依赖、SBOM、签名与唯一 `artifact_id`；同 commit 真实 CI 成功与签名制品上传仍属外部人工门禁（见 §6.1）。
>
> 合并/发布还必须取得 `audit-gate` workflow 的真实运行证据：`quality`、`gate_perf`、`supply_chain` 与聚合 `Required quality gate` 均为 success。workflow 只监听 PR 和手动 dispatch，推送 main 不等于 CI 已通过；required 设置和当前状态按 [`financial-production-guidance.md`](financial-production-guidance.md) 复核。

---

## 2. 启动与守护

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 2.1 | 运行用户存在 | `id taskengine` | 输出 uid/gid |
| 2.2 | 持久目录可写 | `ls -ld /var/lib/task-engine /var/log/task-engine` | 属主为运行用户 |
| 2.3 | 单元文件已装 | `systemctl cat task-engine` | 含 `Type=notify`、`Restart=always`、`WatchdogSec=60` |
| 2.4 | 启用并启动 | `sudo systemctl enable --now task-engine` | `active (running)` |
| 2.5 | 存活 | `systemctl is-active task-engine` | `active` |
| 2.6 | 崩溃自愈 | `sudo kill -9 $(systemctl show -p MainPID --value task-engine)` → 等 10s | MainPID 变化且 `active` |
| 2.7 | 挂死自愈 | 事务里 `sleep 120`（模拟主循环卡死）→ 等 90s | systemd 因看门狗超时重启 |
| 2.8 | 启动环境（POSIX/cwd/绝对路径） | 启动日志 grep `启动环境校验通过`；检查 `--job-db`/`--audit-log`/`--approvals-db`/`--log-file`/`--history-db`/`--nng-ingest-journal` | 非 POSIX 平台启动阶段拒绝并报 POSIX 错误；cwd 存在且可读可进入；生产（非回环监听）持久化路径全部为绝对路径（相对路径启动返回 2 并给修复建议）；回环开发模式相对路径按 cwd 显式解析并记录 |
| 2.9 | 同名进程租约与 daemon=False（C-04/F-05） | 同实例/第二进程尝试启动同名进程隔离服务；`ls -l task_io_logs/process_leases/`（或 `TASK_ENGINE_PROCESS_LEASE_DIR`）；检查隔离任务内派生子进程与 `stop` 后无僵尸/残留 | 第二实例 `start()` 失败并记录 ERROR 含「租约/lease」，不影响持有者；锁文件权限 0640；隔离任务可再派生子进程（`daemon=False`）+ `_watch_parent` 看门狗；`stop()` 后子进程被回收、`/proc` 无 Z 状态、无子进程累积；跨主机/跨 Pod 若未共享租约目录，需由协调层保证同名互斥（默认仅保证同主机/共享 lease 目录语义） |
| 2.10 | 外部任务持久化与重启补偿（F-04） | 检查启动日志 `External task registry persistence: .../external_tasks.db` 与同目录 `external_tasks.db`/`.lock`；注册外部任务+指令后重启引擎，检查 `/api/v1/external/tasks` 与 `recovery_report()`（或 snapshot.persistence） | 默认按 `job_db` 同目录启用 SQLite 持久化（`TASK_ENGINE_EXTERNAL_DB` 可覆盖，显式 `off` 才退回内存并告警）；重启后任务/指令恢复、`generation_seq` 单调、超时任务标 `lost`、同 task_id+原 generation 续租恢复、未 ACK 指令按原 command_id 重投、ACK 结果持久化；SQLite 单写者存储守卫遵守路径要求（见 5.8） |

> 不要用 `--daemon` 当守护器：daemon 模式只做 fork 脱离终端，崩溃后无人拉起。

---

## 3. 启动后验收

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 3.1 | 健康 | `curl -s 127.0.0.1:8765/health` | `{"status":"ok",...}` |
| 3.2 | 就绪 | `curl -s 127.0.0.1:8765/ready` | `ready: true`，五项 checks（`process`/`services`/`nng`/`redis`/`job_runner`）全 true；配置了 Redis 时 ping 失败即非就绪 |
| 3.3 | 服务清单 | `$PY cli.py status` | 目标任务全部 🟢，`errors` 不增长 |
| 3.4 | 运行版本 | `curl -s 127.0.0.1:8766/api/v1/panel/state \| jq .engine` | `version` 与 `commit` 与本次发布一致 |
| 3.5 | 一次性任务 | `curl -s -X POST 127.0.0.1:8766/api/v1/run -d '{"class":"task_engine.tasks.hello_world.HelloWorldTask"}'` | 202 + `task_id`；`GET /api/v1/run/<id>` 变 `done` |

> 3.5 与 4.x 的命令在 `auth_token` 非空时需加 `-H "X-API-Token: $TOKEN"`（APIServer）或 `-H "X-Auth-Token: $TOKEN"`（HealthServer 的 `/status` `/metrics`）。

---

## 4. 监控与告警

| # | 检查项 | 命令/文件 | 通过标准 |
|---|---|---|---|
| 4.1 | 抓取配置 | `scripts/deploy/prometheus.yml.example` | `up{job="task-engine"}` = 1 |
| 4.2 | 告警规则 | `scripts/deploy/alerts.yml.example` | `promtool check rules` 通过 |
| 4.3 | 关键指标存在 | `curl -s 127.0.0.1:8765/metrics \| grep -E "task_ready\|task_queue_jobs\|task_worker_count\|task_http_requests_rejected_total\|task_http_auth_throttled_total\|task_health_requests_rejected_total\|task_secret_rotation_attempts_total\|task_secret_rotation_success_total\|task_secret_rotation_failures_total\|task_auth_old_token_rejected_total"` | 关键指标族都有（含 HTTP/健康端点过载与限速计数、secret 轮换尝试/成功/失败与旧 token 拒绝计数；默认控制面 64 并发预算、5s 读超时、认证失败 5 次/60s 锁 60s；轮换指标无 label 且不含明文） |
| 4.4 | 告警可触发 | 停引擎 3 分钟 | `TaskEngineDown` 进入 firing |
| 4.5 | 就绪告警 | 停掉一个关键任务（`POST /api/v1/services/<name>/stop`） | `TaskEngineNotReady`（若影响 ready） |
| 4.6 | request-id 透传 | `curl -si -H 'X-Request-ID: deploy-check-1' 127.0.0.1:8766/api/v1/services`；查最近日志 | 响应头回显 `X-Request-ID: deploy-check-1`；结构化日志含同一 `request_id`、`trace_id`、`method`、`path`、`status`；未带请求头时自动生成 32 位新 ID |
| 4.7 | 结构化/脱敏日志 | 检查 `/var/log/task-engine/*.log`（默认 JSON 行；环境变量 `TASK_ENGINE_LOG_FORMAT=text` 可切文本） | 每行可 JSON 解析且包含 `asctime/level/logger/request_id/trace_id/message`；`Authorization`/`token`/`password`/cookie 等字段与异常文本已脱敏，不出现明文凭据 |
| 4.8 | 关键 SLO 告警评审 | 对照 `alerts.yml.example` 第 8–12 条与业务/交易/可观测负责人评审 | 订单流不可用/critical/warning、控制面过载拒绝、认证限速规则已评审并纳入部署清单；`python scripts/validate_alerts.py --require-promtool scripts/deploy/alerts.yml.example` 通过；告警路由到值班渠道 |
| 4.8.1 | 日志字段/指标映射/容量模板 | 按 `docs/observability-and-capacity-template.md` 核对统一字段、12 条告警指标映射与缺口、容量输入与评审栏 | 字段与代码/告警规则一致；缺口显式列出（缺口未闭环不得宣称已覆盖）；评审栏由责任角色填写 |
| 4.9 | HTTP 总请求/连接限速默认值（P-06） | 检查启动环境：`TASK_ENGINE_HTTP_TOTAL_REQUEST_TIMEOUT_SECONDS`、`TASK_ENGINE_HTTP_RATE_LIMIT_PER_SECOND`（默认均未设置=不启用，保持原 p99）；`curl -s 127.0.0.1:8765/status` 查看 `http_budget` | 未配置时不改变默认行为；启用时正数秒/连接速率生效，慢滴流在 `total_request_timeout_seconds` 后断开并释放槽位、`budget_stats().deadline_expired_requests` 增长；响应头发出后取消总 deadline 以支持 SSE/流式响应；连接突发超限返回 429+`Retry-After`；非法配置启动 fail-closed |
| 4.10 | M-P2-02 协议兼容与灰度回滚 | 检查 messaging config 顶层 `protocol`（默认 `json`）与 `protocol_overrides`；运行期灰度用 `POST /api/v1/messaging/channels/<topic>/protocol` body `{"protocol":"protobuf.v1"}`，回滚 `{"protocol":"json"}`；旧 JSON publish 入口保持兼容 | 配置非法/未知协议 fail-loud；HTTP/Redis/NNG 双轨帧可被同一消费者解码；灰度/回滚后旧客户端与 protobuf 客户端语义一致；异常版本/畸形帧显式 422/死信；详见 `docs/M_P2_02_COMPAT_MIGRATION.md` |

必配告警（规则文件已给）：`TaskEngineDown`、`TaskEngineNotReady`、`TaskServiceDead`、`TaskQueueBacklog`、
`TaskDeadLetterGrowing`、`TaskExternalLost`、`TaskWorkerRestarting`、`TaskOrderStreamUnavailable`、
`TaskOrderStreamCritical`、`TaskOrderStreamWarning`、`TaskControlApiShedding`、`TaskControlAuthThrottled`。
2026-12-29（BATCH-39/O-01）评审补充：交易订单流三条规则（关键业务 RELIABLE Redis Stream）、控制面过载拒绝与认证失败限速两条规则；阈值按实际业务 SLA 由值班/交易负责人复核，不得放宽后静默处置。
校验命令：`python scripts/validate_alerts.py scripts/deploy/alerts.yml.example`（本地结构/字段/规则名/表达式前缀）；CI 安装 `promtool` 后必须执行 `python scripts/validate_alerts.py --require-promtool scripts/deploy/alerts.yml.example` 完成官方语法校验，缺少 `promtool` 时 fail-closed，不得伪造通过。

---

## 5. 队列、磁盘与日志

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 5.1 | 队列容量已生效 | 启动日志 grep `max_queue` | 与 `jobs.max_queue` 一致（默认 100000） |
| 5.2 | 背压可观测 | 灌满后 `POST /api/v1/run` | 429 `job queue is full`（不是 503） |
| 5.3 | 死信可见 | `curl -s "127.0.0.1:8766/api/v1/jobs?status=dead&limit=5"` | 结构与告警里一致 |
| 5.4 | SQLite 维护 | `$PY scripts/db_maintenance.py --job-db ... --history-db ... --backup-dir /var/backups/task-engine --keep 7` | 退出码 0，生成备份 |
| 5.5 | 日志轮转与结构化 | `grep log_max_bytes config/engine.json`；检查日志 JSON 行 | 非 0；`/var/log/task-engine` 不无限增长；每行含 `request_id`/`trace_id` 结构化字段（O-01） |
| 5.6 | 磁盘水位 | `df -h /var/lib/task-engine` | 使用率 < 80% |
| 5.7 | 掉电语义已告知 | 见下方「掉电与重启语义」 | 负责人确认接受 RPO 定档（D-P0-01） |
| 5.8 | SQLite 本地存储守卫（A-06） | `findmnt -T /var/lib/task-engine -o FSTYPE`；启动日志 grep `SQLite`/`锁`；同目录检查 `<db>.lock`；尝试起第二实例 | 文件系统不是 `nfs/nfs4/cifs/smb3/smbfs`（本地块存储/独立 RWO PVC）；启动后 `<db>.lock` 存在且单写者持有；第二进程打开同一 SQLite 立即失败并提示「单写者锁」；只有经审批的危险开关 `TASK_ENGINE_ALLOW_NETWORK_FS=1` 才放行且日志报 ERROR |
| 5.9 | 同名进程租约与隔离进程回收（C-04/F-05） | 尝试启动同名第二个进程隔离服务；查看 `task_io_logs/process_leases/*.lock`（权限/pid 信息）；隔离任务内派生子进程；`stop` 后检查 `/proc` 与子进程集合 | 第二实例被同名租约拒绝并报 ERROR（不影响首个实例）；`daemon=False` 允许任务内部再派生子进程且父死看门狗退出；`stop`/halt/超时/重启上限等路径释放租约并回收子进程，无僵尸、无 fd/进程累积 |
| 5.10 | 终态 job 保留/归档与审计策略解耦（P-05） | `$PY scripts/job_retention_archive.py --job-db <jobs.db> --dry-run --output task_io_logs/release/job_retention_capacity.json`；按需 `--apply`；检查 `prune_policy()`/`capacity_report()` | 终态（succeeded/dead）job 默认按时间 7 天保留并先归档至同库 `archived_jobs` 再删除，默认归档保留 30 天（可配置 `None` 但显式告警无界），容量上限 2000 为第二道防线；pending/running 永不清理；job 清理/归档不触碰 AuditLog/ApprovalStore/RunHistory，三套策略独立配置；按容量评估阈值关注 DB/WAL 水位（建议 warn 64MiB / critical 256MiB 起步，按实际日速率复核） |
| 5.11 | 本地容量/演练证据汇总（M-04） | `$PY scripts/capacity_report.py --input-dir /opt/plugins/task_io_logs --output task_io_logs/release/capacity_report.json --markdown task_io_logs/release/capacity_report.md`；演练节奏与结论模板见 `docs/drill-cadence.md` | 输出确定性 JSON/Markdown；`full_4h_soak_executed=false` 显式标为 `smoke（非 4h）` 并返回非零，不得当作真实 4h 基线；缺文件/字段类型不符均非零列出；真实演练状态保持“待外部执行”（M12） |

> 队列只允许**单写者**（单机单进程）。不要把 SQLite 放到 NFS/共享盘：启动守卫默认拒绝 NFS/CIFS/SMB 上的 SQLite（`core/storage_guard.py`），并用 `fcntl.flock` + `<db>.lock` 阻止第二进程写者（同进程多实例按引用计数共享；跨进程立即 fail-loud）。`TASK_ENGINE_ALLOW_NETWORK_FS=1` 仅作为需要审批留证的危险开关，不推荐使用。

**掉电与重启语义（必须知情，不能默认）**

- 容量上限是有限精度的：`max_queue` 每 1s 或每 64 次入队校验一次，
  实际上限 ≈ `max_queue + 64`。**禁止把 `jobs.max_queue` 调到 10,000 以下**，
  否则 429 会过于频繁、背压失去意义。
- 队列库自 BATCH-27 起使用 `journal_mode=WAL` + `synchronous=FULL`，与交易意图/
  窗口/审计台账一致：**已提交入队的事务在单机掉电后不会丢失**（单机落盘 RPO=0，
  代价是入队 fsync 吞吐低于 NORMAL）。队列到的任务仍可能因重启/租约过期被重投，
  业务侧仍须依赖幂等键；`RunHistoryStore` 等非受理凭证统计库保留 NORMAL，丢失仅影响
  观测历史，不影响已受理任务。上线前仍需业务方对整体 RPO（含备份/异地）定档签字。
- 队列是 **at-least-once**：重启/升级时处于 `running` 的 job 会在租约过期后
  被重新执行一次。重启前先 `curl -s "127.0.0.1:8766/api/v1/jobs?status=running"`
  记录在途数；在途 > 0 且业务不便重跑时，先等队列排空或暂停后再重启。
  重复执行的安全性完全依赖业务幂等键（如 `intent_id`）。
- **自愈有上限**：进程隔离服务子进程退出重启受 `max_restarts`（默认 5，指数退避约 1 分钟耗尽）限制；
  子进程内部任务连续异常另受时间窗口/总预算限制（默认 60s 窗口最多 5 次、生命周期总预算 20 次，
  可通过 `ProcessService(... error_window_seconds/max_errors_per_window/max_total_errors)` 配置）：
  超限后记录 ERROR 告警日志、子进程以退出码 78 停止、父进程标记 `halted=true`/`halt_reason` 并不再自动重启；
  `/ready` 转 0、`TaskServiceDead` 告警触发；需人工 `POST /api/v1/services/<name>/restart`
  （重新调用 `start()` 会重置预算）或先排查崩溃原因。
- **浸泡建议**：上线首周做一次 4 小时浸泡，观察 RSS / fd / `jobs.db` 是否单调增长
  （24 分钟压测已验证线程/异步/隔离/背压/崩溃自愈，未覆盖长时间资源漂移）。BATCH-37 已提供
  `scripts/drill/jobqueue_soak.py soak --duration-seconds 14400 --output task_io_logs/release/jobqueue_soak.json`
  与 `config/capacity_baseline.json` 阈值判定；本地 5s smoke 明确 `profile=smoke`/`full_4h_soak_executed=false`，
  **不得把短跑当 4h 证据**；真实 4h 运行、真实 Redis 重启与 HTTP+业务扩展+Redis 混合负载峰值仍待性能负责人执行并签字；失败不得调松阈值。
- **外部任务重启补偿**：`ExternalTaskRegistry` 默认持久化到 `job_db` 同目录 `external_tasks.db`
  （`TASK_ENGINE_EXTERNAL_DB` 可覆盖/显式 `off`）；重启后恢复租约与指令、旧代际被拒、未 ACK 指令按原
  `command_id` 重投；新 `task_id` 注册同名任务不继承旧 `lost` 租约指令。该持久化为单机单写者 SQLite 语义，
  多实例/跨主机需共享存储/协调层另行评估。

- **终态 job 与审计保留解耦**：终态 job 默认按时间保留 7 天并归档到同库 `archived_jobs`
  （归档默认 30 天、可配 `None` 但告警），与 AuditLog/ApprovalStore/RunHistory 各自独立策略；
  运维通过 `scripts/job_retention_archive.py --job-db <jobs.db> --dry-run` 先评估容量，再显式 `--apply`。

---

## 6. 安全

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 6.1 | 监听地址 | `ss -ltnp \| grep -E ":(8765\|8766)"` | 默认仅 `127.0.0.1` |
| 6.2 | 非回环必须带 token | 启动日志/退出码 | 空 token + 非回环 → 启动阶段返回非零并报错 |
| 6.3 | token 不进命令行/配置明文 | `ps -ef \| grep task_engine`；检查 `config/engine.json` | 命令行无 token；生产使用 `env:NAME` 或 `file:PATH` 引用，不写明文 |
| 6.4 | 配置文件权限 | `ls -l config/engine.json secrets/*` | `config/engine.json` 建议 `-rw-r-----`；secret 文件 `-rw-r-----` 或 `-rw-------`，禁止 world 访问与 group-write、≤64KB、非空 |
| 6.5 | 敏感端点鉴权 | 非回环时 `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8765/metrics` | 无 token 返回 401 |
| 6.6 | 生产强制 RBAC | 启动日志/退出码 | 非回环监听或 `--require-rbac` 缺 `--rbac-config` → 启动阶段拒绝；非回环缺 RBAC 不再仅告警 |
| 6.7 | Secret 引用解析 | 启动日志（不打印 secret 值） | `env:`/`file:` 引用解析成功；缺失/空/权限过宽/`vault:` 等未配置 scheme 直接失败；快照/API 不回显解析值 |
| 6.8 | 双 token 灰度轮换 | 演练记录；按 `docs/SECRET_RELOAD_ADR.md` SOP 执行滚动重启 | 采用「双 token 重叠窗口 + 逐实例滚动重启」，**不做 SIGHUP 热加载**；secret 文件/RBAC 同主体同时配置旧+新 token（ring ≤8），滚动重启后旧 token 仍可用且 `/metrics` 的 `task_secret_rotation_attempts_total/success_total` 增加；客户端切换后移除旧 token 并再次滚动，旧 token 返回 401/429、`task_auth_old_token_rejected_total` 增加且审计 `auth:reject`/`secret:rotation` 可查；指标/审计/错误文本无明文 token；轮换窗口与步骤留证据 |
| 6.9 | 订单流 Redis 不驱逐 | `redis-cli CONFIG GET maxmemory-policy`；`curl -s -H "X-API-Token: $TOKEN" 127.0.0.1:8766/api/v1/trading/state` | `maxmemory-policy=noeviction`；`order_stream.redis_maxmemory_policy=noeviction` 且 `order_stream.alerts` 无 `redis_eviction_policy` / `stream_probe_failed` |
| 6.10 | 订单流 ACK/归档/安全裁剪 | `python scripts/order_stream_maintenance.py --stream trading:orders`（先只读；再 `--prune --dry-run`） | 交易网关已建立消费组并推进 ACK；存在更早 PENDING 时 `candidate_entries=0` 或边界不越过未确认消息；无消费组时 `skipped_reason=no consumer groups` 且不删除；归档参数与外部保留策略明确 |
| 6.11 | 订单流容量监控与指标 | `curl -s -H "X-API-Token: $TOKEN" 127.0.0.1:8765/metrics \| grep task_trading_order_stream` | 存在 `task_trading_order_stream_up 1` 及 `length/oldest_age_seconds/pending/memory_bytes/archive_length`；告警阈值与 `trading-order-stream-*` 参数一致；归档 Stream 设置 `--trading-order-stream-archive-maxlen` 或外部备份策略 |
| 6.12 | HTTP 峰值/慢连接/限速/恢复追峰 SLO | `python scripts/drill/http_peak_slo.py --output task_io_logs/drill/http_peak_slo.json` | 14/14 项通过且退出码 0：20/100 并发 p99 ≤1000ms（草案阈值，须业务/技术签字后生效）、慢连接超时释放预算并恢复、认证失败 401×N→429+Retry-After 且锁定期后 200、恢复追峰 100% 成功；证据 JSON 不含 token 明文；阈值未达标不得调松 |
| 6.13 | HTTP 过载保护观测 | `curl -s 127.0.0.1:8765/metrics \| grep -E "task_http_requests_(accepted\|rejected)_total\|task_http_requests_(inflight\|max_inflight)\|task_http_auth_throttled_total\|task_health_requests_rejected_total"` | 指标存在；过载返回 503 + `Retry-After`、限速返回 429 + `Retry-After`；健康端点与控制面共享有界实现且退避后可恢复（503/429 不应被误报为服务崩溃） |
| 6.14 | 发布制品与签名验签 | 见 §6.1 | `dependency_lock --check --check-installed`、SBOM `--check`、`freeze_artifact --verify --sbom`、`sign_artifact verify` 全部退出码 0；篡改/错钥匙/缺签名必须非零 |
| 6.15 | 审计保留/WORM/销毁审批（G-02） | 签批参数与对象存储合规锁/不可变副本截图；销毁审批单 | 保留 **24 个月**；WORM 介质为对象存储合规锁/不可变副本（不使用可被单方改写介质）；销毁须**业务+合规双人书面审批**并写入审计链；三项与代码/配置一致 |
| 6.16 | 密钥保管与轮换制度（S-08） | 密钥台账/权限审计；90 天轮换与吊销记录 | 发布签名/API/Redis 密钥双人保管、最小授权、90 天轮换、泄露即吊销重签并留证；私钥/令牌仅经文件（0600）或 `secrets` 注入，不入库/日志/制品 |
| 6.17 | NNG 数据面网络边界现场核查（S-07） | 网络拓扑/防火墙/VPN 策略现场核查记录 | 部署声明仅可信内网/VPN/防火墙边界内运行，核查记录签字；**不宣称已内建加密/鉴权**，越界暴露即禁止上线 |
| 6.18 | Redis 版本基线与能力探针（E-02/E-03） | `redis-cli INFO server \| grep redis_version`；启动/连接日志 grep `Redis .*生产基线 7.2` 或 `6.0 回退路径` | 生产基线 **Redis 7.2**；6.0.x 仅作回退路径且必须通过实际能力探针（任务入口 `XAUTOCLAIM` 或 `XPENDING+XCLAIM`；RELIABLE 订阅需 `XAUTOCLAIM`，不可用即 fail-closed）；日志/错误信息统一标注当前版本、7.2 基线与 6.0 回退边界，不凭版本号绕过探针 |
| 6.19 | 生产配置模板与双 token 灰度轮换（Q-P2-01） | `$PY scripts/check_production_templates.py --check-secret-files --secrets-root /etc/task-engine/secrets`；`$PY scripts/drill/token_rotation_drill.py --output task_io_logs/release/token_rotation_drill.json` | 生产使用 `config/engine.production.json` + `config/rbac.production.json`，所有 secret 字段均为 `env:`/`file:` 且无明文/重复引用；secret 文件权限仅 0640/0600（0644/0620/空/超限 fail-closed）；本地演练证据 `outcome=local_drill_passed`、双 token 灰度后旧 token 失效、RBAC 多引用与权限负例通过、无明文 token；明确 `local_only=true`/`real_cluster_validation=not_performed`（真实滚动/灰度仍须平台按窗口演练留证） |
| 6.20 | 容量基线/4h soak/Redis 追峰（P-03/P-04） | `$PY scripts/drill/jobqueue_soak.py baseline --output task_io_logs/release/jobqueue_capacity_baseline.json`；`$PY scripts/drill/jobqueue_soak.py soak --duration-seconds 14400 --output task_io_logs/release/jobqueue_soak.json`；`$PY scripts/drill/jobqueue_soak.py redis-catchup --output task_io_logs/release/redis_catchup.json` | 阈值来自 `config/capacity_baseline.json`（draft 待性能/技术签字），配置缺失/错类型/非法阈值 fail-loud；基线记录 JobQueue WAL+FULL 入队/claim/完成/租约与重启恢复吞吐及 p99；真实 4h soak 需真实跑满 14400s、RSS/fd/DB/WAL/延迟无异常增长且 `full_4h_soak_executed=true`（短跑为 `profile=smoke`/`false`，不可当 4h 证据）；Redis 追峰证据 `scenario=backlog_drain`、`pending_after=0`、`lag_after=0`、`redis_restart_simulated=false`（非真实 Redis 重启）；HTTP+业务扩展+Redis 混合负载峰值待补；不达标不得调松阈值 |
| 6.21 | 生产模板最小权限与 systemd 崩溃循环防护（BATCH-41 R11-F11/R11-N1） | `$PY -m pytest tests/test_security_defaults.py -q`；检查 `config/engine.production.json`、K8s 模板内置 `engine.json` 与 `scripts/deploy/task-engine.service.example` | 生产/K8s 模板默认 `panel.allow_engine_control=false`（显式开启须经鉴权/审计并记录）；开发默认 `config/engine.json` 与代码默认一致；systemd 模板含 `StartLimitIntervalSec=60`/`StartLimitBurst=5`；静态测试通过 |
| 6.22 | Secret 轮换 ADR、指标与审计（Q-P3-01） | `$PY -m pytest tests/test_secret_rotation_q_p3_01.py tests/test_production_q_p1_04.py -q`；阅读 `docs/SECRET_RELOAD_ADR.md`；检查 `/metrics` 四个轮换指标与审计事件 | 滚动重启 SOP 已文档化且明确拒绝无界 SIGHUP 热加载；配置 secret 解析成功/失败分别计数；缺失 env/空值/0644、0620 权限/空文件/不支持 scheme 均 fail-closed；RBAC 构建成功/失败写 `secret:rotation` allowed/denied 审计（detail 仅 scope/result/reason/ring_size/principal_count）；旧 token 窗口内成功、窗口外 401+`task_auth_old_token_rejected_total`+`auth:reject` 审计；指标/审计/错误均无明文 |

### 6.1 发布制品、SBOM 与签名密钥管理（R-P1-01 / BATCH-33）

**制品链路（干净提交后执行）**

```bash
# 1) 依赖锁校验（CI 用 pip install --require-hashes -r requirements.lock）
$PY scripts/dependency_lock.py --check --check-installed
# 2) 确定性 SBOM（CycloneDX 1.5 风格，默认固定时间戳，可 --check 复现）
$PY scripts/generate_sbom.py --commit "$(git rev-parse HEAD)" \
  --output task_io_logs/release/sbom.cdx.json
$PY scripts/generate_sbom.py --check --commit "$(git rev-parse HEAD)" \
  --output task_io_logs/release/sbom.cdx.json
# 3) 唯一制品清单（绑定 commit/tree、源码、脱敏配置、依赖清单与 SBOM 摘要）
$PY scripts/freeze_artifact.py --sbom task_io_logs/release/sbom.cdx.json \
  --output task_io_logs/release/artifact.json
# 4) 签名与验签（签名私钥权限必须 0600，仅用后即删）
$PY scripts/sign_artifact.py sign \
  --artifact task_io_logs/release/artifact.json \
  --sbom task_io_logs/release/sbom.cdx.json \
  --key /run/secrets/release_signing_key.pem \
  --output task_io_logs/release/artifact.json.sig
$PY scripts/sign_artifact.py verify \
  --artifact task_io_logs/release/artifact.json \
  --sbom task_io_logs/release/sbom.cdx.json \
  --signature task_io_logs/release/artifact.json.sig \
  --public-key task_io_logs/release/release_public_key.pem
$PY scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json \
  --sbom task_io_logs/release/sbom.cdx.json
```

**密钥保管、分发、轮换与吊销**

- 算法与格式：RSA ≥2048（或组织批准的等效非对称算法）；私钥 PEM 仅存在于 CI `secrets.RELEASE_SIGNING_KEY`（base64 编码 PEM）或本机 0600 文件；CI 仅在签名步骤写入 `$RUNNER_TEMP`、`chmod 600`、用后 `rm -f`，禁止打印或在日志/制品中出现。
- 保管与访问：生产签名私钥由发布负责人 + 安全负责人**双人保管**（secrets 权限仅限受控维护者，或后续接入 KMS/HSM）；任何导出/使用审批留审计记录；仓库、镜像、文档与工单禁止保存真实私钥。
- 分发：公开验证键（`release_public_key.pem`）随签名制品上传/分发，使用方仅需公钥即可离线验签；私钥不离开受控边界。
- 轮换：每 **90 天**轮换一次；新旧公钥设置重叠期，旧公钥保留用于校验历史制品；新密钥生效后新制品必须用新密钥重签。轮换记录（日期、操作人、双人复核、新旧公钥指纹）留档。
- 吊销：怀疑或确认泄露时立即撤销 CI secret 并从发布渠道移除公钥、作废相关签名；用新密钥对同一干净提交重新生成并签名制品；吊销与重签过程写审计链并通知下游验证方。
- 失配处理：验签/制品校验失败必须阻断发布，禁止绕过或以“环境差异”为由跳过；离线/本地验证通过不等于真实 CI 已运行，真实 CI 成功与上传签名制品需回写台账。

---

## 7. 回滚

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 7.1 | 记录当前版本 | `git describe --always --dirty` | 与 `/status` 的 `engine.commit` 一致 |
| 7.2 | 回滚到上一版本 | `git checkout <上一 commit> && sudo systemctl restart task-engine` | `/ready` 恢复 true |
| 7.3 | 队列兼容 | 回滚后 `GET /api/v1/jobs?limit=5` | schema 自动迁移，无报错 |
| 7.4 | 回滚触发阈值 | 文档化：`task_ready=0` 或 `error_count` 持续增长 5 分钟 → 立即回滚 | 有人签字确认阈值 |
| 7.5 | 重启前在途任务已确认 | `curl -s "127.0.0.1:8766/api/v1/jobs?status=running"` | 记录在途数；>0 时确认业务幂等可重跑 |
| 7.6 | K8s 自动回滚 | 见 §8（`scripts/deploy/rollout_rollback.py`） | 滚动失败/超时/镜像摘要不符自动回滚；回滚也失败时退出码 3 并人工介入 |

---

## 8. K8s 多 AZ 与滚动回滚（H-P1-01 / BATCH-34）

> **架构边界（必须先确认）**：task_engine 的持久队列/台账为**单机单写者 SQLite**，本仓库不提供外部数据库。
> K8s 清单采用 **StatefulSet**（每个副本独立 PVC，`ReadWriteOnce`，禁止 `ReadWriteMany`/NFS/CIFS），
> 多副本模式要求启用 Redis 协调（`coordination.enabled=true`）并由协调层 leader/epoch fencing 约束单写者；
> 本地 SQLite 的 RPO/RTO 仍受 D-P0-01/DR-P0-01 边界约束。没有可用区感知 StorageClass 或真实多 AZ 集群时，
> **只能声明静态校验/干跑证据，不得声明已完成多 AZ 演练**。

### 8.1 清单渲染（镜像摘要固定）

```bash
export ENGINE=/opt/plugins/task_engine
export PY=/opt/plugins/env/bin/python
export PYTHONPATH=/opt/plugins
cd $ENGINE
# 从制品构建流水线取得真实镜像摘要（必须 sha256:<64位小写hex>，禁止可变 tag）
export IMAGE_DIGEST="sha256:<真实镜像摘要>"
# 渲染到忽略目录（不入库）；storage-class 必须可用区感知
$PY scripts/deploy/rollout_rollback.py render \
  --template scripts/deploy/k8s/task-engine.statefulset.template.json \
  --image-repository registry.example.com/task-engine \
  --image-digest "$IMAGE_DIGEST" \
  --storage-class zone-aware-standard \
  --namespace task-engine --replicas 3 --zone zone-a \
  --output task_io_logs/release/k8s-manifest.json
# 静态字段校验（不依赖 kubectl/集群）
$PY scripts/deploy/rollout_rollback.py validate \
  --manifest task_io_logs/release/k8s-manifest.json
```

通过标准：`render` 拒绝 tag-only/非法/全零摘要与 `<2` 副本、缺失可用区 StorageClass；`validate` 退出码 0。
清单强制包含：`topologySpreadConstraints`（zone + hostname，`DoNotSchedule`、`maxSkew=1`）、
required `podAntiAffinity`（hostname）、readiness `/ready` + liveness/startup `/health`、`minReadySeconds`、
`updateStrategy.rollingUpdate.maxUnavailable=1`、`task-engine/rollout-timeout-seconds=300` 与
`task-engine/rollback-timeout-seconds=180`、镜像 `repo@sha256:...` 与 `task-engine/image-digest` 注解一致、
`PodDisruptionBudget.maxUnavailable=1`、非 root/只读根文件系统/无 hostPath/hostNetwork、
敏感 env 仅 `secretKeyRef`、ConfigMap 中 `auth_token`/`redis_url` 仅 `env:`/`file:` 引用。

### 8.2 集群前置与 Secret（人工/外部）

- 创建外部 Secret（**不得**提交到仓库或写入清单；由 KMS/密钥管理系统或受控 `kubectl create secret generic` 注入）：
  `task-engine-secrets` 至少包含 `auth-token`（轮换用多行 token ring）与 `redis-url`（密码段由 secret 管理）。
- 校验条件：集群有 ≥3 个可用区/节点与可用区感知块存储；StorageClass 支持每 Pod 独立 RWO PVC；
  `kubectl` 与集群凭证由发布/运维负责人持有。无集群时不得跳过此步并声称完成多 AZ。
- 如集群可用，执行服务端干跑：`kubectl apply --dry-run=server -f task_io_logs/release/k8s-manifest.json`
  并记录版本、命名空间、输出（真实 CI/集群证据需回写台账）。

### 8.3 滚动发布与自动回滚

```bash
# 干跑（无集群/预检）：只做静态校验 + 计划命令记录，不触碰集群
$PY scripts/deploy/rollout_rollback.py rollout \
  --manifest task_io_logs/release/k8s-manifest.json \
  --expected-digest "$IMAGE_DIGEST" --dry-run \
  --evidence task_io_logs/release/rollout_rollback_dry_run.json
# 真实滚动（有集群）：超时/失败/摘要不符自动 undo 并在回滚超时内验证
$PY scripts/deploy/rollout_rollback.py rollout \
  --manifest task_io_logs/release/k8s-manifest.json \
  --expected-digest "$IMAGE_DIGEST" \
  --rollout-timeout 300 --rollback-timeout 180 \
  --evidence task_io_logs/release/rollout_evidence.json
# 独立手动回滚（同样有超时上限）
$PY scripts/deploy/rollout_rollback.py rollback \
  --namespace task-engine --kind statefulset --name task-engine \
  --timeout 180 --evidence task_io_logs/release/rollback_evidence.json
```

退出码：`0` 成功/干跑通过；`1` 校验/参数/apply/kubectl 缺失/证据写入失败；`2` 滚动失败（或超时、回滚失败）
但自动回滚成功；`3` 回滚也失败/超时（**必须人工介入**，不得视为成功）。
触发自动回滚的条件：`rollout status` 非零或超时、apply 后读取的容器镜像摘要与期望不完全一致；
回滚命令带 `--timeout=<rollback_timeout>s`，子进程超时上限额外收紧并由脚本强制终止。

### 8.4 本地干跑与真实集群演练步骤（边界声明）

1. **本地可执行（已完成）**：`$PY scripts/drill/rollout_rollback_dry_run.py` → 生成
   `task_io_logs/release/k8s-manifest.json`（样例摘要仅为静态校验合成，不代表真实镜像）与
   `task_io_logs/release/rollout_rollback_dry_run.json`（`cluster_touched=false`、`outcome=dry_run_only`、
   `drill.cluster_available=false`、`drill.real_cluster_validation=not_performed`）。
2. **真实集群工具链干跑**：上述 `kubectl apply --dry-run=server` + `kubectl auth can-i` 记录。
3. **真实滚动与失败回滚演练**（需集群）：先发布旧摘要，再发布新摘要；人为使新版本 readiness 失败或注入摘要不符，
   验证脚本自动 `rollout undo` 且回滚后 `/ready` 恢复 true；记录时间线、事件与证据。
4. **节点排空/PDB 演练**：`kubectl drain` 验证 PDB `maxUnavailable=1` 与反亲和下不会同时驱逐多个副本。
5. **多 AZ 验证**：检查 Pod 分布在不同 `topology.kubernetes.io/zone`，并记录 StorageClass 绑定拓扑；
   未执行前只写“静态校验/干跑完成”，不得写“完成多 AZ 演练”。

> 本地无 `kubectl`/真实集群，BATCH-34 仅交付并验证了渲染、静态校验、干跑证据与回滚执行器（假 kubectl 集成测试
> 覆盖成功/失败/超时/摘要不符/回滚失败路径）；真实集群执行与现场复核为人工/基础设施门禁。

---

## 验收汇总（部署当日填）

| 维度 | 项数 | PASS | FAIL | 负责人 |
|---|---|---|---|---|
| 代码与门禁 | 10 | | | |
| 启动与守护 | 7 | | | |
| 启动后验收 | 5 | | | |
| 监控与告警 | 5 | | | |
| 队列与磁盘 | 6 | | | |
| 安全 | 9 | | | |
| K8s/AZ 与回滚 | 5 | | | |
| 回滚 | 4 | | | |

> 任一项 FAIL 不得上线；`⚠️` 类项（依赖外部系统）当日现场执行并留证据。
