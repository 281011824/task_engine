# 控制面 HTTP 端点契约矩阵（M02-T1 / BATCH-47）

> 范围：`network/http/api_handler.py`、`api_routes.py`、`api_server.py`、`health.py`、`network/messaging/extension.py`。
> 口径：21 个核心控制面端点逐项覆盖方法、路径、鉴权、RBAC 动作、审批、审计、限流、成功/错误状态码、响应 schema 与契约测试；其余扩展/辅助端点列于附录并由既有回归覆盖。
> 通用约定：
> - 鉴权：`server.auth_token` 为空串时仅回环开发放宽；非空时支持换行分隔最多 8 个 token 的 ring（恒时比较），`X-API-Token` 或 `Authorization: Bearer`。
> - RBAC/审批/审计：注入 `SecurityGate` 时由 `_guard()` 统一执行；未知 token → 401，角色不足/审批缺失或无效 → 403 并写 `denied` 审计，允许写操作写 `allowed` 审计（GET 读审计按 `audit_reads` 开关，面板轮询豁免）。
> - 限流：按客户端 IP 统计认证失败，达到阈值后锁定期内返回 429 + `Retry-After`；单请求并发预算过载返回 503 + `Retry-After`（有界 server 层）。
> - request-id：所有 JSON/文本响应回显 `X-Request-ID`（未提供时生成 32 位十六进制），并写入结构化访问日志的 `request_id/trace_id/method/path/status`。
> - 错误体统一为 `{"error": "...", ...}`；内容类型 `application/json; charset=utf-8`。

## 1. 21 个核心端点

| # | 方法 | 路径 | 鉴权 | RBAC 动作 | 审批 | 审计 | 限流 | 成功码与 schema | 错误码 | 契约测试 |
|---|---|---|---|---|---|---|---|---|---|---|
| E01 | GET | `/api/v1`（含 `/api`、`/api/v1/`） | 公开 | — | 否 | 否 | 认证失败 IP 限速 | 200 `{version:"v1", endpoints:[{method,path,desc}]}` | 404 `{error,path}` | `test_e01_root_discovery` |
| E02 | GET | `/api/v1/services` | token / `task:read` | `task:read` | 否 | 允许读（受 `audit_reads` 控制） | 429 认证锁定 | 200 `{services:[{name,alive,snapshot,last_result}],count}` | 401/403/429 | `test_e02_list_services` |
| E03 | GET | `/api/v1/services/{name}` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{name,alive,snapshot,last_result}` | 401/403/404 `{error:"service not found",name}` | `test_e03_service_detail` |
| E04 | POST | `/api/v1/services` | token / `task:create` | `task:create` | 否 | allowed / denied | 429 / 503 | 201 `{status:"started",name,class,isolation,source,services_count}` | 400 参数错误 / 401 / 403 / 409 `service already exists` / 429 / 503 | `test_e04_create_service` |
| E05 | POST | `/api/v1/services/{name}/pause` | token / `service:pause` | `service:pause` | 否 | allowed / denied | 429 | 200 `{status:"paused",name,snapshot}` | 401/403/404 | `test_e05_pause_service` |
| E06 | POST | `/api/v1/services/{name}/resume` | token / `service:resume` | `service:resume` | 否 | allowed / denied | 429 | 200 `{status:"running",name,snapshot}` | 401/403/404 | `test_e06_resume_service` |
| E07 | POST | `/api/v1/services/{name}/terminate` | token / `service:terminate` | `service:terminate` | **是**（双人） | allowed / denied | 429 | 200 `{status:"terminated",name}` | 401/403（含缺审批）/404/409 `stop_timeout` | `test_e07_terminate_service` |
| E08 | POST | `/api/v1/services/{name}/restart` | token / `service:restart` | `service:restart` | 否 | allowed / denied | 429 | 200 `{name,ok:true,message}` | 401/403（回调不可用或角色不足）/400 `ok:false`/500 回调异常 | `test_e08_restart_service` |
| E09 | DELETE | `/api/v1/services/{name}` | token / `service:terminate` | `service:terminate` | **是**（双人） | allowed / denied | 429 | 200 `{status:"stopped_and_removed",name,services_count}` | 401/403/404/409 `stop_timeout` | `test_e09_delete_service` |
| E10 | POST | `/api/v1/run` | token / `task:run` | `task:run` | 否 | allowed / denied | 429（认证/队列满/待处理满） | 202 `{task_id,status,label,request_id,hint}`（持久队列另含 `durable:true`） | 400 `invalid class_path`/`need 'service' or 'class'`/非法 JSON/401/403/429 `job queue is full`/`too many pending tasks`/503 | `test_e10_run_once` |
| E11 | GET | `/api/v1/run/{task_id}` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 任务结果条目 `{task_id,status,...}` | 401/403/404 `{error:"task not found",task_id}` | `test_e11_run_result` |
| E12 | GET | `/api/v1/jobs` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{jobs,count,pending,runner_pool?,runner_timeout?}` | 400 `limit` 非整数 / 401/403 / 404 `job queue not enabled` | `test_e12_list_jobs` |
| E13 | POST | `/api/v1/jobs/{id}/retry` | token / `task:read`→`task:run` | 映射为 `task:run`（写） | 否 | allowed / denied | 429 | 200 `{task_id,status:"pending",requeued:true}` | 400 `job id required`/401/403/404 `job queue not enabled`/409 `job is not in dead state` | `test_e13_job_retry` |
| E14 | POST | `/api/v1/jobs/{id}/priority` | token / `task:run` | `task:run` | 否 | allowed / denied | 429 | 200 `{task_id,status:"pending",level,priority,updated:true}` | 400 `need 'level' or 'priority'`/`use either...`/`priority must be an integer`/401/403/404/409 `job is not pending` | `test_e14_job_priority` |
| E15 | GET | `/api/v1/workers` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{enabled,count,workers,hint?,job_runner_pool?,job_runner_timeout?}` | 401/403/429 | `test_e15_workers_view` |
| E16 | GET | `/api/v1/history` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{enabled,service,count,stats,runs}`（未启用 `{enabled:false,service,runs:[],hint}`） | 400 `limit must be integer` / `limit out of range [1, 500]` / 401/403/503 `history unavailable` | `test_e16_history_query` |
| E17 | GET | `/api/v1/task-types` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{task_types,stats,source:"hot_registry"}` 或 `{task_types,modules,source:"reflection"}` | 401/403/429 | `test_e17_task_types` |
| E18 | GET | `/api/v1/tasks` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 `{tasks,count,external,external_count}` | 401/403/404 `task_manager not configured`（无外部任务时） | `test_e18_tasks_list` |
| E19 | GET | `/api/v1/tasks/{id}` | token / `task:read` | `task:read` | 否 | 允许读 | 429 | 200 任务对象（`task_id` 等字段由 TaskManager 返回） | 401/403/404 `task not found` 或 `task_manager not configured` | `test_e19_task_detail` |
| E20 | GET | `/api/v1/audit` | token / `audit:read` | `audit:read`（最低 approver） | 否 | 读取审计本身不重复写读审计 | 429 | 200 `{events:[...],stats:{chain_intact,...}}` | 401/403/429 / 501 `security gate not configured` | `test_e20_audit_query` |
| E21 | POST | `/api/v1/discover` | token / `config:write` | `config:write` | 否 | allowed / denied | 429 | 200 `{status:"ok",diff,stats}` | 401/403/429 / 501 `hot registry not enabled` | `test_e21_discover` |

跨界回归覆盖（所有受保护端点共享）：
- 未带/错误 token → 401 且回显 `X-Request-ID`：`test_protected_endpoints_require_token`；
- 认证失败达到阈值 → 429 + `Retry-After`、锁定期后恢复：`test_auth_failure_lockout_429` / 既有 `tests/test_http_peak_slo.py`；
- 有界并发预算过载 → 503 + `Retry-After`：既有 `tests/test_http_peak_slo.py`；队列满 → 429：既有 `tests/test_api_services.py::test_run_maps_queue_full_to_429`；
- RBAC 拒绝/审批缺失 → 403 + 审计 denied：`test_viewer_write_denied_and_audited` / 既有 `tests/test_security_api_gate.py`。

## 2. 辅助与扩展端点（同受 `_guard()` 保护，由既有回归覆盖）

| 方法 | 路径 | RBAC 动作 | 说明 / 既有测试 |
|---|---|---|---|
| GET | `/panel`、`/panel/` | `task:read` | 单文件面板 HTML；`tests/test_panel.py::test_panel_page_is_served` |
| GET | `/api/v1/panel/state` | `task:read` | 面板聚合状态（读审计豁免）；`tests/test_panel.py` |
| GET | `/api/v1/config`、`/api/v1/config/tasks/{name}` | `task:read` | 脱敏配置视图（不回显 secret）；`tests/test_panel.py::test_config_endpoints_never_echo_secrets` |
| POST | `/api/v1/config/tasks/{name}` | `config:write` | 保存任务配置；`tests/test_panel.py` |
| DELETE | `/api/v1/config/tasks/{name}` | `task:delete`（高风险，审批） | 删除任务配置；`tests/test_security_rbac_approval.py` |
| POST | `/api/v1/engine/stop`、`/api/v1/engine/restart` | `engine:stop` / `engine:restart`（admin，高风险审批） | 202 `{status:"accepted",action}`；`tests/test_security_api_gate.py` |
| POST | `/api/v1/discover` | `config:write` | 见 E21 |
| GET/POST/DELETE | `/api/v1/external/tasks`、`/{id}`、`/{id}/heartbeat`、`/{id}/commands`、`/{id}/commands/{cid}`、`/{id}/commands/{cid}/ack`、`/{id}/pause|resume|terminate|stop` | `external:register` / `external:control` / `external:ack` / `external:delete`（审批） | 外部任务租约与指令生命周期；`tests/test_security_api_gate.py::test_external_command_lifecycle_is_audited`、`tests/test_external.py` |
| GET/POST | `/api/v1/messaging`、`/api/v1/messaging/channels...`、`/messaging` | `task:read` / `setting:write` | 消息扩展路由（`Extension` 路由表），同一 `_guard()` 鉴权前置；`tests/test_messaging_api.py`、`tests/test_protocol_gray_integration.py` |

## 3. 验证与边界

- 定向：`PYTHONPATH=/opt/plugins ./env/bin/python -m pytest -q tests/test_api_endpoint_matrix.py tests/test_api_contract.py tests/test_security_api_gate.py tests/test_api_services.py`；
- 全量：受控带口令 Redis 下 `quality_gate.py`（0 skip）；
- 本矩阵为契约快照，不新增业务语义；鉴权/审批/限流阈值变更必须同步更新本表与测试。
