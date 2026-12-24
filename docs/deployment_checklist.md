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
| 1.2 | 全量测试 | `PYTHONPATH=/opt/plugins $PY -m pytest -q` | 0 failed（`redis not available` 的 skip 属正常） |
| 1.3 | 类型门禁（core 增量） | `$PY scripts/type_gate.py` | 退出码 0，无 `✗` 行 |
| 1.4 | 审计脚本类型 | `$PY -m mypy` | `Success: no issues found` |
| 1.5 | 语法编译 | `$PY -m compileall -q core network tasks run.py cli.py` | 无输出 |

> 类型门禁只卡"新增错误"：基线在 `scripts/type_baseline.json`。修掉历史错误后可 `python scripts/type_gate.py --update` 收紧。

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
| 3.2 | 就绪 | `curl -s 127.0.0.1:8765/ready` | `ready: true`，四项 checks 全 true |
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

> 队列只允许**单写者**（单机单进程）。不要把 SQLite 放到 NFS/共享盘。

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
