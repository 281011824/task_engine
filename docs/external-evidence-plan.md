# M12 外部取证与人工签核计划（BLOCKED-EXTERNAL）

> 日期：2026-12-29
> 状态：**全部证据项待外部执行；本文件只提供计划/检查单/空白记录模板，未执行项一律不得预填结果，AI 不代签。**
> 模块：M12 外部取证与人工签核（资产：`docs/external-evidence-plan.md`、`docs/review-queue.md`）
> 关联：`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH43_STEPWISE_PLAN.md`、`docs/review-queue.md`、`docs/financial-production-guidance.md` §0.2

## 1. 证据项与责任角色（当前均 BLOCKED-EXTERNAL）

| ID | 内容 | 责任角色 | 前置条件 | 命令 / 检查单 | 证据路径与验收 | 当前状态 |
|---|---|---|---|---|---|---|
| E1 真实 CI | 同 commit `quality`/`gate_perf`/`supply_chain`/`gate`；Windows portable、promtool、完整依赖 0 skip、签名制品上传/下载验签 | 平台/发布 | Step 5 干净提交、受控签名密钥/Secret | `git rev-parse HEAD` → 触发 `audit-gate`；记录 run URL 与四个 job 结论；下载 `release-artifact` 并独立 `sign_artifact.py verify` | run URL/日志、四 job success、验签退出码 0；`task_io_logs/release/ci_evidence_<sha>.json` | BLOCKED-EXTERNAL |
| E2 集群容灾 | 多 AZ 部署、server dry-run、滚动失败自动回滚、PDB 节点排空 | 基础设施/运维 | 真实集群访问与窗口审批 | 按 §3.1 检查单执行；`rollout_rollback.py render/validate/rollout --dry-run` 与真实 apply/rollback | `task_io_logs/drill/az_failure_<date>.json` + manifest 校验 | BLOCKED-EXTERNAL |
| E3 掉电 | 掉电注入实测 RPO≤5s、RTO≤60s | 运维/业务 | 隔离环境与动力操作窗口 | 按 §3.2 时间线模板执行并记录窗口 | `task_io_logs/drill/power_loss_<date>.json`；责任人签字 | BLOCKED-EXTERNAL |
| E4 合规存储 | 对象存储 WORM/合规锁、不可变副本、销毁审批演练 | 合规/安全/业务 | 合规环境与审批链 | `archive_storage_baseline.py`/`audit_retention.py` + 对象存储锁策略核查；按 §3.3 字段记录 | 合规锁证据、审批链、业务/合规/安全签字 | BLOCKED-EXTERNAL |
| E5 安全现场 | NNG 网络边界现场核查、密钥 90 天轮换/双人保管 | 安全/运维 | 现场访问与安全制度 | 按 §3.4 检查单核查绑定地址/防火墙/VPN/隧道/密钥保管与轮换记录 | 边界核查记录、轮换制度与留证 | BLOCKED-EXTERNAL |
| E6 真实 Redis 7.2 | 双轨灰度/回滚、消费组接管、密钥轮换、真实重启/追峰 | 平台/消息/安全 | 真实 7.2 隔离环境 | 用受控 `TASK_ENGINE_TEST_REDIS_URL` 跑全量门禁 0 skip；`protocol_gray`、`coordination_recovery.py`、`token_rotation_drill.py`、真实重启演练 | 0 skip 测试证据、接管/重启记录、`redis_takeover_<date>.json` | BLOCKED-EXTERNAL |
| E7 性能与容量 | 真实 4h soak、容量基线重测、HTTP+业务+Redis 混合峰值 | 性能/可观测/QA | 性能环境与受控 Redis | `jobqueue_soak.py --profile 4h`（或等价真实 4h）、`capacity_benchmark.py`、`http_peak_slo.py`；`capacity_report.py` 汇总 | `profile=4h` 且 `full_4h_soak_executed=true`、`growth_ok=true`、阈值签字 | BLOCKED-EXTERNAL |
| E8 工具与告警 | `promtool check rules`、12 条告警真实触发、Windows Runner、bandit/pip-audit | 平台/可观测/安全 | CI/可观测环境与工具安装 | `validate_alerts.py --require-promtool`；Prometheus/Alertmanager firing 记录；Windows job；安全扫描（工具缺失 fail-closed） | 工具退出码 0、firing 记录、报告归档 | BLOCKED-EXTERNAL |
| E9 人工签核 | 复核队列独立复核、`go-approval.json` 13 字段、RPO/RTO/保留/WORM/SLO 阈值、P3 风险接受、最终候选重冻结/验签/manifest、独立审核与 GO 评审 | 项目负责人 + 业务/风控/合规/安全/运维 | E1–E8 与全部内部步骤完成 | `docs/review-queue.md` 逐行填写；`scripts/freeze_artifact.py` + `sign_artifact.py`；`go_readiness.py --json`；`release_check.py` | 责任角色独立签字无空字段、无 AI 代录；任一未满足保持 **NO-GO** | BLOCKED-EXTERNAL |

> 执行顺序：E1 与 E2/E6 窗口最早预约；E3/E4/E5/E7/E8 按窗口推进；E9 最后。每次外部执行后运行
> `python scripts/drill/evidence_manifest.py --dir <evidence_dir>` 更新清单并 `--verify`，记录 commit/hash；
> 不得改写既有证据。

## 2. 证据字段通用模板（留空待真实执行）

```json
{
  "evidence_id": "E?",
  "executed_at": "",
  "commit": "",
  "operator": "",
  "environment": "",
  "result": "",
  "boundaries": [],
  "artifact_paths": []
}
```

## 3. 分类检查单（全部留空）

### 3.1 E2 集群容灾检查单

| 字段 | 记录 |
|---|---|
| K8s 版本 / kubectl 版本 | ______ |
| 节点数与可用区分布 | ______ |
| StorageClass 与卷绑定结果 | ______ |
| `kubectl apply --dry-run=server` 结果 | ______ |
| 滚动升级失败自动回滚耗时与结果 | ______ |
| PDB 节点排空/驱逐记录（受限数量与耗时） | ______ |
| 证据文件与 sha256 | ______ |
| 结论（通过/整改/不通过）与签字 | ______ |

### 3.2 E3 掉电注入时间线

| 时间 | 事件 | 观察指标（RPO/RTO/数据一致性） |
|---|---|---|
| ______ | 注入前基线 | ______ |
| ______ | 掉电/断电时刻 | ______ |
| ______ | 恢复开始/完成 | ______ |
| ______ | 恢复后校验 | ______ |

RPO 实测：______ s（阈值 ≤5s）；RTO 实测：______ s（阈值 ≤60s）；结论：______；签字：______

### 3.3 E4 WORM / 合规存储字段

| 字段 | 记录 |
|---|---|
| 对象存储/合规锁类型与保留期 | ______ |
| 不可变副本位置与校验结果 | ______ |
| 销毁审批链与双人操作记录 | ______ |
| 业务/合规/安全签字 | ______ |

### 3.4 E5 NNG 边界核查字段

| 字段 | 记录 |
|---|---|
| 绑定地址/端口与监听范围 | ______ |
| 防火墙/安全组规则 | ______ |
| VPN/SSH 隧道或可信内网证明 | ______ |
| 密钥生成/分发/双人保管记录 | ______ |
| 90 天轮换记录与到期提醒 | ______ |
| 核查人/日期/结论 | ______ |

## 4. 纪律

- 任何本地 mock、干跑、样例数据、AI 推演都不能填入本计划作为真实证据；
- 真实执行前所有字段保持空白，状态保持 `BLOCKED-EXTERNAL`；
- 在 E1–E9 全部闭环前，整体准入结论保持 **NO-GO**。
