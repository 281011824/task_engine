# BATCH-39 测试验证报告

> 日期：2026-12-29
> 环境：`/opt/plugins/env/bin/python`（Python 3.10 虚拟环境）、真实 Redis 库 2（`TASK_ENGINE_TEST_REDIS_URL` / `AUDIT_REDIS_URL`）、`PYTHONPATH=/opt/plugins`
> 结论：全量质量门禁 **954 passed / 0 skipped**、Ruff lint 通过、**226 文件**格式通过、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件通过、依赖锁 21 包通过；常驻引擎 `/ready` 200 五项 true。

## 1. 验证命令与结果

### 1.1 全量质量门禁（停常驻引擎后执行）

```bash
PW=$(sed -n 's/^-a //p' ~/.rediscli)
cd /opt/plugins
PYTHONPATH=/opt/plugins \
TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
AUDIT_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
./env/bin/python task_engine/scripts/quality_gate.py
```

实测结果：

- pytest：**954 passed / 0 skipped**（97s）
- Ruff lint：`All checks passed!`
- Ruff format check：`226 files already formatted`
- `type_gate.py`（core）：`0 errors / 0 files`
- `type_gate.py --production`：`0 errors / 0 files (required 0)`
- audit mypy：`Success: no issues found in 8 source files`

### 1.2 定向回归（收尾新增用例）

```bash
cd /opt/plugins/task_engine
PW=$(sed -n 's/^-a //p' ~/.rediscli)
PYTHONPATH=/opt/plugins \
TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
AUDIT_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
/opt/plugins/env/bin/python -m pytest -q \
  tests/test_messaging_batch39.py tests/test_observability.py tests/test_job_runner_pool.py
```

实测结果：**39 passed**（无 skip）。

### 1.3 依赖锁与发布就绪材料

```bash
cd /opt/plugins/task_engine
/opt/plugins/env/bin/python scripts/dependency_lock.py --check --check-installed
/opt/plugins/env/bin/python scripts/drill/go_readiness.py --json
```

- 依赖锁：`依赖锁校验通过（含环境一致性）：21 个包，全部精确版本且带 sha256 哈希`
- `go_readiness.py --json`：`ready=true`、`blockers=[]`（仅表示材料齐备，不代表已 GO）

## 2. 测试覆盖矩阵（核心场景 + 边界条件）

| 领域 | 测试文件 / 用例 | 覆盖内容 | 结果 |
|---|---|---|---|
| 关键业务可靠链路 | `test_messaging_batch39.py::test_critical_business_topics_force_reliable_redis`、`test_is_critical_topic_prefix_boundaries`（14 参数） | `trading.*`/`trade.*`/`order.*`/`orders.*`/`command.*`/`commands.*` 前缀边界、`task_engine.run_requests` 精确匹配、非关键主题不误判；Router/`create_bus` 拒绝 realtime | 通过 |
| 配置与覆盖拒绝 | `test_config_rejects_lossy_critical_topic_and_persist_override`、`test_critical_topic_missing_guarantee_and_override_edges` | 缺省 guarantee 默认 realtime 拒绝、backend=nng 拒绝、初始 overrides 降级拒绝、`stage_override` 拒绝、`persist_override` 合法 auto 通过 | 通过 |
| SLA 声明 | `test_delivery_sla_declares_lossy_and_reliable_semantics` | RELIABLE：at-least-once/不允许丢失/消费方幂等/跨重试顺序不保证；REALTIME：允许丢失、无序；路由决策 `delivery_sla` 暴露 | 通过 |
| Outbox 生产者示例 | `test_outbox_publisher_persists_then_flushes_and_fails_loud`、`test_outbox_publisher_validates_batch_and_limit_boundaries`、`test_outbox_dead_letters_after_max_attempts_and_requires_explicit_reset`、`test_outbox_mark_sent_race_fails_loud` | 重复 message_id 不覆盖；`max_batch`/`limit` bool/非法/越界抛 `ValueError`；发布失败逐条可见并退避；达到 max_attempts 进 dead；dead 不自动复活、显式 reset 后成功；`mark_sent` 竞态抛 `MessagingError` | 通过 |
| 非关键丢失链路 | `test_messaging_config_rejects_unknown_backend_and_allows_lossy_channel` | 非关键 realtime 路由 NNG 允许；未知 backend fail-loud | 通过 |
| 结构化日志与脱敏 | `test_structured_formatter_binds_request_id_and_redacts_fields`、`test_structured_formatter_redacts_exception_and_message_text`、`test_text_formatter_includes_context_fields` | JSON 字段/上下文、敏感 key/nested/Bearer/KV 脱敏、异常文本与 message 脱敏、文本格式上下文 | 通过 |
| request-id 边界与上下文 | `test_normalize_request_id_boundaries_and_nested_context_restore` | 合法 ID 保留；空/非法字符/超长/换行生成 32 位 hex；嵌套上下文恢复外层 trace | 通过 |
| HTTP API/健康端点集成 | `test_http_echoes_request_id_and_logs_structured_response`、`test_run_propagates_request_id_to_durable_job`、`test_health_echoes_request_id_and_logs_structured_access` | 真实 HTTP socket：响应头回显/自动生成/非法 header 规范化；API 与 health 结构化访问日志 `method/path/status/remote/request_id/trace_id`；`/api/v1/run` 响应与 Job 表持久化 request_id | 通过 |
| Job/迁移/线程池 | `test_job_runner_binds_request_id_from_job`、`test_job_queue_migrates_legacy_jobs_table_with_request_id`、`test_job_runner_uses_reusable_bounded_pool` | JobRunner 执行上下文 request_id；旧 `jobs` 表自动补 `request_id` 列并兼容旧行；空 request_id 返回空串；固定有界池复用/状态 | 通过 |
| 协调层可见告警 | `test_coordination_failures_emit_warning_logs` | Agent `report_observed`/`report_absent`、Leader 列表失败改为 WARNING 且保留返回语义 | 通过 |
| 告警规则/部署清单 | `test_alerts_example_contains_batch39_slo_rules`、`test_alerts_example_has_12_structurally_complete_rules` | 12 条唯一告警名、无 tab、每条含 expr/for/severity/summary/runbook、表达式为 `up` 或 `task_*` 指标；部署清单 §4.6–4.8 与关键规则名存在 | 通过 |

## 3. 真实运行验证（常驻引擎）

启动命令：`/opt/plugins/env/bin/python cli.py run --http-port 8765 --api-port 8766 --daemon`

验证记录（2026-12-29）：

1. `GET /ready`（带 `X-Request-ID: batch39-report-ready`）：
   - HTTP `200`，响应头 `X-Request-ID: batch39-report-ready`
   - 响应体：`{"ready": true, "checks": {"process": true, "services": true, "nng": true, "redis": true, "job_runner": true}}`
   - `task_io_logs/task_engine_8765.log` 对应 JSON 行：`message=health request`、`method=GET`、`path=/ready`、`status=200`、`remote=127.0.0.1`、`request_id=batch39-report-ready`、`trace_id=batch39-report-ready`
2. `GET /api/v1/services`（带 `X-Request-ID: batch39-report-api`）：
   - HTTP `200`，响应头回显 `X-Request-ID: batch39-report-api`
   - 日志 JSON 行含 `message=api request`、`method=GET`、`path=/api/v1/services`、`status=200`、`request_id`、`trace_id`
3. `GET /api/v1/workers`：JobRunner 池 `max_workers=8, workers=8, alive_workers=8, started=true, closed=false`
4. 依赖锁与 `go_readiness.py` 见 §1.3。

## 4. 调试与失败记录

- 定向测试首轮 1 处失败：`test_critical_topic_missing_guarantee_and_override_edges` 断言正则 `关键业务通道强制` 与 `read_config` 实际错误文案“关键业务通道 backend 只能是 auto/redis”不一致；此为实现文案差异导致的测试断言错误，修正为匹配“关键业务通道”后通过（未放宽实现校验，未删减断言）。
- 环境限制（未伪造）：本机无 PyYAML、无 `promtool`、无 `ruby`，因此未执行外部 YAML 语法/`promtool check rules`；以 12 条规则结构完整性测试覆盖字段、唯一性、缩进/无 tab、表达式指标前缀；部署清单仍保留人工 `promtool check rules` 验收项。

## 5. 残余测试/验证边界

- 真实 CI（同 commit）、真实集群多 AZ/回滚/PDB、掉电注入、WORM/销毁审批现场证据、NNG 边界现场核查仍 `BLOCKED-EXTERNAL`；
- 告警阈值业务合理性需交易/可观测负责人评审；
- 当前收尾增量未提交，制品仍绑定 BATCH-38 `3091a786a207`；授权提交后需按 `docs/BATCH40_ROADMAP.md` 阶段 0 重跑冻结与验真；
- 整体仍 **NO-GO**。
