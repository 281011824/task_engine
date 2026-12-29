# 待复核队列（CLOSED-PENDING-REVIEW → 人工签核）

> 日期：2026-12-29
> 状态：**全部待人工独立复核**；本文件不预填任何签字、日期或结论，AI 不代录。
> 唯一状态快照与口径：`docs/financial-production-guidance.md` §0.2；复核规则见其 §6.0.1。
> 使用方式：责任人逐项核对证据与边界，填写“复核人 / 日期 / 结论”；缺任一项不得转 `CLOSED`。

## 1. 复核记录规则

1. 复核人必须是该责任角色的独立人员，不得以“AI 分析/自动测试通过”代替签字。
2. 证据路径与 sha256 必须与复核当时一致；证据改动后 `evidence_manifest.py --verify` 失败，复核记录随之失效。
3. `git_dirty=true` 或制品未绑定最终候选提交时，只能复核“方法/本地回归”，不得声明发布版本达标。
4. 真实 CI、真实集群、掉电注入、WORM、NNG 现场、真实 Redis 7.2、4h soak、告警真实触发归 M12
   `BLOCKED-EXTERNAL`，在 `docs/external-evidence-plan.md` 闭环前整体保持 **NO-GO**。

## 2. 复核队列

| ID | 复核对象 | 证据路径 / 摘要 | 复核角色 | 状态 | 复核人 | 日期 | 结论 |
|---|---|---|---|---|---|---|---|
| S-P1-02 | 审计留存/归档/纠删码 | `task_io_logs/drill/audit_retention.json`、`archive_storage_baseline.json`；见 guidance §6.0.1 | 安全/合规 | 待复核 | ______ | ______ | ______ |
| PERF-P1-02 | 吞吐与 P99 证据方法 | `perf_baseline.json`、`capacity_ack_batch.json`、`capacity_group_commit_pipeline.json` | 性能/技术 | 待复核 | ______ | ______ | ______ |
| S-P0-01 | RBAC/双人审批/哈希链审计 | `security.json`、`fault_injection.json` | 安全/业务 | 待复核 | ______ | ______ | ______ |
| DR-P0-01 | 在线备份/恢复/RTO/epoch 接管 | `recovery.json`、`coordination.json` | 运维/业务 | 待复核 | ______ | ______ | ______ |
| M-P0-03 | 三入口共用 InboxGuard | `nng_inbox.json`、`security.json` | 平台/安全 | 待复核 | ______ | ______ | ______ |
| M-P0-05 | 真实 pynng 幂等重投 | `nng_inbox.json` | 平台/安全 | 待复核 | ______ | ______ | ______ |
| L-P1-01 | 同名线程存活拒绝 start | `fault_injection.json`；`tests/test_pytest_core.py` | 平台 | 待复核 | ______ | ______ | ______ |
| L-P1-02 | drain 超时与关库显式错误 | `fault_injection.json`；`tests/test_pytest_core.py` | 平台 | 待复核 | ______ | ______ | ______ |
| C-P1-01 | 外部控制指令幂等 ACK/审计 | `security.json`、`manifest.json` | 平台/安全 | 待复核 | ______ | ______ | ______ |
| O-P1-01 | 数据面按实例/代际/topic 聚合 | `coordination.json`、`security.json` | 平台 | 待复核 | ______ | ______ | ______ |
| Q-P1-02 | CI 门禁 fail-closed 配置 | `.github/workflows/audit-gate.yml`；本地 `quality_gate.py` | 发布/平台 | 待复核（缺真实 CI） | ______ | ______ | ______ |
| D-P0-02 | 活跃 job 排除回收与 lease_stats | `fault_injection.json`；`tests/test_production_p0_audit.py` | 平台 | 待复核 | ______ | ______ | ______ |
| M-P0-04 | 消息不盲裁/能力探针 fail-closed | `capacity.json`、`capacity_ack_batch_control.json` | 消息/平台 | 待复核 | ______ | ______ | ______ |
| S-P0-02 | 写路由鉴权与审计 detail 合法性 | `security.json`；`tests/test_security_api_gate.py` | 安全 | 待复核 | ______ | ______ | ______ |
| L-P0-03 | stop 409/执行器刹车/订单流无 MAXLEN | `fault_injection.json`、`security.json` | 平台/业务 | 待复核 | ______ | ______ | ______ |
| F-P0-03 | 调度台账先停线程/重启恢复 | `manifest.json`；`tests/test_timed_window_ledger.py` | 平台 | 待复核 | ______ | ______ | ______ |
| O-P1-02 | `/ready` 五项与面板读不审计 | `recovery.json`、`security.json` | 平台/可观测 | 待复核 | ______ | ______ | ______ |
| L-P1-03 | 监督线程存活与停机顺序 | `fault_injection.json`；`tests/test_pytest_core.py` | 平台 | 待复核 | ______ | ______ | ______ |
| M-P1-03 | execute_window/fail_window/backfill | `fault_injection.json`；`tests/test_timed_window_ledger.py` | 平台 | 待复核 | ______ | ______ | ______ |
| Q-P1-03 | 生产类型 0/0 与制品验真 | `manifest.json`；`scripts/freeze_artifact.py --verify` | 发布/平台 | 待复核（待重冻结） | ______ | ______ | ______ |
| Q-P1-04 | Secret 引用/双 token/RBAC fail-closed | `security.json`；`tests/test_production_q_p1_04.py` | 安全 | 待复核 | ______ | ______ | ______ |
| SEC-P1-01 | 快照/HTTP 脱敏与写回保留引用 | `security.json`；脱敏回归 | 安全 | 待复核 | ______ | ______ | ______ |
| M-P1-04 | 订单流安全归档裁剪与容量告警 | `manifest.json`；真实 Redis 演练（guidance §6.27） | 业务/消息 | 待复核 | ______ | ______ | ______ |
| PERF-P1-01 | HTTP 峰值/慢连接/限速/恢复 SLO | `http_peak_slo.json`；`docs/go-approval.json` 阈值 | 性能/技术 | 待复核（缺真实 CI） | ______ | ______ | ______ |
| R-P1-01 | 供应链、锁依赖、SBOM、签名与真实 CI | `requirements.lock`、`sbom.cdx.json`、`artifact.json(.sig)`、真实 CI run | 发布/平台 | 待复核 | ______ | ______ | ______ |
| H-P1-01 | K8s 多 AZ 模板与滚动回滚 | `scripts/deploy/k8s/`、`rollout_rollback.py`、干跑证据 | 基础设施/运维 | 待复核（缺真实集群） | ______ | ______ | ______ |
| E-02/E-03 | Redis 7.2 基线与启动环境校验 | `core/redis_compat.py`、`core/environment_checks.py`；测试 | 平台/消息 | 待复核 | ______ | ______ | ______ |
| A-06 | 非本地文件系统拒绝与 SQLite 单写者锁 | `core/storage_guard.py`；测试 | 平台/存储 | 待复核 | ______ | ______ | ______ |
| C-03 | ProcessService 异常窗口与总预算 | `process_service.py`；测试 | 平台 | 待复核 | ______ | ______ | ______ |
| Q-P2-01 | 生产模板 Secret 引用与双 token 演练 | `scripts/check_production_templates.py`、`token_rotation_drill.json` | 安全/发布 | 待复核 | ______ | ______ | ______ |
| C-04/F-05 | 进程租约与 daemon=False 回收 | `core/process_leases.py`、`process_service.py`；测试 | 平台 | 待复核 | ______ | ______ | ______ |
| P-03/P-04 | 容量基线/soak 能力与 Redis 追峰 smoke | `config/capacity_baseline.json`、`jobqueue_soak_smoke.json`、`redis_catchup_smoke.json` | 性能/平台 | 待复核（缺真实 4h） | ______ | ______ | ______ |
| F-04/P-05 | 外部任务持久化与终态 job 保留容量 | `external_store.py`、`job_retention_archive.py`；测试 | 平台 | 待复核 | ______ | ______ | ______ |
| F-P2-01 | JobRunner 固定有界线程池 | `common/thread_pool.py`、`core/job_queue.py`；测试 | 平台 | 待复核 | ______ | ______ | ______ |
| Q-P2-02 | `common/` 公共基础组件层 | `common/**`；纯度与测试 | 平台 | 待复核 | ______ | ______ | ______ |
| M-P2-01 | `messages/` ProtoBuf 协议真源 | `messages/**`、`tests/test_common_messages.py` | 消息/平台 | 待复核 | ______ | ______ | ______ |
| M-06/M-08 | 关键业务强制 RELIABLE + outbox 示例 | `network/messaging/**`、`business/trading/**`；测试 | 消息/业务 | 待复核 | ______ | ______ | ______ |
| O-01 | request-id/trace、结构化日志、12 条告警 | `common/logging_utils.py`、`alerts.yml.example`；测试 | 可观测/平台 | 待复核 | ______ | ______ | ______ |
| R12-P1-1 | API Handler 拆分与路由表 | `network/http/api_handler.py`、`api_routes.py`；`test_api_contract.py` | 平台 | 待复核 | ______ | ______ | ______ |
| R12-P2-2 | Ruff 扩展规则 | `pyproject.toml`；`ruff check` | 质量 | 待复核 | ______ | ______ | ______ |
| R12-P2-3 | `or` 默认值/哈希/随机/subprocess check 治理 | `tests/test_quality_regressions.py` | 质量 | 待复核 | ______ | ______ | ______ |
| R12-P2-4 | deadline 过期唤醒兜底 | `network/http/bounded_server.py`；Windows 真实 Runner 待 M12 | 质量/平台 | 待复核（缺 Windows） | ______ | ______ | ______ |
| R11-F11 | 模板 `allow_engine_control` 默认 false | `config/engine.production.json`、K8s 模板 | 安全/部署 | 待复核 | ______ | ______ | ______ |
| R11-N1 | systemd StartLimit 崩溃循环防护 | `scripts/deploy/task-engine.service.example` | 部署/运维 | 待复核 | ______ | ______ | ______ |
| DOC-01 | 台账/执行计划/报告口径同步 | guidance §0.2/§6、BATCH41 记录 | 文档/项目负责人 | 待复核 | ______ | ______ | ______ |
| P-06 | 连接限速与总请求 deadline | `network/http/bounded_server.py`、`handlers.py`；回归测试 | 平台/安全 | 待复核 | ______ | ______ | ______ |
| F-06 | JobRunner 硬超时与取消事件 | `core/job_queue.py`；`tests/test_job_runner_timeout.py` | 平台 | 待复核 | ______ | ______ | ______ |
| M-P2-02 | HTTP/Redis/NNG 双轨接入与灰度/回滚 | `docs/M_P2_02_COMPAT_MIGRATION.md`；测试 | 消息/平台 | 待复核 | ______ | ______ | ______ |
| M-02 / M09-T1 | `doctor` 单命令环境自检 | `scripts/doctor.py`、`cli.py doctor`；`tests/test_doctor.py` 11 例 | 运维/平台 | 待复核 | ______ | ______ | ______ |
| M-07 / M07-T1 | `release_check` 发布前统一检查 | `scripts/release_check.py`；`tests/test_release_check.py` 7 例 | 发布/平台 | 待复核 | ______ | ______ | ______ |
| BATCH-44 M08 | `validate_manifest` 拆分与清单校验 | `scripts/deploy/rollout_rollback.py`；`tests/test_deployment_rollout.py` 21 例 | 部署/平台 | 待复核 | ______ | ______ | ______ |
| BATCH-44 M10 | 依赖 skip 口径与 Windows 类型门禁 | `scripts/quality_gate.py`、`.github/workflows/audit-gate.yml`；`tests/test_quality_gate.py` | 质量/平台 | 待复核（缺真实 CI/Windows） | ______ | ______ | ______ |
| BATCH-44 M09 | 可观测/容量模板与容量汇总脚本 | `docs/observability-and-capacity-template.md`、`docs/drill-cadence.md`、`scripts/capacity_report.py` | 可观测/运维 | 待复核 | ______ | ______ | ______ |
| BATCH-44 M11 | 复核队列与分步推进记录 | `docs/review-queue.md`、`docs/BATCH44_STEPWISE_RECORD.md` | 文档/项目负责人 | 待复核 | ______ | ______ | ______ |
| BATCH-45 M11 | 台账漂移修正/`task_io_logs` 路径统一/受控 Redis 全量门禁 | `docs/financial-production-guidance.md` §0.2/§6.42、`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH44_STEPWISE_RECORD.md`；`quality_gate.py` 输出 1077 passed / 0 skipped | 文档/项目负责人 | 待复核 | ______ | ______ | ______ |
| BATCH-46 M01-T1 | 拆分 `run.main`/`_worker_main`/`HealthServer.__init__`/`_start_http`/`_discover_and_build`/`_should_execute`；新增 `tests/test_run_main_worker.py` 7 例 | `run.py`、`core/worker.py`、`network/http/health.py`、`tasks/timed_task.py`、`tests/test_run_main_worker.py`；`quality_gate.py` 输出 1084 passed / 0 skipped | 核心/架构负责人 | 待复核 | ______ | ______ | ______ |
| BATCH-47 M02-T1/Q-P3-01 | 21 端点契约矩阵与逐项契约测试；`_post_service_control` 104→15；滚动重启 SOP ADR + 4 个无 label 轮换/旧 token 拒绝指标 + `secret:rotation`/`auth:reject` 审计 + 6 例无明文失败测试 | `docs/API_CONTRACT_MATRIX.md`、`docs/SECRET_RELOAD_ADR.md`、`docs/deployment_checklist.md` §4.3/§6.8/§6.22、`tests/test_api_endpoint_matrix.py`、`tests/test_secret_rotation_q_p3_01.py`；`quality_gate.py` 输出 1116 passed / 0 skipped / 263 文件（真实密钥注入/集群滚动归 M12） | 平台/安全负责人 | 待复核 | ______ | ______ | ______ |
| BATCH-48 M01/M03/M04 收口 | M-01 公共导出 API 231/231 docstring+类型 100%；23 处裸静默显式分级（运行时 AST 0）；拆 `cli.main` 140→29、`RedisConsumerTask.__init__` 137→76、`create_bus` 73→15；新增 5 例契约测试；模块进度 M01 ~90%/M03 ~90%/M04 ~91% | `docs/public-api-audit.md`、`docs/exception-audit.md`、`tests/test_m01_m03_m04_quality_contracts.py`、`docs/task_engine-modules.html`；`quality_gate.py` 输出 1121 passed / 0 skipped / 264 文件（bandit 环境缺失待补；真实 CI/外部证据归 M12） | 核心/质量负责人 | 待复核 | ______ | ______ | ______ |

> 说明：§6.0.1 中 2026-12-28 的 23 项（含 S-P1-02 共 24 行）为“用户授权 AI 代录”的历史记录，
> 其结论仅覆盖本地方法/回归，不替代本队列的独立复核；真实 CI run、生产签名密钥注入、掉电注入、
> 真实集群多 AZ、NNG 边界现场核查与真实 4h soak 仍无外部证据，不得据此宣布 GO。

## 2.1 M12 外部取证责任角色与计划窗口占位（BLOCKED-EXTERNAL，未执行）

| 证据ID | 内容 | 责任角色 | 计划窗口（留空待预约） | 状态 | 证据路径/结论（留空） |
|---|---|---|---|---|---|
| E1 真实 CI | 同 commit quality/gate_perf/supply_chain/gate、Windows/promtool/0 skip/签名制品验签 | 平台/发布 | ______ | BLOCKED-EXTERNAL | ______ |
| E2 集群容灾 | 多 AZ 部署、server dry-run、滚动失败回滚、PDB 排空 | 基础设施/运维 | ______ | BLOCKED-EXTERNAL | ______ |
| E3 掉电 | 掉电注入实测 RPO≤5s / RTO≤60s | 运维/业务 | ______ | BLOCKED-EXTERNAL | ______ |
| E4 合规存储 | 对象存储 WORM/合规锁/不可变副本/销毁审批演练 | 合规/安全/业务 | ______ | BLOCKED-EXTERNAL | ______ |
| E5 安全现场 | NNG 边界现场核查、密钥 90 天轮换/双人保管 | 安全/运维 | ______ | BLOCKED-EXTERNAL | ______ |
| E6 真实 Redis 7.2 | 双轨灰度/回滚、消费组接管、密钥轮换、真实重启/追峰 | 平台/消息/安全 | ______ | BLOCKED-EXTERNAL | ______ |
| E7 性能与容量 | 真实 4h soak、容量基线重测、混合负载峰值 | 性能/可观测/QA | ______ | BLOCKED-EXTERNAL | ______ |
| E8 工具与告警 | promtool、12 条告警真实触发、Windows Runner、bandit | 平台/可观测/安全 | ______ | BLOCKED-EXTERNAL | ______ |
| E9 人工签核 | 复核队列独立复核、go-approval 13 字段、最终候选重冻结/验签/manifest、独立审核与 GO 评审 | 项目负责人 + 业务/风控/合规/安全/运维 | ______ | BLOCKED-EXTERNAL | ______ |

> 说明：上表仅登记责任角色与窗口占位，窗口、证据、结论与签字均留空待责任人真实执行后填写；不预填、不代签，操作细节见 `docs/external-evidence-plan.md`。

## 3. 签核出口

- 全部行填满复核人/日期/结论，且对应 `docs/external-evidence-plan.md` 的 E1–E9 真实证据齐备；
- 最终候选提交干净，重生成 SBOM/制品/签名/证据 manifest 并 `--verify` 通过；
- 独立审核与 GO 评审签字后，方可按 §6.0.1 规则更新状态；在此之前整体保持 **NO-GO**。
