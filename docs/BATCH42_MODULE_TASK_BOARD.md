# BATCH-42 模块任务拆分看板（台账到模块的击破顺序）

> 日期：2026-12-29
> 基线（当时快照）：`main` @ `0392503`（BATCH-41 改动当时未提交）。**后续状态**：BATCH-41~44 已提交为 `f9ead62`（记录时工作树干净），BATCH-45 已完成本地治理/基线收口；最新唯一状态以 `docs/financial-production-guidance.md` §0.2/§6.42 为准，本看板历史验证/数字均为当时快照。
> 依据：`docs/financial-production-guidance.md`、`docs/production-execution-plan-2026-12-27.md`、`docs/BATCH40_ROADMAP.md`、`docs/BATCH41_QUALITY_CLOSURE_RECORD.md`、`task_engine_nogo_special_analysis_report.md`、`task_engine_r12_code_quality_audit_report.md`、`improving-python-code-quality`
> 目的：把台账中仍牵引 NO-GO 的问题按**代码模块 + 配套设施**拆成可独立交付的任务包，停止在单点上反复原地修改。
> 分步实施计划：`docs/BATCH43_STEPWISE_PLAN.md`（按完成度最低模块优先：M09 → M11 → M08 → M01/M10 → M02/M06/M07 → M03/M04/M05，M12 外部轨道并行）。

## 0. 拆分原则

1. **一个模块 = 一个独立工作包**：每个工作包只改本模块文件（见边界表），可单独开分支/会话、单独跑定向测试与门禁，不与其他模块混改。
2. **任务必须有可执行验收**：每条任务绑定命令、断言或真实证据路径；禁止用“已分析/已记录”代替完成。
3. **依赖顺序固定**：Wave 1 内部代码收口 → Wave 2 P3 内部能力 → Wave 3 外部取证（`BLOCKED-EXTERNAL`）→ Wave 4 人工签核与 GO 评审；Wave 3/4 与 Wave 1/2 并行但不互相冒充。
4. **代码模块不触碰外部证据**：外部环境/签字类事项单独归入 M12，不用本地 mock/干跑替代。
5. **每模块出口统一门禁**：停常驻引擎 → `ruff check`/`ruff format --check` → `type_gate.py`/`--production` → 定向 pytest → 全量 `quality_gate.py`（完整依赖、0 skipped）→ 回写台账。新增脚本纳入生产类型门禁与测试。
6. **纪律红线**：不调松阈值、不删用例、不伪造证据、不把 `CLOSED-PENDING-REVIEW` 自动改 `CLOSED`；未获授权不 commit/push/重冻结。

## 1. 模块边界总览

| 模块 | 名称 | 代码/资产边界 | 模块目标 | 当前状态 |
|---|---|---|---|---|
| M01 | 核心运行时 | `core/`（base、job_queue、worker、process_service、external、history、storage_guard、hot_registry、delivery、scheduling、coordination）、`run.py` | 执行内核与持久化不变量稳定、可维护、类型完整 | BATCH-48 完成公共导出 API 231/231 契约、静默异常分级（运行时 AST 裸静默 0）与 `cli.main` 拆分；M01 ~90%，剩余类内方法文档边界与 M12 外部证据 |
| M02 | HTTP 控制面与鉴权 | `network/http/`、`core/security/`、`config/rbac*.json` | 21 端点契约稳定、安全默认最小权限、Secret 可轮换 | BATCH-47 完成 21 端点契约矩阵 + Q-P3-01 滚动重启 SOP/指标/审计；真实密钥注入/集群滚动归 M12 |
| M03 | 消息与协议 | `network/messaging/`、`network/pubsub.py`、`messages/`、`tasks/redis_consumer.py`、`tasks/nng_consumer.py` | 双轨协议、可靠链路与 NNG 边界语义清晰 | BATCH-48 补齐公共 API 契约、拆 `create_bus`、静默分支显式日志；M03 ~90%，真实 Redis 7.2/NNG 现场属 M12 |
| M04 | 任务与调度 | `tasks/`（除消费者外）、`core/scheduling/`、`core/delivery/` | 定时窗口/文件任务/外部任务生命周期可测、确定性 | BATCH-48 拆 `RedisConsumerTask.__init__`、补齐任务公共类 docstring/异常日志；M04 ~91%，真实 4h/混合负载属 M12 |
| M05 | 配置与脚手架 | `config/`、`scaffold/` | 配置 fail-loud、模板最小权限、脚手架可复现 | BATCH-41 生产/K8s 默认 false；模板与文档同步属 M11 |
| M06 | 业务交易域 | `business/trading/`、`core/delivery/journal.py` 关联契约 | 金融语义边界、幂等/outbox/订单流安全保留可审计 | 代码已落地；业务签核属 M12 |
| M07 | 发布与证据治理 | `scripts/freeze_artifact.py`、`sign_artifact.py`、`generate_sbom.py`、`dependency_lock.py`、`drill/evidence_manifest.py`、`drill/go_readiness.py`、新增 `release_check.py` | 发布前检查单命令化、制品/证据绑定当前 HEAD、路径唯一化 | **本轮新增 release_check 与统一路径**；重冻结属 M12 |
| M08 | 部署与安全默认值 | `scripts/deploy/`、`config/engine.production.json`、systemd/K8s 模板 | 最小权限模板、崩溃循环防护、部署脚本可校验 | BATCH-41 已补默认 false/StartLimit；真实集群属 M12 |
| M09 | 运维自检与可观测性 | `scripts/doctor.py`（新增）、`scripts/monitor.py`、`scripts/validate_alerts.py`、告警/观测文档模板 | 单命令环境自检、观测与容量模板、告警可校验 | **本轮新增 doctor（M-02）**；M-04/M-05 待办 |
| M10 | 质量门禁与测试工程 | `scripts/quality_gate.py`、`type_gate.py`、`.github/workflows/`、`tests/` | 门禁真实可触发、跨平台可诊断、依赖缺失不伪装 skip | Ruff 已扩规则；TST-DEP-01/WIN-TYPE-01 待办 |
| M11 | 文档与台账治理 | `docs/`（guidance/execution-plan/roadmap/reports） | 单一真源、状态不漂移、待复核清单可追踪 | 台账仍有 P-06/制品/待复核漂移需持续治理 |
| M12 | 外部取证与人工签核 | 真实 CI/集群/掉电/WORM/NNG 现场/Redis 7.2/4h soak/告警阈值/独立签字 | 关闭 `BLOCKED-EXTERNAL` 与 `CLOSED-PENDING-REVIEW` | 全部待外部执行；禁止 AI 代录/伪造 |

## 2. Wave 1：内部可执行代码收口（先击破，目标：技术项清零）

### M01-T1 大函数拆分（R12-P2-1）
- **台账来源**：R12-P2-1、R12 报告 P2-1（NO-GO 报告 RC-T1）
- **范围**：`scripts/deploy/rollout_rollback.py::validate_manifest`（505 行）、`run.py::main`（374 行）、`network/http/health.py::HealthServer.__init__`（220 行）、`core/worker.py::_worker_main`（206 行）、`core/coordination/leader.py::_reconcile_one`（170 行）、`tasks/timed_task.py::run_once`（145 行）、`network/http/handlers.py::handle_run_once`（248 行）
- **动作**：先补/锁定特征化测试，再逐个提取参数对象与纯函数；每次只拆一个函数，保持行为/错误文案/响应 schema 不变；yield 复杂度趋势（目标 ≤150 行/≤12 近似分支，趋势目标不替代测试）。
- **验收**：定向测试 + 全量 `quality_gate.py` 0 skipped；Ruff/mypy 0；无行为回归（端点契约/golden 不变）。
- **状态**：`CLOSED-PENDING-REVIEW`（本地完成；BATCH-41 已拆 `api_server`；BATCH-44 已拆 `network/http/handlers.py::handle_run_once`、`tasks/timed_task.py::run_once`、`core/coordination/leader.py::_reconcile_one`，`scripts/deploy/rollout_rollback.py::validate_manifest` 随 M08 完成；BATCH-46 已拆 `run.py::main` 374→23、`core/worker.py::_worker_main` 202→11、`HealthServer.__init__` 242→82、`_start_http` 206→57、`_discover_and_build` 133→13、`_should_execute` 128→38，并新增 `tests/test_run_main_worker.py` 7 例；BATCH-47 已拆 `_post_service_control` 104→15 行并保持响应语义；BATCH-48 已拆 `cli.main` 140→29 行（并完成 M-01 公共导出 231/231 契约与 23 处静默异常显式分级）；`run_engine` 140 行纯编排复核保留；非本任务剩余长函数 `execute_rollout` 178 登记下一轮）

### M02-T1 HTTP 端点契约补强
- **台账来源**：R12-P1-1 残余、NO-GO 报告阶段 2.1
- **范围**：`network/http/`、`tests/test_api_contract.py`
- **动作**：在现有契约测试上补齐 21 端点状态码/响应 schema/鉴权/RBAC/审批/审计/request-id/限流矩阵；锁定行为后再继续拆分 `handlers.py`。
- **验收**：契约测试逐端点覆盖；`test_security_api_gate.py`、`test_http_peak_slo.py`、`test_panel.py`、`test_observability.py` 全绿。
- **状态**：`CLOSED-PENDING-REVIEW`（BATCH-41 补 6 项基础契约；BATCH-44 回归锁定 23 例 API/安全/服务用例，并完成 `handle_run_once` 拆分；BATCH-47 新增 `docs/API_CONTRACT_MATRIX.md` 与 `tests/test_api_endpoint_matrix.py` 逐端点覆盖 21 端点状态码/RBAC/审批/审计/request-id/限流/schema，补齐 `/history`、`/run/{task_id}`、`/workers`、`/task-types`、`/tasks/{id}` 与协调分支；全量门禁 1116 passed / 0 skipped / 263 文件；详见 guidance §6.44）

### M07-T1 发布检查单命令 + 证据路径统一（REL-AUTO-01 / G3-EVIDENCE）
- **台账来源**：豆包审核 S1-2/S1-5、BATCH40 横向建议 1
- **范围**：新增 `scripts/release_check.py`；统一发布/证据默认目录到工作区根 `task_io_logs/`，显式参数优先；文档统一引用。
- **动作**：把依赖锁、SBOM 校验、制品验真、签名验签、证据清单校验、告警规则、生产模板校验、准入材料检查串成单命令；任一步失败聚合返回非零并输出可操作建议；`--json` 支持机器消费；不产出 GO 结论。
- **验收**：单命令可复现执行；缺文件/失败步骤非零并列出全部失败；单测覆盖失败聚合与参数透传；生产类型门禁通过。
- **状态**：CLOSED-PENDING-REVIEW（2026-12-29 实施：`scripts/release_check.py` + `tests/test_release_check.py` 7 例；实测正确暴露旧制品 `artifact_verify` FAIL）

### M09-T1 `doctor` 单命令环境自检（M-02）
- **台账来源**：M-02、执行计划 §3.0/§3.4
- **范围**：新增 `scripts/doctor.py`、`cli.py` 本地命令入口；覆盖 Python 版本、依赖锁与环境一致性、配置/schema/secret 引用、端口占用、数据目录写权限、磁盘余量、Redis 连通性。
- **动作**：逐项检查输出 `OK/WARN/FAIL` + 修复建议；失败非零退出；`--json` 输出确定性结构；检查只读不改环境；Secret 只报告引用与解析结果，不回显明文。
- **验收**：健康临时配置返回 0；缺失 secret/非法配置/端口占用/低磁盘/Redis 不可达返回非零并给建议；单测覆盖成功与失败路径；生产类型门禁通过。
- **状态**：CLOSED-PENDING-REVIEW（2026-12-29 实施：`scripts/doctor.py` + `cli.py doctor` + `tests/test_doctor.py` 11 例）

### M10-T1 测试工程治理（TST-DEP-01 / WIN-TYPE-01）
- **台账来源**：BATCH-41 §2 S1-4/S1-6
- **范围**：`tests/`、`scripts/quality_gate.py`、`scripts/type_gate.py`、`.github/workflows/`
- **动作**：逐文件梳理 `pynng`/`redis`/`promtool`/Windows 用例，区分「干净开发环境缺依赖」与「生产门禁缺依赖」；前者统一有理由 skip 且汇总可见，后者仍 0 skip 失败；Windows 类型门禁在真实 runner 复验后再改。
- **验收**：本机完整依赖 0 skipped 不倒退；干净环境输出明确缺失依赖清单；不得用 skip 掩盖真实失败。
- **状态**：CLOSED-PENDING-REVIEW（2026-12-29 BATCH-44：`quality_gate.py` 增加 skip 原因归类/缺失依赖汇总与显式 `--allow-optional-skips` 本地 reduced 模式（默认严格 0 skip）；Windows job 增加 `scripts/type_gate.py --production` 与 `PYTHONUTF8=1`；新增门禁策略自测；真实 Windows Runner/CI 证据仍归 M12）

### M11-T1 台账漂移收口与复核队列
- **台账来源**：NO-GO 报告 §1.4、RC-P6/RC-P2
- **范围**：`docs/`（guidance/execution-plan/BATCH40/BATCH41）
- **动作**：修正 P-06/制品/待复核的过期描述；把 `CLOSED-PENDING-REVIEW` 整理为逐项复核队列（责任人/证据 hash/结论）；每条任务状态与本看板互链。
- **验收**：同一事项在 guidance/plan/roadmap 状态一致；无过期描述；复核队列可逐项签核。
- **状态**：CLOSED-PENDING-REVIEW（2026-12-29 BATCH-44：新增 `docs/review-queue.md` 逐项复核队列（签字栏留空）、`docs/BATCH44_STEPWISE_RECORD.md` 收口记录；guidance §0.2 增加唯一状态快照，§6.40 记录本批，§6.0.1 指向复核队列；队列独立复核仍需责任人完成）

## 3. Wave 2：P3 内部能力（可与 Wave 1 并行，按到期日）

| 任务 | 模块 | 内容 | 验收 | 状态 |
|---|---|---|---|---|
| `Q-P3-01` | M02 | Secret 轮换自动化/SIGHUP 热重载或明确滚动重启 SOP + 轮换指标/审计 | 轮换可观测、失败显式；测试覆盖失败路径 | `CLOSED-PENDING-REVIEW`（BATCH-47 本地完成：`docs/SECRET_RELOAD_ADR.md` 滚动重启 SOP、4 个无 label 轮换/旧 token 拒绝指标、`secret:rotation`/`auth:reject` 审计、6 例无明文失败测试；真实密钥注入/集群滚动/90 天轮换归 M12） |
| `M-01` | M01/M02/M03/M04 | 公共 API docstring/类型覆盖、死代码清理 | 公开契约有类型/docstring；行为不变；门禁通过 | `CLOSED-PENDING-REVIEW`（BATCH-48 公共导出模块级 API 231/231 docstring+类型 100%，`docs/public-api-audit.md`；类内方法/死代码边界记录，全量 1121 passed / 264 文件） |
| `M-03` | M07/M10 | 依赖/SBOM 自动安全巡检与升级节奏、跨平台评估 | 巡检节奏与升级/回滚流程文档化、可执行 | CLOSED-PENDING-REVIEW（本地文档 `docs/dependency-governance.md`；真实 CI 定时巡检证据归 M12） |
| `M-04` | M08/M09 | 混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板 | 季度演练计划 + 可复核证据模板/看板 | PARTIAL（`docs/drill-cadence.md` + `scripts/capacity_report.py` 本地交付；真实演练/看板部署归 M12） |
| `M-05` | M09 | 结构化观测与容量规划模板 | 统一字段/脱敏审计/容量模板评审通过 | CLOSED-PENDING-REVIEW（`docs/observability-and-capacity-template.md`；人工评审栏留空） |

## 4. Wave 3：外部取证（M12，`BLOCKED-EXTERNAL`，不可代码替代）

| 证据项 | 责任人角色 | 当前状态 |
|---|---|---|
| 同 commit 真实 CI（quality/gate_perf/supply_chain/gate，Windows portable、promtool、0 skip）与签名制品上传验签 | 平台/发布 | BLOCKED-EXTERNAL |
| 真实集群多 AZ / 滚动失败自动回滚 / PDB 节点排空 | 基础设施/运维 | BLOCKED-EXTERNAL |
| 掉电注入实测 RPO≤5s / RTO≤60s | 运维/业务 | BLOCKED-EXTERNAL |
| 对象存储 WORM 合规锁 / 不可变副本 / 销毁审批演练 | 合规/安全/业务 | BLOCKED-EXTERNAL |
| NNG 网络边界现场核查 + 密钥 90 天轮换制度留证 | 安全/运维 | BLOCKED-EXTERNAL |
| 真实 Redis 7.2 双轨灰度/回滚/消费组接管/密钥轮换/真实重启 | 平台/消息/安全 | BLOCKED-EXTERNAL |
| 真实 4h soak、容量基线重测、混合负载峰值、RTO/RPO 复核 | 性能/可观测/QA | BLOCKED-EXTERNAL |
| `promtool check rules`、12 条告警真实触发、Windows Runner、bandit 复扫 | 平台/可观测/安全 | BLOCKED-EXTERNAL |
| 当前 HEAD 制品/SBOM/签名重冻结与验真（旧制品归档） | 发布 | BLOCKED-EXTERNAL（需授权+密钥） |

## 5. Wave 4：人工签核与 GO 评审（M12，独立于代码批次）

- 逐项复核 `CLOSED-PENDING-REVIEW`（BATCH-33~41、R11/R12、F-06、P-06、M-P2-02 等），责任人填写复核人/日期/证据 hash/结论。
- `docs/go-approval.json` 13 字段、§6.0.1 复核表、D-P0-01 RPO/RTO、G-02 保留/WORM/销毁、R-06、S-07/S-08 由业务/风控/合规/安全/运维独立签字，不用 AI 代录。
- 12 条告警阈值与 SLO 阈值责任人签字；P3 未完成项取得书面风险接受或明确延期。
- 最终候选提交：全量门禁 0 skip + 重冻结/验签 + 证据 manifest `--verify` + 独立审核 + GO 评审签字；任一未满足保持 **NO-GO**。

## 6. 本轮（BATCH-42）实施范围与进度

| 任务 | 模块 | 交付物 | 状态 |
|---|---|---|---|
| `M09-T1` | M09 | `scripts/doctor.py` + `cli.py doctor` + `tests/test_doctor.py`（11 例） | CLOSED-PENDING-REVIEW |
| `M07-T1` | M07 | `scripts/release_check.py` + `tests/test_release_check.py`（7 例） | CLOSED-PENDING-REVIEW |
| 看板 | M11 | 本文件 | CLOSED-PENDING-REVIEW |

验证（2026-12-29 BATCH-42，当时快照）：`ruff check` / `ruff format --check`（258 文件）通过；`type_gate.py --production` 0 errors / 0 files；新测试 + `test_cli.py` 共 **79 passed**；全量 pytest **1065 passed / 1 failed**，唯一失败为 `tests/test_capacity_soak.py::test_redis_catchup_real_backlog_drain_passes_and_cleans_up`（本机隔离 Redis 未设口令，URL 无 `***` 可脱敏；属环境前提差异，未改测试/阈值，完整门禁按 guidance §0.1 使用带口令受控测试 Redis）。`release_check.py` 实跑已正确报出 `artifact_verify` FAIL（制品仍绑定 `3091a78`），未伪造绿灯。

## 7. 本轮（BATCH-44）分步推进

| 任务 | 模块 | 交付物 | 状态 |
|---|---|---|---|
| M08-T1 | M08 | `scripts/deploy/rollout_rollback.py::validate_manifest` 505 行拆为编排 + 12 个纯校验 helper，行为/文案顺序由 21 例回归锁定 | CLOSED-PENDING-REVIEW |
| M10-T1 | M10 | `quality_gate.py` skip 分类/缺失依赖清单/显式 `--allow-optional-skips`；Windows job `type_gate.py --production`；门禁策略自测 | CLOSED-PENDING-REVIEW |
| M11-T1 | M11 | `docs/review-queue.md`、`docs/BATCH44_STEPWISE_RECORD.md`、guidance §0.2 快照/§6.40 | CLOSED-PENDING-REVIEW |
| M01-T1（本地完成） | M01/M02/M04 | BATCH-44 拆分 `handle_run_once`/`run_once`/`_reconcile_one` 等；BATCH-46 拆分 `run.main`、`_worker_main`、`HealthServer.__init__`、`_start_http`、`_discover_and_build`、`_should_execute` 并补 7 个特征测试；全量门禁 1084 passed / 0 skipped | CLOSED-PENDING-REVIEW |
| M02-T1/Q-P3-01（本地完成） | M02/M11 | BATCH-47 新增 `docs/API_CONTRACT_MATRIX.md`、`tests/test_api_endpoint_matrix.py`、`docs/SECRET_RELOAD_ADR.md`、`tests/test_secret_rotation_q_p3_01.py`；`_post_service_control` 104→15；轮换指标/审计；全量门禁 1116 passed / 0 skipped / 263 文件 | CLOSED-PENDING-REVIEW（真实轮换/CI 归 M12） |
| M01/M03/M04 收口（本地完成） | M01/M03/M04/M10 | BATCH-48 新增 `docs/public-api-audit.md`、`docs/exception-audit.md`、`tests/test_m01_m03_m04_quality_contracts.py`（5 例）；公共导出 231/231 契约；23 处裸静默显式分级（运行时 AST 0）；拆 `cli.main` 140→29、`RedisConsumerTask.__init__` 137→76、`create_bus` 73→15；全量门禁 1121 passed / 0 skipped / 264 文件 | CLOSED-PENDING-REVIEW（M01~90%/M03~90%/M04~91%；bandit 环境缺失待补，真实 CI/外部证据归 M12） |
| M09-M04/M-05 | M09/M08 | `docs/observability-and-capacity-template.md`、`docs/drill-cadence.md`、`scripts/capacity_report.py` + `tests/test_capacity_report.py`（8 例） | CLOSED-PENDING-REVIEW（真实演练/看板归 M12） |
| M07-M03 | M07/M10 | `docs/dependency-governance.md`；CI 纳入 doctor 冒烟 | CLOSED-PENDING-REVIEW（真实巡检证据归 M12） |
| M12 | M12 | `docs/external-evidence-plan.md` E1–E9 计划与空白检查单（未执行、未伪造） | BLOCKED-EXTERNAL |
| 架构结论 | M01–M12 | 曾建立的 `modules/` 门面层经评估不符合真实模块化目标，已**全部撤回**并恢复 `core/` 等原目录组织 | 已撤回（不保留门面/清单/测试） |

验证（2026-12-29 BATCH-44，当时快照）：`ruff check` / `ruff format --check`（**260 文件**）通过；`type_gate.py --production` **0 errors / 0 files**、core `type_gate.py` 0/0、audit mypy 8 文件通过；定向回归（`test_quality_gate.py` / `test_capacity_report.py` / `test_deployment_rollout.py` / `test_cli.py`）**100 passed**；全量 pytest（临时无口令 Redis）**1076 passed / 1 failed**，唯一失败仍为 `test_capacity_soak.py::test_redis_catchup_real_backlog_drain_passes_and_cleans_up` 的 URL 脱敏断言（环境前提差异，未改测试/阈值）。**当时未提交；后续 BATCH-41~44 已提交为 `f9ead62`、仍未 push/重冻结**，制品仍绑定 `3091a78`、证据清单仍绑定 `b8b7178`，整体仍 **NO-GO**。

> 后续每个模块单独开一轮：按本看板领任务 → 实施 → 定向与全量门禁 → 回写对应状态与台账。不要在一个会话里跨 3 个以上模块混改。
