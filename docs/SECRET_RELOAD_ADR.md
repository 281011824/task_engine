# ADR：Secret 轮换采用滚动重启 SOP，不做无界 SIGHUP 热加载（Q-P3-01 / BATCH-47）

- 状态：Accepted（本地落地；真实集群/真实密钥系统演练仍归 M12 `BLOCKED-EXTERNAL`）
- 日期：2026-12-29
- 关联：`docs/financial-production-guidance.md` §0.2/Q-P3-01、`docs/deployment_checklist.md` §6.8/§6.22、`core/security/secrets.py`、`run.py`、`network/http/api_server.py`、`network/http/health.py`、`tests/test_secret_rotation_q_p3_01.py`

## 1. 背景与问题

控制面 secret（`server.auth_token`、`coordination.redis_url`、RBAC `tokens` 引用）通过
`env:NAME` / `file:PATH` 在启动时解析；token ring 支持最多 8 个 token 恒时比较，用于双 token
灰度。当前没有 SIGHUP/运行期热加载：运行中直接重读文件会引入部分失败、半更新 ring、审计缺失、
旧 token 何时失效不可判定等风险。

## 2. 决策

**采用「双 token 重叠窗口 + 逐实例滚动重启」SOP；显式拒绝无界 SIGHUP 热加载。**

- 不新增 `SIGHUP` 重载处理器，不允许运行期静默替换 secret/ring；
- 新 secret 仅在进程启动路径解析、校验并原子生效（失败即 fail-closed，启动退出码非 0）；
- 轮换过程通过不可变指标与审计事件留痕，不允许在指标 label、审计 detail、错误文本、日志中
  出现 token/secret 明文；
- 旧 token 在重叠窗口内仍可用；移出 ring 并滚动重启后，请求以 401 拒绝并计入指标/审计。

理由：滚动重启边界清晰、可回滚、失败可见，且与现有单机单写者 SQLite/进程模型和 K8s
`maxUnavailable=1` 滚动策略一致；SIGHUP 热加载的收益不足以抵消“半更新/静默失败”的风险。

## 3. 标准操作步骤（Rolling Restart SOP）

### 3.1 前置检查（双人复核）

1. 记录当前健康与版本：`curl -s 127.0.0.1:8765/ready` 五项全 true；记录当前 commit/制品；
2. 记录在途队列：`GET /api/v1/jobs?status=running`，在途 >0 时确认业务幂等可重跑或等待排空；
3. 备份当前 `engine.json`/`rbac.json` 与 secret 文件（脱敏归档，勿复制明文到工单/日志）；
4. 校验新 secret 文件权限：仅 `0600`/`0640`，非空、≤64KB；env 变量非空白；
5. 确认新旧 token 属于同一主体/允许角色，ring 总数 ≤8，无重复 token。

### 3.2 阶段 A：重叠窗口（旧 + 新 token 并存）

1. 更新 secret 文件/env 或 RBAC 配置：旧 token 保留 + 加入新 token（多行 ring 或同主体多引用）；
2. 逐实例滚动重启（systemd `restart` 或 K8s 滚动，`maxUnavailable=1`），每实例等待 `/ready`
   五项全 true 后再继续；
3. 验收：
   - 旧 token 与新 token 访问 `/api/v1/services`、`/status` 均成功；
   - `/metrics` 中 `task_secret_rotation_attempts_total` 与
     `task_secret_rotation_success_total` 随实例启动增加，`failures` 不增加；
   - 配置了 RBAC 审计时，审计时间线出现 `action=secret:rotation, outcome=allowed`，
     detail 仅含 `scope/result/ring_size/principal_count`，不含明文；
4. 切换调用方：将客户端/上游配置逐步指向新 token，观察旧 token 使用量归零。

### 3.3 阶段 B：退役旧 token

1. 从 secret 文件/env（及 RBAC `tokens`）移除旧 token，再次双人复核文件权限；
2. 逐实例滚动重启并确认 `/ready`；
3. 验收：
   - 旧 token 请求返回 401（或触发认证限速时 429 + `Retry-After`）；
   - `task_auth_old_token_rejected_total` 随旧 token 拒绝增加；
   - 配置了 RBAC 审计时，`action=auth:reject, outcome=denied` 事件可查且不含 token 明文；
   - 新 token 访问正常，`task_secret_rotation_success_total` 继续增加。

### 3.4 回滚

- 旧 token 尚未移除：恢复上一版配置/secret 并滚动重启，重新确认 `/ready` 与两种 token 可用；
- 旧 token 已移除且确认泄漏：不得把旧 token 放回 ring；立即签发新 token 重新走阶段 A/B；
- 任何阶段启动失败（secret 缺失/空/权限过宽/不支持的 scheme/RBAC 非法）都会 fail-closed：
  进程退出、指标 `failures` 增加、审计记录 `secret:rotation, outcome=denied`（仅 reason 类名），
  按错误修复后重试，不得绕过校验。

## 4. 可观测契约

### 4.1 指标（`/metrics`，无 label，绝不携带 token/secret 值）

| 指标 | 类型 | 含义 |
|---|---|---|
| `task_secret_rotation_attempts_total` | counter | 启动时 secret 引用解析/RBAC token 解析/鉴权 ring 激活尝试次数 |
| `task_secret_rotation_success_total` | counter | 上述解析/激活成功次数 |
| `task_secret_rotation_failures_total` | counter | 上述解析/激活失败次数（缺失/空/权限/scheme/非法配置） |
| `task_auth_old_token_rejected_total` | counter | ring 非空时因 token 不在当前 ring 而返回 401 的次数（含已退役旧 token） |

### 4.2 审计事件（配置 RBAC/SecurityGate 时写入 SQLite 审计链）

| action | actor | outcome | detail（脱敏后） |
|---|---|---|---|
| `secret:rotation` | `system` | `allowed` | `{"scope":"rbac_tokens","result":"success","ring_size":N,"principal_count":M}` |
| `secret:rotation` | `system` | `denied` | `{"scope":"engine_config"|"rbac_tokens","result":"failure","reason":"<异常类名>"}` |
| `auth:reject`（既有） | `<unknown>` | `denied` | 现有只记录 method/path/reason，不含 token |

说明：未配置 SecurityGate 的开发/单 token 模式仅有指标与 401，不落审计台账；生产非回环监听
强制 RBAC（fail-closed），轮换事件可审计。审计 detail 键名已避开 `token`/`secret` 敏感键，
确保即使经过通用脱敏也不会丢失轮换结构统计。

## 5. 验证与边界

- 契约测试：`tests/test_secret_rotation_q_p3_01.py`（指标成功/失败/空值/权限/不支持 scheme、
  RBAC 审计成功/失败无明文、旧 token 窗口内可用/窗口外 401+指标+审计、`/metrics` 与
  `_engine_metrics` 输出）；
- 既有回归：`tests/test_production_q_p1_04.py`、`scripts/drill/token_rotation_drill.py`；
- 真实密钥管理系统（Vault/KMS）接入、真实集群滚动、90 天轮换记录与双人保管证据仍归 M12
  `BLOCKED-EXTERNAL`，不得以本地测试替代。
