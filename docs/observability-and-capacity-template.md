# 结构化观测与容量规划模板（M-05 / M09）

> 日期：2026-12-29
> 状态：`CLOSED-PENDING-REVIEW`（本地模板与映射已落地；真实 promtool、12 条告警真实触发、真实 4h soak 与 Grafana/Prometheus 看板部署归 M12 `BLOCKED-EXTERNAL`）
> 真源：`common/logging_utils.py`、`common/redaction.py`、`network/http/health.py`、`run.py`、`business/trading/order_stream.py`、`scripts/deploy/alerts.yml.example`

## 1. 统一日志字段

生产默认输出单行 JSON（`TASK_ENGINE_LOG_FORMAT=text` 可切文本格式，仍保留 `request_id/trace_id` 与扩展字段）。

### 1.1 必填字段（与 `StructuredFormatter` 一致）

| 字段 | 类型 | 来源 | 说明 |
|---|---|---|---|
| `asctime` | string | 日志事件 UTC 时间（毫秒精度 ISO） | 由 formatter 生成，不接受调用方伪造 |
| `level` | string | `record.levelname` | DEBUG/INFO/WARNING/ERROR/CRITICAL |
| `logger` | string | `record.name` | 统一 `task_engine.*` 命名空间 |
| `thread` | string | `record.threadName` | 线程名；跨进程任务由子进程日志各自输出 |
| `request_id` | string | `contextvars` / `record.request_id` | HTTP 入口透传或生成 32 位十六进制；缺失为空串 |
| `trace_id` | string | `contextvars` / `record.trace_id` | 跨消息/任务传递；缺失为空串 |
| `message` | string | `redact_text(record.getMessage())` | 已脱敏 |

异常时追加 `exception`（已脱敏 traceback）；`stack_info` 存在时追加 `stack`（已脱敏）。
扩展字段通过 `extra={...}` 传入，键按 `sort_keys=True` 输出；与必填字段同名的扩展不会覆盖必填字段。

### 1.2 模块扩展字段建议

| 模块 | 字段 | 说明 |
|---|---|---|
| HTTP 控制面 / 健康端点 | `method`、`path`、`status`、`remote`、`duration_ms`（已有字段以代码实际输出为准） | 访问日志与业务日志共用 `request_id` 关联 |
| 任务执行 / 消费 | `task_name`、`job_id`、`topic`、`consumer_group`、`stream` | 不记录消息正文中的敏感业务数据 |
| 协调 / 租约 | `instance_id`、`leader_epoch`、`operation` | 失败必须 `WARNING/ERROR` 且带 `exc_info=True` |
| 演练/发布脚本 | `evidence_path`、`sha256`、`step` | 不打印私钥、token、连接串口令 |

### 1.3 禁止记录的字段与脱敏

- 禁止出现：`Authorization`/`Cookie`/`X-API-Token` 明文、`token`、`password`、`secret`、私钥内容、完整 Redis/NNG 连接串口令、数据库口令、交易账户/持仓等敏感业务明文。
- 复用 `common.redaction`：`redact` / `redact_text` / `redact_headers` / `REDACTED`（替换为 `***`）；键判定由 `is_sensitive_key` 负责。
- 异常文本与 stack 同样经过 `redact_text`，不得因为“只在 debug 打印”绕过脱敏。
- 上下文缺失时显式输出空串（不是省略字段），排查时按 `request_id` / `job_id` 反查；**不得**在缺失时编造随机 ID 掩盖链路断裂。

## 2. 指标字典与告警映射（`alerts.yml.example` 12 条）

| # | 告警规则 | 指标表达式 | 指标类型/标签 | 采集来源（代码位置） | 映射状态 |
|---|---|---|---|---|---|
| 1 | `TaskEngineDown` | `up{job="task-engine"} == 0` | Prometheus `up` gauge | Prometheus 抓取 `prometheus.yml.example` | 已映射（抓取侧） |
| 2 | `TaskEngineNotReady` | `task_ready == 0` | gauge | `network/http/health.py` `/ready` 汇总 | 已映射 |
| 3 | `TaskServiceDead` | `min by (job) (task_service_alive) == 0` | gauge `{name}` | `network/http/health.py` 按服务渲染 | 已映射 |
| 4 | `TaskQueueBacklog` | `task_queue_jobs{status="pending"} > 5000` | gauge `{status}` | `run.py` 持久队列快照 | 已映射 |
| 5 | `TaskDeadLetterGrowing` | `increase(task_queue_jobs{status="dead"}[15m]) > 0` | gauge `{status}` 按 15m 变化 | `run.py` 持久队列 `dead` 计数 | 已映射（需确保 dead 状态持续暴露） |
| 6 | `TaskExternalLost` | `task_external_lost > 0` | gauge | `run.py` 外部任务租约快照 `lost` | 已映射 |
| 7 | `TaskWorkerRestarting` | `increase(task_worker_restarts_total[10m]) > 3` | counter | `run.py` Worker 状态 `restart_total` | 已映射 |
| 8 | `TaskOrderStreamUnavailable` | `task_trading_order_stream_up == 0` | gauge `{stream}` | `business/trading/order_stream.py` 经 `Extension.metrics()` 汇聚 | 已映射 |
| 9 | `TaskOrderStreamCritical` | `task_trading_order_stream_alert{level="critical"} > 0` | gauge `{level,stream}` | 同上 | 已映射 |
| 10 | `TaskOrderStreamWarning` | `task_trading_order_stream_alert{level="warning"} > 0` | gauge `{level,stream}` | 同上 | 已映射 |
| 11 | `TaskControlApiShedding` | `increase(task_http_requests_rejected_total[5m]) > 0` | counter | `run.py` 控制面有界 server `budget_stats()` | 已映射 |
| 12 | `TaskControlAuthThrottled` | `increase(task_http_auth_throttled_total[5m]) > 20` | counter | `run.py` 控制面认证失败限速统计 | 已映射 |

其他基础指标（部署清单 4.3 使用）：`task_run_total{name}`、`task_errors_total{name}`、`task_paused_gauge{name}`、`task_worker_count`、`task_health_requests_rejected_total`。

Secret 轮换观测指标（Q-P3-01，部署清单 4.3/6.22，无 label、不含明文）：

| 指标 | 类型 | 来源 | 说明 |
|---|---|---|---|
| `task_secret_rotation_attempts_total` | counter | `core/security/secrets.py` 经 `run.py::_engine_metrics` | 配置/RBAC token/鉴权 ring 解析激活尝试次数 |
| `task_secret_rotation_success_total` | counter | 同上 | 解析激活成功次数 |
| `task_secret_rotation_failures_total` | counter | 同上 | 解析激活失败次数（fail-closed） |
| `task_auth_old_token_rejected_total` | counter | `network/http/api_handler.py`、`health.py` 经 `_engine_metrics` | token 不在当前 ring 时返回 401 的拒绝次数（含退役旧 token） |

### 2.1 明确缺口（不得模糊描述为“已覆盖”）

- **真实 Grafana/Prometheus 看板未部署/未入库**：当前仅提供 Prometheus 抓取与告警模板，真实看板部署、数据源连通和告警路由归 M12 `BLOCKED-EXTERNAL`。
- **告警阈值尚未由业务/交易/可观测负责人签字**：`alerts.yml.example` 阈值为草案（`thresholds_status` 语义），需在 M12 Wave 4 签核；不得为消警放宽阈值。
- **`promtool check rules` 与 12 条告警真实触发**：本机未安装/未执行真实 promtool 与 firing 演练，只有结构校验（`scripts/validate_alerts.py`）与契约测试；真实执行归 M12 E8。
- **4h soak / 真实 Redis 重启 / 真实集群容量基线**：本地仅有 smoke 与短跑证据，`scripts/capacity_report.py` 对 `full_4h_soak_executed=false` 会显式标为 `smoke（非 4h）` 并返回非零；真实 4h 证据归 M12 E6/E7。

## 3. 容量规划模板

### 3.1 输入（每项必须给出实测/估算来源，不得留空或填样例）

| 输入项 | 单位 | 当前证据/配置来源 | 填写 |
|---|---|---|---|
| 峰值 QPS（HTTP 控制面） | req/s | `task_io_logs/drill/http_peak_slo.json` | ______ |
| 任务吞吐（消息/秒） | msg/s | `task_io_logs/drill/capacity.json` | ______ |
| 队列峰值与 pending 水位 | 条 | `task_queue_jobs{status}` / `config/capacity_baseline.json` | ______ |
| 终态 job 日增与保留窗口 | 条/天、天 | `scripts/job_retention_archive.py --dry-run` | ______ |
| WAL/DB 水位与增长速率 | MiB、MiB/天 | `job_db` 与归档容量评估 | ______ |
| Redis 内存与 Stream 深度/PENDING | MiB、条 | 订单流与消息链路指标 | ______ |
| 日志/审计/证据保留 | 天、GiB | `docs/deployment_checklist.md` §5 与审计留存策略 | ______ |
| 磁盘余量与告警线 | GiB / % | `cli.py doctor` 磁盘检查与部署监控 | ______ |
| soak profile 与时长 | 小时 | `scripts/drill/jobqueue_soak.py` 输出 | ______ |

### 3.2 估算方法与阈值来源

1. 阈值基线以 `config/capacity_baseline.json` 为准；阈值变更必须走人工评审并记录理由，禁止为通过门禁而调松。
2. 按“峰值 × 安全系数（默认 1.5，写明依据）”估算 CPU/内存/磁盘/Redis 容量，并给出单实例与多 AZ 副本数。
3. 终态 job 清理与归档先 `--dry-run` 校准日增，再决定保留窗口；pending/running 永不清理。
4. 用 `python scripts/capacity_report.py --input-dir /opt/plugins/task_io_logs --output <json> --markdown <md>` 汇总本地证据；报告 `ok=false` 时必须逐条处理 `errors/gaps`，不得手工改成通过。

### 3.3 触发升级路径

| 条件 | 动作 | 责任角色（留空待签） |
|---|---|---|
| 任一容量项超过基线 80% | 当班复核并记录趋势；24h 内给出扩容/限流方案 | ______ |
| 超过基线 100% 或连续两次告警 firing | 升级至平台/运维负责人；必要时降载/暂停非关键任务 | ______ |
| `doctor` 磁盘/端口/Redis 检查 FAIL | 阻止上线或立即止损；修复后重新执行 `cli.py doctor` | ______ |
| 容量报告出现 `soak:not_full_4h` 或 `real_cluster_validation=not_performed` | 只能作为本地参考，禁止作为生产容量准入；安排 M12 真实演练 | ______ |

## 4. 评审栏（人工填写，AI 不代签）

| 评审对象 | 责任角色 | 评审人 | 日期 | 结论（通过/整改/延期） | 遗留项 |
|---|---|---|---|---|---|
| 日志字段与脱敏规则 | 可观测/安全负责人 | ______ | ______ | ______ | ______ |
| 12 条指标映射与缺口 | 可观测/交易负责人 | ______ | ______ | ______ | ______ |
| 容量基线与告警阈值 | 平台/业务负责人 | ______ | ______ | ______ | ______ |

> 整体准入结论保持 **NO-GO**，直到 M12 外部证据与人工签核闭环。
