# task_engine 生产上线检查清单（单机）

> 适用：`/opt/plugins/task_engine`，Python 3.10+，单机单写者部署。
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
| 1.8 | 制品/配置冻结（干净提交后） | `$PY scripts/freeze_artifact.py`；部署前 `$PY scripts/freeze_artifact.py --verify task_io_logs/release/artifact.json` | 干净工作树生成清单与确定性 digest；`--verify` 通过；脏工作树必须拒绝（exit 1） |

> core 基线已收紧为 `scripts/type_baseline.json = {}`，不得用 `--update` 接纳新错误。生产包由 `type_gate.py --production` 强制 0 错误、不设 baseline；不得把 core/生产类型清零写成“已完成唯一制品绑定”。`freeze_artifact.py` 不落盘 token/密码等敏感值，只记录哈希与脱敏视图；当前仓库工作树未干净时不得生成实际制品清单，锁依赖/SBOM/签名仍由 `R-P1-01` 跟踪。
>
> 合并/发布还必须取得 `audit-gate` workflow 的真实运行证据：`quality`、`gate_perf` 与聚合 `Required quality gate` 均为 success。workflow 只监听 PR 和手动 dispatch，推送 main 不等于 CI 已通过；required 设置和当前状态按 [`financial-production-guidance.md`](financial-production-guidance.md) 复核。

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
| 4.3 | 关键指标存在 | `curl -s 127.0.0.1:8765/metrics \| grep -E "task_ready\|task_queue_jobs\|task_worker_count"` | 三族都有 |
| 4.4 | 告警可触发 | 停引擎 3 分钟 | `TaskEngineDown` 进入 firing |
| 4.5 | 就绪告警 | 停掉一个关键任务（`POST /api/v1/services/<name>/stop`） | `TaskEngineNotReady`（若影响 ready） |

必配告警（规则文件已给）：`TaskEngineDown`、`TaskEngineNotReady`、`TaskQueueBacklog`、
`TaskDeadLetterGrowing`、`TaskExternalLost`、`TaskWorkerRestarting`。

---

## 5. 队列、磁盘与日志

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 5.1 | 队列容量已生效 | 启动日志 grep `max_queue` | 与 `jobs.max_queue` 一致（默认 100000） |
| 5.2 | 背压可观测 | 灌满后 `POST /api/v1/run` | 429 `job queue is full`（不是 503） |
| 5.3 | 死信可见 | `curl -s "127.0.0.1:8766/api/v1/jobs?status=dead&limit=5"` | 结构与告警里一致 |
| 5.4 | SQLite 维护 | `$PY scripts/db_maintenance.py --job-db ... --history-db ... --backup-dir /var/backups/task-engine --keep 7` | 退出码 0，生成备份 |
| 5.5 | 日志轮转 | `grep log_max_bytes config/engine.json` | 非 0；`/var/log/task-engine` 不无限增长 |
| 5.6 | 磁盘水位 | `df -h /var/lib/task-engine` | 使用率 < 80% |
| 5.7 | 掉电语义已告知 | 见下方「掉电与重启语义」 | 负责人确认接受 RPO 定档（D-P0-01） |

> 队列只允许**单写者**（单机单进程）。不要把 SQLite 放到 NFS/共享盘。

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
- **自愈有上限**：进程隔离服务连续崩溃达到 `max_restarts`（默认 5，指数退避约 1 分钟耗尽）
  后停止自愈，`/ready` 转 0、`TaskServiceDead` 告警触发；需人工
  `POST /api/v1/services/<name>/restart` 或先排查崩溃原因。
- **浸泡建议**：上线首周做一次 4 小时浸泡，观察 RSS / fd / `jobs.db` 是否单调增长
  （24 分钟压测已验证线程/异步/隔离/背压/崩溃自愈，未覆盖长时间资源漂移）。

---

## 6. 安全

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 6.1 | 监听地址 | `ss -ltnp \| grep -E ":(8765\|8766)"` | 默认仅 `127.0.0.1` |
| 6.2 | 非回环必须带 token | 启动日志 | 空 token + 非回环 → 进程拒绝绑定并报错 |
| 6.3 | token 不进命令行 | `ps -ef \| grep task_engine` | 不含 token；放 `config/engine.json`（权限 640） |
| 6.4 | 配置文件权限 | `ls -l config/engine.json` | `-rw-r-----`，属主为运行用户 |
| 6.5 | 敏感端点鉴权 | 非回环时 `curl -s -o /dev/null -w '%{http_code}' 127.0.0.1:8765/metrics` | 无 token 返回 401 |

---

## 7. 回滚

| # | 检查项 | 命令 | 通过标准 |
|---|---|---|---|
| 7.1 | 记录当前版本 | `git describe --always --dirty` | 与 `/status` 的 `engine.commit` 一致 |
| 7.2 | 回滚到上一版本 | `git checkout <上一 commit> && sudo systemctl restart task-engine` | `/ready` 恢复 true |
| 7.3 | 队列兼容 | 回滚后 `GET /api/v1/jobs?limit=5` | schema 自动迁移，无报错 |
| 7.4 | 回滚触发阈值 | 文档化：`task_ready=0` 或 `error_count` 持续增长 5 分钟 → 立即回滚 | 有人签字确认阈值 |
| 7.5 | 重启前在途任务已确认 | `curl -s "127.0.0.1:8766/api/v1/jobs?status=running"` | 记录在途数；>0 时确认业务幂等可重跑 |

---

## 验收汇总（部署当日填）

| 维度 | 项数 | PASS | FAIL | 负责人 |
|---|---|---|---|---|
| 代码与门禁 | 5 | | | |
| 启动与守护 | 7 | | | |
| 启动后验收 | 5 | | | |
| 监控与告警 | 5 | | | |
| 队列与磁盘 | 6 | | | |
| 安全 | 5 | | | |
| 回滚 | 4 | | | |

> 任一项 FAIL 不得上线；`⚠️` 类项（依赖外部系统）当日现场执行并留证据。
