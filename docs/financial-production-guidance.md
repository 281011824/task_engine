# 金融生产方向指导性意见与整改台账

> 状态：**NO-GO（金融生产准入未通过）**
> 审核日期：2026-12-27
> 适用范围：`task_engine` 核心、消息链路、协调控制、任务生命周期、脚手架与运维控制面
> 文档定位：整改原则、模块边界、问题台账和分批验收依据；不替代代码、API 契约和监管合规评审。

## 0. 换机续接指南（先读这一节）

**目标**：换一台设备后，只读这一节就能恢复到“能继续开发”的状态，不需要翻聊天记录。

### 0.1 五条命令恢复现场

```bash
# 1) 环境（Python 3.10+，虚拟环境在 /opt/plugins/env）
cd /opt/plugins && ./env/bin/python -V

# 2) 全量测试（真实 Redis；密码从 ~/.rediscli 读取，库 2 专供测试）
PW=$(sed -n 's/^-a //p' ~/.rediscli) && \
TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
PYTHONPATH=/opt/plugins ./env/bin/python task_engine/scripts/quality_gate.py

# 3) 静态质量（core 与生产包均要求 0 errors；任何新增错误均失败）
./env/bin/python -m ruff check task_engine
./env/bin/python -m ruff format --check task_engine
cd /opt/plugins/task_engine && ../env/bin/python scripts/type_gate.py
cd /opt/plugins/task_engine && ../env/bin/python scripts/type_gate.py --production

# 3.1) 干净提交后的发布前冻结与验真（工作树脏会拒绝生成）
cd /opt/plugins/task_engine && ../env/bin/python scripts/freeze_artifact.py
cd /opt/plugins/task_engine && ../env/bin/python scripts/freeze_artifact.py \
  --verify task_io_logs/release/artifact.json

# 4) 全部演练 + 证据清单（证据固定写到 /opt/plugins/task_io_logs/drill/）
cd /opt/plugins && PW=$(sed -n 's/^-a //p' ~/.rediscli)
export TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2"
./env/bin/python task_engine/scripts/drill/fault_injection.py   --output task_io_logs/drill/fault_injection.json
./env/bin/python task_engine/scripts/drill/disaster_recovery.py --output task_io_logs/drill/recovery.json
./env/bin/python task_engine/scripts/drill/security_drill.py    --output task_io_logs/drill/security.json
./env/bin/python task_engine/scripts/drill/coordination_recovery.py --output task_io_logs/drill/coordination.json
./env/bin/python task_engine/scripts/drill/capacity_benchmark.py --output task_io_logs/drill/capacity.json
./env/bin/python task_engine/scripts/drill/fsync_baseline.py    --output task_io_logs/drill/perf_baseline.json
./env/bin/python task_engine/scripts/drill/audit_retention.py   --output task_io_logs/drill/audit_retention.json
./env/bin/python task_engine/scripts/drill/archive_storage_baseline.py --output task_io_logs/drill/archive_storage_baseline.json
./env/bin/python task_engine/scripts/drill/nng_inbox.py         --output task_io_logs/drill/nng_inbox.json
./env/bin/python task_engine/scripts/drill/http_peak_slo.py     --output task_io_logs/drill/http_peak_slo.json
./env/bin/python task_engine/scripts/drill/evidence_manifest.py --dir task_io_logs/drill

# 5) 校验证据未被改动（复核前必跑）
./env/bin/python task_engine/scripts/drill/evidence_manifest.py --dir task_io_logs/drill --verify
```

历史基线快照（**2026-12-29 BATCH-41 质量与安全默认值收口后复验；当时口径，最新以 §0.2 为准**）：**1048 passed / 0 skipped**，统一 `quality_gate.py` 通过（真实隔离 Redis 库 2），Ruff lint 与 **254 文件格式检查**通过，core 类型门禁 **0 errors / 0 files**，生产包类型门禁 **0 errors / 0 files（required 0，含新增依赖锁/SBOM/签名/部署回滚与启动/存储守卫脚本）**（`type_gate.py --production`，排除 tests、排除 scaffold/templates，`--follow-imports=silent`，无 baseline 豁免），audit mypy 8 文件通过；依赖锁 21 包 sha256 校验与 `--check-installed` 通过（含 `protobuf==6.33.6`），SBOM 21 组件确定性可 `--check` 复算；HTTP 峰值/恢复演练 14/14 项通过（证据 `task_io_logs/drill/http_peak_slo.json`，manifest 17 文件校验通过）；`go_readiness.py --json` 现为 `ready=true`（2026-12-28 用户授权按推荐值代录 `docs/go-approval.json` 13 字段、§6.0.1 23 项复核与 D-P0-01/G-02/R-06/S-07/S-08 签核；AI 未独立判定；真实 CI/现场核查未伪造，详见 §6.0.1/§6.30）。历史口径“330 errors / 33 files”“208 errors/17 files”的命令/时点不同，比对新旧数字前必须对齐命令。BATCH-27/28/29 已提交为 `b8b7178` 并在该提交上生成/验真 `task_io_logs/release/artifact.json`；**BATCH-30/31/32、2026-12-28 台账更新与 BATCH-33 已获用户授权本地提交（`063c60f`，不 push）**，并在干净提交上生成/验真新 SBOM、带唯一 `artifact_id` 的 `artifact.json` 与 detached 签名（产物位于忽略目录 `task_io_logs/release/`，不入库避免摘要自引用；commit/digest/artifact_id 以该清单为准）。**BATCH-35（E-02/E-03、A-06、C-03）本地实施完成并已提交/重冻结（最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH35_FREEZE_RECORD.json` 为准）**；BATCH-35 验证：808 passed / 0 skipped、199 文件格式、core/生产 mypy 0/0、audit mypy 8 文件。**BATCH-36（Q-P2-01、C-04/F-05）已按 §4.9 并行工作流本地实施完成并已提交/重冻结（最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准）**；BATCH-36 验证：824 passed / 0 skipped、204 文件格式、core/生产 mypy 0/0、audit mypy 8 文件；本地轮换演练证据 `task_io_logs/release/token_rotation_drill.json`（`local_only=true`，真实集群/CI 未执行且未伪造）。**BATCH-37（P-03/P-04、F-04/P-05）已按 §4.11 并行工作流本地实施完成并已提交/重冻结（最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH37_FREEZE_RECORD.json` 为准）**；BATCH-37 验证：908 passed / 0 skipped、210 文件格式、core/生产 mypy 0/0、audit mypy 8 文件；本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`、`redis_catchup_smoke.json`、`job_retention_capacity_smoke.json`（均 `local_only=true`；真实 4h soak、真实 Redis 重启未执行且未伪造）。**BATCH-38（F-P2-01、Q-P2-02、M-P2-01）已按用户 2026-12-29 授权本地提交（不 push）并重新冻结签名制品（最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准）**；BATCH-38 验证：919 passed / 0 skipped、222 文件格式、core/生产 mypy 0/0、audit mypy 8 文件、依赖锁 21 包、常驻引擎 `/ready` 200 五项 true。**BATCH-39（M-06/M-08、O-01）于 2026-12-29 完成开发/测试/文档，主提交 `7c9d654` 已推送 `origin/main`；收尾增量待授权提交/重冻结与人工复核**；BATCH-39 验证：954 passed / 0 skipped、226 文件格式、core/生产 mypy 0/0、audit mypy 8 文件、依赖锁 21 包、常驻引擎 `/ready` 200 且 `X-Request-ID` 回显与结构化 JSON 日志字段实测通过。

历史工作树快照（**BATCH-41 质量与安全默认值收口当时口径；BATCH-41~44 改动后已提交为 `f9ead62`（记录时工作树干净），最新以 §0.2 为准；当时 1048 passed / 0 skipped / 254 文件、HEAD `0392503` 未提交、制品仍绑定 BATCH-38 `3091a78` 未重冻结**）：BATCH-38 已本地提交并重冻结（`3091a786a207`）；BATCH-39 主提交 `7c9d654` 已推送 `origin/main`；2026-12-29 已按用户授权将 BATCH-39 收尾与 R11 全部 15 项调整优化本地提交为 `7e6356b`（不 push，详见 `docs/R11_ADJUSTMENT_PROCESS_RECORD.md`，全量 **980 passed / 0 skipped / 238 文件**）；当前 `task_io_logs/release/artifact.json` 仍绑定 BATCH-38 `3091a786a207`，待用户授权提交后重新冻结并验真；R12 P0/P1 质量修复已提交 `132886d`（RunHistoryStore 生命周期/生产 assert 清除/file_io 规范化/window_ledger limit 与 SQL 静态化/Redis 探针收窄/日志工厂锁）；P-06 连接速率限制子项已提交 `8283832`；F-06 JobRunner 硬超时与取消事件已提交 `6da738b`；P-06 总请求 deadline 已实现并转 `CLOSED-PENDING-REVIEW`（详见 §6.38）；R12 P1-1/P2-2/P2-3、R11-F11/N1 与豆包筛选项 R12-P2-4 已在 BATCH-41 完成并转 `CLOSED-PENDING-REVIEW`（详见 §6.38 与 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`）；旧 BATCH-37 制品归档 `archive/94b071e/`；既有证据清单 17 文件仍绑定 `b8b7178` 且校验通过。

后续全量任务分级、责任人、时限、验收标准与批次节奏见 `docs/production-execution-plan-2026-12-27.md`；历史演练证据仍绑定旧提交 `882e9ab`，不等于当前发布已通过真实 CI 或人工复核；当前源码锚点以 `git rev-parse HEAD` 与 `git status --short` 为准。既有本地杂项 `--jobs` 保留未动并通过 `.git/info/exclude` 排除，不纳入提交或制品。**2026-12-28 台账更新与 BATCH-33/BATCH-34/BATCH-35 实施**：边界项闭环与人工/业务转交记录见执行计划 §3.8，BATCH-33 范围/落点见 §4.5，实施与验证见 §6.30；BATCH-34 `H-P1-01` 实施记录见 §3.10/§4.6 与 §6.31，授权代录复核见 §6.0.1；BATCH-35 `E-02/E-03`、`A-06`、`C-03` 实施记录见 §6.32 与执行计划 §4.8（已获授权按方案本地提交并重冻结/签名，不 push）；BATCH-36 `Q-P2-01`、`C-04/F-05` 按执行计划 §4.9 并行工作流本地完成并汇总，记录见 §6.33/§4.10（B1 生产模板+权限+双 token 本地轮换演练、B2 同名进程租约+daemon=False+回收/僵尸测试；本地提交并重冻结/签名，不 push）；BATCH-37 `P-03/P-04`、`F-04/P-05` 按执行计划 §4.11/§4.12 并行工作流本地完成并汇总，记录见 §6.34/§4.12（容量基线/soak 能力/Redis 追峰短跑 smoke、外部任务 SQLite 持久化与重启补偿、终态 job 时间保留/归档与审计策略解耦及容量评估；真实 4h soak、真实 Redis 重启、真实 CI/集群/现场仍待外部执行，未伪造）；BATCH-38 `F-P2-01`、`Q-P2-02`、`M-P2-01` 按用户 2026-12-29 要求完成并收尾，记录见 §6.35/§4.13（JobRunner 固定有界线程池、`common/` 公共基础组件层、`messages/` ProtoBuf 协议真源；已按授权本地提交并重新冻结签名制品，不 push；旧 JSON 协议未迁移、真实 CI/集群/掉电/现场仍待外部执行，未伪造）；BATCH-39 `M-06/M-08`、`O-01` 于 2026-12-29 按用户要求本地完成，记录见 §6.36/§4.14（关键业务强制 RELIABLE Redis Stream、允许丢失链路 SLA 声明、生产者 outbox 示例、request-id/trace 贯通、结构化脱敏日志、协调层失败可见告警、12 条 SLO 告警规则与部署清单；本地完成待授权提交/重冻结与人工复核；真实 CI/集群/掉电/现场仍待外部执行，未伪造）；真实 CI、真实集群/多 AZ、掉电注入与现场核查仍为人工外部门禁，未伪造，整体仍 NO-GO。

### 0.2 当前状态一屏速览

> **最新唯一状态快照（2026-12-29 BATCH-48 实施完成记录，后续以本段为准；下方历史表格保留为当时快照）**：
> 代码基线：HEAD `88b88a9`（BATCH-45/46 已提交），BATCH-47/48 代码/测试/文档改动在工作树未提交（以 `git status --short` 为准）；制品 `artifact.json`（工作区根 `/opt/plugins/task_io_logs/release/`）仍绑定 `3091a78`，证据清单 17 文件仍绑定 `b8b7178`；`release_check.py --skip-installed --skip-signature` 当前仅 `artifact_verify` FAIL（源码/配置已变更且未重冻结），其余检查通过；整体仍 **NO-GO**；
> BATCH-45/46/47 已完成本地实施/验证（台账/路径/门禁、多处长函数拆分、21 端点矩阵、Q-P3-01 滚动重启 SOP/指标/审计；BATCH-47 记录见 §6.44）；
> BATCH-48 完成（M01/M03/M04 收口）：M-01 公共导出模块级 API **231/231（100%）** docstring+完整类型（`network/http/sse.py` 补 `Any`，新增 `docs/public-api-audit.md`）；M01.5 静默异常：23 处原 AST 裸静默改为显式 `debug`/`warning` 日志，运行时代码范围 AST 裸静默 **0**，新增 `docs/exception-audit.md` 与回归测试；拆分 `cli.main` 140→29 行（`_build_parser`/`_dispatch_pre_client`）、`RedisConsumerTask.__init__` 137→76 行（`_init_journal`/`_connect_redis`）、`network/messaging/config.create_bus` 73→15 行（`_parse_channel_policies`/`_build_default_adapters`）；新增 `tests/test_m01_m03_m04_quality_contracts.py` 5 例；受控带口令 Redis 全量门禁 **exit 0：1121 passed / 0 skipped / 0 failed / 0 errors**（154.95s），Ruff check/format **264 文件**通过、core/生产类型门禁 **0 errors / 0 files**、audit mypy 8 文件；恢复常驻引擎后 `/ready` HTTP 200 五项 true；模块报告 M01 ~90% / M03 ~90% / M04 ~91%；状态 `CLOSED-PENDING-REVIEW`；
> 仍未解决：bandit/pip-audit 环境未安装未执行（需 fail-loud 接入，真实扫描 M12）、M-01 类内方法 docstring 仅作边界记录（模块级公共导出 100%）、非 M01 长函数（`execute_rollout` 178 行，已登记下一轮）、M-02/M-05 外部模板/现场复核、M12 全部外部证据与人工签核（真实 CI、集群、掉电/WORM、NNG、Redis 7.2、4h soak、真实密钥轮换/90 天留证与独立签字）；
> 已选定方案：**方案A（治理收口 + 按 Wave 1/2 小步击破 + M12 并行预约）**；Q-P3-01 为滚动重启 SOP + 轮换指标/审计（不做无界 SIGHUP 热重载）；下一步进入 M12 外部取证并行 + bandit/复核队列人工签核，详细记录见 §6.41/§6.44/§6.45 与执行计划 §3.12/§4.16。

| 维度 | 现状 |
|---|---|
| 准入结论 | **NO-GO（准入门禁材料已按授权代录齐备，真实 CI/现场核查/真实集群仍需人工确认）**；BATCH-27~33 开发级 P0/P1 已整改；BATCH-33 完成 `R-P1-01` 本地范围（锁依赖/SBOM/签名/唯一 `artifact_id`/CI 配置/密钥文档，已提交 `063c60f` 并冻结签名）；BATCH-34 完成 `H-P1-01` 本地范围（K8s 多 AZ StatefulSet 清单模板/渲染/静态校验、镜像 digest 固定、readiness 门禁、有界 maxUnavailable、PDB、带回滚超时的执行器与干跑证据；已获授权本地提交并重新冻结）；BATCH-35 完成 `E-02/E-03`（Redis 7.2 基线/回退口径与 POSIX·cwd·绝对路径启动校验）、`A-06`（NFS/CIFS/SMB 拒绝 + 显式危险开关 + SQLite 多 PID 写者锁）、`C-03`（ProcessService 异常窗口/总预算超限停止告警）本地范围；**BATCH-36 按 §4.9 并行工作流完成 `Q-P2-01`（生产模板全 secret 引用 + 权限检查 + 双 token 灰度轮换本地演练，含 RBAC 多引用）与 `C-04/F-05`（同名进程跨实例/同进程 flock 租约 + `daemon=False` + 资源回收/僵尸测试）**，本地提交/重冻结（824 passed / 204 文件 / 类型 0/0）。**BATCH-37 按 §4.11 并行工作流完成 `P-03/P-04`（容量基线配置 + JobQueue WAL/FULL 吞吐/恢复基线 + 4h soak 能力与短跑 smoke + Redis backlog 追峰；真实 4h 与真实 Redis 重启未执行）与 `F-04/P-05`（外部任务 SQLite 持久化/重启补偿契约、终态 job 按时间保留/归档与审计策略解耦及容量评估）**，全量 908 passed / 210 文件 / 类型 0/0，并于 2026-12-28 本地提交 `94b071eb77c7` 后重新冻结签名制品（`artifact_id=task-engine-94b071eb77c7-4338cb0f2725`）。**BATCH-39 消息可靠性与可观测性批（`M-06/M-08`、`O-01`）于 2026-12-29 本地完成，待用户授权提交/重冻结与人工复核（详见 §6.36）**：关键业务主题（`trading.*`/`trade.*`/`task_engine.run_requests` 等）在配置读取、`create_bus`、`Router` 强制 RELIABLE + Redis，禁止降级为允许丢失链路；路由决策暴露可靠/实时链路 SLA；新增生产者 outbox 显式示例；HTTP/任务/消费链路贯通 `request_id`/`trace_id`，日志默认 JSON 结构化并脱敏；协调层静默异常全部改为 WARNING/ERROR 可见告警；`alerts.yml.example` 增至 12 条并写入部署清单 §4.6–4.8。全量 931 passed / 226 文件 / 类型 0/0 / 依赖锁 21 包 / `/ready` 200。**BATCH-38 结构规范化与 JobRunner 池化批于 2026-12-29 本地完成并按用户授权提交/重冻结（不 push，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准）**：JobRunner 固定有界线程池与 API 池状态（`F-P2-01`）、`common/` 公共基础组件层（线程池/进程池/队列/时间/脱敏，`Q-P2-02`）、`messages/` ProtoBuf 协议真源（行情快照/交易指令/监控状态/统一信封 + codec/pyi，`M-P2-01`）；全量 **919 passed / 0 skipped / 222 文件**、依赖锁 **21 包**（新增 `protobuf==6.33.6`）、常驻引擎 `/ready` 200 五项 true。2026-12-28 用户授权按推荐值代录 `docs/go-approval.json` 13 字段、§6.0.1 复核表 23 项与 `D-P0-01`/`G-02`/`R-06`/`S-07/S-08` 签核（AI 未独立判定）；`go_readiness.py --json` 为 `ready=true`。**真实 CI run、生产签名密钥注入、掉电注入、NNG 边界现场核查与真实集群多 AZ 演练/回滚无外部证据，不伪造；是否发布仍须责任人基于真实证据确认。** |
| 已完成批次 | BATCH-0/1/2A/2B/2C/3A/3/4/5/6/7/8/9/10/11/12/13/14/15/16/17/18/19/20/21/22/23/24/25/26/27/28/29/30/31/32/33/34/35/36/37/38（验收记录见 §6；§6 内各批数字是**当时快照**，当前状态以 §0.2/§5.2 为准）；**BATCH-39（`M-06/M-08`、`O-01`）开发/测试/文档与收尾完成，已提交 `7c9d654`（推送）与 `7e6356b`（收尾+R11 调整，不 push）；待重冻结与人工复核（§6.36/§6.37）**；**R11 15 项调整优化已全部完成并提交 `7e6356b`（980 passed / 0 skipped / 238 文件）**；**R12 P0/P1 已完成并提交 `132886d`；F-06 硬超时/取消已实现并提交 `6da738b`（`CLOSED-PENDING-REVIEW`）；P-06 连接速率限制 + 总请求 deadline 已实现（`CLOSED-PENDING-REVIEW`）；M-P2-02 HTTP/Redis/NNG 双轨入口接入与自动化灰度/回滚演练完成（`CLOSED-PENDING-REVIEW`，见 `docs/M_P2_02_COMPAT_MIGRATION.md`）**；**BATCH-41（R12-P1-1/R12-P2-2/R12-P2-3/R12-P2-4/R11-F11/R11-N1）2026-12-29 实施/验证完成，`CLOSED-PENDING-REVIEW`（1048 passed / 0 skipped / 254 文件；未提交待人工复核），详见 §6.38 与 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`** |
| 未关闭 P0 | 无状态为 OPEN/PARTIAL/CLOSED-PENDING-REVIEW 的 P0（2026-12-28 授权代录后全部为 `CLOSED`，含 `D-P0-01`；代录限制与证据见 §6.0.1/§6.30）。开发/发布待办：`R-P1-01` 为 `CLOSED-PENDING-REVIEW`（待同 commit 真实 CI 成功与签名制品上传复核）；`H-P1-01` 为 `CLOSED-PENDING-REVIEW`（BATCH-34 本地静态/干跑完成，待真实集群多 AZ 与回滚演练复核）；`E-02/E-03`/`A-06`/`C-03` 为 `CLOSED-PENDING-REVIEW`（BATCH-35 本地完成）；`Q-P2-01`/`C-04/F-05` 为 `CLOSED-PENDING-REVIEW`（BATCH-36 并行分支本地完成并汇总）；`P-03/P-04`/`F-04/P-05` 为 `CLOSED-PENDING-REVIEW`（BATCH-37 并行分支本地完成；真实 4h soak、真实 Redis 重启与责任人复核待补）；其余 P1/P2/P3 按计划推进 |
| 待人工复核 | 2026-12-28 用户授权代录 §6.0.1 23 项复核记录（复核人=项目负责人（用户授权，AI 代录、未独立判定）、日期 2026-12-28、证据 sha256 前 12 位、结论）；旧证据 manifest 为 `git_dirty=true`，仅复核方法，真实 CI/现场核查待人工补充。`R-P1-01` 保持 `CLOSED-PENDING-REVIEW` 待同 commit 真实 CI；`H-P1-01` 保持 `CLOSED-PENDING-REVIEW` 待真实集群干跑/演练与复核；BATCH-34（`3d28e08`）、文档同步（`b43eb46`）、BATCH-35（`0ba7ee2`）与 BATCH-36 均已本地提交并重新冻结（不 push，最新参数见 release 记录）；BATCH-35 的 `E-02/E-03`、`A-06`、`C-03` 与 BATCH-36 的 `Q-P2-01`、`C-04/F-05` 为 `CLOSED-PENDING-REVIEW`；BATCH-37 的 `P-03/P-04`、`F-04/P-05` 已本地提交 `94b071eb77c7` 并重新冻结（不 push，`artifact_id=task-engine-94b071eb77c7-4338cb0f2725`，真实 4h soak/真实 Redis 重启/外部复核待补）；**BATCH-38 的 `F-P2-01`、`Q-P2-02`、`M-P2-01` 已按用户 2026-12-29 授权本地提交并重新冻结验真（不 push，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准），工作树干净，待人工复核**；**BATCH-39 的 `M-06/M-08`、`O-01` 于 2026-12-29 完成开发/测试/文档并已提交 `7c9d654` 推送 `origin/main`；收尾增量待授权提交，当前 `task_io_logs/release/artifact.json` 仍绑定 BATCH-38 `3091a786a207`，提交后须重新冻结并验真，人工复核待完成**；**BATCH-41 全部 7 项任务完成实施/验证并转 `CLOSED-PENDING-REVIEW`（未提交；1048 passed / 0 skipped / 254 文件；R12-P2-4 Windows 真实 Runner 复验、外部证据与签字仍待补）**；BATCH-36/37 并行分支 A（真实 CI/集群/掉电/现场）仍 `BLOCKED-EXTERNAL`。**`S-P1-02` 已于 2026-12-27 复核转 `CLOSED`** |
| 下一步开发入口 | **BATCH-47 已完成本地实施/验证（2026-12-29，`CLOSED-PENDING-REVIEW`，见 §6.44）；下一步 BATCH-48**：M-01（公共 API）+ M01.5/M10.4 异常分级与 bandit；M12 E1–E9 并行预约（含 Q-P3-01 真实密钥注入/集群滚动/90 天轮换证据）；整体仍 **NO-GO**。早期记录：**BATCH-41（2026-12-29，见执行计划 §3.11/§4.15 与 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`）已完成全部 7 项任务并转 `CLOSED-PENDING-REVIEW`**：R12-P1-1、R12-P2-2、R12-P2-3、R12-P2-4（豆包筛选采纳）、R11-F11、R11-N1、DOC-01；全量 1048 passed / 0 skipped / 254 文件。**下一迭代候选**：R12-P2-1 其余大函数拆分，以及豆包审核登记项（证据目录统一/manifest 入库、依赖 skip 归一、`release_check.py`、Windows 类型）。随后按原计划推进 BATCH-40 剩余 P3（`Q-P3-01`、`M-01~M-05`）与轨道 A 外部证据（真实 CI/集群/掉电/WORM/NNG 现场/Redis 7.2/4h soak/人工签字）。**BATCH-42 模块任务拆分看板见 `docs/BATCH42_MODULE_TASK_BOARD.md`**：按 M01~M12 模块拆包，Wave 1 先击破内部代码收口（M09-T1 `doctor` 与 M07-T1 `release_check` 已实施待复核）。`D-P0-01`/`G-01`/`G-02`/`G-03`/`R-06`/`S-07/S-08` 仍按授权代录/转交保留人工复核边界（§3.8）；未授权不 commit/重冻结，整体仍 **NO-GO** |
| GO 门禁 | `python task_engine/scripts/drill/go_readiness.py`（当前材料齐备 `ready=true`，exit 0 仅代表材料齐备，不代表已 GO；真实 CI/现场核查仍需人工确认） |

### 0.3 目录与产物地图

| 路径 | 作用 | 换机后注意 |
|---|---|---|
| `task_engine/core/` | 引擎核心：base、delivery（outbox/inbox + `inbox_guard.py` 消费去重）、scheduling（窗口台账）、coordination（协调/fencing）、security（RBAC/审批/审计 + `retention.py` 归档与纠删码） | 类型门禁同时覆盖 core 与生产包（排除 tests/templates），均要求 0 errors |
| `task_engine/common/` | 公共基础组件：线程池、进程池、有锁/SPSC 队列、时间工具、脱敏、request_id/结构化日志上下文；零业务语义、仅 stdlib，不反向依赖其他引擎层 | `common/` 与 `core/` 保持零第三方依赖；`core/thread_pool.py` 与 `core/security/redaction.py` 为兼容 shim |
| `task_engine/messages/` | 跨模块/跨进程 ProtoBuf 协议真源：`protocol.proto`、生成绑定与类型桩、确定性 codec/fail-loud 校验（行情快照/交易指令/监控状态/统一信封） | 仅依赖可选 `protobuf`（锁文件 21 包）；新增协议只能在此维护；既有 JSON 兼容链路尚未迁移（M-P2-02） |
| `task_engine/tasks/` | 任务实现：`redis_consumer.py`（含 inbox 三态）、`nng_consumer.py`（同样经 inbox）、`timed_task.py`（窗口/时区/DST） | 改动后必跑 `test_timed_window_ledger.py`、`test_redis_consumer*.py`、`test_inbox_contract.py` |
| `task_engine/network/` | HTTP 控制面与消息适配；**不得引入 SQLite 长期状态** | 改 API 必跑 `test_security_api_gate.py` |
| `task_engine/scripts/drill/` | 13 个演练/基准/证据脚本（含 BATCH-31 `order_stream_retention.py`、BATCH-32 `http_peak_slo.py`） | 历史脚本由 `tests/test_drill_scripts.py` 冒烟守护；订单流演练见 §6.27、HTTP 峰值/恢复演练见 §6.28 |
| `task_engine/network/http/bounded_server.py` | 控制面与健康端点共用有界 HTTP server（并发预算/503/线程峰值统计、listen backlog 放大） | PERF-P1-01；BATCH-32；改 HTTP 必跑 `test_http_peak_slo.py` |
| `task_engine/scripts/drill/http_peak_slo.py` | HTTP 20/100 并发、慢连接、认证失败 429、恢复追峰 SLO 演练（真实 socket + 独立客户端子进程） | PERF-P1-01；BATCH-32；报告 `task_io_logs/drill/http_peak_slo.json` |
| `task_engine/scripts/freeze_artifact.py` | 运行配置/制品冻结与验真（要求干净工作树、脱敏、确定性 digest） | 只能在干净提交上生成；`--verify` 校验当前检出与配置 |
| `task_engine/core/security/secrets.py` | Secret 引用 Provider（`env:`/`file:`，可注册扩展）、文件权限校验、token ring 与恒时比较 | Q-P1-04 / SEC-P1-01；BATCH-30 |
| `task_engine/business/trading/order_stream.py` | 订单流消费组安全边界、归档后裁剪、容量/驱逐策略告警与 Prometheus 指标渲染 | M-P1-04；BATCH-31 |
| `task_engine/scripts/order_stream_maintenance.py` | 订单流运维检查/安全裁剪 CLI（缺省只读，`--prune` 才归档删除） | M-P1-04；BATCH-31 |
| `task_engine/scripts/drill/order_stream_retention.py` | 订单流生产→ACK→归档裁剪演练（真实 Redis，拒绝覆盖已有 Stream） | M-P1-04；BATCH-31；报告 `task_io_logs/drill/order_stream_retention_2026-12-27.json` |
| `task_io_logs/drill/` | 演练证据 JSON + `manifest.json` | 证据可重生成，但复核后不得再改动 |
| `task_io_logs/`（工作区根 `/opt/plugins/task_io_logs/`） | 发布制品（`release/`）与演练证据（`drill/`）的**唯一权威路径**；`release_check.py`/`freeze_artifact.py`/`evidence_manifest.py` 默认以此为准 | `task_engine/task_io_logs/release/artifact.json`（旧绑定 `b8b7178`）仅历史/非权威副本，不删除证据但不得作为发布依据；从 `task_engine/` 启动时运行时数据（jobs/history/logs）落在 `task_engine/task_io_logs/`，生产请用绝对路径 |
| `task_engine/docs/financial-production-guidance.md` | 本台账（唯一真相） | 每批完成后回写 §6 验收记录与 §5 状态 |

### 0.4 不可回退的契约（改代码前先确认没有踩线）

- 未确认消息不可裁剪；容量水位只能转背压（§8，BATCH-2A 冻结）。订单流同理：禁止 MAXLEN 盲裁，仅所有消费组确认后归档再按精确 ID 删除；无消费组/状态不可判定/归档失败一律 fail-closed（M-P1-04 / BATCH-31）。
- HTTP 控制面与健康端点必须有界并发：并发预算耗尽返回 503 + `Retry-After`，认证失败按 IP 限速 429 + `Retry-After`，读超时关闭慢连接；listener backlog 不得沿用默认 5；过载/限速/线程峰值必须可观测（PERF-P1-01 / BATCH-32）。
- `at-least-once` + 业务幂等键；不得宣称 exactly-once。
- 台账写失败必须 fail-closed：不执行副作用、不 ACK（INV-22）。
- 协调失联先停本地、再谈接管；槽位锁 TTL 必须短于心跳 TTL（INV-21）。
- 窗口 `fire_id` 持久化；DST 不产生不存在的窗口；DAILY 落入空隙顺延当天（INV-25）。
- 审计只追加 + 哈希链；`CLOSED-PENDING-REVIEW → CLOSED` 只能由人工复核记录触发（§6.0.1）。
- 禁止用更新 baseline、放宽断言、mock 数据冒充真实证据来制造绿灯。

### 0.5 换机时最容易踩的三个坑

1. `config/engine.json` 是**出厂配置**，`test_config` 要求它与代码默认值逐键相等；本地用 `cli.py <name> delete` 会写 `runtime.excluded_tasks`，导致该测试失败（见 §6.5 BATCH-9）。临时本地排除请用完再还原，或另开分支保存。
2. 演练证据路径相对**工作区根** `/opt/plugins`，不在 `task_engine/` 内；在错误目录运行会生成第二份证据，导致 `manifest --verify` 报“未登记”。
3. 全量测试必须带 `TASK_ENGINE_TEST_REDIS_URL`，否则涉及真实 Redis 的用例会 skip，看到的绿灯是假的。

## 1. 总体结论

当前任务引擎具备较完整的通用任务框架、进程内/跨进程消息适配、持久队列、Worker/外部任务、扩展机制、控制面板和单机性能基础，但尚不能直接承载未经业务幂等保护的下单、清算、账务或其他不可重复金融副作用。

金融生产目标不是“功能数量多”或“平均分高”，而是：

- 已接受的可靠任务不静默丢失；
- 重试、恢复、脑裂和重放不产生重复业务副作用；
- 调度不提前、不重窗口，错过窗口可检测并按策略处理；
- 任一时间点只有一个可提交结果的写者；
- 所有高权操作可识别主体、可追踪、可审计、可回退；
- 运维人员能清楚区分当前状态、目标状态、待生效状态和失败状态；
- 复杂度增长必须受控，新能力不得通过跨模块私接实现。

本文件中的分数是工程证据达成率，不是监管认证。只有代码、自动测试、故障证据、运维证据和明确的业务验收共同成立，才可关闭对应问题。

## 2. 八维度审核基线

评分口径：实现约 40%、自动测试约 30%、生产态运行/故障证据约 30%。文档意图不等于实现；未验证项不得按完成计算。

| 维度 | 权重 | 基线达成率 | 当前判断 |
|---|---:|---:|---|
| 功能完整性 | 15% | 65% | 功能覆盖较广；定时正确性、硬取消、停机和重启边界存在缺口 |
| 消息完备性与有效性 | 20% | 46% | 保留/背压、能力预检、持久 outbox/inbox 机制已闭环；真实消费链路尚未接入 inbox，顺序与事务提交仍未达标 |
| 性能指标 | 10% | 72% | 单机基准较好；真实 Redis、故障降级、容量与长期资源证据不足 |
| 架构合理性 | 15% | 50% | 有 HA 框架；失联接管、陈旧写者、RPO、故障域和灾备未达标 |
| 可维护性 | 10% | 56% | 标注与规范有基础；类型债务、门禁真实性和巨型入口函数需治理 |
| 可扩展性 | 10% | 73% | Extension 与脚手架较好；分布式扩展、隔离和插件兼容协商不足 |
| 易用性 | 5% | 78% | CLI/面板/文档较丰富；部署复现、配置一致性和错误指导仍需加强 |
| 可控可观性 | 15% | 55% | 指标与控制较多；统一数据面、控制 ACK、追踪和持久审计不足 |

加权基线约 **59/100**（BATCH-2B 后由 58 上调，仅反映“持久意图/outbox/inbox 机制 + 交易侧跨重启去重”闭环；inbox 未接入真实消费链路，不计入消息维度满分）。P0 存在时，无论平均分如何均保持 NO-GO。

> **2026-12-27 BATCH-27 审核注记**：上表为 BATCH-2B 时的历史基线，不代表当前状态；当前准入与剩余缺口以 §0.2/§5 及 `docs/financial-production-audit-2026-12-27.md` 为准。BATCH-27 已修正“三入口 inbox 实为两入口接线”“结果流默认 MAXLEN 裁剪”“RBAC 写路由遗漏”“控制面终止假成功”“交易执行器线程静默死亡”等与历史声明不符的缺口；同时仍需承认以下结构性差距未关闭：生产包类型债与制品冻结、Secret 后端/轮换、HTTP 限速与超时预算、AZ 反亲和/回滚、真 CI 与人工复核、订单流长期保留与业务 RPO 签字。

## 3. 不可突破的模块边界

### 3.1 职责与依赖方向

| 模块 | 只负责 | 不得承担 |
|---|---|---|
| `core/base.py` | 通用执行循环、暂停/停止、执行前内部钩子、运行统计 | 具体 cron 规则、交易语义、Redis/NNG 选择 |
| `tasks/timed_task.py` | 时间窗口计算、到期判断、错过窗口计数与调度状态 | 通用线程管理、HTTP 控制、持久队列实现 |
| `core/process_service.py` | 子进程监督、命令、心跳和有限唤醒 | 自行推断业务是否到期；绕过任务到期判定 |
| `core/job_queue.py` | 持久 job、租约、重试、完成/失败提交 | 伪装下游 exactly-once、代替业务幂等台账 |
| `core/coordination/` | 期望状态、分配、租约、epoch/fencing 与实例对账 | 具体任务逻辑；无 fencing 的下游副作用提交 |
| `network/messaging/` | 消息契约、能力路由、适配器、服务端能力预检、保留/背压与可靠确认与传输观测 | SQLite 长期状态、交易规则、隐式跨语义降级 |
| `network/http/` | 鉴权、请求边界、路由、响应和管理接口 | 业务状态机、调度算法、直接操作适配器内部 |
| `core/extensions.py` | 扩展生命周期和注册契约 | 具体业务实现；隐式全局依赖查找 |
| `business/` | 领域规则、业务幂等和领域存储 | 修改核心调度/网络内部状态来实现业务需求 |
| `scaffold/` | 生成符合公共契约的资源与配置 | 生成另一套私有调度、消息或控制语义 |
| `config/` | 配置 schema、校验、原子读写和运行覆盖 | 泄露 secret；绕过业务校验修改内部对象 |

依赖必须沿公共契约流动。禁止为了少改几行代码，让核心导入业务、让业务直接修改引擎私有字段，或让控制面绕过领域服务直接操作数据面内部状态。

### 3.2 变更边界规则

1. 一个批次只处理一到两个明确问题，不做无关重构。
2. 公共接口优先增量扩展；改变现有语义必须写清兼容影响和回退方式。
3. 新增通路必须实现统一 Port，不允许业务代码新增后端判断。
4. 新增配置必须同时提供默认值、边界校验、示例、状态展示和错误提示。
5. 新增线程、进程、全局单例或后台轮询必须说明所有权、停止方式和资源上限。
6. 不得用 `except: pass`、空成功结果、默认数据或自动降级掩盖失败。
7. 控制面“已暂存”“已应用”“已确认”“重启生效”必须是不同状态。
8. 核心纯度、模块归属和依赖方向检查必须随变更运行。

## 4. 易用性与复杂可控性门禁

### 4.1 易用性不是简化可靠性

每项生产功能必须提供：

- **安全默认值**：缺省配置不得扩大权限、丢失数据或隐式触发资金副作用。
- **启动前检查**：依赖版本、端口、地址、权限和存储能力失败时给出修复建议并非零退出。
- **可预览变更**：高风险配置支持 plan/diff/确认；禁止直接覆盖后无记录。
- **明确状态文字**：当前值、目标值、待重启值、最近错误和最后操作时间可见。
- **一致入口**：CLI、HTTP 和 HTML 使用同一应用服务与校验，不各写一套业务规则。
- **可恢复操作**：失败信息包含是否已提交、是否可重试、如何回退和查询位置。
- **文档同步**：公共行为变更必须更新现有使用文档，不产生相互矛盾的“新旧真相”。

### 4.2 复杂度预算

提交前必须回答：

- 是否引入了新的核心概念？能否复用现有契约？
- 稳态调用链是否变长？新增跳转是否必要且可解释？
- 是否增加配置排列组合？非法组合是否在启动前被拒绝？
- 是否增加运维人员必须记住的隐式规则？
- 是否可以通过状态机、表格或单一路由解释降低认知负担？
- 故障时是否能从一个快照回答“在哪里、哪一代、谁操作、是否提交”？

若功能提高能力但显著降低可解释性，应先收缩设计，不得以“后续再整理”为理由合入。

### 4.3 五维设计协同契约（架构 / 功能 / 金融 / 性能 / 消息）

每个批次在写代码前，必须按下列五个视角各自给出结论；任一视角出现“未回答”即不得开工，避免用实现倒推设计后返工。

| 设计视角 | 本批必须回答的问题 | 交付物（可评审） | 典型失败信号 |
|---|---|---|---|
| 架构设计 | 归属哪个模块？依赖方向是否仍单向？是否新增跨层调用或第二套真相？ | 模块归属说明、依赖图变更、回退边界 | 核心导入业务、业务改私有字段、控制面绕过领域服务 |
| 功能设计 | 输入/输出、状态机、边界与错误是否完整？手动触发与自动触发是否区分？ | 状态与错误表、用例与反例清单 | 只实现成功路径、状态含义重叠、错误被吞 |
| 金融设计 | 该动作是否可重复？唯一幂等键是什么？失败后资金/账务处于什么状态？ | 不变量列表、副作用点、对账口径 | 用“重试即可”代替幂等、把 at-least-once 说成 exactly-once |
| 性能设计 | 峰值 QPS、容量水位、超时与背压策略？故障时是降级还是拒绝？ | 容量假设、背压/限流参数、压测与追峰结论 | 无上限队列、靠扩内存兜底、过载时静默丢弃 |
| 消息设计 | 保证语义、顺序范围、确认时机、重放与死信、版本能力要求？ | 通道声明、确认/重试时序图、能力矩阵 | 发送成功当成处理成功、裁剪未确认消息、无能力预检 |

协同规则：

1. 五维结论必须落在同一份批次说明中，由同一评审记录归档；不得口头约定后再由实现“补文档”。
2. 金融与消息视角具有**否决权**：不可重复副作用、不可确认投递、无能力预检，任一未解决即阻断合入。
3. 性能结论必须是可复现的参数与测量口径，不接受“应该够快”。
4. 架构视角只允许复用既有契约解决问题；确需新契约时，先写兼容与迁移路径，再改代码。
5. 评审结论要能对应到台账问题 ID；无法映射的需求视为范围外，另立条目。

### 4.4 防返工顺序（依赖 DAG）

整改必须按下列顺序推进，后置批次不得抢先修改前置批次的语义，否则前面的验收证据会失效：

```text
通道语义冻结（at-least-once / 顺序范围 / 幂等责任）
        ↓
保留与背压（未确认不可裁、能力预检 fail-closed）      ← BATCH-2A ✅
        ↓
持久幂等台账 + outbox/inbox（业务意图与结果可恢复）   ← BATCH-2B ✅
        ↓
inbox 接入真实消费链路（Redis 任务入口）              ← BATCH-2C ✅
        ↓
调度持久化 fire_id、时区/DST、deadline、补跑策略      ← BATCH-3A ✅
        ↓
写者唯一性（Leader epoch、下游 fencing、fail-closed）  ← BATCH-3 ✅
        ↓
安全与审计（RBAC、审批、脱敏、不可抵赖）              ← BATCH-4 ✅
        ↓
容量与灾备演练（峰值、分区、异地恢复、对账）          ← BATCH-5
```

禁止的越序动作（会直接造成返工）：

- 在持久幂等台账落地前，把“重试即安全”写进业务说明或扩大可靠通道使用面。
- 在 fencing 落地前做多活/双写，或在协调失联时继续提交下游副作用。
- 在能力预检落地前，宣称旧版本 Redis 已满足 RELIABLE。
- 用调大 `maxlen`、延长保留期或增加内存来代替背压设计。
- 用“后续补审计”换取高权接口先上线。

## 5. 问题台账

状态：`OPEN` 未处理；`IN PROGRESS` 正在分批整改；`PARTIAL` 仅部分风险关闭，仍阻断金融生产；`CLOSED-PENDING-REVIEW` 整改与演练已完成，但证据尚未通过人工复核或业务签字，不得据此宣称达标；`CLOSED` 必须附代码、测试和运行证据，且经人工复核确认。

### 5.1 P0：金融生产阻断

| ID | 问题 | 状态 | 关闭要求 |
|---|---|---|---|
| F-P0-01 | TimedTask 启动即触发、hourly/daily 跳期、60 秒轮询误触发 | **CLOSED / BATCH-1** | 到期前不执行、窗口不重复、错过窗口可见；进程与线程路径一致（验收记录见 §6） |
| F-P0-02 | 调度缺持久 fire_id、时区/DST、deadline、跨重启幂等与补跑策略 | **CLOSED / BATCH-3A** | 持久窗口台账 + 显式时区/DST + deadline + 三种补跑策略；跨重启/DST/故障测试通过（验收记录见 §6） |
| M-P0-01 | Redis Stream MAXLEN 可裁掉仍 PENDING 的消息正文 | **CLOSED / BATCH-2A** | 未确认消息不可裁；容量水位转为显式背压/安全保留（验收记录见 §6） |
| M-P0-02 | 当前 Redis 6.0 不支持 XAUTOCLAIM，健康检查仍可能成功 | **CLOSED / BATCH-2A** | 启动/ready 校验真实能力，支持版本真实集成测试（验收记录见 §6） |
| M-P0-03 | 无统一持久 intent/outbox/inbox；崩溃和 ACK 失败可重复副作用 | **CLOSED / BATCH-18** | 三条入口共用 `InboxGuard`：Redis 任务入口（BATCH-2C，真实 Redis）、NNG 任务入口（真实 pynng PULL 重投只执行一次、缺 `request_id` 拒绝、租约占用跳过）、消息订阅链路（RELIABLE 重投只重放且必 ACK）。证据见 §6.14；剩余为 RPO/裁剪策略的业务批准（与 `D-P0-01` 同源） |
| H-P0-01 | Agent 部分失联路径不停本地任务，TTL 接管可双跑 | **CLOSED / BATCH-3** | 看门狗机制：连续 `max_renew_failures` 次续约失败即停止所有本地任务并清除协调心跳；`_reconcile`/`_ensure_running` 在失联时 fail-closed（验收记录见 §6） |
| H-P0-02 | 旧 Leader 可越 epoch 写 assignment | **CLOSED / BATCH-3** | `assign_with_epoch`/`unassign_with_epoch` 带 epoch 的 CAS 写入；Leader 检测到 epoch 不匹配时主动退位（验收记录见 §6） |
| D-P0-01 | SQLite NORMAL 允许最近已接收入队在掉电时丢失 | **CLOSED / BATCH-27 + 2026-12-28 业务签核代录** | 明确 RPO；金融关键链路同步持久或采用一致复制。**BATCH-27 更正**：此前台账称代码侧已 FULL，但 `JobQueueStore` 实际为 `NORMAL`；现已改为 `synchronous=FULL` + WAL 并加回归（§6.23）。仍缺 RPO 数值定档、掉电窗口量化与业务签字（§6.0 第 5 项），故保持 OPEN。**2026-12-28 台账更新**：属非自动化范围，已转交业务负责人（协办合规/技术）并记录交接时间 2026-12-28、要求时限 2026-12-29，详见执行计划 §3.8 BD-01 |
| D-P0-02 | JobRunner 租约续期短暂失败后本地 `recover_expired` 重新入队同一活跃 job，造成同进程重复执行 | **CLOSED / BATCH-27** | `recover_expired(exclude_ids=活跃 job)` 排除本地仍在执行的 job；续期失败/丢失计入 `lease_stats()` 并 ERROR 日志；回归覆盖排除活跃与过期回收（§6.23） |
| M-P0-04 | 任务入口 Redis 结果/死信 `XADD MAXLEN` 盲裁剪、Redis 6.0 陈旧 PENDING 回收被 debug 吞掉、stop 关连接竞态、可靠适配器能力探针 fail-open、多消费组裁剪只看单组 | **CLOSED / BATCH-27** | 结果/死信默认不携带 MAXLEN（显式配置才启用）；`XAUTOCLAIM` 不可用时走 XPENDING+XCLAIM 等价回收，探测非 unknown 错误/无回退能力即启动失败；stop 先停线程再 ACK/关连接；能力探针任何异常 fail-closed；安全裁剪边界对全部消费组取最小；回归与真实 Redis 用例通过（§6.23） |
| M-P0-05 | NNG 任务入口未在 `run.py` 注入 inbox 台账（M-P0-03“三入口统一”接线缺口），重投可重复副作用 | **CLOSED / BATCH-27** | 新增 `--nng-ingest-journal`（默认 `task_io_logs/nng_ingest.db`），`off` 显式告警；台账打不开启动失败；NngConsumerTask `stop()` 先停线程再关 socket/台账；回归覆盖同 request_id 重投只执行一次（§6.23） |
| S-P0-02 | RBAC 写路由表遗漏 `/api/v1/run`、`/api/v1/services`、jobs retry/priority、discover、messaging override；非 `/api/v1` 扩展 POST 在单 token 模式下可绕过鉴权；审计 detail 超长截断产生非法 JSON | **CLOSED / BATCH-27** | RBAC 补齐全部写路由映射并加策略回归；write 请求统一强制鉴权；审计超长 detail 改为合法 JSON 信封，旧非法记录查询降级为显式 `_invalid_json` 哨兵；权限回归通过（§6.23） |
| L-P0-03 | 服务 terminate/delete 先摘表并立即返回成功，stop 超时后存活线程被隐藏；交易执行器线程异常静默死亡、停机限速等待期间仍可能发单、实盘订单流 `XADD MAXLEN` 盲裁剪 | **CLOSED / BATCH-27** | terminate/delete 改为先 stop 并确认退出，仍存活返回 409 且保留跟踪；执行器异常触发刹车且线程存活，停机等待检查退出并取消；订单流默认不携带 MAXLEN；回归通过（§6.23）；订单流长期保留/归档策略仍归 M-P1-04 |
| F-P0-03 | TimedTask stop 先关台账再停线程导致在途访问已关闭连接；重启后台账不再打开；崩溃遗留 pending/failed 窗口不恢复 | **CLOSED / BATCH-27** | stop 先停线程、超时放弃时保留台账；重启重新打开台账并加载 pending/failed 窗口补处理（deadline 过期标 skipped）；回归覆盖恢复与放弃竞态（§6.23）；业务执行钩子缺口归 M-P1-03 |
| S-P0-01 | 共享 Token 无 RBAC/双人复核，审计不防篡改 | **CLOSED / BATCH-5** | 角色白名单 + 双人审批 + 哈希链审计已挂在 API 写路径；真实 HTTP 渗透/回放演练通过（BATCH-7）。审计留存/WORM/异地已拆分为 S-P1-02（在 §5.2），不再阻塞本项 |
| DR-P0-01 | 异地副本、协调恢复、RTO/RPO 与业务对账未演练 | **CLOSED / BATCH-5** | 单机同目录骨架（BATCH-5）+ 在线备份/异地目录/冷启动 RTO/epoch 接管（BATCH-7）+ 真实 Redis 协调恢复（BATCH-10）。待复核：无真实跨机房，RPO 边界仍依赖 WAL 归档 |

### 5.2 P1：高优先级工程与运维风险

| ID | 问题 | 状态 | 关闭要求 |
|---|---|---|---|
| L-P1-01 | abandoned 旧任务被移除后可启动新实例，存在新旧双跑 | **CLOSED / BATCH-19** | `ThreadService` 按 `name` 维护进程内租约：旧线程仍存活时同名新实例 `start()` 返回 `False`（覆盖 `/terminate`、`DELETE services`、面板重启、worker `stop_service` 等「先摘注册表再 stop」路径）；面板重建遇到未退出的旧实例直接拒绝并保留跟踪。回归：`test_same_name_instance_cannot_start_while_old_thread_alive`（§6.15） |
| L-P1-02 | 持久队列停机只短等活动任务，随后可能关闭 SQLite | **CLOSED / BATCH-19** | `JobRunner.stop()` 改为 drain（默认 5s，可配）→ 超时**显式升级**返回 `StopReport(drained=False, abandoned=...)` 并由 `APIServer.stop()` 记 ERROR；`JobQueueStore.close()` 幂等且关闭后读写抛 `JobQueueClosed`，迟到写回不再撞 `sqlite3.ProgrammingError`，租约保留待重启 at-least-once 恢复。回归：`test_stop_drains_running_job_before_returning` / `test_stop_escalates_then_close_fails_explicitly`（§6.15） |
| C-P1-01 | 外部控制指令拉取即清空，无 ACK/执行结果 | **CLOSED / BATCH-20** | `command_id` + TTL + 未 ACK 同 ID 重投 + 首次 ACK 固定结果 + 结果查询 + enqueue/deliver/ack 审计；同 ID 提交/ACK 幂等，失败结果必须有 error。真实脚手架挂载验证 pause 执行与 ACK；引擎重启持久化不在本项承诺内（§6.16） |
| O-P1-01 | 消息控制面未统一接入所有 project 数据面，聚合可能重复 | **CLOSED / BATCH-21（BATCH-24 补强）** | 数据面指标随租约心跳上报（`generation` + 紧凑 `channels`）；聚合键为「实例 + 代际 + topic」，`totals` 只对唯一键求和并给出 `sources`；旧代际 409、缺代际/非法上报 400，重复键或非法上报使 `complete=false`。控制面 `GET /api/v1/messaging[/instances]` 统一展示；真实 project 进程已端到端验证（§6.17）；BATCH-24 复核专项 21 passed 并清零数据面模块 4 个包级类型错误，仍待人工复核（§6.20） |
| Q-P1-01 | 类型门禁在 mypy 缺失/空输出时可能假绿 | **CLOSED / BATCH-1** | 工具失败非零退出、空报告失败、回归退出码有测试（验收记录见 §6） |
| Q-P1-02 | CI 性能/类型 report-only，全量测试未形成统一强制门禁 | **CLOSED / BATCH-23（BATCH-25/26 补强）** | `quality_gate.py` 统一阻断 Ruff/格式/类型/全量 pytest；CI 两个执行 job 均取消 `continue-on-error`，full 性能启用真实 Redis + strict + forbid-skip，唯一 `gate` 聚合状态在上游失败/取消时也失败。源码 `5b7f578` 已推送 origin/main，但 workflow 仅监听 PR/手动 dispatch，推送后 Actions 仍为 0，required 设置因需认证而未核验；必须取得同一 commit 的真实 CI 与管理员证据后再人工复核（§6.19/§6.21/§6.22） |
| Q-P1-03 | 全量类型错误与格式偏差；生产包类型债、运行配置/制品冻结未完成 | **CLOSED / BATCH-29** | 已完成：格式漂移清零并纳入强制门禁（当前 **178 文件**通过）；core **0 errors / 0 files**、baseline `{}`；BATCH-29 将生产包（排除 tests、排除 scaffold/templates，`--follow-imports=silent`）从 208 errors/17 files 收敛到 **0 errors / 0 files / 119 checked**，`scripts/type_gate.py --production` 纳入 `quality_gate.py`（无 baseline 豁免）；新增 `scripts/freeze_artifact.py`（拒绝脏工作树、commit/tree+受控源码+运行配置+依赖清单哈希、脱敏视图、确定性 `artifact_digest`、`--verify`）与 `tests/test_artifact_freeze.py` 5 例。已按授权提交 BATCH-27/28/29 并在干净提交上生成 `task_io_logs/release/artifact.json` 且 `--verify` 通过（清单不入库避免摘要自引用）；按 §6.0.1 待人工复核 |
| R-P1-01 | 无锁依赖、SBOM、签名和唯一发布制品；工作树难绑定证据 | **CLOSED-PENDING-REVIEW / BATCH-33（2026-12-28 本地实施）** | **BATCH-33 本地已落地（§6.30）**：`requirements.lock`（20 包精确版本+sha256，全新 venv `pip install --require-hashes -r requirements.lock` 实测通过）+ `scripts/dependency_lock.py --check --check-installed`；`scripts/generate_sbom.py` 确定性 CycloneDX 1.5 风格 SBOM（20 组件，`--check` 逐字节复算，无密钥）；`scripts/sign_artifact.py sign\|verify`（真实 openssl RSA detached 签名，篡改/SBOM 篡改/错钥匙/缺签名/权限过宽非零退出，私钥 0600 临时落盘用后删除）；`freeze_artifact.py` 唯一确定性 `artifact_id = task-engine-<commit12>-<digest12>` 并绑定源码/配置/锁/SBOM 摘要；`.github/workflows/audit-gate.yml` 增加锁安装（3 个 job 均 `--require-hashes -r requirements.lock`）与 `supply_chain` job（lock 校验/SBOM/freeze/签名/验签/上传 `release-artifact`，密钥仅 `secrets.RELEASE_SIGNING_KEY`，保留期 30 天，`gate` 聚合需 quality/gate_perf/supply_chain 全部 success）；`docs/deployment_checklist.md` §1.9–1.10/§6.14–6.17/§6.1 密钥保管与 90 天轮换/吊销流程；新增 `tests/test_release_supply_chain.py` 7 例；全量 **743 passed / 0 skipped**、191 文件格式、生产 mypy 0/0。**待人工外部证据**：同 commit 真实 CI 成功+签名制品上传下载验签由平台/安全负责人执行并回写 G-01/G-03；未取得前保持 `CLOSED-PENDING-REVIEW`，不得转 `CLOSED` |
| H-P1-01 | 无 AZ 反亲和、真实代码摘要和失败滚动自动回滚 | **CLOSED-PENDING-REVIEW / BATCH-34（2026-12-28 本地静态/干跑完成，待真实集群与人工复核）** | 已交付 `scripts/deploy/k8s/task-engine.statefulset.template.json`（StatefulSet：zone/hostname topologySpreadConstraints DoNotSchedule + required podAntiAffinity、readiness `/ready`、`maxUnavailable=1`、镜像 `@sha256` 与注解摘要绑定、每 Pod RWO PVC 禁 RWX/NFS、PDB、非 root/只读根/无 hostPath/secretKeyRef）、`scripts/deploy/rollout_rollback.py`（render/validate/rollout/rollback；滚动失败/超时/摘要不符自动 undo，回滚超时上限与退出码 0/1/2/3 fail-loud）、`scripts/drill/rollout_rollback_dry_run.py` 干跑证据（`cluster_touched=false`、`outcome=dry_run_only`、`real_cluster_validation=not_performed`）、`tests/test_deployment_rollout.py` 21 例（假 kubectl 覆盖成功/失败/超时/摘要不符/回滚失败、静态校验反例、干跑）；全量 **764 passed / 0 skipped**、**194 文件**格式、生产 mypy 0/0。**未执行真实集群/多 AZ 演练（本机无 kubectl/集群），未伪造；需在真实集群执行 `kubectl apply --dry-run=server`、滚动失败回滚、PDB/节点排空与 AZ 分布验证并由发布/运维负责人复核后方可转 CLOSED** |
| Q-P1-04 | 生产默认安全基线：Secret 引用/轮换与生产强制 RBAC（承接 `SEC-P1-01` 剩余缺口） | **CLOSED / BATCH-30** | BATCH-30 已做：`core/security/secrets.py` 提供 `env:`/`file:` Provider 协议与可注册扩展（未注册显式 secret scheme 失败）；文件 secret 要求权限不向 other 开放且禁止 group-write、限制 64KB、拒绝空值；`ConfigStore.load_engine()` 解析敏感字段、写回/快照走 `load_engine_raw()` 保留引用并脱敏；`parse_token_ring` 支持换行分隔最多 8 个 token 的灰度 ring，APIServer/HealthServer 恒时校验；RBAC `tokens` 键支持 secret 引用与同主体多 token，重复/空 token 拒绝；非回环监听或 `--require-rbac` 缺 RBAC、非回环缺 token 在启动早期 fail-closed（回环开发保持显式告警）；新增 5 个回归（`tests/test_production_q_p1_04.py`）。边界：不内置 Vault 客户端；轮换通过多 token ring+滚动重启生效，尚无热重载；其余见待复核记录 |
| SEC-P1-01 | 配置快照可能回显 Token/Redis URL 等敏感信息 | **CLOSED / BATCH-22 + BATCH-30** | BATCH-22 已完成统一脱敏与泄露测试（快照/HTTP 读接口 token 与密码段为 `***`，读写还原）。BATCH-30（Q-P1-04）补齐 Secret 引用后端（`env:`/`file:` + 可扩展 Provider）、文件 secret 权限/空值/大小 fail-closed、写回保留引用、双 token ring 轮换、RBAC token 引用解析与生产默认强制 RBAC/token 启动校验；`health.py` token 比较改为恒时。Q-P2-01 已由 BATCH-36 本地完成生产模板切换与双 token 轮换演练（`CLOSED-PENDING-REVIEW`，见 §6.33）；Q-P3-01 做热重载/轮换指标；按 §6.0.1 待复核 |
| PERF-P1-01 | HTTP 缺连接/请求预算、超时、限速和金融峰值降级压测 | **CLOSED / BATCH-28 + BATCH-32** | BATCH-28 已完成：非法/负数 `Content-Length` 与非 UTF-8 400、写请求统一鉴权；并发预算（默认 64，超限 503 + Retry-After 1）、按 IP 认证失败限速（默认 5 次/60s→锁 60s，429 + Retry-After）、读超时（默认 5s）、`budget_stats()`。BATCH-32 补齐：健康端点复用共享 `BoundedThreadingHTTPServer`（默认 64 预算、可配读超时、503/Retry-After、线程峰值统计）；发现并修复 `ThreadingHTTPServer` 默认 listen backlog=5 导致的突发并发 p99 1200~1400ms 问题（`request_queue_size=max(128,2*budget)`，修复后 20/100 并发 p99 5.4/37.5ms，阈值保持 1000ms 未调松）；APIServer/HealthServer 统计 accepted/rejected/active/max_active/auth_throttled 并经 `/metrics` 暴露 `task_http_*` 与 `task_health_*`；新增可复现真实 HTTP/socket 演练 `scripts/drill/http_peak_slo.py`（独立客户端子进程、token 不入 argv/JSON）与 `tests/test_http_peak_slo.py` 9 例 + `test_drill_scripts.py` 冒烟；默认证据 14/14 通过（20 并发 p99 5.4ms、100 并发 p99 37.5ms、慢连接 64/64 槽位超时 5.004s 关闭并恢复、认证失败 5×401→429 且锁定期后 200、恢复追峰 100% 成功）。边界：SLO 阈值（p99≤1000ms、100 并发成功率≥85%、慢连接超时+1.5s 等）为**草案待业务/技术签字**；未接业务扩展/Redis 混合负载（RBAC+审计链由金融场景测试覆盖）；低于读超时的缓慢滴流仅受并发预算约束（总请求截止时间列为后续优化）；4h+ 浸泡/Redis 追峰属 P-03/P-04；详见 §6.28 |
| O-P1-02 | `/ready` 未在运行期检查已配置 Redis 连接存活与扩展健康；`audit_reads` 默认对每次 GET 写 FULL fsync 审计 | **CLOSED / BATCH-28** | BATCH-28 已做：run.py 对已配置 Redis URL 注入 ping 探针（失败/异常即非绿），`HealthServer` 支持 `extra_checks`，聚合扩展 `healthy/ready` 与 `JobRunner.alive`；`/ready` 当前输出含 `job_runner`；`SecurityGate` 读审计跳过 `/api/v1/panel/` 高频只读轮询，敏感读（服务/审计/配置）仍审计；新增 3 个回归（额外检查失败/抛异常、面板读不审计） |
| L-P1-03 | ProcessService 在子进程重启退避窗口再次 `start()` 可创建第二个 supervisor；扩展先于服务停止的顺序在途任务可能访问已停组件 | **CLOSED / BATCH-28** | BATCH-28 已做：ProcessService `start()` 在监督线程存活时 fail-closed 拒绝重复启动（并清理 supervisor 已死的孤儿 child 后重启）；run.py 停机顺序改为“协调 Leader/Agent → 服务 → worker → health → API → 扩展 → 存储”，避免在途任务访问已停扩展；新增重复 start 回归；停机顺序由生命周期测试与复核覆盖 |
| M-P1-03 | TimedTask 仅登记/返回窗口触发，无内置业务执行钩子与失败标记；补跑窗口只登记 applied，不能保证真实业务被补执行 | **CLOSED / BATCH-28** | BATCH-28 已做：新增 `execute_window(window_id)` 业务钩子，backfill 与有效窗口均在 `complete_window` 前执行；异常调用 `fail_window` 后上抛，业务返回值写入 `business_result`；重启按 pending/failed 恢复重试；新增 backfill+有效/失败恢复/已 applied 不重复执行 3 个回归 |
| M-P1-04 | 交易实盘订单流默认取消 MAXLEN 后无界增长，缺少消费确认/归档与容量监控策略 | **CLOSED / BATCH-31** | BATCH-31 已做：新增 `business/trading/order_stream.py`（`OrderStreamPolicy`/`OrderStreamRetention`），安全边界取所有消费组「最早 PENDING，若 PENDING=0 取 last-delivered-id」的最小值，只处理严格更早条目；无消费组/状态不可判定/归档失败一律 fail-closed 不删除；先全部归档到独立 Stream（默认 `<stream>:archive`，可选 `archive_maxlen`）成功后再按精确 ID 批量 `XDEL`；支持 dry-run 与 `max_entries_per_run` 限流。运行时后台采样并暴露 `/api/v1/trading/state.order_stream` 与 `/metrics`（长度、最老消息年龄、总 PENDING、内存水位、归档长度、告警、`up`），覆盖 entries/pending/age/memory/Redis 内存比例阈值与 `maxmemory-policy != noeviction` critical 告警；交易扩展新增对应 CLI 参数与 `metrics()`，`Extension.metrics()` 汇总到 `/metrics`；新增运维脚本 `scripts/order_stream_maintenance.py` 与真实 Redis 演练 `scripts/drill/order_stream_retention.py`；新增 `tests/test_order_stream_retention.py` 6 例覆盖无消费组拒绝、跨组 ACK 边界/归档、归档失败不误删、容量/驱逐策略告警/指标、最老消息年龄与运行时集成。实测演练 2000 条：ACK 2000、归档/裁剪 1999、保留最后已投递锚点 1 条、PENDING 0、耗时 0.138s（Redis 6.0.16）；全量 **726 passed**、184 文件格式、类型 0/0/123。边界：不自动创建消费组或代替交易网关 ACK；归档 Stream 默认不设上限（生产须启用 `archive_maxlen` 或外部备份/保留策略）；尚未做 4h+ 实盘长跑浸泡（P-03/P-04 范围），当前为真实 Redis 2000 条演练 |
| PERF-P1-02 | 消息消费吞吐受单盘 fsync 限制（BATCH-7 实测约 290 msg/s） | **CLOSED / BATCH-15** | 分组提交 + 跨消息提交流水线 + 合并 XACK 已落地（同拓扑 176.7 → **607.6 msg/s**，P50 20.89 → 5.01ms，P99 29.17 → 13.23ms，5 轮全部 ≥586，PEL=0）；**≥582 门槛达成**，待 §6.0.1 人工复核后转 `CLOSED` |
| S-P1-02 | 审计留存、WORM 与异地保留未落地（BATCH-4 遗留前置，BATCH-7 从 S-P0-01 拆分） | **CLOSED / BATCH-17（复核 2026-12-27）** | 按月归档 + 裁撤锚定 + 只读封存/sha256 + 篡改检出（§6.12）；BATCH-17 补：保留策略与 WORM 选型方案、目录精简（整份副本 2.0× → XOR 4+1 的 1.25×，省 37.5%）、能力基线（归档 24 万条/s、校验 13.5 万条/s、单分片恢复 0.5ms），详见 §6.13。复核记录见 §6.0.1（结论限定“方法正确”，`git_dirty=true`） |

### 5.3 P2：持续质量改进

- Worker ready 后清零重启计数，需改为时间窗口和总预算。
- 公共函数 docstring 偏低，APIServer/启动入口职责过重，应按既有边界逐步拆分（`run.py` 同时占生产包 155/207 类型错误）。
- 终态 job 数量清理不能替代金融审计保留策略。**BATCH-37 P-05 本地落点**：`JobQueueStore` 终态 job 按时间（默认 7 天）保留并归档至同库 `archived_jobs`（默认归档保留 30 天，可配置 `None` 关闭并显式告警），容量上限 2000 作为第二道防线；`prune_terminal()`/`archive_stats()`/`capacity_report()` 与 `scripts/job_retention_archive.py` 支持 dry-run/apply 与容量评估；与 AuditLog/ApprovalStore/RunHistory 策略完全独立，由测试双向验证。
- 本地备份已验证可恢复 pending job，但不能据此关闭异地灾备问题。
- `RunHistoryStore` 保留 `synchronous=NORMAL`：仅作非受理凭证的运行统计，需在部署文档/业务验收中明确其可丢失窗口，避免与任务受理 RPO 混淆（**2026-12-28 业务签核代录：接受其为非受理凭证/允许丢失最近未刷盘统计，不影响任务受理 RPO**）。
- NNG PULL 崩溃在途丢失仍无生产者 outbox 补丢；需业务侧 outbox 或改用 RELIABLE Redis Stream。
- 外部任务注册表/控制指令仅进程内存，重启丢失租约与指令历史；若承载关键业务需持久化或明确业务补偿。**BATCH-37 F-04 本地落点**：`ExternalTaskRegistry(store_path=...)` 使用 SQLite（StorageGuard 单写者、WAL、`synchronous=FULL`）持久化租约与指令，支持重启恢复、`generation_seq` 单调不重用、恢复时 sweep/lost 判定、同 `task_id`+原 `generation` 心跳恢复并继续拉取/ACK 未过期指令、未 ACK 指令按原 `command_id` 重投、ACK 结果持久化与 `recovery_report()`；`run.py` 默认按 `job_db` 同目录 `external_tasks.db` 接入（`TASK_ENGINE_EXTERNAL_DB` 可覆盖/显式 off），`store_path=None` 保持内存模式向后兼容；新 task_id 注册同名任务不继承旧 `lost` 租约指令。
- HTTP 控制面需要请求级 trace/请求 ID、统一结构化日志；峰值/恢复 SLO 压测与过载指标已在 BATCH-32 落地（`PERF-P1-01` 待 SLO 签字/复核），但低于读超时的缓慢滴流仍无总请求截止时间（**2026-12-28 已登记为 P-06**，S–M，1–2 人日，2027-02-05，目标：总请求 deadline/连接速率限制 + 测试且默认 p99 不退化），长连接/慢读取压力与 4h+ 浸泡及混合负载峰值并入 **P-03/P-04**（见执行计划 §3.8 BD-07/BD-08）。**BATCH-37 P-03/P-04 本地落点**：新增 `config/capacity_baseline.json`（阈值状态 `draft-pending-perf-tech-signoff`，禁止调松阈值消除失败）、`scripts/drill/jobqueue_soak.py`（`baseline`/`soak`/`redis-catchup`）：真实 JobQueue WAL+FULL 入队/claim/完成/租约过期与重启恢复基线、4h soak 采样 RSS/fd/DB/WAL/延迟增长判定（默认 14400s，短跑明确 `full_4h_soak_executed=false`）、真实 Redis backlog 追峰（`scenario=backlog_drain`、`redis_restart_simulated=false`、唯一前缀并清理）；本地 5s smoke 通过，**真实 4h soak、真实 Redis 重启、HTTP+业务扩展+Redis 混合负载峰值与阈值签字仍待性能/可观测负责人完成**。
- 协调层 Agent/Leader 有若干 best-effort `except Exception: pass`（停止本地服务/续约/释放租约/负载统计），不伪造结果但缺少告警日志，纳入 O-01；`JobRunner` 执行线程无硬超时（本轮审核新增 F-06，P2）；NNG 数据面无内建鉴权/加密（S-07/S-08，部署边界核查 + 制度留证；**2026-12-28 授权代录部署边界声明：仅可信内网/VPN/防火墙内运行、密钥 90 天轮换与双人保管/访问控制制度留证，不宣称已内建加密；现场核查记录仍待安全/运维负责人补齐**）。
- `ProcessService` 子进程 `daemon=True` 限制内部再派生子进程；BATCH-28 已禁止监督线程存活时重复 `start()`，跨实例同名进程租约仍需运维/协调层约束。
- JobQueue 改为 FULL 后需重跑容量基线，评估入队吞吐与是否需要批量 enqueue/group commit 折中。

- **BATCH-35 本地已闭环（2026-12-28，见 §6.32）**：`E-02/E-03` 统一 Redis 生产基线 7.2（6.0 回退须能力探针；日志/错误带版本/基线/回退说明），启动环境校验 POSIX/cwd/绝对路径（回环开发相对路径显式解析记录、生产拒绝相对路径）；`A-06` SQLite 存储守卫默认拒绝 NFS/CIFS/SMB，显式 `TASK_ENGINE_ALLOW_NETWORK_FS=1` 仅审批危险开关并报 ERROR，`<db>.lock` + `fcntl.flock` 阻止跨进程多写者（同进程重开按引用计数允许），覆盖 JobQueue/Audit/Approval/History/WindowLedger/DeliveryJournal；`C-03` ProcessService 子进程任务异常改为滑动时间窗口（默认 60s/5 次）+ 生命周期总预算（默认 20 次），超限 ERROR 告警、退出码 78、父进程标记 `halted`/`halt_reason` 且不再自动重启，需人工重启。残余边界：Linux `/proc/self/mountinfo` 无法判定文件系统类型时返回 `unknown` 并按本地路径继续（需部署核查本地块存储）；POSIX 仅支持 Linux；真实 Redis 7.2 实例、真实 CI/集群/掉电/现场核查仍为人工外部门禁。

- **BATCH-39 已完成开发/测试/文档（2026-12-29，见 §6.36）**：`M-06/M-08` 对关键业务主题（`trading.*`/`trade.*`/`task_engine.run_requests` 等）在配置读取、`create_bus`、`Router` 强制 RELIABLE+Redis，禁止显式/持久覆盖降级；`RouteDecision/explain` 暴露 `delivery_sla`（可靠 at-least-once/按流顺序/业务幂等；实时链路明确允许丢失与无序）；新增 `network/messaging/outbox.py` 显式生产者 outbox 示例（持久化意图→发布→成功标记/失败退避可见，不后台自动补发；补充 `limit`/`max_batch` bool 边界校验）；`O-01` 新增 `common/logging_utils.py`，HTTP 响应回显 `X-Request-ID` 并输出结构化访问日志（API 与健康端点均含 `method/path/status/remote/request_id/trace_id`），任务入队持久化 `request_id` 并在 JobRunner/同步线程池/子进程执行时恢复上下文，Redis/NNG 消费按消息 request_id 绑定；文件日志默认 JSON 且字段/异常文本脱敏；`core/coordination/` 静默异常全部改为 WARNING/ERROR；`alerts.yml.example` 新增 5 条规则（共 12 条）并写入部署清单 §4.6–4.8。**边界**：关键业务强制仅以协议/配置层约束为主，未实现生产端事务性 outbox 自动补偿（由业务显式调用 `OutboxPublisher.flush`）；旧 JSON 协议未迁移（`M-P2-02`）；真实 CI/集群/掉电/现场仍 `BLOCKED-EXTERNAL`；主提交 `7c9d654` 已推送 `origin/main`，收尾增量待授权提交，制品仍绑定 BATCH-38 `3091a786a207`；全量 **954 passed / 0 skipped / 226 文件 / `/ready` 200**。

- **BATCH-38 本地已完成（2026-12-29，见 §6.35）**：`F-P2-01` JobRunner 改为复用固定有界守护线程池并暴露池状态（`/api/v1/jobs` 与 `/api/v1/workers`）；`Q-P2-02` 新增 `common/` 公共组件层（`thread_pool`/`process_pool`/`queue`/`timeutils`/`redaction`，旧路径保留兼容、边界测试守护无反向依赖）；`M-P2-01` 新增 `messages/protocol.proto`、生成绑定/类型桩与 `codec.py`（ProtoBuf deterministic 编解码、信封与 payload 校验 fail-loud；依赖锁升级 21 包）。**边界**：`SPSCQueue` 仅依赖 CPython GIL 原子性，不冒充真 MPMC 无锁；既有 JSON/HTTP/Redis/NNG 链路未强行切换；已按用户 2026-12-29 授权本地提交并重冻结（不 push，旧 BATCH-37 制品归档 `archive/94b071e/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准）；全量 919 passed / 222 文件 / `/ready` 200。

- **BATCH-36 并行工作流本地已闭环（2026-12-28，见 §6.33）**：按 §4.9 两条互不重叠分支并行并由主线汇总：B1 `Q-P2-01` 新增生产模板（`config/engine.production.json`、`config/rbac.production.json`，全部 secret 引用 + 绝对路径）、模板/权限校验 CLI、双 token 灰度轮换本地演练与 7 例测试；B2 `C-04/F-05` 新增同名进程租约（`core/process_leases.py`：flock 锁文件 0640、同/跨进程互斥、失败含租约/pid、幂等释放、环境变量/参数指定租约目录）、`ProcessService` `daemon=False` 与统一回收/僵尸无残留、租约嵌入 start/stop/halt/超时路径及 9 例测试；汇总全量 824 passed / 0 skipped / 204 文件 / mypy 0/0 / audit 8；本地轮换证据 `task_io_logs/release/token_rotation_drill.json`（local_only=true，无明文 token，不伪造真实集群/CI）。边界：同名租约默认保证同主机/共享租约目录语义，跨主机/跨 Pod 需共享租约目录或协调层同名互斥；真实 CI、集群、掉电与现场核查仍为人工门禁。

### 5.4 P3：长期优化与体验

- 公共 API 类型标注/docstring 覆盖率提升；清理死代码与过时示例。
- CLI/面板错误提示与部署复现脚本统一，提供单命令环境自检；补齐跨平台（非 POSIX）支持评估。
- 依赖版本治理与升级节奏（锁文件/SBOM 落地后的自动安全更新）；演练与混沌测试常态化（AZ/网络分区/时钟跳变/磁盘满）。
- 指标与日志结构化治理（统一字段、脱敏审计、容量趋势看板），沉淀容量规划与演练报告模板。

## 6. 分批实施路线

### 6.0 全局优先级排序（按严重度与依赖）

排序依据：先消除“静默丢失 / 静默重复 / 双写者”，再补审计与容量；同等级内优先影响面小、可独立验证、能锁死后续语义的项。

| 序号 | 问题 ID | 主题 | 为什么排在这里 | 依赖 |
|---|---|---|---|---|
| 1 | M-P0-01 / M-P0-02 | 未确认不可裁 + 能力预检 | 直接决定 RELIABLE 是否名副其实，且必须先冻结保留语义，后面的幂等与扩容才有意义 | 无 ✅ BATCH-2A |
| 2 | M-P0-03 | 持久幂等台账与 outbox/inbox | 解决崩溃/ACK 失败导致的重复副作用；依赖通道语义与保留边界已定 | 第 1 项 ✅ BATCH-2B/2C/18（Redis / NNG / 订阅三入口统一，待复核） |
| 3 | F-P0-02 | 持久 fire_id、时区/DST、deadline、跨重启幂等 | 与第 2 项共用幂等与结果恢复机制，避免做两套 | 第 2 项 ✅ BATCH-3A |
| 4 | H-P0-01 / H-P0-02 | Agent fail-closed、Leader epoch fencing | 消除双跑与陈旧写者；必须在多活/扩容前完成 | 第 1、2 项 ✅ BATCH-3 |
| 5 | D-P0-01 | SQLite RPO 明确 | 决定哪些链路可用本地队列，影响第 2、3 项落点 | 第 2 项 |
| 6 | S-P0-01 | RBAC、双人复核、不可抵赖审计 | 高风险操作上线前的最后一道闸 | 第 4 项 ⚠️ BATCH-4/5（待复核） |
| 7 | DR-P0-01 | 异地恢复、RTO/RPO、对账演练 | 只有前面语义稳定后演练才有意义 | 全部 ⚠️ BATCH-5（演练骨架，待复核） |

### 6.0.1 状态机与复核记录（BATCH-6 新增）

`CLOSED-PENDING-REVIEW` 只能通过**人工复核记录**转 `CLOSED`，机械规则如下：

1. 复核输入 = 证据目录下的 `manifest.json`（含每份证据的 sha256、git commit、工作树是否干净）。
2. 复核人必须填写下表一行；缺任一项（复核人 / 日期 / 证据哈希前 12 位 / 结论）则状态不得变更。
3. `git_dirty=true` 时只能复核“方法是否正确”，不得声明“已发布版本达标”（台账 R-P1-01 未关闭）。
4. 证据被改动后 `evidence_manifest.py --verify` 必须失败，复核记录随之失效。
5. `manifest.json` 自身每次新增/重生成证据都会重算 sha256；复核锚点是**证据文件自身的 sha256**，manifest 哈希只记录复核当时的快照，不作为长期比对基准。

| 问题 ID | 复核人 | 复核日期 | 证据（manifest 条目 + sha256 前 12 位） | 结论 |
|---|---|---|---|---|
| S-P1-02 | 项目负责人（用户；本会话授权，AI 仅代录、未参与判定） | 2026-12-27 | `audit_retention.json` `3827e0d1810a`；`archive_storage_baseline.json` `20963203586d`（复核当时 `manifest.json` 快照 `8bb192fc45d1`，其后因新增 BATCH-18 证据已重算为 `1d14980f97d5`） | **方法正确**：按月归档、裁撤锚定、逐行哈希链跨文件校验、篡改（含同步改清单）检出、XOR 4+1 单分片恢复均可由上述证据复算。因 `git_dirty=true`，按规则仅复核方法，**不声明“已发布版本达标”**（R-P1-01 未关闭） |
| PERF-P1-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `perf_baseline.json` `e390eb6f20a2`；`capacity_ack_batch.json` `209b8044f432`；`capacity_group_commit_pipeline.json` `4ada9f795caf` | **方法正确（授权代录）**：吞吐≥582 msg/s（实测 607.6，PEL=0）；旧证据 `git_dirty=true`，仅复核方法，不声明已发布达标（R-P1-01 真实 CI 待补） |
| S-P0-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `security.json` `8c019b733b3c`；`fault_injection.json` `55301d155730` | **本地回归/证据复核通过（授权代录）**：RBAC+双人审批+哈希链审计；真实 CI 待补 |
| DR-P0-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `recovery.json` `543efdd40fca`；`coordination.json` `7fab069a35a9` | **本地演练复核通过（授权代录）**：在线备份/异地目录/冷启动 RTO/epoch 接管；无真实跨机房，边界如实保留 |
| M-P0-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `nng_inbox.json` `65fc3458b00b`；`security.json` `8c019b733b3c` | **本地回归复核通过（授权代录）**：三入口共用 InboxGuard；真实 CI 待补 |
| M-P0-05 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `nng_inbox.json` `65fc3458b00b` | **本地真实 pynng 幂等复核通过（授权代录）**：同 request_id 重投只执行一次 |
| L-P1-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；本地 `test_pytest_core.py` | **本地回归复核通过（授权代录）**：同名旧线程存活拒绝 start；真实 CI 待补 |
| L-P1-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；本地 `test_pytest_core.py` | **本地回归复核通过（授权代录）**：drain 超时显式报告、关库抛 `JobQueueClosed` |
| C-P1-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `security.json` `8c019b733b3c`；`manifest.json` `432ba636ba38` | **本地回归/真实挂载复核通过（授权代录）**：command_id 幂等 ACK 与审计；真实 CI 待补 |
| O-P1-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `coordination.json` `7fab069a35a9`；`security.json` `8c019b733b3c` | **本地真实挂载复核通过（授权代录）**：按实例+代际+topic 聚合；真实 CI 待补 |
| Q-P1-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `manifest.json` `432ba636ba38`；本地 `quality_gate.py` 743 passed | **本地门禁复核通过（授权代录）**：CI fail-closed 配置静态断言通过；**无同 commit 真实 CI run URL，真实 CI 证据待补** |
| D-P0-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；本地 `test_production_p0_audit.py` | **本地回归复核通过（授权代录）**：活跃 job 排除回收与 lease_stats |
| M-P0-04 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `capacity.json` `cee011875d43`；`capacity_ack_batch_control.json` `9927fb7d75e8` | **本地真实 Redis 回归复核通过（授权代录）**：无 MAXLEN 盲裁、XPENDING 回退、能力探针 fail-closed |
| S-P0-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `security.json` `8c019b733b3c`；本地 `test_security_api_gate.py` | **本地鉴权回归复核通过（授权代录）**：写路由策略与审计 detail 合法 JSON |
| L-P0-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；`security.json` `8c019b733b3c` | **本地回归复核通过（授权代录）**：stop 存活检查 409、执行器刹车、订单流无 MAXLEN |
| F-P0-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `manifest.json` `432ba636ba38`；本地 `test_timed_window_ledger.py` | **本地回归复核通过（授权代录）**：台账先停线程、重启恢复 pending/failed；真实 CI 待补 |
| O-P1-02 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `recovery.json` `543efdd40fca`；`security.json` `8c019b733b3c` | **本地回归复核通过（授权代录）**：`/ready` Redis/扩展/job_runner 检查与面板读不审计 |
| L-P1-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；本地 `test_pytest_core.py` | **本地回归复核通过（授权代录）**：监督线程存活拒绝重复 start、停机顺序调整 |
| M-P1-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `fault_injection.json` `55301d155730`；本地 `test_timed_window_ledger.py` | **本地回归复核通过（授权代录）**：execute_window/fail_window/backfill 业务执行与恢复 |
| Q-P1-03 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `manifest.json` `432ba636ba38`；本批 `artifact.json`/`sbom.cdx.json` 验真 | **方法/本地验真通过（授权代录）**：生产类型 0/0、`freeze_artifact --verify --sbom`；真实 CI 待补 |
| Q-P1-04 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `security.json` `8c019b733b3c`；本地 `test_production_q_p1_04.py` | **本地安全回归复核通过（授权代录）**：Secret 引用/双 token/RBAC fail-closed |
| SEC-P1-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `security.json` `8c019b733b3c`；本地脱敏回归 | **本地脱敏回归复核通过（授权代录）**：快照/HTTP 读接口 `***` 且写回保留引用 |
| M-P1-04 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `manifest.json` `432ba636ba38`；订单流 2000 条真实 Redis 演练（1999 裁剪/1 锚点/0 PENDING，§6.27） | **本地真实 Redis 演练复核通过（授权代录）**：fail-closed 边界/归档后精确 XDEL/容量告警；4h+ 浸泡归 P-03/P-04 |
| PERF-P1-01 | 项目负责人（用户；2026-12-28 授权代录，AI 未独立判定） | 2026-12-28 | `http_peak_slo.json` `71a11e70ac33`；`go-approval.json` 阈值代录（p99≤1000ms、100 并发成功率≥85%、慢连接超时+1.5s、503/429 带 Retry-After） | **14/14 演练与 SLO 阈值代录复核通过（授权代录）**：真实 CI `gate_perf` 证据待补；不调松阈值 |

> 2026-12-28 授权代录说明：用户（项目负责人）明确授权按推荐值代录上表 23 项与 `docs/go-approval.json`（13 字段），AI 未独立判定业务/风控结论；复核人栏已注明代录。旧证据 manifest 为 `git_dirty=true`（17 文件校验通过，commit `b8b7178`），据规则 3 仅复核“方法/本地回归”，**不声明已发布版本达标**；真实 CI run、生产密钥注入、掉电注入与现场核查仍须责任人在发布前补齐真实证据。执行计划 §3.8 BD-02/BD-05/BD-06 的人工转交边界继续有效。

生成/校验命令：

```bash
python task_engine/scripts/drill/evidence_manifest.py --dir task_io_logs/drill
python task_engine/scripts/drill/evidence_manifest.py --dir task_io_logs/drill --verify
```

> 全部 `CLOSED-PENDING-REVIEW` 项的逐项复核队列见 `docs/review-queue.md`（复核人/日期/结论留空，不预填、不代签）。上表 2026-12-28 的 23 项为“用户授权 AI 代录”的历史记录，仅覆盖本地方法/回归，不替代独立复核；真实 CI/集群/掉电/WORM/NNG/4h soak 等外部证据见 `docs/external-evidence-plan.md`。

### BATCH-0：基线冻结与业务确认

- 确认任务清单、金融副作用、调度窗口、幂等键、可接受延迟和补跑语义。
- 确认 SLO、RTO、RPO、数据/审计保留和故障域。
- 将证据绑定到干净提交和唯一制品，禁止把未提交工作树称为已发布版本。

### BATCH-1：确定性与门禁真实性

范围仅限：

- TimedTask 到期判定、下一窗口推进、错过窗口计数和状态展示。
- 线程循环与进程循环共同遵守“未到期只等待、不执行”。
- 类型门禁缺工具、空报告和真实回归必须非零退出。

本批未修改消息保留、协调协议或存储一致性，没有进行大爆炸迁移。F-P0-01 与 Q-P1-01 已按下列证据关闭，其余 P0 继续保持 NO-GO。

**BATCH-1 验收记录（2026-12-27）**：

- 调度/核心专项：80 passed；含真实 ProcessService 子进程“未来窗口不执行”回归。
- 类型门禁专项：7 passed；项目环境为 85 errors / baseline 85，退出 0；系统 Python 缺 mypy 时退出 2。
- CLI 隔离回归：61 passed；测试显式使用不可用端口，不读取开发机真实引擎。
- 全量：456 passed、1 failed、7 skipped。唯一失败来自本机**未提交**的 `config/engine.json` 把 `video_*` 加入 `excluded_tasks`（运行期本地配置，不是提交代码漂移），归入 BATCH-0 工作树冻结处理。
- Ruff 规则检查通过；仍有 4 个此前消息/脚手架文件未通过格式检查，本批未借机改写。
- compileall 通过；类型 baseline 未更新，未通过放宽断言或跳过失败制造全绿。

上述结果只关闭两个明确问题，不改变金融生产总体 NO-GO。

### BATCH-2A：可靠消息的保留边界与能力预检

范围仅限 `network/messaging/adapters/redis_stream.py`、错误类型与配置校验，不修改路由契约、不改业务模块：

- 发布不再使用 `XADD MAXLEN` 盲裁剪；`maxlen` 语义改为**容量水位**。
- 达到水位时先尝试仅回收已确认区间（`XTRIM MINID`，需服务端 >= 6.2），无法确定安全边界即显式背压拒绝，绝不裁掉未确认正文。
- 构造时探测 `XAUTOCLAIM` 真实能力；不支持则 `subscribe()` fail-closed，`health()` 不为绿，扩展启动即拒绝。
- `status()` 暴露服务端版本、能力、容量水位、背压拒绝次数与最近回收错误。

验收要求：真实 Redis 6.0 上能力判定为不支持且健康非绿；容量压力下 PENDING 正文逐条可读；背压错误信息可直接指导处置。

**BATCH-2A 验收记录（2026-12-27）**：

- 发布路径已移除 `XADD MAXLEN`；`maxlen` 改为容量水位，达到水位先尝试 `XTRIM MINID` 回收已确认区间，否则抛 `BackpressureError`。
- 构造时探测 `XAUTOCLAIM`；不支持则 `subscribe()` fail-closed，`health()` 与 `MessagingExtension.start()` 均拒绝，不降级。
- 真实 Redis 6.0.16 证据：`bus.healthy=False`、`capabilities.xautoclaim=False`、`server_version=6.0.16`、`retention=never_trim_unacked`、订阅被 `RouteUnavailable` 阻断。
- 真实容量压力证据：`maxlen=2`、两条 PENDING 未确认时第三次发布被背压拒绝，`XRANGE` 前后逐字节一致，`XLEN` 仍为 2。
- 专项：`test_messaging_redis_safety.py` 9 passed、1 skipped（`XTRIM MINID` 用例需 >= 6.2，6.0 环境按预期跳过）。
- 消息回归：`test_messaging.py`/`test_messaging_api.py`/`test_pubsub.py` 31 passed。
- 全量：472 passed、1 failed、1 skipped；唯一失败仍是本机未提交 `excluded_tasks` 本地配置项，与本批无关。
- Ruff 规则与格式、`compileall`、类型门禁（85/85）通过；baseline 未更新。

仍未关闭：死信 Stream 仍使用近似 `MAXLEN` 保留（终态数据，另行评估审计留存）；未在 6.2+/7.x 与托管 Redis 上跑版本矩阵；业务幂等台账尚未建立（BATCH-2B）。

### BATCH-2B：业务提交点与幂等台账

- 建立持久 intent、outbox/inbox、结果恢复和稳定幂等键。
- 验证处理成功→下游提交→ACK，以及各阶段崩溃和重放。
- 在 A 批冻结的保留语义之上扩展，不得回头修改“未确认不可裁”的约定。

**BATCH-2B 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新增 `core/delivery/`：`DeliveryJournal`（SQLite 台账）+ `OutboxRelay`（按稳定键重发）。它只提供“稳定键 + 状态机 + 崩溃可恢复”的机制，不定义幂等键语义、不承载业务规则。依赖方向仍是 `business → core` 单向；`network/messaging` 不引入 SQLite 长期状态；`core/job_queue.py` 不被复用为业务幂等台账。回退边界：删除接入点即回到原行为，台账文件可独立保留/丢弃。 |
| 功能设计 | outbox 状态机：`pending → sent`、`pending → pending`（退避重试）、`pending → dead`（超次数）、`pending → failed`（不可自动重试，运维显式复位）。inbox 状态机：`processing → applied`、`processing → failed`（可重投）、`processing` 租约过期 → 重新 `processing`。重复键返回“已存在”且必须**不覆盖**原状态与正文；`in_flight`（租约未过期）显式拒绝并发应用。自动触发（relay）与人工/业务复位（`reset_for_retry`）严格区分。 |
| 金融设计 | 不变量：INV-1 同一稳定键至多一条意图记录（并发提交亦然）；INV-2 重发时 `message_id` 逐字节不变；INV-3 `applied` 后重投不再执行副作用且复用已存结果；INV-4 崩溃后“已提交意图”不消失（本地 `synchronous=FULL`）；INV-5 `failed/dead` 与 `last_error` 必须可查询。副作用点有两处并分别处理：发布可重复（靠 `message_id` 收敛），业务应用由 inbox 收敛为至多一次。对账口径：`outbox` 各状态计数 + inbox `applied` 集合 = 下游可宣称已应用的集合。仍不宣称 exactly-once。 |
| 性能设计 | 每次登记意图一次本地事务；`synchronous=FULL` 明确以写入吞吐换“不掉电丢意图”。BATCH-27 起 `job_queue` 同样改用 `synchronous=FULL` + WAL（已接受入队不因掉电丢失），吞吐取舍需用新容量基线评估；仅 `RunHistoryStore` 等非受理凭证观测库保留 NORMAL。relay 默认 `batch=50`、`interval=0.5s`，无忙等；`pending` 读取受 limit 约束，退避上限 30s。不做自动裁剪，避免引入未经 BATCH-0 批准的保留策略，仅提供显式 `prune_sent(before)`。 |
| 消息设计 | 语义仍为 at-least-once：发布成功→标记 `sent` 之间崩溃会用同一 `message_id` 重发；消费侧必须用 inbox 或下游自身幂等键收敛。不跨通道承诺顺序；能力预检与“未确认不可裁”沿用 BATCH-2A，不修改。死信与重投上限由消费方按 REL-03/REL-04 决定，机制层只记录 `attempts` 与错误。 |

本批边界与不做的事：

- 只在 `core/delivery/` 新增机制，并在 `business/trading` 用它替换进程内去重窗口；不改消息路由、保留语义、协调协议。
- **不自动重放重启前未发布的意图**：是否重发属于资金决策，机制层只把它们标为 `failed` 并计数暴露，由运维判定。
- 不关闭 M-P0-03：inbox 尚未接入真实消费链路，RPO/保留策略仍待 BATCH-0 批准。

**BATCH-2B 验收记录（2026-12-27）**：

- 新增 `core/delivery/`：`DeliveryJournal`（SQLite，`synchronous=FULL`）承载 outbox（意图：`pending/sent/dead/failed`）与 inbox（`processing/applied/failed`，含租约与结果缓存）；`OutboxRelay` 按稳定 `message_id` 重发，成功才标记 `sent`，失败按退避重试并记录 `last_error`。
- 业务接入：`OrderExecutor` 的进程内去重集合换成持久台账（`business/trading/executor.py`），`TradingRuntime` 在规则状态同目录创建/关闭台账，`/state` 增加 `orders_pending`、`orders_abandoned` 与 `delivery` 台账快照。发送失败转为 `failed`（不自动重试），重启遗留的未发布意图被标为 `failed` 并计数，**不自动补发**。
- 语义边界：仍是 at-least-once；发布成功→标记 `sent` 之间崩溃会用同一 `message_id` 重发，消费侧必须用 inbox 或下游幂等键收敛；不宣称 exactly-once。
- 专项：`test_delivery_journal.py` 16 passed（并发同键只落一行、退避后 `message_id` 不变、重试预算耗尽进 `dead`、`applied` 重投不重复副作用、租约未过期拒绝并发、重新打开后记录不丢、`prune_sent` 只删已发）。
- 交易回归：`test_business_trading.py` 72 passed，含新增“去重跨重启有效”和“重启不重放未发布意图”两个用例。
- 组合回归：专项 + 交易 + 核心纯度 + 类型门禁 98 passed。
- 全量（`TASK_ENGINE_TEST_REDIS_URL` 指向真实 Redis 6.0.16 db2）：490 passed、1 failed、1 skipped；唯一失败仍是本机未提交 `config/engine.json` 的 `excluded_tasks` 本地配置（BATCH-0 工作树冻结），与本批无关。
- Ruff 规则检查通过；本批涉及文件已格式化，仍有 4 个前序文件（`network/messaging/adapters/nng.py`、`network/pubsub.py`、`tests/test_create_resources.py`、`tests/test_messaging.py`）未通过格式检查，未借机改写。
- `compileall` 通过；类型门禁 85 errors / 11 files 与基线一致，未更新 baseline、未放宽断言。

仍未关闭：inbox 尚未接入 `tasks/redis_consumer.py` 与消息订阅链路，因此“崩溃后重投导致重复业务副作用”只在机制与用例层面被收敛，尚未在真实消费路径上取得运行证据；台账为单机 SQLite，掉电/异地 RPO 仍受 D-P0-01 约束；保留与裁剪策略（除显式 `prune_sent` 外）待 BATCH-0 批准，本次未引入自动裁剪。

### BATCH-2C：inbox 接入真实消费链路

范围仅限 Redis 任务入口（`tasks/redis_consumer.py`）与它在 `run.py` 的装配参数；不改 `core/delivery` 语义、不改 `network/` 分层、不改保留与协调协议。

**BATCH-2C 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 消费侧属于 `tasks` 层，允许持有本地 SQLite；`network/` 仍不引入长期状态，`core/delivery` 只被调用不被修改。归属：`RedisConsumerTask` 自持 `DeliveryJournal`（路径由 `run.py` 注入），进程独占、单写者。稳定键为 `流名/组名:request_id`，`request_id` 缺省时用 Redis 消息 ID，保证同一消息重投得到同一键。回退边界：不传 `--redis-ingest-journal` 即回到无去重行为，并在启动期显式告警“重复副作用未被抑制”，不静默降级。 |
| 功能设计 | 每条消息三态分支：`new` → 执行 → `complete_inbox(结果快照)` → 写结果流 → `XACK`；`applied` → 不执行，重放已存结果 → `XACK`；`in_flight` → 不执行、不 ACK、记 warn，保留 PENDING 等租约过期。台账自身故障（`sqlite3.Error`）转 `TransientDeliveryError`，不 ACK。任务执行异常先 `fail_inbox` 再走原有“死信 + ACK”。`applied` 但结果快照缺失视为台账损坏 → 死信 + ACK，用显式失败哨兵，不伪造成功。结果不可 JSON 序列化时保存可读副本并告警，避免“已执行但永久不可提交”的死循环。 |
| 金融设计 | 不变量：INV-6 同一稳定键进入 `applied` 后重投不得再次执行副作用，只能重放结果；INV-7 `XADD`/`XACK` 失败不得造成二次执行；INV-8 台账不可用时宁可保留 PENDING 重复投递，也不得静默确认。诚实边界：崩溃发生在“副作用已发生、`complete_inbox` 未提交”之间时，重投仍会再执行一次，消费侧不能据此宣称 exactly-once，需下游自身幂等键或把副作用与台账纳入同一事务。 |
| 性能设计 | 每条消息两次本地短事务（`begin_inbox`/`complete_inbox`），`synchronous=FULL` 换“不丢已应用记录”；不新增线程与内存队列，沿用现有批处理循环；`in_flight` 直接跳过，不阻塞同批其它消息；台账仍是 WAL + `busy_timeout=5000`。容量结论沿用 BATCH-2B，不改写入吞吐取舍。 |
| 消息设计 | 确认时机后移到“结果快照已持久化之后”：`XADD` 失败或 `XACK` 失败都保留 PENDING，用同一稳定键重投并由 inbox 收敛为一次执行。语义仍为 at-least-once；不跨通道承诺顺序；能力预检与“未确认不可裁”沿用 BATCH-2A，不修改。 |

本批边界与不做的事：

- 只接入 Redis 任务入口；NNG 入口与 `network/messaging` 订阅链路留待后续批次复用同一 inbox 契约。
- 不把 inbox 说成 exactly-once，也不因本批关闭 M-P0-03：真实 Redis 上的崩溃注入证据到位后仍需 BATCH-0 批准 RPO/保留策略。
- 不引入自动清理，inbox 记录只随台账文件生命周期保留。

**BATCH-2C 验收记录（2026-12-27）**：

- 接入点：`tasks/redis_consumer.py` 新增 inbox 分支（`new` 执行 / `applied` 重放 / `in_flight` 跳过不 ACK），确认顺序改为“执行 → `complete_inbox(结果快照)` → 结果 `XADD` → `XACK`”；台账故障（`sqlite3.Error`）转 `TransientDeliveryError` 不 ACK；`applied` 但无结果快照走死信 + ACK 的显式失败，不伪造成功。
- 装配：`run.py` 新增 `--redis-ingest-journal`（默认 `task_io_logs/ingest.db`，传 `off` 关闭），台账打不开即启动失败（`return 1`），关闭时在启动日志中显式标注 `inbox=off`；`RedisConsumerTask.delivery` 暴露台账计数与 `replayed`/`in_flight_skips`。
- 诚实边界：任务执行异常仍按原路径死信 + ACK，同时 `fail_inbox` 允许人工重投再执行；“副作用已发生、`complete_inbox` 未提交”之间崩溃仍会再执行一次，未宣称 exactly-once。
- 专项（mock 阶段注入 + 真实 Redis 6.0.16）：`test_redis_consumer_inbox.py` 11 passed——XACK 失败重投、结果 XADD 失败重投、跨重启同台账重投均只执行 1 次且 PENDING 清零；租约未过期不 ACK 不执行；台账损坏死信 + ACK；台账查询失败不 ACK；台账路径不可用 fail-closed；无台账时快照 `enabled=False`。
- 组合回归：消费者/核心/messaging/台账/交易 163 passed（`TASK_ENGINE_TEST_REDIS_URL` 指向真实 Redis db2）。
- 全量：501 passed、1 failed、1 skipped；唯一失败仍是本机未提交 `config/engine.json`（BATCH-0 工作树冻结），与本批无关。
- 静态质量：Ruff 检查通过，本批 3 个文件已格式化（前序 4 个未格式化文件未顺手改动）；`compileall` 通过；类型门禁 85 errors / 11 files 与基线一致，未更新 baseline。

仍未关闭：NNG 任务入口与 `network/messaging` 可靠订阅尚未共用该 inbox 契约；台账仍是单机 SQLite，掉电/异地 RPO 受 D-P0-01 约束；保留与裁剪策略仍待 BATCH-0 批准。M-P0-03 因此保持 PARTIAL。

### BATCH-3A：调度持久化与时区语义（F-P0-02）

范围仅限 `core/scheduling/`（新增窗口台账）、`tasks/timed_task.py`（接入）、`core/process_service.py`（进程路径保持同一到期判定）；不改消息、协调协议或存储一致性。

**BATCH-3A 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新建 `core/scheduling/window_ledger.py`：`WindowLedger`（SQLite，`synchronous=FULL`）只承载「任务名 + 窗口起点」的状态机，与消息 inbox 完全独立——调度窗口需要按日期查询、支持补跑、不可裁剪，生命周期不同。依赖方向：`tasks → core/scheduling` 单向；`network/` 不引入。回退边界：不传 `ledger_path` 即回到进程内窗口状态，日志显式告警"跨重启不保证 exactly-once"。 |
| 功能设计 | 窗口状态机：`pending`（已登记未执行）→ `applied`（已执行）/ `skipped`（跳过）/ `failed`（执行失败可重试）。同一窗口键至多一条记录；`applied` 后重投返回"已执行"不再触发。TimedParams 新增：`timezone`（默认 None = 本地 naive 保持兼容；显式指定用 `zoneinfo`）、`deadline_seconds`（窗口过期多久后不再执行，默认 None = 无限制）、`misfire_policy`（`collapse_to_latest` 默认 / `skip` / `backfill`）。`backfill` 按窗口顺序逐个补跑，每个窗口独立幂等。 |
| 金融设计 | 不变量：INV-9 同一窗口键跨重启至多执行一次（`applied` 后不再触发）；INV-10 DST 跳过的窗口不产生 fire_id；INV-11 DST 重复的窗口以 UTC offset 区分（`fold=0`/`fold=1`），不合并；INV-12 `deadline_seconds` 过期的窗口标为 `skipped` 并计数，不静默丢弃。补跑语义：`collapse_to_latest` 只执行最近窗口并累计错过数；`skip` 跳过所有错过窗口只执行当前；`backfill` 逐个执行所有错过窗口（每个独立幂等）。 |
| 性能设计 | 每次窗口判定一次本地事务；`synchronous=FULL` 换"不丢已执行窗口"；台账只增不删（金融审计要求），提供显式 `prune_applied(before)` 但默认不自动清理。窗口查询用索引 `(task_name, window_start)`。 |
| 消息设计 | 本批不改消息语义。窗口台账与消息 inbox 共用"稳定键 + 状态机 + 崩溃可恢复"机制，但不共享表结构。调度窗口不经过 Redis Stream，不涉及 ACK/重投。 |

本批边界与不做的事：

- 只覆盖 TimedTask 的调度窗口；其他任务类型（interval-only、manual）不受影响。
- 不引入分布式锁或 Leader 选举；多实例部署同一任务名时需 BATCH-3 的 fencing 保证单写者。
- 不自动清理台账；`prune_applied` 需显式调用。
- 时区默认保持本地 naive（兼容现有部署）；金融生产要求显式指定 `timezone`。

**BATCH-3A 验收记录（2026-12-27）**：

- 新增 `core/scheduling/`：`WindowLedger`（SQLite，`synchronous=FULL`）承载窗口状态机（`pending/applied/skipped/failed`），与消息 inbox 完全独立。支持 `begin_window`（幂等登记）、`complete_window`（确认执行）、`fail_window`（失败可重试）、`skip_window`（显式跳过）、`reset_window`（复位补跑）、`applied_windows`（时间范围查询）、`prune_applied`（显式清理，不自动裁剪）。
- `tasks/timed_task.py` 接入：`TimedParams` 新增 `timezone`（zoneinfo，处理 DST 跳过/重复）、`deadline_seconds`（过期窗口标为 skipped 并计数）、`misfire_policy`（`collapse_to_latest`/`skip`/`backfill`）、`ledger_path`（持久台账路径，不传则日志显式告警）。DST 跳过的窗口通过 `_is_valid_local` 检测（UTC 往返转换），不产生 fire_id；DST 重复的窗口以 UTC offset 区分。
- 确认顺序：窗口到期 → `begin_window` 登记 → 执行业务 → `complete_window` 落 applied → 返回结果；`applied` 后重投返回 `skipped=True, reason=already_applied`，不再执行。
- 专项：`test_timed_window_ledger.py` 14 passed——跨重启不重复执行、DST 跳过窗口不产生 fire_id、DST 重复窗口可区分、deadline 过期标为 skipped 并计数、backfill 逐个补跑且各自幂等、collapse 把错过窗口标为 skipped、skip 跳过所有错过窗口、台账打不开 fail-closed、台账查询失败不执行、applied_windows 时间范围查询、prune_applied 只删已执行、reset_window 允许补跑。
- 既有回归：`test_timed_scheduler.py` 5 passed + `test_process_service.py`（含真实子进程"未来窗口不执行"）通过，未破坏 BATCH-1 语义。
- 全量：515 passed、1 failed、1 skipped；唯一失败仍是本机未提交 `config/engine.json`（BATCH-0 工作树冻结），与本批无关。
- 静态质量：Ruff 检查通过，本批 4 个文件已格式化；`compileall` 通过；类型门禁 85 errors / 11 files 与基线一致，未更新 baseline。

仍未关闭：多实例部署同一任务名时需 BATCH-3 的 fencing 保证单写者；台账仍是单机 SQLite，掉电/异地 RPO 受 D-P0-01 约束。

**BATCH-3A 调试验证与冒烟测试记录（2026-12-27）**：

调试阶段发现并已修复 4 个问题：

1. `_next_valid_window` 循环上限不足：`EVERY_MINUTE` 步长 1 分钟，DST 跳过 1 小时需要 60 次迭代，原上限 48 次不够。修复：根据步长动态计算上限（`max(48, int(2.0 / step_hours) + 2)`），覆盖 2 小时 DST 跳过。
2. 手动触发与窗口 fire_id 冲突：手动调用 `execute_once` 时 `fire_id` 是当前时间戳，可能与窗口时间冲突。修复：手动触发不登记台账（`is_manual` 分支），避免与窗口混淆。
3. `complete_window` 返回值未检查：窗口记录不存在时返回 False 但不报错。修复：返回 False 时抛 `RuntimeError`，fail-loud。
4. `skipped_windows` 计数与台账不一致：`skip_window` 失败（如窗口已 `applied`）时计数仍累计。修复：只在 `skip_window` 返回 True 时才累计 `_skipped_windows`。

新增回归测试 3 项：`test_dst_every_minute_skips_full_gap`（DST 60 次迭代）、`test_manual_trigger_not_recorded_in_ledger`（手动触发不登记）、`test_manual_trigger_does_not_conflict_with_window`（手动触发后窗口仍可执行）。

冒烟测试覆盖 7 个核心流程：正常触发（有台账）、跨重启不重复执行、deadline 过期、backfill 补跑、DST 处理、手动触发不登记台账、无台账模式——全部通过。

性能冒烟：无台账 1000 次 `_should_execute` 0.23ms/op；有台账 1000 次 0.22ms/op（相当）；有台账 100 次完整执行 6.07ms/op（含 SQLite 事务）；WindowLedger 1000 次 begin+complete 4.6ms/op。无性能劣化。

调试验证后全量：518 passed、1 failed（本机 config）、1 skipped。Ruff 通过；类型门禁 85 errors / 11 files 与基线一致。

### BATCH-3：HA、生命周期与故障域

范围仅限 `core/coordination/agent.py`、`core/coordination/leader.py`、`core/coordination/store.py`（写入路径 fencing）；不改业务模块、消息语义或调度窗口。

**BATCH-3 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 修改点集中在 `core/coordination/` 三个文件：Agent 增加失联 fail-closed（看门狗）、Leader 增加写入路径 epoch fencing。依赖方向不变；不引入新的存储层。回退边界：不传 `watchdog_enabled` / `fencing_enabled` 即回到原行为（但日志显式告警"脑裂防护未启用"）。 |
| 功能设计 | **H-P0-01 修复**：Agent 增加看门狗线程，周期性检查所有本地任务的槽位锁；连续 `max_renew_failures`（默认 3）次续约失败即停止**所有**本地任务（而非仅失败的那个），并上报 `OBS_ERROR`。ProcessService 增加 `coord_heartbeat` 检查点：每次 `run_once` 前检查 Agent 是否存活（通过共享的 `threading.Event`），Agent 失联时 ProcessService 自动停止。**H-P0-02 修复**：Leader 的 `assign`/`unassign` 调用改为带 epoch 的 CAS 写入——`store.assign_with_epoch(task, instances, epoch)`，Lua 脚本校验当前 Leader 的 epoch 是否匹配；不匹配则拒绝写入。Leader 每次 `_reconcile_one` 前检查 `self._is_leader` 和 epoch 是否仍有效。 |
| 金融设计 | 不变量：INV-13 Agent 失联时本地任务必须在 `slot_lock_ttl_ms` 内停止（看门狗保证）；INV-14 旧 Leader 的 assignment 写入必须被 epoch fencing 拒绝（不产生双跑）；INV-15 看门狗停止任务时必须上报 `OBS_ERROR` 并释放槽位锁，让 Leader 能接管。脑裂窗口：最坏情况下 `slot_lock_ttl_ms`（默认 8s）内可能出现双跑，但窗口有限且可观测。 |
| 性能设计 | 看门狗周期 `slot_lock_ttl_ms / 3`（默认 ~2.7s），开销可忽略；epoch fencing 的 Lua 脚本增加一次 `GET` 校验，Redis 往返不增加。Agent 失联时停止所有本地任务的时间复杂度 O(n)，n = 本地任务数。 |
| 消息设计 | 本批不改消息语义。协调事件（`ASSIGN_CHANGED`）仍通过 Pub/Sub 广播，丢失由轮询兜底。 |

本批边界与不做的事：

- 不实现完整的分布式锁服务（如 Raft/etcd）；仍用 Redis 租约 + fencing token。
- 不做 AZ 反亲和调度（需要基础设施支持）；只保证同实例不双跑。
- 不做制品验真和滚动回滚（BATCH-5 的演练内容）。
- abandoned/drain/cancel/deadline 的进程监督闭环留待后续批次（L-P1-01/L-P1-02）。

**BATCH-3 验收记录（2026-12-27）**：

- H-P0-02 修复：`store.py` 新增 `acquire_leader_with_epoch`（原子抢 Leader + 递增 epoch）、`assign_with_epoch`/`unassign_with_epoch`（带 epoch 的 CAS 写入，Lua 脚本校验）。`leader.py` 的 `_reconcile_one` 和 `_reap_dead_instances` 全部改用带 epoch 的写入；检测到 epoch 不匹配时主动退位（`self._is_leader = False`）。
- H-P0-01 修复：`agent.py` 新增看门狗线程（`_watchdog_loop`），周期性检查所有本地任务的槽位锁；连续 `max_renew_failures` 次续约失败即设置 `_coord_lost = True`、清除 `coord_heartbeat`、停止所有本地任务。`_reconcile` 和 `_ensure_running` 在 `coord_heartbeat` 被清除时 fail-closed（不启动新任务）。`_renew_and_report` 在续约失败时也增加看门狗计数。
- 关键设计决策：`_coord_lost` 标志一旦设置就阻止看门狗重设心跳，避免并发竞态导致的"心跳反复设置/清除"。看门狗在无本地任务时也检查失败计数（因为 `_renew_and_report` 可能已停止任务）。
- 专项：`test_coordination_ha.py` 8 passed——旧 epoch 写入被拒绝、unassign 也被拒绝、Leader 检测到 epoch 不匹配主动退位、看门狗停止所有任务、协调恢复后 `_coord_lost` 不被设置、看门狗关闭时保持原行为、Agent 停止时心跳清除、集成场景（旧 Leader 被拒绝后新 Leader 接管）。
- 既有回归：`test_coordination.py` 21 passed，未破坏协调语义。
- 全量：526 passed、1 failed（本机 config）、1 skipped。
- 静态质量：Ruff 通过；类型门禁 70 errors / 11 files（比基线 85 少，因修复了 `redis_client` 类型注解），未更新 baseline。

仍未关闭：多实例部署仍需真实网络分区测试；abandoned/drain/cancel/deadline 的进程监督闭环留待后续批次。

### BATCH-4：安全、统一观测与审计

范围：新增 `core/security/`（主体身份、最小权限、双人复核、脱敏、防篡改审计），并在 `network/http/api_server.py` 的写路径上真正生效；不改消息、调度与协调语义。

**BATCH-4 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新建 `core/security/`，四个独立单元：`redaction`（纯函数，零状态）、`rbac`（策略表 + 判定）、`approval`（SQLite 持久审批）、`audit`（SQLite 哈希链）。`gate.py` 只做编排（鉴权 → 审批 → 审计），不持有业务逻辑。依赖方向：`network/http → core/security` 单向；`core/security` 不依赖 network/tasks。回退边界：`APIServer` 未注入 `security` 时保持旧行为，但启动日志显式告警“RBAC/审计未启用”。 |
| 功能设计 | 主体：`Principal(subject, roles)`；角色 `viewer < operator < approver < admin`。动作→最小角色映射表，未知动作一律拒绝（fail-closed）。高风险动作（引擎 stop/restart、服务 terminate、配置写入）额外要求 `X-Approval-Id`，且审批必须是“两名不同主体”复核，申请人不得自审。审计事件记录 actor/roles/action/target/outcome/detail，detail 经脱敏后落库。 |
| 金融设计 | 不变量：INV-16 未授权主体不得执行写动作（默认拒绝）；INV-17 高风险动作缺少有效双人审批时必须拒绝，不得降级为单人执行；INV-18 审计记录只可追加，任何改写/删除都能被 `verify_chain()` 定位到首个损坏序号；INV-19 审计与日志中不得出现明文 token/密码/密钥。诚实边界：审批为“同一进程/同一库内的双人”，跨实例防重放依赖共享库，本批不提供跨区域一致性。 |
| 性能设计 | 审计写入 `synchronous=FULL`（安全优先），单条一次事务；哈希链只保留 `prev_hash` 与 `hash` 两列，无全表扫描；RBAC 判定为内存查表 O(1)；脱敏为线性遍历，仅作用于审计 detail 与日志参数。审计队列不做异步批处理，避免“崩溃丢审计”。 |
| 消息设计 | 不改消息通道语义。审计事件不进入 Redis Stream，避免审计丢失与业务消息耦合；保留语义与 at-least-once 契约不变。 |

本批边界与不做的事：

- 不做完整身份提供方（OIDC/LDAP）对接，只提供 token→主体映射与可注入判定器。
- 不做跨区域审计复制与 WORM 存储；单机 SQLite 哈希链是当前上限，异地留存属 DR-P0-01。
- 不改面板前端交互；401/403 语义保持不变，仅新增 403 明确拒绝原因与审计留痕。
- 不宣称 S-P0-01 已完全关闭：需 BATCH-5 的渗透/回放演练与留存策略批准。

**BATCH-4 验收记录（2026-12-27）**：

- 新增 `core/security/`：`redaction`（键名+凭据形态脱敏，递归深度上限，永不抛异常）、`rbac`（角色强弱 + 动作白名单 + 高风险标记，未知动作默认拒绝）、`approval`（SQLite `synchronous=FULL`，自审拒绝、一次性核销、作用域绑定、过期失效）、`audit`（SQLite 哈希链，`verify_chain()` 定位首个损坏序号）、`gate`（鉴权→审批→审计编排，审计失败即请求失败）。
- API 接线：`APIServer` 新增 `security` 参数；`do_GET/do_POST/do_DELETE` 统一走 `_guard()`；未知 token → 401，角色不足/审批无效 → 403 并留审计；新增 `GET /api/v1/audit`（需 `approver`+）。
- 启动装配：`run.py` 新增 `--rbac-config` / `--audit-log` / `--approvals-db`；`--rbac-config` 解析失败或主体非法即启动失败（fail-closed）；未配置时启动日志显式告警“无角色/审批/审计”。
- 专项：`test_security_rbac_approval.py`（15）、`test_security_audit_gate.py`（15）、`test_security_api_gate.py`（8）共 **38 passed**——含死信链篡改/删行检测、审计落库脱敏（`super-secret-token` 不出现在库文件）、viewer 写被拒、admin 无审批被拒、审批通过后 202、审批重放被拒、跨动作审批被拒、`--rbac-config` 装配与坏配置 fail-closed。
- 既有回归：`test_api_services.py` + `test_messaging_api.py` 13 passed（未破坏单 token 兼容路径）。
- 全量：564 passed、1 failed（本机未提交 `config/engine.json`，BATCH-0 冻结）、1 skipped。
- 静态质量：Ruff 全仓通过，本批文件已格式化；类型门禁 69 errors / 11 files（低于基线 85，未更新 baseline）。

仍未关闭：无渗透测试/审批重放演练（BATCH-5）；审计为单机 SQLite 哈希链，WORM 与异地留存属 DR-P0-01；RBAC 仅 token 映射，未接 OIDC/LDAP。

### BATCH-5：金融生产验证与受控发布

范围：演练脚本与运行证据，不写新业务模块。所有演练脚本放在 `scripts/drill/`，输出结构化 JSON 证据到 `task_io_logs/drill/`。

**BATCH-5 设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 演练脚本独立于业务代码，只调用公开 API 与台账；不修改 `core/`、`network/`、`tasks/`。每个脚本输出 JSON 证据（时间戳、场景、断言、结果、指标），可重复运行、可审计。 |
| 功能设计 | 四类演练：①故障注入（SIGKILL、网络分区、磁盘满、时钟跳变）；②容量基准（吞吐、延迟、内存）；③灾备恢复（备份→恢复→对账）；④安全演练（渗透测试、审批回放）。每个场景有明确断言（如"SIGKILL 后重投不重复执行"），失败即退出码非零。 |
| 金融设计 | 不变量：INV-20 SIGKILL 后未确认消息必须重投且不重复副作用；INV-21 网络分区期间不得双跑（看门狗 + epoch fencing 生效）；INV-22 磁盘满时审计/台账写入失败必须 fail-closed；INV-23 时钟跳变后窗口幂等仍成立；INV-24 恢复后对账一致（意图数、已执行数、结果数匹配）。RPO/RTO 目标：RPO ≤ 5s（`synchronous=FULL` 保证已确认记录不丢），RTO ≤ 60s（单进程重启 + 台账恢复）。 |
| 性能设计 | 容量基准测量：消息吞吐（msg/s）、P50/P95/P99 延迟、内存峰值、SQLite 写入延迟。测试负载：1000 条消息/10 并发；每个场景运行 3 次取中位数，确保可重复。 |
| 消息设计 | 不改消息语义。演练只验证既有契约：at-least-once、幂等、fail-closed、epoch fencing。 |

本批边界与不做的事：

- 不做真实多机房演练（需要基础设施）；网络分区用 mock 模拟。
- 不做自动化 CI 集成；演练脚本手动运行，证据保存到本地文件。
- 不做性能优化；只测量与记录，发现瓶颈留给后续批次。
- 不宣称金融生产已达标：所有演练证据需人工复核后才能考虑 GO。

### BATCH-5 演练脚本清单

| 脚本 | 场景 | 关键断言 |
|---|---|---|
| `fault_injection.py` | SIGKILL、网络分区、磁盘满、时钟跳变 | INV-20/21/22/23 |
| `capacity_benchmark.py` | 吞吐、延迟、内存 | 可重复的性能基线 |
| `disaster_recovery.py` | 备份→恢复→对账 | INV-24 |
| `security_drill.py` | 渗透测试、审批回放 | S-P0-01 关闭前置 |

### BATCH-5 验收记录（2026-12-27）

**演练脚本**：`scripts/drill/` 下 4 个脚本，全部通过。

**故障注入**（`fault_injection.py`）：

- SIGKILL：模拟 ACK 前崩溃，重投后消息未重复执行（INV-20，**mock 级**）。
- 网络分区：看门狗停止所有任务，`coord_lost=True`（INV-21 的“单实例不自跑”，**未覆盖双实例不双跑**）。
- 磁盘满：写入失败抛异常（INV-22，**实际验证的是“关闭连接后写入报错”，未注入 ENOSPC**）。
- 时钟跳变：时钟回拨不触发、重投返回 `already_applied`（INV-23，**直接改 `_next_fire_at`，未验证调度计算**）。

证据：`task_io_logs/drill/fault_injection.json`。

**容量基准**（`capacity_benchmark.py`，fake redis + fake dispatch，串行 1000 条）：

- 消息吞吐：**16,705 msg/s**（3 次中位数；第 3 次单次为 13,222，此前误抄为“中位数”）。
- 窗口台账写入延迟：P50 4.09 ms，P95 6.13 ms，P99 8.02 ms。
- 内存：`tracemalloc` 峰值 0.02 MB——**仅 Python 堆，非 RSS，不构成容量结论**。

证据：`task_io_logs/drill/capacity.json`。

**灾备恢复**（`disaster_recovery.py`）：

- 备份→恢复→对账：四类台账计数与审计链一致（INV-24，**单机同目录、库已关闭后拷贝**）。
- RTO：0.004s——**仅 3 次拷贝+对账耗时，不含进程启动/配置加载/Redis 重连/协调恢复**。
- RPO：依据 `synchronous=FULL` 推断，**未用运行中或崩溃后的备份验证**。
- inbox 对账为空对空（演练未产生 inbox 记录）。

证据：`task_io_logs/drill/recovery.json`。

**安全演练**（`security_drill.py`，进程内 `SecurityGate`，非 HTTP）：

- 未授权访问：无 token/错误 token → 401，viewer 写 → 403，operator 高风险 → 403。
- 审批回放：自审拒绝、重复使用拒绝、跨动作复用拒绝。
- token 猜测：10 个弱 token 全部拒绝。

证据：`task_io_logs/drill/security.json`。

**结论**：演练脚本可运行、可重复，但证据强度只到“骨架级”。DR-P0-01 与 S-P0-01 置为 **CLOSED-PENDING-REVIEW**，不构成关闭依据；总体 NO-GO 不变。

**最终验证（2026-12-27）**：

- 全量测试：564 passed、1 failed（本机未提交 `config/engine.json`，BATCH-0 冻结）、1 skipped。
- 静态质量：Ruff 全仓通过；类型门禁 69 errors / 11 files（低于基线 85，未更新 baseline）。

### BATCH-5 复核意见（自查，2026-12-27）

以下问题在复核演练证据时发现，**在修正前不得把演练结论写入任何达标声明**：

| 编号 | 问题 | 位置 | 影响 |
|---|---|---|---|
| R-1 | 台账吞吐误抄为“13,222 中位数”，证据实为 16,705（13,222 是第 3 次单次值） | 本条验收记录 vs `capacity.json` | 已在本文修正；说明“人工誊写”环节无校验 |
| R-2 | `disk_full` 场景未注入 ENOSPC，只验证了关闭连接的写入报错 | `scripts/drill/fault_injection.py` `drill_disk_full` | INV-22 实际未被验证 |
| R-3 | `network_partition` 仅单实例，未验证双实例不双跑 | `drill_network_partition` | INV-21 只覆盖一半（看门狗），epoch fencing 竞争未演练 |
| R-4 | `clock_jump` 直接赋值 `_next_fire_at`，绕过 `_reset_schedule`/`_should_execute` | `drill_clock_jump` | 真实时钟跳跃（尤其向前跨多窗口）行为未验证 |
| R-5 | 容量基准用 fake redis + fake dispatch、串行执行，设计承诺的“10 并发”未实现 | `capacity_benchmark.py` | 数字不可外推为生产容量 |
| R-6 | 内存指标为 `tracemalloc` 堆峰值，非 RSS | 同上 | 不能作为内存容量证据 |
| R-7 | 灾备无异地、无协调状态、无进程重启；RTO/RPO 口径不成立 | `disaster_recovery.py` | DR-P0-01 仍实质未演练 |
| R-8 | 备份在数据库全部 `close()` 后执行，未验证崩溃/运行中一致性 | 同上 | RPO 0 无证据；真实灾备最易在此出事 |
| R-9 | 安全演练为进程内调用，无真实 HTTP `X-Approval-Id` 重放、无限速/暴力破解、未复验 token 不落审计库 | `security_drill.py` | S-P0-01 的“渗透测试”未被真正执行 |
| R-10 | 与 BATCH-4 自定前置冲突：WORM/异地留存未做却曾标 CLOSED | §6 BATCH-4 边界 | 关闭口径不一致，需业务裁决 |
| R-11 | drill 脚本不在 `mypy core` 范围、无 pytest 覆盖，且直接读写 `agent._coord_lost`/`task._next_fire_at`/`audit._conn` | `scripts/drill/` | 内核重构会让演练静默失效 |
| R-12 | 证据为本地可写 JSON，无哈希清单/签名，时间戳取自本机时钟 | `task_io_logs/drill/` | 只能算演练记录，不能作合规留存 |

### 6.1 BATCH-5 之后的下一步建议（按重要程度分级）

分级口径：**P0 = 会让结论失真、或掩盖静默丢失/重复，必须下一批处理**；**P1 = 决定能否对外承诺指标，需在签字前完成**；**P2 = 工程质量与长期治理，可并行推进**。

### P0（最高，先修证据有效性，避免“假绿”）

| 序号 | 事项 | 状态 |
|---|---|---|
| P0-1 | 重做 `disk_full`：真实 SQLITE_FULL，断言审计、outbox、window 三类写入都 fail-closed 且不静默降级 | ✅ BATCH-6 |
| P0-2 | 重做 `network_partition` 为**双实例**：A 失联、B 接管，断言旧实例先停、新实例后起，运行区间不重叠 | ✅ BATCH-6 |
| P0-3 | 重做 `clock_jump`：注入可替换时钟，覆盖回拨、向前跨 3 窗口、DST 边界 | ✅ BATCH-6（并修复 DAILY DST 整日跳过缺陷） |
| P0-4 | 修正容量口径：真实 Redis + 真实 dispatch + 并发 N + RSS 采样，证据标注 backend/concurrency | ✅ BATCH-6 |
| P0-5 | 明确状态机：`CLOSED-PENDING-REVIEW` 只能由人工复核记录（复核人、日期、证据哈希）转 `CLOSED` | ✅ BATCH-6（§6.0.1 + manifest） |

### P1（高，决定能否给出 RTO/RPO 与安全承诺）

| 序号 | 事项 | 状态 |
|---|---|---|
| P1-1 | 灾备升级：异地副本、`VACUUM INTO` 在线备份、在**写入进行中**备份 | ✅ BATCH-7（异地=独立目录，跨机房仍缺） |
| P1-2 | RTO 重定义并测量：新进程导入 + 打开台账 + 写入读回 | ✅ BATCH-7（0.115s，3 次中位；未含 Redis 重连） |
| P1-3 | 协调状态恢复演练：旧 epoch 被拒、新 epoch 接管 | ✅ BATCH-10（真实 Redis 键：leader/epoch/assign/lock/fencing） |
| P1-4 | 安全演练升级为真实 HTTP（重放/越权/弱 token/落库扫描） | ✅ BATCH-7 |
| P1-5 | 拆分 WORM/异地审计留存为独立条目 | ✅ BATCH-7（新增 `S-P1-02`） |
| P1-6 | 业务签字：GO 阈值、RPO/RTO 承诺、变更与回滚责任人 | ✅ BATCH-11（门禁 `go_readiness.py` + 签字模板；**签字本身待业务**） |
| P1-7 | 消费吞吐受单盘 fsync 限制（实测约 290 msg/s）→ 批量/组提交方案 | ✅ BATCH-13/14/15（176.7 → **607.6 msg/s**，门槛 ≥582；待 §6.0.1 复核） |

### P2（中，工程治理，可与 P0/P1 并行）

| 序号 | 事项 | 状态 |
|---|---|---|
| P2-1 | `scripts/drill/` pytest smoke 并纳入 CI | ✅ BATCH-8/16/17/18（`tests/test_drill_scripts.py`，10 个用例；带 Redis 时 10 passed，无 Redis 时 2 skip） |
| P2-2 | 消除演练对私有成员的依赖 | ⚠️ 部分（时钟改为注入、连接改为捕获；`_should_execute`/`_journal` 仍为受保护访问） |
| P2-3 | 证据 manifest（sha256 + commit + 工作树脏标记） | ✅ BATCH-8（`evidence_manifest.py`，含篡改检测测试） |
| P2-4 | 类型门禁收紧（85→69→0） | ✅ BATCH-24（core 实测 0 errors / 35 files，`type_baseline.json={}`）；BATCH-29 已将生产包类型门禁收紧到 0 errors（`type_gate.py --production`，详见 §6.25） |
| P2-5 | `test_config` 失败根因 | ✅ BATCH-9（还原出厂 `config/engine.json`，全量 571 passed / 0 failed） |
| P2-6 | 台账指标改由脚本生成 | ⚠️ 部分（manifest 自动生成；指标段仍需人工誊写，已用 R-1 案例标注风险） |

### 6.2 BATCH-6：P0 证据有效性修复（2026-12-27）

范围：只修演练脚本与一处调度缺陷，不改消息、协调、存储语义。

**设计结论（按 §4.3，编码前定稿）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 故障注入用“存储层注入”而非“改业务私有状态”：SQLITE_FULL 通过 `PRAGMA max_page_count` 实现；时钟通过子类覆盖 `_now()` 注入；分区通过 store 子类按实例抛 `ConnectionError`。演练仍只依赖公开契约，不改 `core/` 业务逻辑（唯一例外是 DST 步长缺陷修复，见下）。 |
| 功能设计 | 四个场景各自给出可证伪断言：FULL 后计数不增且恢复可写；分区后“先停后接”且区间不重叠；时钟回拨不触发、跨 3 窗口只执行最近、重启重投 `already_applied`、DST 顺延当天；容量证据带 `backend/concurrency/latency_scope`。 |
| 金融设计 | 不变量：INV-20/21/22/23 从“文字断言”升级为“可复现实验”；新增 INV-25：DAILY 窗口落在 DST 空隙时必须顺延到当天第一个存在窗口，不得整日不执行（数据缺口）。 |
| 性能设计 | 容量基准改为真实 Redis 6.0.16 + 4 并发消费者 + 真实 dispatch，`dispatch` 延迟与 drain 吞吐分开报告；内存同时给 `tracemalloc` 与 RSS，避免用小堆冒充容量。 |
| 消息设计 | 不改消息语义；基准额外断言 PEL 清零（`XPENDING == 0`），确认并发消费未留下未确认消息。 |

**验收记录（2026-12-27）**

- `fault_injection.py`（4 场景全通过）：
  - SIGKILL：重投后执行次数 1（`evidence_level: mock`，真实 SIGKILL 证据仍以 BATCH-2C 真实 Redis 用例为准）。
  - 网络分区：双实例共享 store，`inst-1` 分区后 **0.200s** 内停止（slot TTL 300ms），**0.602s** 后 `inst-2` 接管启动；运行区间两两不重叠；配置不变量 `slot_ttl < heartbeat_ttl` 显式断言。
  - 磁盘满：审计/outbox/窗口三类台账均在真实 `database or disk is full` 后停止写入，计数不增，释放上限后可继续写，审计链仍完整；消费入口在台账不可用时不执行、不 ACK。
  - 时钟跳变：14:29 不触发；14:30 触发；回拨 13:50 不触发；跳到 17:35 只执行 17:30 且 `missed_windows=2`、台账 `applied=2/skipped=2`；重启重投 17:30 返回 `already_applied`；DST 2026-03-08 02:30 顺延到 03:30。
- **调度缺陷修复**：`_next_valid_window` 原来按调度周期步进，DAILY 窗口落入 DST 空隙时被推后 24 小时（整日不执行）。改为 `step=min(step_hours, 1.0)`，新增回归测试 `test_dst_daily_window_shifts_same_day_not_next_day`。
- `capacity_benchmark.py`（真实 Redis 6.0.16，4 并发，1000 条，3 轮中位数）：吞吐 **291 msg/s**（drain 3.43s），`dispatch` P50 0.12ms / P95 0.22ms / P99 0.28ms，PEL 清零；窗口台账 begin+complete P50 4.1ms；RSS 36.6MB（Δ<0.01MB）。
  - **重要更正**：BATCH-5 的 16,705 msg/s 来自 fake redis + 串行 + 无台账 fsync，**高估约 57 倍**，不得再引用。
  - 观测到的新问题（记录不优化）：把 `XAUTOCLAIM` 按 30s 节流后吞吐**无变化**（281~314 msg/s），说明瓶颈不在它，而在每条消息两次 `synchronous=FULL` 提交（单盘 fsync 约 4ms）。已登记为 `PERF-P1-02`（批量/组提交方案），本批不动语义。
- `evidence_manifest.py`：证据目录生成 `manifest.json`（sha256 + git commit + 工作树脏标记），`--verify` 可校验；当前 commit `882e9ab`、工作树有 84 个未提交改动（证据尚未绑定唯一制品）。

仍待处理：跨机房异地（P1-1 剩余）、RTO 含 Redis 重连（P1-2 剩余）、协调恢复真实 Redis 键路径（P1-3）、业务签字（P1-6）、fsync 吞吐（P1-7）。

### 6.3 BATCH-7：P1 证据升级（2026-12-27）

范围：灾备、协调恢复、安全三类证据从“骨架/进程内”升级为“在线备份 + 冷启动 RTO + 真实 HTTP”，并拆分审计留存条目。

**设计结论（按 §4.3）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 备份改用 SQLite `VACUUM INTO`（在线、无需停写），备份目录独立于主库目录；RTO 用真实子进程冷启动测量；安全演练起真实 `APIServer` 并用 `urllib` 打真实 HTTP。 |
| 功能设计 | 对账断言改为“备份点前已提交记录 100% 可恢复 + 审计链完整 + 审批不丢”，并显式给出 RPO 边界（备份点后写入不在副本内）。 |
| 金融设计 | INV-24 从“拷贝后一致”升级为“在线备份后一致”；新增 INV-26：备份点前提交的意图/窗口/审计/审批在恢复后必须全部存在。RPO 承诺仍是 ≤5s 目标，但本演练**只证明边界，不证明 WAL 归档能力**。 |
| 性能设计 | RTO 计入解释器启动、引擎导入、四类台账打开与首写，3 次取中位；不再用拷贝耗时代替 RTO。 |
| 消息设计 | 不改消息语义；协调恢复只验证 assignment/epoch 的 fencing 语义（内存 store），真实 Redis 键路径列为 P1-3 剩余。 |

**验收记录（2026-12-27）**

- `disaster_recovery.py`：主库持续写入下 `VACUUM INTO` 备份 4 个台账（2ms），备份期间额外写入 26 条；从异地目录恢复后对账：outbox `pending=11/sent=10`、window `applied=10`、audit 20 条且链完整、审批 1 条不丢（INV-26 ✅）。
- RTO：**0.115s**（样本 0.108/0.115/0.127），口径=新进程导入引擎 + 打开四类台账 + 写入并读回；未含 Redis 重连（P1-2 剩余）。
- 协调恢复：旧 epoch 写入被拒、新 epoch 经 `unassign → assign` 接管为 `{"inst-2"}`；记录到 assignment 是**集合 union 语义**，接管必须先撤旧。
- `security_drill.py`（真实 HTTP）：无 token/错误 token 401；10 个弱 token 全 401；viewer 写 403、operator 高风险 403（拒绝审计 14 条）；无审批 403 → 审批 202 → **同一 `X-Approval-Id` 网络重放 403** → 跨动作复用 403；自审被拒；审计链完整；审计库/审批库无 token 明文。
- 缺口如实记录：20 次失败鉴权**无 429**（无限速，`PERF-P1-01`）。**BATCH-28 更新**：已实现按 IP 认证失败限速，演练现触发 429 且不再记 gap，`test_drill_scripts.py` 断言同步改为 `rate_limit_present is True`。
- 台账拆分：新增 `S-P1-02`（审计留存/WORM/异地），S-P0-01 不再因 WORM 未做而无法复核。

### 6.4 BATCH-8：P2 工程治理（2026-12-27）

- **P2-1 演练冒烟入 CI**：新增 `tests/test_drill_scripts.py`，5 个用例（故障注入/灾备/安全/容量/清单），4.85s 通过；容量用例在缺少 `TASK_ENGINE_TEST_REDIS_URL` 时 skip，不伪造真实后端。
- **P2-3 证据清单**：`evidence_manifest.py` 生成/校验 `manifest.json`；新增“篡改后校验必须失败”的用例，防止清单变成摆设。
- **P2-5 `test_config` 根因**：失败原因是工作树里 `config/engine.json` 的 `runtime.excluded_tasks` 被本地改成 4 个 `video_*`，而代码默认是 `[]`。这是**配置漂移**，不是测试过严；按台账原则不削弱断言。已在 BATCH-9 通过还出厂文件解决（见 §6.5）。
- **未做**：P2-4（baseline 收紧需单独批准，本批拒绝改 baseline）、P2-2/P2-6 仅部分完成（`_should_execute`/`_journal` 仍属受保护访问；指标段仍人工誊写）。

**最终验证（BATCH-6/7/8 合计）**

- 全量：BATCH-8 结束时 570 passed / 1 failed / 1 skipped；该失败在 BATCH-9 修复后为 **571 passed / 0 failed / 1 skipped**。
- Ruff 全仓通过；类型门禁 **69 errors / 11 files**（baseline 85，未更新）。
- 四个演练脚本退出码均 0；证据清单 `manifest.json` 校验通过（commit `882e9ab`，工作树仍脏）。

### 6.5 BATCH-9：出厂配置归位，全量转绿（2026-12-27）

**问题**：`test_config.py::test_shipped_engine_json_matches_code_defaults` 长期失败，被前几批记为“与本批无关”。

**根因**（不是测试过严）：

- `config/engine.json` 同时承担两个角色：①**出厂默认制品**（必须与 `config/store.py::_ENGINE_DEFAULTS` 逐键相等）；②**运行时可变状态**（`cli.py <name> delete` 会把任务名写进 `runtime.excluded_tasks`，README 明确“手改该列表恢复”）。
- 本机曾用 `delete` 删掉 4 个 `video_*` 示例任务，于是出厂制品被写脏，`test_config` 如实报错。前几批把它归为“环境问题”，等于让一条真门禁长期红着——这正是台账 R-1 同类风险（人工判断替代机器信号）。

**处置**：

- `git checkout -- config/engine.json` 还原出厂文件（`excluded_tasks: []`），不放宽任何断言。
- 记录该双角色冲突为已知设计债：建议后续把运行时可变状态外置（如 `TASK_ENGINE_CONFIG_DIR` 覆盖目录或 `engine.local.json` 覆盖层），使“出厂制品”与“本机状态”分离。在此之前，本地 `delete` 会再次让该测试变红，属预期行为，应还原后再提交/交付。

**验证**：

- `test_config.py`：17 passed。
- 全量（真实 Redis 6.0.16 db2）：**571 passed、0 failed、1 skipped**（71.4s）。
- Ruff 全仓通过；类型门禁 69 errors / 11 files（baseline 未动）。

**影响面**：仅还原配置文件；4 个 `video_*` 示例任务恢复为可被发现（本地如需再次排除，用 `cli.py <name> delete` 或运行期 `--only`）。

### 6.6 BATCH-10：P1-3 协调状态恢复（真实 Redis）（2026-12-27）

**目标**：把 BATCH-7 只在内存 store 上验证的 epoch fencing，补成**真实 Redis 键路径**的证据，关闭 P1-3。

**设计结论（按 §4.3）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新增独立演练 `scripts/drill/coordination_recovery.py`，直接用 `RedisDesiredStateStore`（唯一协调实现），不新增生产代码路径；每次运行使用唯一前缀 `te:drill:coord:{ts}`，结束按前缀清理，绝不 flushdb。 |
| 功能设计 | 三个场景各自可证伪：①Leader 租约过期 → B 以更高 epoch 上任，A 的 assign/unassign 均被拒；②assign 是 union，接管必须显式 unassign；③同一实例旧 token 不能续约、TTL 过期后新 token 接管且旧 token 失效。 |
| 金融设计 | 不变量：INV-27 故障转移后旧 epoch 不得写入；INV-28 接管必须“先撤后添”，否则同一任务会同时分配给两个实例；INV-29 槽位锁 token 单调且旧 token 必须失去续约能力（这是 Agent 看门狗停本地的判据）。 |
| 性能设计 | 演练用 400~500ms 租约，实测总耗时约 1s；不引入额外轮询线程，避免与测试库争用。 |
| 消息设计 | 不改消息语义；`assign/unassign/acquire/renew/release` 仍由 Lua 脚本保证原子性，演练只验证结果。 |

**验收记录（2026-12-27）**

- 新增 `scripts/drill/coordination_recovery.py`（真实 Redis 6.0.16 db2）：epoch `1 → 2`，旧 epoch 的 assign 与 unassign 均被拒；union 语义下显式 unassign 后最终分配 `["inst-2"]`；token `1 → 2`，旧 token 续约被拒。
- 新增 `tests/test_coordination_redis_recovery.py`（5 用例，1.04s 通过）：故障转移拒绝陈旧 epoch、接管需显式撤销、旧 token 不可续约、fencing 单调递增、释放锁必须匹配 token。
- 演练纳入冒烟：`tests/test_drill_scripts.py` 增至 **6 用例**（6.05s），缺 Redis 时 skip 而非假通过。
- Ruff 全仓通过；类型门禁 69 errors / 11 files（baseline 未动）。

**已知边界（不夸大）**：演练验证的是 store 层的键语义与 fencing，不覆盖真实跨机房网络分区、Redis 主从切换丢写、以及 Leader 进程自身的选主竞争；这些属于部署层演练，需基础设施支持。

### 6.7 BATCH-11：P1-6 GO 准入门禁（2026-12-27）

**目标**：把“业务签字”从口头约定变成**可执行、可复核、不可代签**的机制。

**设计结论（按 §4.3）**

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新增 `scripts/drill/go_readiness.py`（纯校验器）+ `docs/go-approval.json`（签字产物模板）。校验器只读台账文本、证据清单和签字文件，不写任何状态，也不产出 GO 结论。 |
| 功能设计 | 四类检查：①§5.1 P0 状态必须全部 `CLOSED`；②§6.0.1 复核记录不得再是“（待填）”；③`manifest --verify` 通过；④签字文件 13 个必填字段非空且 `decision` 只接受 `GO`。任一不满足即退出码 1 并列出阻断项。 |
| 金融设计 | 关键约束：**门禁不替人签字**。脚本通过 ≠ 可以上线；`decision` 必须由签字人填写，且证据 commit 必须与复核绑定。 |
| 性能设计 | 纯本地文本/JSON 校验 + 一次清单核验，耗时 < 0.2s，可放进发布流水线前置步骤。 |
| 消息设计 | 不涉及。 |

**验收记录（2026-12-27）**

- 新增 `docs/go-approval.json` 模板（全部字段为 `null`，附模板说明）。
- 新增 `scripts/drill/go_readiness.py`；对当前真实台账运行结果：**10 个 P0 条目**、清单通过、复核表未填、签字缺失 13 字段 → 退出码 1，阻断项逐条打印。
- 新增 `tests/test_go_readiness.py`（**10 用例**，0.14s 通过）：P0 解析、`CLOSED-PENDING-REVIEW`/`PARTIAL`/`OPEN` 三类阻断、复核占位阻断、空模板缺字段、`decision≠GO` 拒绝、齐备通过、端到端 assemble。
- 顺带修正：`S-P1-02` 之前误放在 §5.1（P0 表），已移到 §5.2；门禁正则收紧为只匹配 `*-P0-*`，避免 P1 条目被当成 P0。
- 全量：**587 passed / 0 failed / 1 skipped**（72.2s）；Ruff 全仓通过。

**仍未完成**：真实签字（需业务/风控填写 `docs/go-approval.json`）；`§6.0.1` 复核记录需复核人填写。

### 6.8 BATCH-12 预案：PERF-P1-02 与 S-P1-02（已冻结，已于 §6.9–§6.13 实现）

> 说明：这两项已按用户指定顺序**启动设计**，但尚未实现，状态保持 `OPEN`，不得计入完成。

**PERF-P1-02（fsync 吞吐）方案草案**

| 方案 | 做法 | 风险 | 结论 |
|---|---|---|---|
| A. 批量提交（group commit） | inbox `begin+complete` 与 outbox 状态更新按 N 条/每 t 毫秒合并为一次事务提交 | 崩溃时最多丢一批；需保证“副作用前必须先落 begin”的顺序 | 需先量化收益再实施 |
| B. 合并 begin/complete | 新消息一次事务写 processing→applied | **破坏崩溃语义**：副作用执行中崩溃无法区分“已执行但未记账”，会重复执行 | ❌ 否决 |
| C. 降级 `synchronous` | 台账改 NORMAL | 违背 D0/审计承诺（掉电丢最近提交） | ❌ 否决 |
| D. 换存储引擎 | WAL 放独立盘 / 内存队列 + 定期落盘 | 依赖部署形态，非代码级改动 | 记录为部署建议 |

**验收标准**：真实 Redis + 4 并发下吞吐提升 ≥ 2×，且 INV-20/22 用例与 `tests/test_drill_scripts.py` 全绿，审计链完整。

**BATCH-12 实验结果（2026-12-27，`scripts/drill/fsync_baseline.py` + `capacity_benchmark.py --journal-dir`）**

| 测量面 | 结果 | 说明 |
|---|---|---|
| 生产台账逐条提交（真实磁盘，WAL+FULL） | P50 2.97ms / 均值 2.94ms → 单写者 **340 条/s** | `DeliveryJournal.record_intent` 公共 API |
| 同一代码放 tmpfs（无真实落盘） | P50 0.082ms / 均值 0.085ms → **11,765 条/s** | 与上者差值即落盘成本 |
| fsync/磁盘占比 | **97%** | 单条记录成本几乎全部是落盘 |
| 批量提交（合成表，每 N 行一次事务） | batch=1: 3.01ms/行；10: 0.31ms；50: 0.064ms；200: 0.020ms | 合成数据，只反映“提交次数”，**不可外推为吞吐** |
| 端到端（真实 Redis 4 并发 1000 条） | 磁盘台账 **291 msg/s**；tmpfs 台账 **816 msg/s** | 后者是“fsync 完全消失”的**乐观上界** |

**判定**：合成外推 13,531 msg/s 被实测上界 816 msg/s 封顶（group commit 不可能超过无 fsync 上限），取 **816 msg/s ≥ 2×291 = 582** → **方案 A 值得实现**。

**实现约束（下一批，BATCH-13）**：
1. 必须保持“**副作用执行前先落 begin**”的顺序，只允许把 begin 与 complete 的**提交**聚合，不允许合并成一次写入；
2. flusher 聚合窗口（建议 2~5ms）会抬高 p99，验收需同时给 p50/p99 与恢复追峰；
3. 批量失败要整批回滚，并保持 INV-22 fail-closed（写失败即不执行、不 ACK）；
4. 完成后重跑 `capacity_benchmark.py`，要求 ≥582 msg/s 且 `PEL=0`、审计链完整。

**S-P1-02（审计留存/WORM）方案草案**

| 子项 | 做法 | 验收 |
|---|---|---|
| 保留期 | `audit_events` 增加按时间归档（导出到按月文件 + 校验链） | 归档后 `verify_chain()` 仍可跨文件校验 |
| WORM | 归档文件写只读介质/对象锁（本地可用 `chattr +i` 或只读挂载模拟） | 篡改归档后校验失败并被记录 |
| 异地留存 | 归档文件推送到独立目录/主机，纳入 manifest | 恢复演练可读取归档并校验 |

> 已于 BATCH-16 实现并通过演练，验收记录见 §6.12（本地只读位为模拟，真实对象锁介质待选型）。

### 6.9 BATCH-13：方案 A（group commit）落地与验收（2026-12-27）

**改了什么（代码）**

| 位置 | 变更 |
|---|---|
| `core/delivery/journal.py` | `DeliveryJournal(..., group_commit_window_ms=0.0, group_commit_max_batch=256)`；新增 `flush()`、`stats()["commit_batching"]`；9 个写方法（`record_intent`/`mark_sent`/`mark_failed`/`reset_for_retry`/`fail_stale_pending`/`prune_sent`/`begin_inbox`/`complete_inbox`/`fail_inbox`）统一走 `_write()`，由 flusher 线程按窗口合并 commit |
| `tasks/redis_consumer.py` | 新增 `journal_group_commit_ms`（默认 0=关闭）与 `journal=`（注入共享台账，生命周期归创建方）；`journal` 与 `journal_path` 互斥 |
| `scripts/drill/capacity_benchmark.py` | 新增 `--group-commit-ms`/`--journal-shared`、端到端 P50/P95/P99（取到消息→XACK）、`journal_writes`/`journal_commits` |

默认 `group_commit_window_ms=0`，未开启时逐条 commit，行为与 BATCH-12 完全一致（`tests/test_delivery_journal.py::test_group_commit_is_off_by_default`）。

**§6.8 四条约束的满足方式**

| 约束 | 实现 | 证据 |
|---|---|---|
| 1. 只聚合提交，不合并写入；副作用前先落 begin | 每条写仍单独执行；`_write()` 只有等到自己的 commit 落盘才返回，`begin_inbox` 返回后才允许执行副作用 | `test_group_commit_keeps_begin_durable_before_side_effects`（另一个连接在 begin 返回时立刻可见 processing）、`test_group_commit_uses_one_commit_per_write_when_serial`（串行时 begin/complete 各一次 commit，绝不合并） |
| 2. 窗口抬高 p99，需同时给 p50/p99 与恢复追峰 | 窗口可配；证据同时记录 `end_to_end_p50/p95/p99`、`drain_s`、`journal_commits`；恢复追峰用容量场景本身度量（1000 条积压一次性追平，`drain_s`） | 见下表；**实测与草案假设相反**：2~5ms 窗口反而更慢（3ms → 236 msg/s），0.05ms 最优；追峰 drain 5.66s → 2.89s |
| 3. 批量失败整批回滚 + INV-22 fail-closed | `_abort_locked` 回滚整批并把 `sqlite3.OperationalError` 抛给批内每个等待者；commit 失败同样整批回滚再广播 | `test_group_commit_rolls_back_whole_batch_when_disk_is_full`（真实 `PRAGMA max_page_count` 注入 SQLITE_FULL，失败意图零残留，恢复后可继续写）；`test_redis_consumer_inbox.py` 中台账故障仍抛 `TransientDeliveryError` 不 ACK |
| 4. 重跑 `capacity_benchmark.py`：≥582 msg/s、PEL=0、审计链完整 | PEL=0 与审计链已达成；**吞吐未达标** | 见下表与结论 |

**吞吐实测（真实 Redis 6.0.16，4 并发，1000 条，3 轮取中位数）**

| 配置（1 个/4 个台账） | 吞吐 | drain | 端到端 P50 | P95 | P99 | 写/commit |
|---|---|---|---|---|---|---|
| 4 台账、无分组提交（BATCH-12 基线重现） | **290.4 msg/s**（单轮） | 3.44s | 11.54ms | 15.90ms | 18.96ms | 2002/2002 |
| 1 共享台账、无分组提交（同拓扑对照） | **176.7 msg/s** | 5.66s | 20.89ms | 26.47ms | 29.17ms | 2002/2002 |
| 1 共享台账、分组提交 **0.05ms** | **345.9 msg/s** | 2.89s | 8.98ms | 13.70ms | 16.69ms | 2002/749 |
| 1 共享台账、分组提交 0.3ms（单轮探索） | 344.0 / 328.4 / 319.0 | 2.9~3.1s | 9.1~10.2ms | — | 14.8~16.5ms | 2002/644~691 |
| 1 共享台账、分组提交 3ms（单轮探索） | 236.4 | 4.23s | 14.37ms | 18.66ms | 20.94ms | 2002/502 |

证据：`task_io_logs/drill/capacity_group_commit.json`、`capacity_group_commit_control.json`（`manifest.json` 已登记）。

**结论（必须如实记）**

1. 分组提交**确实生效**：2002 次写只用了 749 次 commit（2.67 写/次），同拓扑吞吐 **176.7 → 345.9 msg/s ≈ 1.96×**，P50 **20.89 → 8.98ms**、P99 **29.17 → 16.69ms**（p99 也改善，因为不再排队等各自的 fsync）。
2. 但 §6.8 的绝对目标 **≥582 msg/s 未达成**（345.9 / 582 = 0.59）。相对 BATCH-12 的 291 只有 1.19×。
3. 根因是**结构性的，不是窗口调参能解决的**：每条消息要两次**因果串行**的 commit（begin→副作用→complete）。同一线程的第二次 commit 不可能与自己的第一次合并，所以单条消息恒定要等 2 次 fsync（本机约 2.9~3.2ms）+ 约 1.9ms 的非台账开销（取数/写结果/ACK）。4 个单线程消费者的理论上界约为 `4 / (2×2.94ms + 1.9ms) ≈ 500 msg/s`，即使窗口归零也到不了 582；实测 345.9 已接近该上界扣除调度损耗后的水平。
4. 草案“窗口 2~5ms”的假设被实测否定：窗口本身是纯加在每条消息上的延迟（每条消息加 2×窗口），3ms 时反而比不开分组提交更慢（236 vs 291）。
5. 部署含义：分组提交只有在**同一台账存在并发写者**时才有收益；每进程一个台账（写者串行）时收益为零。单进程多消费线程应显式共享一个 `DeliveryJournal`（`journal=` 注入）。

**BATCH-14 建议（已在 §6.10 实施）**：把 `complete_i` 的 commit 与 `begin_{i+1}` 合并成一次提交（跨消息流水线），使每条消息只付 1 次 fsync。代价：`run_once` 需要把 `XACK_i` 推迟到 `begin_{i+1}` 提交之后，并引入“已完成未确认”的跨调用状态；崩溃时该消息留在 PEL。实施后实测 547.6 msg/s（同拓扑对照 176.7 的 3.10×），仍未稳定达到 582 门槛，详见 §6.10。

**质量门禁**：`598 passed / 0 failed / 1 skipped`（含新增 10 个分组提交与共享台账用例）；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调）；`manifest.json` 9 个文件校验通过。

### 6.10 BATCH-14：跨消息提交流水线（2026-12-27）

**要解决的问题**：BATCH-13 的分组提交只能合并不同线程的写；同一条消息的 begin 与 complete 是因果串行的，单线程每条消息恒定等 2 次 fsync，4 个单线程消费者的上界约 500 msg/s（§6.9 结论 3）。

**做法**：让 `complete_i` 的 commit 与 `begin_{i+1}` 合并成一次 commit，把每条消息的 fsync 从 2 次降到约 1 次。

| 位置 | 变更 |
|---|---|
| `core/delivery/journal.py` | 新增 `CommitTicket`（`wait()` 前不得视为已持久化）与 `complete_inbox_deferred()`；`_write()` 拆成 `_enqueue()`（返回 `(结果, 凭据)`）+ `ticket.wait()`，未开分组提交时凭据立即 settled |
| `tasks/redis_consumer.py` | 新增 `pipelined_commit`（默认 False）；`_pending_ack` 保存「已 complete 未 ACK」的消息；`_drain_pending_ack()` 在**下一次 begin 之后**执行 `ticket.wait() → XADD → XACK`；`run_once` 批末与 `stop()` 都会补齐；同一条消息被重投且仍待确认时只补断开销，不重复执行 |
| `scripts/drill/capacity_benchmark.py` | 新增 `--pipelined-commit`、`--max-messages-per-poll`；证据记录 `pipelined_commit`/`max_messages_per_poll` |

**顺序契约（未放宽）**

| 时机 | 保证 |
|---|---|
| 副作用前 | `begin_i` 返回前 commit 已落盘（与 BATCH-13 相同） |
| ACK 前 | `complete_i` 的 `CommitTicket.wait()` 已返回；ACK 仍在提交之后 |
| 崩溃在 complete 与 commit 之间 | 结果丢失、消息留在 PEL，重投走 `applied`/租约重试，不重复执行副作用（窗口比 BATCH-13 略长：本条 complete 现在与下一条 begin 一起提交） |
| 流水线中断（XADD/XACK/commit 失败） | 上一条消息保留 PENDING；当前条若已 begin 则 `fail_inbox` 释放租约，不等 300s 租约超时 |

**吞吐实测（真实 Redis 6.0.16，4 并发，1000 条，同一次会话）**

| 配置 | 吞吐（中位数） | drain | 端到端 P50 | P99 | 写/commit |
|---|---|---|---|---|---|
| 1 共享台账、无分组提交（BATCH-13 对照） | 176.7 msg/s（3 轮） | 5.66s | 20.89ms | 29.17ms | 2002/2002 |
| 1 共享台账、分组提交 0.3ms（BATCH-13，poll=50） | **392.0 msg/s**（3 轮） | 2.55s | 8.74ms | 16.58ms | 2002/531 |
| + 跨消息提交流水线（poll=50，0.3ms） | **547.6 msg/s**（5 轮） | 1.83s | **5.36ms** | **15.03ms** | 2002/**339** |
| 同上单轮最快 | 620.0 msg/s | 1.61s | 4.96ms | 11.74ms | 2002/304 |
| 4 台账、无分组提交（BATCH-12 基线） | 290.4 msg/s（单轮） | 3.44s | 11.54ms | 18.96ms | 2002/2002 |

窗口与批量扫描（单轮探索）：poll=20/0.3ms 515.6；poll=50/0.3ms 547.6；poll=100/0.3ms 540.5；poll=50/0.5ms 548.1；poll=10/0.5ms 542.0。0.3ms 附近最稳，poll 超过 50 不再增益。

证据：`task_io_logs/drill/capacity_group_commit_pipeline.json`（5 轮）、`capacity_group_commit_pipeline_control.json`（3 轮）。（`manifest.json` 已登记）

**结论**

1. 流水线生效且正确：2002 次写 / 339 次 commit（5.90 写/次），drain 5.66s → 1.83s，端到端 P50 20.89 → **5.36ms**、P99 29.17 → **15.03ms**，`PEL=0`。
2. 相对同拓扑对照（176.7）是 **3.10×**；相对 BATCH-12 基线（290.4）是 **1.89×**；相对 BATCH-13（392.0，同参数）是 **1.40×**。
3. **≥582 msg/s 门槛仍未稳定达成**：5 轮中位数 547.6（差 6%），最快单轮 620.0。原因不是 fsync 总量（339 次 commit ≈ 1.1s 磁盘，占用 337 次/s 能力的 33%），而是**车队效应**：flusher 持锁做 commit 的 ~3ms 里，所有写者都阻塞在锁上，只能赶下一批，于是每条消息平均要等 1.2~1.5 个 commit 周期（实测 `begin` 均值 4.08ms、p50 3.54ms，而单周期约 3.3ms）。单连接单写者是 SQLite 的硬约束，无法在 commit 期间执行下一条语句。→ 已在 BATCH-15（§6.11）用合并 XACK 补上这 6%，实测 607.6 msg/s。
4. 已验证但不采用的下一档手段：合并 XACK（`XACK id...`）约省 0.4ms/条，但会把确认粒度放大到整批；提高并发消费者数可以线性扩展，但违反“4 并发”的验收口径。二者都记为后续可选项，不擅自改口径。
5. 部署建议：`pipelined_commit=True` + 共享台账 + `group_commit_window_ms≈0.3` + `max_messages_per_poll≥20`；单条延迟会从 20ms 级降到 5ms 级，适合吞吐优先的消费链路。

**质量门禁**：`604 passed / 0 failed / 1 skipped`（新增 6 个流水线用例：延迟提交可见性、跨消息合并成一次 commit、关闭分组提交时凭据立即完成、批内 ACK 与副作用顺序、重投不重复执行、`stop()` 补 ACK）；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调）；`manifest.json` 11 个文件校验通过。

### 6.11 BATCH-15：合并 XACK（2026-12-27）

**要解决的问题**：BATCH-14 后每条消息仍有 2 次 Redis 往返（结果 `XADD` + `XACK`）。实测 `ack` p50 0.43ms/条、`xadd` p50 0.54ms/条（4 线程 GIL 争用下远高于单线程的 0.05ms），合计约占每条消息 7.3ms 墙钟的 13%。

**做法**：只合并 `XACK`（`XACK key group id [id ...]` 原生支持多 id），`XADD` 仍逐条确认后再入队。

| 位置 | 变更 |
|---|---|
| `tasks/redis_consumer.py` | 新增 `ack_batch_size`（默认 **1 = 逐条 ACK**，与 BATCH-14 完全一致）；`_unconfirmed` 由单条改为按到达顺序的列表；`_ready_ack_ids` 累积“结果已写入”的 id；`_flush_acks()` 一次 `XACK` 多条；达到上限、`run_once` 批末、`stop()` 都会 flush；错误路径用 `_flush_acks_quietly()` 收尾，不覆盖原始异常 |
| `scripts/drill/capacity_benchmark.py` | 新增 `--ack-batch-size`，证据记录 `ack_batch_size` |

**契约（未放宽）**：进入待确认队列的前置条件仍是「complete 的 `CommitTicket.wait()` 已返回 + 结果 `XADD` 成功」。合并只推迟**确认**动作，不推迟结果写入，也不改变「begin 落盘先于副作用」。

**代价（如实记录）**：合并后崩溃窗口内的重投条数从 1 条放大到最多 `ack_batch_size` 条（本测 64，实际按批 50 条），这些消息重投时命中 `applied` 只重放结果、不重复执行副作用，即最多多写若干条重复结果记录 —— 与既有 at-least-once 语义一致，但比 BATCH-14 更粗。

**吞吐实测（真实 Redis 6.0.16，4 并发，1000 条，共享台账 + 流水线 + 0.3ms 窗口 + poll=50）**

| 配置 | 吞吐（中位数） | drain | 端到端 P50 | P95 | P99 | 写/commit |
|---|---|---|---|---|---|---|
| 逐条 ACK（BATCH-14，3 轮） | 542.7 msg/s | 1.84s | 5.64ms | 11.39ms | 14.68ms | 2002/340 |
| **合并 XACK = 64（5 轮）** | **607.6 msg/s** | **1.65s** | **5.01ms** | 9.03ms | 13.23ms | 2002/288 |
| 同上逐轮 | 586.1 / 606.1 / 608.1 / 606.6 / 607.6 | 1.65~1.71s | 4.89~5.19ms | — | 11.41~15.12ms | — |

对照：同拓扑无分组提交 176.7 msg/s、BATCH-12 基线 290.4 msg/s。

证据：`task_io_logs/drill/capacity_ack_batch.json`（5 轮）、`capacity_ack_batch_control.json`（3 轮）。`manifest.json` 已登记并 `--verify` 通过（13 个文件）。

**结论**

1. **≥582 msg/s 达成**：5 轮中位数 **607.6**，最低一轮 586.1，全部过线；相对 BATCH-12 基线 **2.09×**，相对同拓扑对照 **3.44×**，相对 BATCH-14 **1.12×**。
2. 端到端 P50 20.89 → **5.01ms**、P99 29.17 → **13.23ms**、`PEL=0`、审计链用例全绿；合并 XACK 顺带减少了对 Redis 的 1000 次往返。
3. 相对同拓扑对照的绝对提升：176.7 → 607.6（3.44×）；绝对吞吐已超过 §6.8 冻结的验收线，剩余项转入人工复核（§6.0.1）。
4. 部署建议：`pipelined_commit=True` + 共享台账 + `group_commit_window_ms≈0.3` + `max_messages_per_poll≥20` + `ack_batch_size≈64`；对“崩溃后重复结果记录”敏感的场景把 `ack_batch_size` 调小即可线性收紧窗口。

**质量门禁**：`607 passed / 0 failed / 1 skipped`（新增 3 个用例：两条消息合并成一次 XACK 且 id 齐全、批末/`stop()` 补发、`ack_batch_size<1` 拒绝）；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调）；`manifest.json` 13 个文件校验通过。

### 6.12 BATCH-16：S-P1-02 审计留存/WORM/异地落地（2026-12-27）

**改了什么（代码）**

| 位置 | 变更 |
|---|---|
| `core/security/audit.py` | `record(..., now=)`（仅供回放/演练）；`hash_event()` 公开供归档复算；新增 `audit_prune_state` 表、`rows_before()`、`prune_archived(until_seq, anchor_hash)`、`archived_until_seq`；`verify_chain()` 从归档锚点续算，台账被裁空后新事件仍接在归档链尾 |
| `core/security/retention.py`（新增） | `AuditArchive`：按月 NDJSON 归档（一次写成、`chmod 0444` + 尽力 `chattr +i`）、`index.json` 记 sha256/链尾/封存方式、`verify()` 跨文件复算、`replicate()` 异地副本并独立校验、`stats()`；`month_start()` 提供 UTC 月边界 |
| `scripts/drill/audit_retention.py`（新增） | 归档→裁撤→链校验→篡改检测→异地副本五步演练，产出 `task_io_logs/drill/audit_retention.json` |
| `tests/test_audit_retention.py` / `tests/test_drill_scripts.py` | 10 个语义用例 + 1 个演练冒烟 |

**§6.8 三个子项的验收对应**

| 子项 | 实现 | 验收证据 |
|---|---|---|
| 保留期（按月归档 + 校验链） | `rows_before` + `archive(until_ts=month_start())` 只封存已走完的月份；`prune_archived` 裁行并把链起点固定为归档链尾 | 归档 3 文件/120 条后 `verify()` 通过；裁撤 120 条后 `verify_chain()=(True,None)` 且新事件续链成功 |
| WORM（不可改写） | 文件 0444 + 尽力 `chattr +i`；每份文件 sha256 入清单；逐行哈希链兜底 | 篡改字节 → `verify()` 在 `sha256 mismatch` 处失败；**连清单哈希一起改** → 在逐行 `record hash mismatch` 处失败；失败结果写入审计链（`audit.archive.verify` outcome=failed） |
| 异地留存 | `replicate()` 复制归档 + 清单到独立目录并设置只读，再用副本自身复算 | 副本 3 文件校验通过，`index.json` 与 3 份归档的 sha256 全部入证据 JSON |

**演练结果（`audit_retention.json`）**

| 步骤 | 结果 |
|---|---|
| 写入 | 125 条（3 个历史月 ×40 + 当月 5），链完整 |
| 归档 | 3 个文件 / 120 条，封存方式 `chmod`（容器内 `chattr` 不可用，已降级并记录） |
| 裁撤 | 删除 120 条，剩余 5 条，`archived_until_seq=120`，链仍完整 |
| 压缩包篡改 | 改写 1 字节 → `ok=false / sha256 mismatch`；恢复原字节 → `ok=true` |
| 异地副本 | 3 文件 + 清单复制并校验通过 |

**诚实边界（必须一并复核）**

1. `chmod 0444` 与 `chattr +i` 只是**本地模拟**；真实 WORM（对象锁/合规桶/一次写多次读介质）未接入，介质选型是待决策项。
2. `index.json` 必须可更新（新增月份），因此不在只读保护内；对抗“改文件 + 改清单”靠逐行哈希链，且证据清单（`manifest.json`）另行绑定 `audit_retention.json`。
3. 保留**月数**与到期销毁策略未定（合规决策），代码只提供“归档/裁撤/校验”的能力，不内置自动删除策略 —— 不擅自替业务决定留存期限。
4. 未演练“删除归档文件”的恢复：`verify()` 会报 missing，但归档本身没有纠删冗余（副本目录是唯一冗余）。

**质量门禁**：`618 passed / 0 failed / 1 skipped`；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调，新增模块零错误）；`manifest.json` 14 个文件校验通过；`go_readiness.py` 证据清单通过（阻断项仍为 P0 复核）。

### 6.13 BATCH-17：S-P1-02 存储策略、纠删码冗余与能力基线（2026-12-27）

#### 一、审计保留与到期销毁策略（建议值，**待业务/合规批准**）

| 参数 | 建议值 | 依据 / 说明 |
|---|---|---|
| 在线台账保留 | 3 个月 | 查询与排障都在近月；更老的事故追溯走归档，减少在线表膨胀 |
| 归档保留 | **60 个月** | 证券业档案留存常见下限为 5 年；具体年限需合规确认，代码不硬编码 |
| 归档粒度 | 按 UTC 月 | 与 `AuditArchive` 的封存单位一致（已走完的月份才封存） |
| 到期销毁 | **默认关闭，且不由本代码执行** | WORM 与“可删除”天然冲突：归档的过期销毁应交给对象存储的 retention-until 生命周期规则，代码只做归档与校验 |
| 在线裁撤 | `prune_archived()`，需归档校验通过后才允许 | 裁撤把链起点锚定到归档链尾，`verify_chain()` 仍完整（§6.12 已验） |
| 销毁审批 | 双人复核 + 销毁记录写入审计链 | 复用 `ApprovalStore`（S-P0-01 已落地）；**审批流未接线**，属待办 |

代码边界：本批只提供“归档 / 裁撤 / 校验”能力，**没有**实现自动删除，也不接受“到期自动静默删除”的默认行为。

#### 二、WORM 介质选型评估

| 候选 | 不可变性强度 | 成本 | 运维复杂度 | 异地能力 | 结论 |
|---|---|---|---|---|---|
| 本地只读位（`chmod 0444` + `chattr +i`） | 弱（有权限即可绕过） | 最低 | 低 | 无 | **仅演练**，不可用于生产合规留存 |
| NFS/SMB 只读挂载 | 弱~中（依赖共享端策略） | 低 | 中 | 需自建复制 | 过渡方案 |
| 对象存储 Object Lock（compliance 模式 + retention until） | **强**（保留期内任何人不可删改） | 中 | 低 | 原生多区复制 | **推荐用于生产** |
| 磁带/一次写光盘（WORM 物理介质） | 强 | 高（离线周转） | 高 | 需异地库房 | 作为离线冷备补充 |

推荐组合：**热层**=对象存储 Object Lock（compliance，60 个月）；**冷层**=磁带/光盘离线库房（按年归档）；本地只读位只保留在演练与单机部署。落地前需确认：供应商合规认证、保留期锁定不可提前解除、跨区复制的一致性证明。

#### 三、归档目录结构精简（消除整份副本冗余）

| 方案 | 结构 | 冗余开销 | 容错 |
|---|---|---|---|
| BATCH-16（旧） | `archive/`（月度文件 + index）+ `replica/`（**整份副本**） | **2.00×** | 丢一份还有一份 |
| BATCH-17（新，默认） | `archive/`（月度文件 + index）+ `parity/`（XOR 4+1 分片） | **1.25×** | 任意**单分片**丢失/损坏可恢复 |
| 保留能力 | `replicate()` 仍保留 | 2.00× | 仅用于离线交付/整份热备场景 |

同样容错目标下空间占用下降 **37.5%**（`1 - 1.25/2.00`）。

#### 四、纠删码实施（`ErasureStore`，XOR 4+1）

| 项 | 说明 |
|---|---|
| 位置 | `core/security/retention.py::ErasureStore` |
| 算法 | 文件补齐到 4 的整数倍后切 4 份数据分片，校验分片 = 各分片按字节异或（RAID-5 式）；任一单片可由其余分片异或还原 |
| 接口 | `seal(path)` / `verify()` / `recover(name)` / `repair(name)` / `stats()` |
| 完整性 | 清单 `shards.json` 记原文件 sha256、分片长度、每片 sha256；`recover()` 还原后必须与封存 sha256 一致，否则报错 |
| 容错边界 | 丢 1 片 → `verify()` 标 `degraded` 并告警，可恢复可修复；丢 ≥2 片 → `verify()` 标 `unrecoverable`，`recover()` 直接抛错（**不假装可恢复**） |
| 分片位置 | 分片落盘即 `chmod 0444`，与归档原件同等对待 |

#### 五、能力基线初始数据（`archive_storage_baseline.json`）

| 指标 | 实测值 |
|---|---|
| 事件量 / 归档结果 | 1200 条 → 3 个按月文件 / 1200 条（全量归档，无遗漏） |
| 归档吞吐 | **240,000 条/s**（465,357 B / 5ms） |
| 归档全量校验 | **134,831 条/s**（逐行复算哈希链） |
| 单条归档体积 | 387.8 B/条 |
| 冗余开销 | 逻辑 465,357 B → 物理 581,700 B = **1.25×**（整份副本需 2.00×） |
| 单分片丢失恢复 | 检出 `degraded`，恢复 **0.5ms**，字节与封存 sha256 一致，修复后校验通过 |
| 裁撤后链状态 | 裁撤 1200 条，`verify_chain()=(True, None)` |

这组数字是 S-P1-02 的**初始基准**：后续改动归档格式、加密、压缩或介质时，用它判断“是否变慢/变大”。

#### 六、状态说明（已于 2026-12-27 复核转 `CLOSED`）

- 复核记录已按 §6.0.1 填入该章表格：复核人＝项目负责人（用户，本次会话授权；AI 仅代录、未参与判定），日期 2026-12-27，锚点是 `audit_retention.json` `3827e0d1810a` 与 `archive_storage_baseline.json` `20963203586d`（复核当时 manifest 快照 `8bb192fc45d1`；其后新增 BATCH-18 证据，manifest 现为 `1d14980f97d5`，两证据文件本身未变）。
- 结论**限定为“方法正确”**：`manifest.json` 记 `git_dirty=true`（87 个未提交改动，R-P1-01 未关闭），按 §6.0.1 第 3 条不得声明“已发布版本达标”。
- 复核记录**可失效**：任一份证据被改动后 `evidence_manifest.py --verify` 会失败，届时本行复核结论自动失效，状态须退回 `CLOSED-PENDING-REVIEW`。
- 复核只覆盖**工程实现与容错边界**；下面三项业务参数仍待批准，不影响本次关闭。

#### 七、待业务批准的三项参数

1. 归档保留 **60 个月**（以及是否冷热分层）；
2. WORM 介质：对象存储 Object Lock（compliance）是否为指定供应商/区域；
3. 到期销毁的审批流：是否复用 `ApprovalStore` 的双人复核、销毁记录保留年限。

**质量门禁**：`624 passed / 0 failed / 1 skipped`（新增 5 个纠删码用例 + 1 个基线演练冒烟）；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调）；`manifest.json` 15 个文件校验通过。

### 6.14 BATCH-18：M-P0-03 收口——NNG 入口与订阅链路共用 inbox（2026-12-27）

**缺口**：此前只有 Redis 任务入口按 inbox 去重。NNG 入口直接 `dispatch()`（重投=重复执行副作用），`network/messaging` 订阅在 `handler()` 后 ACK 但没有幂等台账（重投=重复执行）。差异本身就是缺陷：同一条消息在不同入口的副作用次数不一致。

**修法**：新增 `core/delivery/inbox_guard.py::InboxGuard`，把「一条消息只执行一次」的流程收口成一处，三个入口只负责传 `message_id`/`request_id` 与 `apply()`：

| 状态 | 行为 |
|---|---|
| `new` | 执行一次；成功后写「已应用 + 结果快照」 |
| `applied` | **不执行**，返回快照（重放） |
| `in_flight` | 抛 `InboxBusy`：既不执行也不确认（调用方按通路语义重投或计数丢弃） |
| 执行失败 | 先 `fail_inbox` 释放租约，再**原样抛出**（不吞异常、不复用失败结果） |
| 未配置台账 | 直接执行且 `replayed=False`；NNG 入口额外打警告，不假装有去重 |
| `None` 结果 | 归一成 `{"ok": True}`；台账里 `NULL` 保留为「已应用但快照丢失」的错误信号 |

**接入点**（改动表）：

| 入口 | 改动 | 关键约束 |
|---|---|---|
| NNG 任务入口 `tasks/nng_consumer.py` | `journal_path` / `inbox_topic` / `require_request_id`；经 `InboxGuard` 执行并在重放时同样回传结果 | 启用台账后缺 `request_id` **拒绝**（无法去重就不执行）；台账打不开 fail-closed |
| 订阅链路（NNG/local）`adapters/nng.py` | `TransportSubscription.bind_inbox()`；`InboxBusy` 计入 `busy` 状态 | 实时通路失去的消息必须**可见计数**，不静默 |
| 订阅链路（RELIABLE）`adapters/redis_stream.py` | `RedisStreamSubscription.bind_inbox()`；忙时**不 ACK**、`busy` 计数、留给 claim 重投 | 重放成功也要 ACK，否则 PEL 永不清理 |
| 门面 `MessageBus` | `inbox_journal_path` / `inbox_lease_seconds`；只向适配器传非空 guard | 打开失败即失败，不降级 |

**真实 NNG 演练**（`task_io_logs/drill/nng_inbox.json`，`all_passed=true`，真实 pynng PULL/PUSH，副作用为文件追加）：

| 场景 | 结果 |
|---|---|
| 同一 `request_id` 连发两次 | 副作用 **1 次**；第一次 `replayed=false`，第二次 `replayed=true` |
| 换 `request_id` 再发 | 副作用 2 次（去重不误杀正常消息） |
| 缺 `request_id` | 拒绝，`MissingRequestId`，副作用不变（2 次） |
| 另一消费者持租约 | 状态 `skipped`，不执行（副作用仍 2 次） |

**诚实边界**：
1. inbox 只解决**重复**，不解决**丢失**：NNG PULL 无 ACK，进程在 `dispatch` 前崩溃，这条消息就是丢了（要补丢需生产者侧 outbox，属 `M-P0-03` 之外）。
2. 「消息订阅链路」的真实 Redis 重投证据缺失：本机 Redis 6.0.16 无 `XAUTOCLAIM`，可靠订阅按设计 fail-closed（`test_redis_stream_server_supports_reliable_subscription` 显式 skip）；当前该分支由 MagicMock 用例覆盖，**升级到 ≥6.2 后必须补一条真实重投证据**。
3. 租约默认 300s：处理超过 300s 的任务会被另一消费者重复执行，属 inbox 机制的固有限制（业务需保证单次执行短于租约或调大 `inbox_lease_seconds`）。
4. NNG 入口的重放结果仍通过同一个 `result_pub` 发回，生产者需要按 `request_id` 去重消费结果。

**质量门禁**：`633 passed / 0 failed / 2 skipped`（新增 8 个 inbox 契约用例 + 1 个 NNG 演练冒烟；2 个 skip 是「真实 Redis 订阅」探针与既有 Redis 环境用例）；Ruff 全仓通过；类型门禁 69 errors / 11 files（基线 85，未上调）；`manifest.json` 16 个文件校验通过。

### 6.15 BATCH-19：L-P1-01/L-P1-02 生命周期与停机收口（2026-12-27）

#### 一、缺口（可定位到行）

| 问题 | 旧行为 | 后果 |
|---|---|---|
| L-P1-01 | `ThreadService.start()` 只挡自己（`_abandoned`，`core/base.py` 旧 L201-L206），没有跨实例约束；而引擎侧多处「先把实例移出注册表，再 `stop()`」：`run.py` 面板重建、`api_server.py` `/terminate` 与 `DELETE /services/{name}`、`core/worker.py` `stop_service` | `stop()` 超时后旧线程仍在跑同一任务，新实例照常 `start()` 成功 → **新旧双跑**，且旧线程已不被任何注册表跟踪（既停不掉也观测不到） |
| L-P1-02 | `JobRunner.stop()` 固定 join 调度线程 2s、再盲等 `_active` 清空 2s，然后静默返回；`JobQueueStore.close()` 直接 `sqlite3.Connection.close()` | 在跑任务超过 2s 就被放弃但**无任何信号**；调用方随即关库，迟到写回撞 `sqlite3.ProgrammingError: Cannot operate on a closed database`，任务终态丢失而台账仍显示 `running` |

#### 二、修法

| 子项 | 机制 | 关键约束 |
|---|---|---|
| L-P1-01 | `core/base.py` 新增进程内**同名实例租约**（`_LIVE_LEASES` + `_LEASE_LOCK`）：`start()` 在 `_lifecycle_lock` 内先抢租约，持有者线程仍存活则拒绝启动；`stop()` 确认线程退出后释放 | fail-closed：宁可拒绝启动并打 ERROR，也不允许两个线程执行同一个 `name`；租约跟随线程真实存活状态（僵尸线程退出后同名实例可再启动） |
| L-P1-01 | `run.py::_restart_task` 先 `stop()` 再判 `alive`：旧实例未退出就直接返回失败，**不再把它从 `state.services` 摘掉** | 面板重建失败时旧实例仍被引擎跟踪，避免「摘表即失控」 |
| L-P1-02 | `JobRunner.stop(drain_timeout=5.0)` 返回 `StopReport(drained, abandoned)`：停领取 → join 调度线程 → 按 deadline 排空 → 超时记 ERROR 并列出 job id | 超时是**显式升级**而非静默；被放弃任务保留租约，重启按 at-least-once 恢复（既有语义） |
| L-P1-02 | `JobQueueStore`：新增 `_db` 统一连接出口、`closed` 属性、`JobQueueClosed`；`close()` 幂等（先置 `_closed` 再关连接） | 关闭后任何读写都抛 `JobQueueClosed`，`JobRunner._run_one` 与 `_loop` 分别按「保留租约」与「安静退出」处理，不再出现 sqlite 裸异常 |
| L-P1-02 | `APIServer.stop()` 保存并检查 `StopReport`，未排空时记 ERROR；`run.py` 在 `api.stop()` 之后才 `job_store.close()` | 关闭顺序写进代码与注释，防止后续重排 |

#### 三、能区分旧错误的回归测试（`tests/test_pytest_core.py`）

| 用例 | 旧实现表现 | 现在断言 |
|---|---|---|
| `test_same_name_instance_cannot_start_while_old_thread_alive` | 旧实例 `stop()` 超时后，新同名实例 `start()` 返回 `True`（双跑） | 返回 `False` 且 `alive=False`；旧线程退出后同名租约可重新获取 |
| `test_stop_drains_running_job_before_returning` | `stop()` 返回 `None` | 返回 `drained=True`，且任务在返回前已落 `done` |
| `test_stop_escalates_then_close_fails_explicitly` | 排空失败无信号；关库后写回抛 `sqlite3.ProgrammingError` | `drained=False` 且 `abandoned` 含该 job；关库后读写抛 `JobQueueClosed`；`close()` 幂等 |
| `test_drain_timeout_must_be_positive` | 无该校验 | `drain_timeout<=0` 抛 `ValueError` |

#### 四、诚实边界

1. Python 线程**无法被强杀**：`drain_timeout` 用尽后只能「放弃写回 + 保留租约」，靠重启后的 at-least-once 恢复。要让停机真正排空，仍须业务任务本身可中断（单次执行短于 `drain_timeout`）。
2. 租约只在**进程内**生效：跨进程（如两个引擎进程同名任务）依赖既有的服务名唯一性与协调面，不在本批范围。
3. `ProcessService` 未纳入同名租约：它的 `stop()` 有 `terminate()/kill()` 兜底，双跑风险与线程模型不同，留待需要时单独评估。
4. 本批**未新增演练证据**，也未重跑既有演练（避免改写 sha256 使 `S-P1-02` 复核记录失效）；证据侧仍以 `tests/test_pytest_core.py` 的回归用例与全量测试为准。

**质量门禁**：`637 passed / 0 failed / 2 skipped`（BATCH-18 的 633 + 本批 4 个新用例；2 个 skip 与上批同因）；Ruff 全仓通过；类型门禁 **69 errors / 11 files**（基线 85，未上调；本批未改 baseline 文件）；`evidence_manifest.py --verify` 通过（16 个文件，commit `882e9ab`，证据未改动）。

### 6.16 BATCH-20：C-P1-01 外部控制指令 ACK 与幂等重投（2026-12-27）

#### 一、旧缺陷与冻结语义

旧 `ExternalTaskRegistry.pop_commands()` 在 GET 时直接清空 deque，外部进程在「已拉取、未执行」之间崩溃会永久丢指令；同时控制结果不可查询，RBAC 把所有 external POST 都记成 `external:register`，无法从审计区分下发与 ACK。

本批冻结为**同一 task_id 租约内 at-least-once 交付**，不声称跨租约恢复或 exactly-once：

| 环节 | 新契约 | 异常/重试行为 |
|---|---|---|
| 下发 | 生成或接受 1~128 位安全 `command_id`；记录 `created_at/expires_at` | 同任务同 ID 同指令返回原记录且不重复入队；同 ID 不同指令 409 |
| 拉取 | GET 返回带 ID/TTL/投递次数的 `deliveries`，未 ACK 按心跳周期重投同一 ID | 重投间隔内不密集重复；过期指令不交付 |
| ACK | `succeeded/failed + result/error`；failed 必须带非空 error | 同参数重复 ACK 返回 `ack_replayed=true`；不同结果 409，首次结果不可覆盖 |
| 边界 | 未投递不能 ACK；首次迟到 ACK 拒绝；结果可按 ID 查询 | 未投递/冲突/过期均显式 4xx，不伪造成功 |
| 配置 | `external.command_ttl_seconds=300.0`；重投间隔等于心跳周期 | 非有限值或 ≤0 启动即拒绝 |

响应保留旧 `commands: list[str]` 字段供旧客户端读取；新客户端只使用 `deliveries` 并 ACK，旧引擎缺少该字段时直接报错，不静默降级。

#### 二、代码与客户端落点

- `core/external.py`：`ExternalCommand` 状态机（pending/delivered/succeeded/failed/expired）、投递租约、幂等提交/ACK、结果查询；任务快照新增 `command_counts`，`pending_commands` 只统计未终结指令。
- `network/http/api_server.py`：新增 `GET .../commands/{command_id}` 与 `POST .../commands/{command_id}/ack`；控制 POST 可传 `command_id`，错误映射为 400/404/409。
- `core/security`：新增 `external:ack` RBAC 动作，控制下发归到 `external:control`；通过 `SecurityGate.record_event()` 追加 `external:command:enqueue/deliver/ack` 审计，包含 ID、TTL、投递次数与结果，审计写失败原样抛出使请求失败。
- 脚手架 `client.py/run.py` 与现有 `packages/projects/stock_screen`：执行前检查 TTL，执行后 ACK；ACK 失败记 ERROR，未确认指令后续按同 ID 重投。

#### 三、验证

- 外部/配置/RBAC/HTTP 安全专项 **64 passed**：覆盖未 ACK 同 ID 重投、重复 ACK 不覆盖、过期不交付、提交去重、失败 error 必填、审计主体与 command_id。
- 脚手架与真实 mount **50 passed**：生成代码可编译；外部 project 实际执行 pause 后，结果查询为 `succeeded`。
- 全量 **643 passed / 0 failed / 2 skipped**（BATCH-19 的 637 + 本批净增 6 个用例），真实 Redis 口径不变。
- `ruff check task_engine` 通过；本批 13 个 Python 文件 `ruff format --check` 与 lint 均通过。额外执行的全仓 `ruff format --check task_engine` 仍报告既有格式漂移，本批未为制造绿灯而扩大格式化范围。
- 类型门禁 **69 errors / 11 files**（基线 85，未上调）；`evidence_manifest.py --verify` 通过（16 文件，commit `882e9ab`）。未重跑任何既有演练，未改变证据哈希。

#### 四、诚实边界与复核要求

1. 重投只覆盖**同一 task_id 租约**。外部进程崩溃后若换新 ID，旧指令不会迁移；注销租约也会删除结果历史。本项不替代 jobs 的跨重启持久任务语义。
2. 指令与结果历史仍是**进程内**状态，引擎重启后丢失，不改变 `D-P0-01` 的 RPO 缺口；启用 RBAC 时审计事件持久，但不能据此重放业务指令。
3. at-least-once 意味着「执行成功、ACK 未达」会重复执行。当前 pause/resume/stop 幂等；未来新增非幂等指令必须另做 command_id 业务去重，不能套用本结论。
4. 旧客户端不 ACK 时会在重投间隔后重复收到指令直到过期，必须升级到新 `deliveries + ACK` 协议；保留 `commands` 字段不代表旧客户端获得可靠语义。
5. `C-P1-01` 置为 **CLOSED-PENDING-REVIEW**，须在 §6.0.1 人工填写复核人/日期/证据/结论后才能转 CLOSED；GO 门禁仍 **NO-GO**，未替业务签字。

### 6.17 BATCH-21：O-P1-01 消息控制面统一接入 project 数据面（2026-12-27）

#### 一、缺口

`network/messaging` 的 `/api/v1/messaging` 只聚合本进程 `MessageBus.snapshot()`。project 是独立进程，各自持有一套 bus：它们的积压/重试/死信在控制面完全不可见；若按 topic 简单合并，同一 topic 的多个实例会被加成一个数（看起来吞吐翻倍，实际是重复计数）。同时没有任何机制阻止「旧进程租约」继续写指标。

#### 二、修法（四个约束逐条落地）

| 约束 | 实现 |
|---|---|
| 实例注册 | 沿用外部任务租约：注册返回 `generation`（单调递增），实例身份 = `task_id`，不新增第二套注册通道 |
| 跨进程上报 | 心跳新增 `messaging` 字段（`{"contract_version":1,"channels":[{topic,backend,pending?,retries?,dead_letters?}]}`）；project 侧 `summarize_snapshot()` 把本进程 bus 快照压成该契约，未初始化的传输层不上报（不伪造 0） |
| 唯一指标键 | 聚合键 = `"{task_id}#{generation}|{topic}"`；`totals` 只对唯一键求和并给出 `sources`；本进程通道以 `engine#0` 参与同一键空间 |
| 目标代际 | `messaging` 必须配 `generation`：缺代际 400，代际不匹配 409 并累加 `stale_reports`；旧进程无法覆盖新实例数据 |

失败可见性（不静默）：

- `parse_report()` 严格校验：未知字段、负数/布尔计数、单次重复 topic、>64 通道一律 400；
- 聚合输入出现重复唯一键 → 记入 `duplicate_keys` 且 `complete=false`，只计一次，不覆盖；
- 非法上报结构 → 记入 `stale_instances` 且 `complete=false`；
- 控制面未绑定租约表 → `data_planes.available=false` + 原因，仅显示本进程通道，不宣称完整。

#### 三、验证

- 新增 `tests/test_messaging_dataplane.py`（13 用例）：上报契约（版本/未知字段/负数/重复 topic/超限）、计数不补 0、同 topic 双实例 `sources=2`、重复键 `complete=false`、非法上报计入 stale、代际缺失/过期拒绝与计数、HTTP 端到端聚合与 `/instances`、未绑定租约表的 `available=false`。
- 扩展真实挂载用例 `tests/test_scaffold_mount.py`：真实生成的 external project 进程随心跳上报 `data_plane`，租约返回的 `generation` 与上报一致，且 `contract_version=1`（不是 mock）。
- 全量 **656 passed / 0 failed / 2 skipped**（BATCH-20 的 643 + 本批 13 个新用例）；Ruff `check .` 通过，本批文件 `ruff format --check` 通过；类型门禁 **69 errors / 11 files**（基线 85，未上调）。
- `evidence_manifest.py --verify` 通过（16 文件，commit `882e9ab`）；未重跑演练，未改变证据哈希。

#### 四、诚实边界

1. 指标是**上报值**，不是引擎侧独立测量：project 卡死时会话租约转 `lost`，其最后一份指标仍留在快照里，需结合 `heartbeat_age_seconds` 判断新鲜度；面板不把它当作实时值。
2. 计数器语义由适配器决定（Redis 的 `pending/retries/dead_letters`、NNG 的 `queue_depth/failures`）；拿不到的字段直接省略，`totals` 也不会补 0。不同后端的数值不可直接比较。
3. 数据面指标随心跳写入**进程内租约**，引擎重启后丢失；跨重启历史仍依赖专门观测/归档，不属于本项。
4. 并发上报由注册表锁串行化，单实例每秒一次量级；高频指标（如逐笔成交）不应塞进心跳，需走专门的指标通道。
5. `O-P1-01` 置为 **CLOSED-PENDING-REVIEW**，须在 §6.0.1 人工复核后才能转 `CLOSED`；GO 门禁仍 **NO-GO**。

### 6.18 BATCH-22：SEC-P1-01 配置/连接串脱敏（2026-12-27）

#### 一、缺口

`ConfigStore.snapshot()` 原样返回整个 `engine` 分组，其中 `server.auth_token` 与 `coordination.redis_url`（常带密码）直接下发到 `GET /api/v1/config`、`GET /api/v1/panel/state` 与 `GET /api/v1/config/tasks/{name}`。已有的 `core/security/redaction.py::redact()` 只按**键名**匹配（token/password/secret…），`redis_url` 键名不含这些词，值里的 `redis://:pw@host` 会原样回显。

#### 二、修法

| 层 | 改动 | 约束 |
|---|---|---|
| 值规则 | `redact_text()` 新增连接串 userinfo 规则：`redis://:pw@host`、`postgres://user:pw@host` 的密码段替换为 `***`，**保留协议、用户名、主机、端口、库号** | 排障仍能确认连的是谁；用户名不算凭据 |
| 视图 | `ConfigStore.snapshot()` 默认返回脱敏视图；`load_task_raw(name, redact_sensitive=True)` 供读接口 | 内部构造服务仍用原文（`get_task().params`），不改变运行语义 |
| 回写 | `save_task()` 用 `_restore_redacted()` 把提交值里的 `***` 还原成当前真实值 | 面板「读脱敏视图 → 改别的字段 → 写回」不会把密钥写成 `***` |
| 出口 | `GET /api/v1/config`、`/api/v1/panel/state`、`GET /api/v1/config/tasks/{name}` 统一走脱敏视图 | 读接口不留第二条明文通道 |

#### 三、验证（4 个新用例）

| 用例 | 断言 |
|---|---|
| `tests/test_config.py::test_snapshot_redacts_engine_and_task_secrets` | 快照 JSON 全文不含 `auth_token` / 连接串密码 / 任务 `api_token`；`127.0.0.1:6379` 仍可读 |
| `tests/test_config.py::test_save_task_restores_redacted_placeholders` | 脱敏视图改 `interval` 后写回，`api_token` 仍是原值（不是 `***`） |
| `tests/test_security_rbac_approval.py::test_redact_text_masks_url_credentials` | redis / postgres 两种连接串密码段脱敏，主机与用户名保留 |
| `tests/test_panel.py::test_config_endpoints_never_echo_secrets` | 真实 HTTP 扫 `/api/v1/config`、`/api/v1/panel/state`、`/api/v1/config/tasks/panel_task`，三个响应体都不含密钥 |

**质量门禁**：`662 collected / 660 passed / 0 failed / 2 skipped`；Ruff `check task_engine` 通过；类型门禁 **69 errors / 11 files**（基线 85，未上调）；`evidence_manifest.py --verify` 通过（16 文件，commit `882e9ab`，本批未新增/未重跑证据）。

#### 四、诚实边界

1. **只完成脱敏，未完成 Secret 后端与轮换**：`config/engine.json` 仍是 0640 明文，拥有文件读权限的用户/进程可直接读原文；因此 `SEC-P1-01` 记为 **PARTIAL**，不是 `CLOSED-PENDING-REVIEW`。
2. 脱敏是展示层防护，不是加密；`***` 回写还原只覆盖「提交值恰好是 `***` 且当前值为字符串」的情形，用户显式把配置改成 `***` 仍会被当成占位符。
3. 连接串密码段若含 `/`（未 URL 编码）无法被现有正则完整识别，只能保证不匹配而不是误伤；建议使用 URL 编码密码，或等 Secret 后端落地。
4. 本批未改动审计链路（审计 detail 早已走 `redact()`），也未新增演练 JSON；`manifest.json` 仍为 16 文件。

### 6.19 BATCH-23：Q-P1-02 统一强制质量门禁（2026-12-27）

#### 一、缺口

`.github/workflows/audit-gate.yml` 的 quick/full 两个 job 均带 `continue-on-error: true`，CI 没有运行 Ruff、core 类型门禁、audit mypy 或全量 pytest；`Makefile test-all` 与部署清单还允许 Redis 不可用时以 SKIP 形成表面绿灯。性能脚本即使显式启用 Redis，`env-gated` 阈值失败也不参与 `--strict`，且没有禁止 SKIP 的开关。

#### 二、五维设计结论

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 新增 `scripts/quality_gate.py` 作为本地/CI 共用编排；不改核心、业务、配置或消息状态机。 |
| 功能设计 | Ruff lint、core 类型门禁、audit mypy、全量 pytest 全部执行并汇总退出码；基础设施错误返回 2，断言/阈值失败返回 1。 |
| 金融设计 | 缺 `TASK_ENGINE_TEST_REDIS_URL` 直接失败；JUnit 中任何金融/核心 SKIP 都失败。唯一豁免是仓库外 `video_samples` 非金融示例引用测试。 |
| 性能设计 | 既有阈值、基线和环境分类不改；权威性能证据仍由独占 `gate_perf` runner 的 full ×3 + jitter 产生。 |
| 消息设计 | `--with-redis` 后 `env-gated` 阈值失败纳入 `--strict`；新增 `--forbid-skip`，真实 Redis 未测量不得通过。 |

#### 三、实现

| 层 | 改动 | fail-closed 约束 |
|---|---|---|
| 统一入口 | `quality_gate.py` 顺序执行静态检查与全量 pytest，保留各命令输出并汇总失败 | 任一非零即失败；pytest 成功但 JUnit 缺失/不可解析返回 2 |
| SKIP 防护 | 解析 JUnit `<skipped>`；仅 `tests.test_video_reference` 可豁免 | 金融、核心、Redis、NNG 等其他 SKIP 全部返回 1 |
| 金融旧版本断言 | Redis 6.0 无 XAUTOCLAIM 时断言可靠订阅 `RouteUnavailable`；无 XTRIM MINID 时断言容量满后 `BackpressureError` 且正文保留 | 原 2 个 SKIP 改为真实行为验证，不要求靠升级本机制造绿灯 |
| 性能脚本 | `--strict` 覆盖 must-encode 与已启用 env-gated；新增 `--forbid-skip` | Redis 已启用后，失败与 SKIP 均阻断 |
| CI | `quality`（全量质量）+ `gate_perf`（full strict）均使用隔离 Redis 7.2 service；移除所有 `continue-on-error` | 最终 `gate` 使用 `if: always()`，只有两个上游均为 `success` 才通过，失败/取消不跳过成假绿 |
| 本地入口 | `make quality-gate`；`make gate = quality-gate + audit-gate-strict` | full strict 同样启用真实 Redis 与 forbid-skip |

#### 四、回归与实测

1. 新回归先在旧实现运行：**7 项失败**（无 `--forbid-skip`、env-gated 失败返回 0、统一入口不存在、CI report-only）；实现后专项 **46 passed**。
2. 本批新增 **7 个用例**：`test_quality_gate.py` 5 个（金融 SKIP、唯一示例豁免、失败聚合、缺 Redis、CI 聚合门禁），`test_audit_gate.py` 2 个（性能 SKIP 阻断、env-gated 阈值阻断）。
3. 最终统一入口实测：Ruff lint 通过；core 类型 **69 errors / 11 files**（基线 85 未上调）；audit mypy **8 source files** 通过；全量 **669 passed / 0 failed / 0 skipped**。
4. quick SLO 诊断实测 **21 PASS / 2 FAIL / 0 SKIP**，脚本按设计退出 1：`low.order_single.p99_ms=5.0409 > 2.0`，`low.executor_noop.ops_per_s=198.5 < 15000`；3 个真实 Redis 指标均 PASS。**未改阈值、未改基线、未把失败记成性能达标。**
5. `ruff format --check .` 实测 **28 files would be reformatted / 146 formatted**；属于 `Q-P1-03`，本批未格式化这些无关文件。统一入口只执行原部署清单已有的 Ruff lint，格式债不由本批掩盖或扩张整改范围。
6. `evidence_manifest.py --verify` 通过（16 文件，commit `882e9ab`）；本批未新增、未重跑既有演练证据。常驻引擎在测试前正常停止，测试后按原参数重启并确认 `ready=true`。

#### 五、诚实边界

1. `Q-P1-02` 仅转 **CLOSED-PENDING-REVIEW**。代码中的唯一 `gate` 已 fail-closed，但 GitHub branch protection 的 required 设置是仓库管理面操作，本地无法验证；真实 CI 运行与管理员设置均待 §6.0.1 人工复核。
2. full ×3 抖动门禁未在本机重跑；共享机 quick 的两项阈值失败已如实保留，需另做性能归因，不能据此宣称 full CI 已通过。
3. `Q-P1-03` 的格式漂移与历史类型债仍 OPEN；本批类型数字 69/11 只表示既有增量门禁未回退。
4. GO 门禁仍 **NO-GO**：`D-P0-01`、复核记录和业务签字均未由本批替代。

### 6.20 BATCH-24：O-P1-01 数据面复核与 Q-P1-03 格式/core 类型清零（2026-12-27）

#### 一、范围与五维设计结论

本批处理两个既定条目，不新增业务功能：`O-P1-01` 只做实现复核、专项回归和静态类型补强，状态保持待人工复核；`Q-P1-03` 先消除格式漂移与核心类型债，其他生产模块和制品冻结继续后续分批。

| 设计视角 | 本批结论 |
|---|---|
| 架构设计 | 只改统一质量编排、既有类型标注和机械格式，不引入新模块、状态、跨层调用或第二套真相。 |
| 功能设计 | `ruff format --check .` 成为统一门禁的独立失败项；core 基线只能随实测下降，0 基线后任何错误均失败。O 的聚合、代际和错误响应语义不变。 |
| 金融设计 | 不触碰副作用、台账提交、审计或签字；不用更新基线掩盖新增错误，不把核心清零扩张解释为全仓清零。 |
| 性能设计 | 新增一次确定性的格式扫描；不调整性能阈值、不新增后台任务、不改变容量与背压参数。 |
| 消息设计 | 不改动 at-least-once、ACK、重放、顺序或指标聚合语义；只补充数据面局部变量类型。 |

#### 二、实现与红绿回归

1. **格式防增长**：`quality_gate.py` 新增 `python -m ruff format --check .`。新增 `test_quality_gate_blocks_format_drift`，旧入口下该用例失败且误报“质量门禁通过”，实现后 `test_quality_gate.py` **6 passed**。随后机械执行 `ruff format .`：**28 files reformatted / 146 unchanged**；最终 **174 files already formatted**。
2. **core 类型清零**：修复 `base/hot_registry/process_service/worker/worker_pool/registry/params` 与 `coordination/{store,models,leader,agent}` 的缺失标注、内置 `list` 被类方法遮蔽、Redis 返回类型、可选值窄化和迁移参数过宽等问题。未改公开方法名或运行时状态机，未新增 `type: ignore` 掩盖错误。`mypy core` 从 **69 errors / 11 files** 降为 **0 errors / 35 source files**，`type_baseline.json` 收紧为 `{}`。
3. **O 数据面补强**：复核心跳代际、重复键、聚合与真实 project 挂载；`test_messaging_dataplane.py + test_messaging_api.py + test_scaffold_mount.py` **21 passed**。另为 `dataplane.py` 的 channels/row 添加精确标注，包级 mypy 从 4 errors 降为 0；没有改变聚合行为，也没有把 `O-P1-01` 转为 `CLOSED`。

#### 三、全量验证

- 统一 `quality_gate.py`：Ruff lint 通过；Ruff 格式 **174 files** 通过；core 类型 **0/0（baseline 0）**；audit mypy **8 source files** 通过；全量 **670 passed / 0 failed / 0 skipped**。
- 分组专项：基础/热注册 **57 passed**；协调（含真实 Redis 恢复）**39 passed**；进程/Worker/配置 **30 passed**；O 数据面与真实挂载 **21 passed**。
- 生产包剩余口径（工作区根 `/opt/plugins`，排除 tests）：`./env/bin/python -m mypy --config-file task_engine/pyproject.toml --exclude '/tests/' -p task_engine`，实测 **330 errors / 33 files / 143 checked**。该口径包含 examples 等生产包内模块，不能与 BATCH-0 的旧“286/32”直接作同范围增减比较。
- `evidence_manifest.py --verify` 通过（**16 文件**，commit `882e9ab`）；未重跑、未改写既有演练证据。常驻引擎在全量测试前通过控制 API 正常停止，测试后按原参数重启，`/ready=true` 且四项 checks 全 true。

#### 四、诚实边界

1. `Q-P1-03` 仅为 **IN PROGRESS**：格式与 core 已清零，但生产包其余 **330 errors / 33 files** 尚未清理，不能转 `CLOSED-PENDING-REVIEW` 或 `CLOSED`。
2. 工作树仍包含前序与本批未提交改动；本批未获提交、签名或发布授权，**干净提交、运行配置冻结、唯一制品与证据绑定仍未完成**，不得声称当前证据对应唯一已发布制品。
3. `O-P1-01` 仍为 **CLOSED-PENDING-REVIEW**，§6.0.1 复核人/日期/证据/结论仍待人工填写；BATCH-24 只是补充代码与测试证据。project 卡死后的最后上报值仍需结合心跳年龄判断，原有边界不变。
4. GO 门禁仍 **NO-GO**：`D-P0-01`、人工复核和业务签字均未由本批替代。

### 6.21 BATCH-25：Q-P1-02 CI 契约补强与远端可验证性复核（2026-12-27）

#### 一、本批范围

不重复实现 BATCH-23，不修改生产行为。只补强 CI 契约回归，并以只读方式核对真实 CI 与 required 设置是否已有可认领证据；不把本地测试或远端空记录解释为通过。

#### 二、本地补验

- `test_ci_has_one_fail_closed_aggregate_gate` 除原有 report-only/needs 检查外，新增精确断言：full 性能命令必须同时包含 `--strict --strict-jitter --with-redis --forbid-skip --repeat 3`，最终聚合必须实际执行 `QUALITY_RESULT == success && PERF_RESULT == success` 判断，避免只出现 env 变量名却没有强制比较。
- `test_quality_gate.py + test_audit_gate.py`：**45 passed**；相关 3 文件 Ruff lint 与格式通过。没有新增测试用例数，当前全量收集基线仍为 **670**；BATCH-24 的 670 passed 是最近一次全量实测，本批未冒充重跑。
- BATCH-24 加入的 `ruff format --check .` 已位于同一个 CI `quality` job，不存在第二条绕过格式检查的 CI 入口。

#### 三、远端只读核验（不是 CI 通过证据）

| 检查 | 实测结果 | 可得结论 |
|---|---|---|
| `git ls-remote --symref origin HEAD refs/heads/main` | `origin/main = aeb6eb043b1650e20cd264325c81b07cb82530d0` | 远端落后本地证据提交 `882e9ab`；当前 workflow 与 BATCH-23/24/25 工作树改动尚未推送，远端没有这套门禁的可运行制品 |
| `GET /repos/281011824/task_engine/actions/runs?per_page=10` | HTTP 200，`total_count=0`、`workflow_runs=[]` | 没有可认领的 Actions 运行记录；不得写“真实 CI 已通过” |
| `GET /repos/281011824/task_engine/branches/main/protection` | HTTP 401，`Requires authentication` | required 设置**未核验**；不能推断为已设置，也不能推断为未设置 |

#### 四、仍需外部动作与状态

1. 需经用户明确授权后提交并推送/发起 PR，再运行 `audit-gate`；必须取得同一 commit 上 `quality`、`gate_perf` 和唯一 `Required quality gate` 均为 success 的 run URL 与日志/制品。当前未提交、未推送、未触发远端运行。
2. 需仓库管理员核验并把唯一聚合检查设为 required；不能用 `quality` 或 `gate_perf` 其中一项替代，也不能保留 report-only 旁路。
3. 真实 CI 与 required 证据齐备后，仍需人工在 §6.0.1 填写复核记录。`Q-P1-02` 本批继续保持 **CLOSED-PENDING-REVIEW**，没有转 `CLOSED`。
4. GO 仍为 **NO-GO**；本批未替业务签字，未新增或重跑演练 JSON，既有 16 文件证据清单仍需保持原哈希。

### 6.22 BATCH-26：开发文档与已推送源码/CI 状态同步（2026-12-27）

#### 一、源码与远端事实

- 用户明确授权后，BATCH-0 至 BATCH-25 的 152 个文件已提交为 **`5b7f578136123320259b32d96713dbc40a5ff106`**（`feat(prod-readiness): harden financial task engine and quality gates`）并普通推送到 `origin/main`；未强推、未跳过钩子。本地基准输出 `--jobs` 未纳入提交。
- 推送后再次读取 `origin/main`，与上述提交一致。它证明源码已有可定位锚点，**不等于**历史证据、干净工作树、运行配置或唯一发布制品已经完成绑定。
- 推送后再次查询 Actions，仍为 `total_count=0`。原因是 workflow 只监听 `pull_request` 与 `workflow_dispatch`，不监听 `push`；这次 main 推送没有自动产生质量或性能运行记录。branch protection 仍需管理员认证核验，不能由源码推送推断 required 已设置。

#### 二、开发文档同步

| 文档 | 当前化内容 |
|---|---|
| 根 `README.md` | `quality-gate` 明确包含 Ruff format；core 类型基线为 0；区分性能 `run_gate.py` 与全量 `quality_gate.py`；删除“格式债仍未治理”的过期现状；补充 PR/dispatch 触发与 run URL 要求 |
| `docs/README.md` | 增加当前统一门禁、670 passed 最近基线、full strict 与真实 CI 凭证入口，链接本台账本节 |
| `docs/STRUCTURE.md` | 脚本职责补入 `quality_gate.py` 与 `drill/`；验证命令统一为真实 Redis + quality gate + full strict，明确本地 quick 和 main 推送不能替代 CI |
| `docs/deployment_checklist.md` | 格式检查独立列出；core 零基线禁止用 `--update` 接纳新错误；部署前需三个 CI job 全 success，main 推送不算 CI 通过 |
| 本台账 | 更新当前源码锚点、Q-P1-02/Q-P1-03 边界和证据索引；BATCH-25 的远端状态保留为当时历史快照，不改写历史 |

#### 三、文档与静态验证

- 5 份变更文档的本地 Markdown 链接检查通过；`git diff --check` 通过，最终差异仅为这 5 个文档和未跟踪的既有 `--jobs`。
- `test_go_readiness.py + test_quality_gate.py`：**16 passed**；Ruff lint、174 文件格式、core 0 类型门禁与 audit mypy 8 文件均通过。本批未重跑全量 pytest，最近全量仍为 BATCH-24 的 670 passed。
- `evidence_manifest.py --verify` 通过：16 文件，manifest 仍指向 `882e9ab`；未生成新证据或篡改历史哈希。

#### 四、未改变的状态与证据边界

1. `Q-P1-02` 继续 **CLOSED-PENDING-REVIEW**：远端已有源码，但没有真实 CI run 和 required 核验证据，不得转 `CLOSED`。下一步是在同一 commit 上发起 PR 或手动 dispatch，取得 `quality`、`gate_perf`、聚合 `gate` 全 success 的 run URL 与制品。
2. `Q-P1-03` 继续 **IN PROGRESS**：其他生产模块 330 errors/33 files 未清理；`manifest.json` 仍记录旧证据提交 `882e9ab`，本批不重跑演练、不重写证据、不宣称已绑定 `5b7f578`。
3. 本批只改现有文档，不新增概念或文件，不改变生产代码、测试数量、性能阈值和 GO 门禁。GO 仍为 **NO-GO**，人工复核与业务签字不得由文档同步替代。

### 6.23 BATCH-27：全量金融生产审核与 P0 阻塞修复（2026-12-27）

完整审核、八维度发现、文档交叉核对差异与 P0–P3 完整待办清单见 `docs/financial-production-audit-2026-12-27.md`。本批范围限定为审核发现的开发级 P0 缺陷与对应文档纠偏，不改消息协议主契约、不更新类型 baseline、不重写历史演练证据。

#### 一、审核新发现并已修复的 P0

| ID | 缺陷 | 修复与回归 |
|---|---|---|
| D-P0-01（纠偏） | `JobQueueStore` 实际 `synchronous=NORMAL`，与台账“代码侧已 FULL”不符；已入队任务掉电可能丢失 | 改为 `synchronous=FULL` + WAL，`durability` 属性读取真实 PRAGMA；`test_job_queue_durability_is_full`；仍 OPEN 等 RPO 定档签字 |
| D-P0-02 | `JobRunner` 续租短暂失败/丢失时，本地 `recover_expired` 会重排同一活跃 job 导致重复执行 | `recover_expired(exclude_ids=活跃)`、`lease_stats()` 计数与 ERROR 日志；`test_recover_expired_excludes_active_job` |
| M-P0-04 | 任务入口结果/死信 `XADD MAXLEN` 盲裁剪、Redis 6.0 陈旧 PENDING 回收 debug 吞掉、stop 关连接竞态、适配器能力探针非 unknown 错误 fail-open、多消费组裁剪只看单组 | 结果/死信默认不携带 MAXLEN；XPENDING+XCLAIM 等价回退与能力 fail-closed；stop 先停线程再 ACK/关连接；探针先建组且任何异常为 False；`_safe_trim_boundary` 对全部 group 取最小；新增 6 个回归 |
| M-P0-05 | `run.py` 没有给 NNG 入口注入 inbox 台账，M-P0-03 所称“三入口统一”实际缺一入口 | 新增 `--nng-ingest-journal`（默认 `task_io_logs/nng_ingest.db`），台账不可用启动失败；`NngConsumerTask.stop()` 顺序修正；重投去重回归 |
| S-P0-02 | RBAC 写路由遗漏 `/api/v1/run`、`/api/v1/services`、jobs retry/priority、discover、messaging override；非 `/api/v1` 扩展 POST 单 token 绕过；审计超长 detail 截断为非法 JSON | 补齐写路由策略并逐条回归；写请求统一鉴权；审计 detail 改合法信封且旧非法记录查询显式标注；审计超长/权限回归 |
| L-P0-03 | terminate/delete 摘表后假成功隐藏存活线程；交易执行器线程异常静默死亡、停机限速等待后仍可能发单、订单流 `XADD MAXLEN` 盲裁剪 | stop 后确认 `alive`，仍存活返回 409 并保留注册表；执行器异常触发刹车且线程存活，停机等待检查退出；订单流默认无 MAXLEN；3 个交易/控制面回归 |
| F-P0-03 | TimedTask stop 先关台账再停线程、重启后不再打开台账、崩溃 pending/failed 窗口不恢复 | stop 先停线程、超时保留台账；start 重新打开并恢复 pending/failed（过期标 skipped）；2 个调度回归 |

新增测试文件 `tests/test_production_p0_audit.py` 共 **26 个用例**（含上表与鉴权/内容长度/审计/调度/交易回归）。

#### 二、本批验证（最终工作树）

- 统一质量门禁（真实 Redis 6.0.16 库 2）：Ruff lint 通过、**175 文件**格式通过、core 类型 **0 errors / 0 files**、audit mypy 8 文件通过、全量 **696 passed / 0 skipped**。
- 生产包类型：仍为 **207 errors / 17 files / 118 checked**（`mypy task_engine --exclude tests --exclude scaffold/templates --follow-imports=silent`），本批未新增错误、未改 baseline。
- 文档交叉核对修正：README 删除“结果流 `maxlen=10000`”过期描述并补 `--nng-ingest-journal`；部署清单将队列 `NORMAL` 改为 `FULL` 并保留 RPO 签字要求；设计准则同步结果/死信默认不裁剪、NNG 台账与多组安全边界。
- 未提交、未推送：工作树含本批 10 个生产文件、1 个新测试、5 份既有文档同步与 1 份新审核报告；既有未跟踪 `--jobs` 保留未动。历史 `manifest.json` 仍绑定 `882e9ab`，本批未新增/篡改演练证据。

#### 三、状态与边界

- 新增 P0 均标 `CLOSED-PENDING-REVIEW`，必须按 §6.0.1 人工复核后才能转 `CLOSED`；`D-P0-01` 因 RPO 定档与业务签字未完成保持 `OPEN`。
- 本次审核未关闭：生产类型债与制品冻结（Q-P1-03/R-P1-01）、Secret 后端/轮换（SEC-P1-01）、HTTP 限速/超时（PERF-P1-01 转 PARTIAL）、AZ/回滚（H-P1-01）、`/ready` 依赖与扩展健康（O-P1-02）、ProcessService 双启动/停机顺序（L-P1-03）、TimedTask 业务钩子（M-P1-03）、订单流长期保留（M-P1-04）等。
- 结论仍为 **NO-GO**：没有干净提交/唯一制品/真 CI/人工复核与业务 RPO 签字，不得宣称满足金融生产上线前置。

### 6.24 BATCH-28：P1 生产完善批次（2026-12-27）

范围：在 P0 开发阻塞清零后启动 P1 迭代，落地 HTTP 预算/限速、就绪检查与读审计治理、ProcessService 启动幂等与停机顺序、TimedTask 业务执行钩子；不改变任务/消息核心协议、不更新类型 baseline、不重写历史演练证据。

#### 一、本批完成项

| ID | 内容 | 回归 |
|---|---|---|
| PERF-P1-01（代码项） | APIServer：`_BoundedThreadingHTTPServer` 并发预算（默认 64，超限立即 503 + `Retry-After: 1` 不无限建线程）、按 IP 认证失败限速（默认 5 次/60s 锁 60s，429 + Retry-After，成功认证清零）、Handler 读超时 5s、`budget_stats()`；`security_drill.py` 用 `auth_failure_limit=15` 隔离前序场景，20 次失败鉴权实测触发 429 | 新增 429 锁定/恢复、并发预算 503、慢连接读超时回归；更新演练断言 |
| O-P1-02 | `run.py` 对已配置 Redis URL 注入 ping 探针（连接/权限失败即非绿）；`HealthServer` 新增 `extra_checks`，聚合扩展 `healthy/ready` 与 `JobRunner.alive`；`/ready` 返回 `job_runner`；`SecurityGate` 读审计豁免 `/api/v1/panel/` 轮询，敏感 GET 仍审计 | 新增额外检查 false/抛异常、面板读不审计而服务读审计回归 |
| L-P1-03 | `ProcessService.start()` 监督线程存活即拒绝重复启动（覆盖子进程崩溃重启退避窗口），supervisor 已死但孤儿 child 存活时先 stop 再启动；`run.py._shutdown` 顺序改为 Leader/Agent → 服务 → worker → health → API → 扩展 → 存储 | 新增监督线程存活重复 start 回归；停机顺序由生命周期测试与复核覆盖 |
| M-P1-03 | `TimedTask.execute_window(window_id)` 业务扩展点；backfill 与有效窗口在 `complete_window` 前执行；异常落 `fail_window` 后上抛；业务返回值写入 `business_result`；重启按 pending/failed 恢复重试 | 新增 backfill+有效窗口、失败标记与恢复、已 applied 不重复执行回归 |

新增 `tests/test_production_p1_batch28.py` 共 **10 个用例**。

#### 二、验证（最终工作树）

- 统一质量门禁：Ruff lint 通过、**176 文件**格式通过、core 类型 **0 errors / 0 files**、audit mypy 8 文件通过、全量 **706 passed / 0 skipped**（真实 Redis 6.0.16 库 2）。
- 生产包类型：实测 **208 errors / 17 files / 118 checked**（`run.py` 154），baseline 未改；Q-P1-03 继续跟踪。
- 常驻引擎已按原命令恢复；`/ready` 新输出：`{"ready": true, "checks": {"process": true, "services": true, "nng": true, "redis": true, "job_runner": true}}`。
- 工作树仍未提交；既有未跟踪 `--jobs` 保留未动；`manifest.json` 仍绑定旧提交。

#### 三、仍未关闭的 P1 与边界

- `PERF-P1-01` 保持 **PARTIAL**：限速/超时/并发预算已落地，但峰值与恢复追峰的 SLO 数值定档和压测证据待补。
- `Q-P1-03` / `R-P1-01`：生产类型债、锁依赖/SBOM/签名、配置与唯一制品冻结、干净提交与真实 CI 仍待完成。
- `H-P1-01`：AZ 反亲和、镜像摘要验真、滚动失败自动回滚仍待基础设施侧落地与演练。
- `SEC-P1-01`：Secret 后端/轮换与默认生产 RBAC 强制仍待完成。
- `M-P1-04`：交易订单流取消默认 MAXLEN 后的消费确认/归档/内存监控策略仍待设计实施。
- BATCH-27 P0 与 BATCH-28 P1 均需按 §6.0.1 人工复核；`D-P0-01` 仍等待业务 RPO 签字；整体结论仍为 **NO-GO**。

### 6.25 BATCH-29：Q-P1-03 生产类型债清零与制品冻结工具（2026-12-27）

范围：把生产包（排除 tests/scaffold/templates）mypy 从 208 errors/17 files 收敛到 0 并纳入统一质量门禁；实现只在干净提交上工作的运行配置/制品冻结与验真脚本。不改变任务/消息/API 正常路径语义，不改 core 类型 baseline。代码实现阶段工作树非干净，随后按用户授权提交并在干净提交上执行冻结/验真（见本节三）。

#### 一、实现

| 项 | 改动 | 回归 |
|---|---|---|
| 生产类型债清零 | `run.py` 为 `_EngineState` 声明完整启动参数与运行期资源类型（`WorkerPool`/`HotTaskRegistry`/`ConfigSyncLoop`/`JobQueueStore`/`SecurityGate` 等）并用局部变量/断言收窄 None；`api_server.py`、`health.py`、`redis_consumer.py`、`bridge.py`、`config/store.py`、`cli.py`、任务示例与演练脚本按真实契约补齐类型/边界校验（如外部指令 `outcome` 非字符串显式 400、ImageProc 返回局部结果字典、Redis response/XRANGE 空结果显式处理），不改变正常路径行为 | 全量 715 passed；演练冒烟、真实 Redis 容量基准通过 |
| 生产类型零错误门禁 | `scripts/type_gate.py --production`（对应 `mypy task_engine --exclude task_engine/tests --exclude task_engine/scaffold/templates --ignore-missing-imports --follow-imports=silent --python-version 3.10`）要求 0 errors，无 baseline 豁免；`scripts/quality_gate.py` 新增 `production type gate`；Makefile `type-gate` 同时跑 core+生产 | `tests/test_type_gate.py` 新增 3 例、`tests/test_quality_gate.py` 新增 1 例并更新调用数断言 |
| 运行配置/制品冻结 | 新增 `scripts/freeze_artifact.py`：拒绝脏工作树（exit 1 且不写文件）；记录 commit/tree、全部受控源码 sha256、运行配置（`engine.json`+`tasks/*.json`，排除运行期生成 `registry.json`）sha256 与脱敏视图、依赖清单哈希；计算确定性 `artifact_digest`；`--verify` 校验当前检出/配置/清单摘要一致；脱敏视图不落盘 token/密码 | `tests/test_artifact_freeze.py` 5 例：干净生成确定性与脱敏、脏工作树拒绝、CLI 生成+验真、配置变更与 commit 漂移检出、清单摘要篡改检出 |

补充：实现阶段在本机脏工作树实测 `freeze_artifact.py` 返回 exit=1（列出未提交项、未写输出文件）；按用户明确授权提交后，在干净提交上实际生成与验证记录见本节三。

#### 二、验证（最终工作树）

- 统一质量门禁：Ruff lint 通过、**178 文件**格式通过、core 类型 **0 errors / 0 files**、生产包类型 **0 errors / 0 files / 119 checked**、audit mypy 8 文件通过、全量 **715 passed / 0 skipped**（真实 Redis 6.0.16 库 2）。
- 常驻引擎已按原命令恢复；`/ready` 200 且五项检查（`process`/`services`/`nng`/`redis`/`job_runner`）为 true。
- BATCH-27/28/29 已按授权提交，提交后工作树干净（既有本地杂项 `--jobs` 保留且经本地 `.git/info/exclude` 排除，不纳入提交/制品）；`manifest.json` 仍绑定旧演练提交；未改 `type_baseline.json`。

#### 三、提交与冻结执行（2026-12-27）

- 按用户明确授权提交 BATCH-27/28/29 全部改动；既有未跟踪 `--jobs` 未修改、未纳入提交，仅通过 `.git/info/exclude` 避免污染工作树状态。
- 在干净提交上运行 `scripts/freeze_artifact.py` 生成 `task_io_logs/release/artifact.json`，并运行 `--verify` 通过；清单绑定 commit/tree、全部受控源码、运行配置（脱敏）与依赖清单哈希，输出路径被 `.gitignore` 忽略。具体 commit 与 `artifact_digest` 以 `git log -1` 与清单文件为准，不写入源码以避免摘要自引用。
- 后续任何源码/配置变更都会使 `--verify` 失败，必须重新提交并重新冻结。

#### 四、状态与边界

- `Q-P1-03` 已完成并转 **CLOSED-PENDING-REVIEW**（生产类型债清零、门禁强制、冻结/验真工具与回归就绪，已提交并生成/验证实际制品清单）；按 §6.0.1 待人工复核，复核前不得宣称发布已达标。
- `R-P1-01` 仍 OPEN：锁依赖/精确版本/SBOM/签名/真实 CI 与灰度回滚未完成；本批只提供“干净提交 + 源码 + 配置 + 依赖清单哈希”的冻结工具。
- `H-P1-01`、`SEC-P1-01`、`M-P1-04`、`PERF-P1-01` 峰值 SLO、`D-P0-01` RPO 签字与 BATCH-27/28/29 人工复核仍未关闭；整体 **NO-GO**。

### 6.26 BATCH-30：Q-P1-04 生产安全基线（Secret 引用/轮换/强制 RBAC，2026-12-27）

范围：完成 `SEC-P1-01` 剩余 Secret 后端/轮换与生产默认强制 RBAC，并消除本批排查到的凭据写回/比较/启动校验缺口；不内置第三方 Vault 客户端，不改变 `config/engine.json` 既有默认值 schema，不自动提交工作树。

#### 一、实现

| 项 | 改动 | 回归 |
|---|---|---|
| Secret Provider 与配置解析 | 新增 `core/security/secrets.py`：`EnvSecretProvider`/`FileSecretProvider`/`SecretResolver`/可注册 Provider；`env:NAME`、`file:PATH`（相对配置目录）解析敏感字段 `server.auth_token` 与 `coordination.redis_url`；显式未支持 scheme（vault/secret/kms 等）fail-closed；文件权限禁止 other 访问与 group-write、限 64KB、拒绝空；`ConfigStore.load_engine()` 解析，`load_engine_raw()` 供输入/写回/快照保留引用，避免解析值覆盖落盘 | `test_production_q_p1_04.py`：env 解析/快照脱敏/exclude 写回保留引用；缺失/空/不支持 scheme/权限过宽/group-write/空文件/缺失文件失败 |
| 双 token 灰度与恒时校验 | `parse_token_ring` 支持换行分隔多 token（最多 8、去重）；`token_matches` 恒时比较；APIServer 与 HealthServer 使用共享 ring 鉴权（Health 的 Bearer/X-Auth-Token 均恒时比较） | 新增 ring 解析/上限/匹配及 APIServer+HealthServer 旧/新 token 接受、坏 token 401 回归 |
| RBAC 凭据引用与轮换 | `_load_rbac_principals` 解析 `tokens` 键的 secret 引用（base_dir=rbac 文件目录），同主体可配多 token 做灰度；解析后重复 token/空 token/缺失引用启动失败，错误不回显 secret 值；`_prepare_config_and_modes` 早期校验 RBAC | 新增 RBAC 双引用工作、重复 token 拒绝、缺失 env 失败且不回显旧 token 回归 |
| 生产启动 fail-closed | 非回环监听或 `--require-rbac` 缺 `--rbac-config`、非回环缺有效 `auth_token` 在配置阶段返回 2；`--require-rbac` 接入 argparse/_EngineState/run_engine；回环开发无 RBAC 保留显式告警 | 新增回环允许、非回环缺 RBAC、回环 require-rbac、缺 token、secret 引用失败等启动校验回归 |

新增 `tests/test_production_q_p1_04.py` **5 个用例**；台账新增执行计划附件 `docs/production-execution-plan-2026-12-27.md`。

#### 二、验证（最终工作树）

- 统一质量门禁：Ruff lint 通过、**180 文件**格式通过、core 类型 **0 errors / 0 files**、生产包类型 **0 errors / 0 files / 120 checked**、audit mypy 8 文件通过、全量 **720 passed / 0 skipped**（真实 Redis 6.0.16 库 2）。
- 常驻引擎已按原命令恢复；`/ready` 200 且五项 checks（`process`/`services`/`nng`/`redis`/`job_runner`）为 true。
- 未改 `type_baseline.json`；未重写演练 JSON；BATCH-30 改动未提交（未获提交授权），工作树脏。

#### 三、状态与边界

- `Q-P1-04` / `SEC-P1-01` 转 **CLOSED-PENDING-REVIEW**；BATCH-30 需按 §6.0.1 人工复核后才可转 `CLOSED`。
- 未完成边界（BATCH-30 当时快照；Q-P2-01 模板/轮换演练已由 BATCH-36 本地完成）：`config/engine.json` 出厂模板仍为兼容默认（生产模板见 `config/engine.production.json`/`config/rbac.production.json`）；无 SIGHUP 热重载/轮换自动化（Q-P3-01）；不内置 Vault/KMS 客户端（通过 `SecretProvider` 扩展）；BATCH-30 提交后需重新运行 `freeze_artifact.py` 生成新制品清单并 `--verify`（Q-P1-03 现有清单仍绑定 `b8b7178`）。
- 整体仍 **NO-GO**：`D-P0-01`、人工复核/真实 CI、业务参数、`M-P1-04`、`PERF-P1-01` 峰值 SLO、`R-P1-01`、`H-P1-01` 与全部 P2/P3 按 `docs/production-execution-plan-2026-12-27.md` 推进。

### 6.27 BATCH-31：M-P1-04 订单流安全保留/归档/容量监控（2026-12-27）

范围：在不恢复默认 `XADD MAXLEN` 盲裁的前提下，为实盘订单流补齐消费确认安全边界、归档后删除、容量/驱逐策略告警与运维/演练入口；不自动创建消费组、不代替交易网关 ACK。

#### 一、实现

| 项 | 改动 | 回归 |
|---|---|---|
| 安全边界与归档裁剪 | 新增 `business/trading/order_stream.py`：`OrderStreamPolicy` 校验阈值与归档命名；`OrderStreamRetention.inspect()` 采集长度、最老消息年龄、各消费组 pending/lag/last-delivered、总 PENDING、`MEMORY USAGE`、Redis 内存比例、`maxmemory-policy`；`prune()` 安全边界取所有消费组最早 PENDING（PENDING=0 取 last-delivered-id）的最小值，仅处理严格更早条目；无消费组/XPENDING 异常/无效锚点 fail-closed；先归档到独立 Stream（默认 `<stream>:archive`，可选 `archive_maxlen`）全部成功后再按 id 分块 `XDEL`；归档失败不删除；支持 `dry_run` 与 `max_entries_per_run` | `test_order_stream_retention.py` 真实 Redis：无消费组拒绝；broker 未 ACK 时阻止、仅 ACK 后推进边界并归档；归档故障不误删原消息；最老消息年龄告警；容量/驱逐策略告警 |
| 容量告警与指标暴露 | `OrderStreamRetention.inspect()` 输出 entries/pending/age/memory/Redis 比例阈值告警；`maxmemory-policy != noeviction` 为 critical，`CONFIG GET`/`MEMORY USAGE`/`INFO memory` 不可用为显式 warning；`render_order_stream_metrics()` 输出 `task_trading_order_stream_{up,length,oldest_age_seconds,pending,memory_bytes,archive_length,alert}`；交易运行时后台线程按间隔采样、状态变化打 ERROR/WARNING 日志，`state()["order_stream"]` 暴露缓存快照；`TradingExtension` 新增 CLI 阈值/归档参数与 `metrics()`；`Extension.metrics()` 契约与 `run.py` 汇总到 `/metrics` | 运行时 real Redis 集成测试覆盖采样/state/metrics/裁剪；容量测试断言告警与指标行 |
| 运维与演练入口 | 新增 `scripts/order_stream_maintenance.py`（默认只读，`--prune` 才执行且受安全边界约束，报告脱敏 Redis 密码）；新增 `scripts/drill/order_stream_retention.py`（拒绝已存在 Stream，生产→ACK→归档裁剪→校验并清理） | 演练实跑（见下）；运维脚本 `--help`/lint/类型门禁通过 |

新增 `tests/test_order_stream_retention.py` **6 个用例**；新增真实 Redis 演练报告 `task_io_logs/drill/order_stream_retention_2026-12-27.json`（忽略目录，不入库）。

#### 二、验证（最终工作树）

- 统一质量门禁：Ruff lint 通过、**184 文件**格式通过、core 类型 **0 errors / 0 files**、生产包类型 **0 errors / 0 files / 123 checked**、audit mypy 8 文件通过、全量 **726 passed / 0 skipped**（真实 Redis 6.0.16 库 2）。
- 真实 Redis 订单流演练（`--entries 2000 --batch 200`）：produced/acked 2000，archived/pruned **1999**（保留最后已投递锚点 1 条），remaining 1，PENDING 0，归档长度 1999，总耗时 **0.1381s**（生产 115906.3/s、消费 ACK 136082.8/s、裁剪 0.1047s），`up=1` 与指标可用；报告见 `task_io_logs/drill/order_stream_retention_2026-12-27.json`（URL 密码脱敏）。
- 常驻引擎已按原命令恢复；`/ready` 200 且五项 checks（`process`/`services`/`nng`/`redis`/`job_runner`）为 true。
- 未改 `type_baseline.json`；未重写既有演练 JSON；BATCH-30/31 改动未提交（未获提交授权），工作树脏。

#### 三、状态与边界

- `M-P1-04` 转 **CLOSED-PENDING-REVIEW**；需按 §6.0.1 人工复核后才可转 `CLOSED`。
- 部署要求：Redis 必须 `maxmemory-policy noeviction`（否则监控报 critical 且仍可能丢单），交易网关/券商适配器必须建立并推进消费组 ACK；归档 Stream 默认不设上限，生产必须配置 `--trading-order-stream-archive-maxlen` 或外部备份/保留策略；容量告警需接入 `/metrics` 采集与告警规则。
- 未完成边界：未自动创建消费组或自动触发裁剪（运维通过 `order_stream_maintenance.py --prune` 或显式调用运行期方法执行）；尚未做 4h+ 实盘浸泡与多实例长时间压测（P-03/P-04 范围）；BATCH-30/31 提交后需重新运行 `freeze_artifact.py` + `--verify`（现有制品清单仍绑定 `b8b7178`）。
- 整体仍 **NO-GO**：`D-P0-01`、人工复核/真实 CI、业务参数、`PERF-P1-01` 峰值 SLO、`R-P1-01`、`H-P1-01` 与全部 P2/P3 按 `docs/production-execution-plan-2026-12-27.md` 推进。

### 6.28 BATCH-32：PERF-P1-01 HTTP 峰值/慢连接/限速/恢复追峰 SLO（2026-12-27）

范围：补齐 `PERF-P1-01` 剩余峰值与故障恢复追峰 SLO、慢连接/健康端点预算与过载观测；完成全量代码审核与标准化任务台账（审核报告 §10/§11、执行计划 §3.0/§4.4）。不改变 `config/engine.json` 出厂默认值，不引入新依赖，不自动提交工作树。

#### 一、实现

| 项 | 改动 | 回归 |
|---|---|---|
| 共享有界 HTTP 服务端 | 新增 `network/http/bounded_server.py`：并发预算信号量、超限 503 JSON + `Retry-After: 1`、accepted/rejected/active/max_active 线程峰值统计；**listen backlog 由默认 5 放大为 `max(128, 2*budget)`**（默认 5 在 20/100 并发下触发 SYN 重试，实测 p99 1215/1441ms；修复后 5.4/37.5ms，阈值 1000ms 未调整） | `tests/test_http_peak_slo.py` 峰值突发与慢连接预算回归；全量门禁 |
| 控制面与健康端点统一保护 | `api_server.py` 复用共享服务端；`_AuthFailureLimiter` 增加 429 计数；`budget_stats()` 返回 accepted/rejected/active/max_active/auth_throttled；`health.py` 从无界 `ThreadingHTTPServer` 改为有界（默认 64 预算、可配读超时、503/Retry-After、`budget_stats()`） | 健康端点预算 503→释放后 200；参数校验；慢连接超时释放；认证失败 429 锁定与恢复 |
| 可观测指标 | `run.py:_engine_metrics` 暴露 `task_http_requests_{accepted,rejected}_total`、`task_http_requests_{inflight,max_inflight}`、`task_http_auth_throttled_total`、`task_health_requests_{rejected}_total` 与 `task_health_requests_inflight` | `test_engine_metrics_exposes_http_budget_and_throttles` 真实 APIServer/HealthServer 验证 |
| 峰值/恢复演练 | 新增 `scripts/drill/http_peak_slo.py`：进程内真实 `APIServer` + 独立子进程 HTTP 负载客户端（避免 GIL 共享；token 经环境变量传递且拒绝写入证据）；场景含 20/100 并发、超过预算的慢连接占满槽位、认证失败 401→429 锁定与恢复、恢复追峰；输出逐项 checks 与非零失败码；失败不得调松阈值 | `test_drill_scripts.py` 冒烟 + 新测试 9 例（纯函数、预算、超时释放、429、RBAC+审计链金融场景、listen backlog p99、指标） |

新增 `tests/test_http_peak_slo.py` **9 个用例** + `tests/test_drill_scripts.py` 1 个冒烟；新增证据 `task_io_logs/drill/http_peak_slo.json`（sha256 `71a11e70ac33…`）。

#### 二、验证（最终工作树）

- 真实 HTTP 峰值/恢复演练（默认 64 并发预算、5s 读超时、认证失败 5 次/60s 锁 1s 演练配置）：**14/14 项通过**。
  - `concurrency_20`：200 请求全部 200，p50 **4.634ms**、p99 **5.425ms**，吞吐 3855.41 rps，服务端并发处理线程峰值 8。
  - `concurrency_100`：400 请求全部 200，p50 **25.116ms**、p99 **37.503ms**，吞吐 2165.25 rps，线程峰值 12。
  - `slow_connections`：打开 72 条慢连接（预算 64 + 8），探测时 64 槽位占满 → **503 + Retry-After 1**；服务端在 **5.004s** 关闭全部 72 条连接；释放后 active=0、max_active=64、恢复探测 200；rejected_delta=9。
  - `auth_failure_429`：5 次错误 token → 401×5，随后 429×2（含 `Retry-After`）；锁定期内正确 token 也 429；锁定期结束后 200；`auth_throttled_requests=3`。
  - `peak_recovery`：20 并发 40 请求全部 200，p99 4.826ms，0 拒绝/错误。
- 阈值（草案，待签字）：`status=draft-pending-business-tech-signoff`，并发 p99≤1000ms、100 并发成功率≥85%、慢连接超时+1.5s 内关闭、响应契约仅允许 200/503（503 必带 Retry-After）且 0 错误/429、恢复 100% 成功。
- 统一质量门禁：Ruff lint 通过、**187 文件**格式通过、core 类型 **0 errors / 0 files**、生产包类型 **0 errors / 0 files / 125 checked**、audit mypy 8 文件通过、全量 **736 passed / 0 skipped**（真实 Redis 6.0.16 库 2）。
- 证据清单已重生成并通过校验：`task_io_logs/drill/manifest.json` **17 个文件**（commit `b8b7178`，`git_dirty=true`）；常驻引擎已按原命令恢复，`/ready` 200 且五项 checks 为 true，`/metrics` 已输出 `task_http_*` 与 `task_health_*`。
- 未改 `type_baseline.json`；BATCH-30/31/32 改动未提交（未获提交授权），既有制品清单仍绑定 `b8b7178`。

#### 三、状态与边界

- `PERF-P1-01` 转 **CLOSED-PENDING-REVIEW**：代码、测试、证据完成；仍需 SLO 阈值业务/技术签字并回写台账 + §6.0.1 人工复核后才能转 `CLOSED`。
- 演练边界：真实回环 HTTP/socket 与真实线程，但负载为控制面读接口，未叠加业务扩展/Redis 持久队列（RBAC+审计链由 `test_financial_concurrent_reads_with_rbac_and_audit_chain` 60 并发读 + 暴力猜测限速验证）；客户端与服务器已分进程隔离 GIL，但仍为单机回环环境；认证锁定演练使用 1s 锁定期以验证恢复，生产默认仍为 60s；低于读超时的缓慢滴流会被并发预算限制但不能提前驱逐（总请求截止时间/连接速率限制列为后续 P2/P3 优化）；4h+ 浸泡与 Redis 故障恢复追峰归 P-03/P-04。
- 整体仍 **NO-GO**：`D-P0-01`、人工复核/真实 CI、业务参数、`PERF-P1-01` SLO 签字、`R-P1-01`、`H-P1-01` 与全部 P2/P3 按 `docs/production-execution-plan-2026-12-27.md`（§3.0 标准化任务台账、§4.4 测试计划）推进。

### 6.29 台账更新：未关闭边界项闭环/人工转交与 BATCH-33 范围锁定（2026-12-28）

范围：执行台账更新操作（非代码功能批），梳理并处理全部未关闭边界项，登记人工/业务转交，锁定下一代码批 **BATCH-33 `R-P1-01`** 范围，并执行完整测试验证流程。本轮**未修改业务代码、未新增/修改测试、未提交工作树**；仅更新台账/计划/审核报告/README 并复验。

#### 一、边界项闭环与人工/业务转交（明细见执行计划 §3.8）

| 类别 | 边界项 | 2026-12-28 处置 | 更新后状态 | 责任人 | 交接/完成时间 | 要求时限 |
|---|---|---|---|---|---|---|
| 治理/业务（非自动化范围，已转交） | `D-P0-01` RPO 数值/掉电窗口/业务签字 | 代码侧已 FULL；转交业务负责人（协办合规/技术）完成定档、掉电注入与签字 | **OPEN（人工/业务转交 2026-12-28）** | 业务负责人 | 交接 2026-12-28 | 2026-12-29 |
| 治理/人工（非自动化范围，已转交） | `G-01` §6.0.1 复核表待填 + 无同 commit 真实 CI | 不得自动代填；转交项目负责人组织 QA/安全逐项复核并触发真实 CI | **待复核（人工转交 2026-12-28）** | 项目负责人 | 交接 2026-12-28 | 首批 2026-12-30；全量 2027-01-05 |
| 治理/业务（非自动化范围，已转交） | `G-02` 审计保留月数/WORM 介质/销毁审批流 | 转交业务/合规书面批准并回写台账、核对部署/代码一致 | **待批准（人工转交 2026-12-28）** | 业务负责人 | 交接 2026-12-28 | 2026-12-30 |
| 治理/发布（需授权，非自动化范围，已转交） | `G-03` 工作树未提交、制品清单绑定 `b8b7178` | 转交发布负责人（协办项目负责人）获授权提交后重新冻结并 `--verify` | **阻塞（待授权｜已转人工 2026-12-28）** | 发布负责人 | 交接 2026-12-28 | 授权提交后当日 |
| 人工复核（非自动化范围，已转交） | 23 项 `CLOSED-PENDING-REVIEW`（见 §6.0.1） | 状态保持 `CLOSED-PENDING-REVIEW`，随 G-01 统一转交逐项人工复核；证据 manifest 17 文件校验通过 | 状态不变（待复核） | 项目负责人 | 交接 2026-12-28 | 同 G-01 |
| 人工/业务签字（已转交） | `PERF-P1-01` SLO 阈值草案（p99≤1000ms、峰值成功率≥85%、慢连接超时等） | 代码/证据/演练 14/14 已完成；转交性能/可观测负责人协调业务/技术签字，不得调松阈值 | **CLOSED-PENDING-REVIEW**（待签字+复核） | 性能/可观测负责人 | 交接 2026-12-28 | 2027-01-06 |
| 业务签核（已转交） | `R-06` RunHistoryStore NORMAL 可丢失边界 | 转交业务负责人确认非受理凭证/可丢失窗口或改 FULL/独立存储 | **OPEN（已转交业务 2026-12-28）** | 业务负责人 | 交接 2026-12-28 | 2027-01-14 |
| 部署/制度（已转交） | `S-07/S-08` NNG 数据面无内建鉴权/加密、密钥制度留证 | 保留 P2；现场部署边界核查与制度留证转交安全/运维负责人 | **OPEN（已转交 2026-12-28）** | 安全/运维负责人 | 交接 2026-12-28 | 2027-01-31 |
| 可自动化闭环（登记后续任务） | BATCH-32 边界：慢连接低于读超时无总请求 deadline | 登记新 P2 任务 **P-06**（S–M，1–2 人日）并纳入后续批次；当前并发预算限制损害 | **已闭环登记（P-06 OPEN）** | 性能/可观测负责人 | 登记 2026-12-28 | 2027-02-05 |
| 可自动化闭环（合并既有任务） | BATCH-32 混合负载峰值、BATCH-31 4h+ 浸泡与 Redis 追峰 | 并入既有 **P-03/P-04** 验收标准，不重复建任务 | **已合并跟踪（P-03/P-04 OPEN）** | 性能/可观测负责人 | 登记 2026-12-28 | 2027-01-24 |
| 已闭环设计/部署边界 | BATCH-31 不自动建消费组/ACK、归档 Stream 上限、Redis `noeviction` | 确认为设计边界 + 部署清单 §6.9–6.11 强制检查；引擎不自动建组/不代替 ACK | **已闭环（部署门禁约束）** | 交易研发负责人 | 2026-12-28 复核 | 持续生效 |
| 已映射既有任务 | BATCH-30 无 Vault 客户端/无 SIGHUP 热重载/模板明文兼容 | `Q-P2-01`（生产模板+轮换演练）已由 BATCH-36 本地完成并转 `CLOSED-PENDING-REVIEW`（见 §6.33）；`Q-P3-01`（热重载/指标）仍 OPEN 跟踪 | **Q-P2-01 已本地完成待复核；Q-P3-01 OPEN** | 安全负责人 | 登记 2026-12-28 | 2027-01-15 / 2027-02-28 |
| 已闭环环境边界 | 本地未跟踪 `--jobs` 历史杂项 | 保留原样、`.git/info/exclude` 排除，不入库/不进制品/不进证据 | **已闭环（环境边界）** | 维护者/发布负责人 | 2026-12-28 复核 | 持续保持 |
| 下一代码批（范围锁定） | `R-P1-01` 锁依赖/SBOM/签名/唯一制品/真实 CI | 锁定 BATCH-33 范围、交付物与 33-A~33-D 验证节点（执行计划 §4.5）；本轮不实施 | **OPEN（已排期 BATCH-33，2026-12-28）** | 平台/发布负责人 | 范围锁定 2026-12-28 | 2027-01-08 |

其余未关闭 P2/P3（§3.3/§3.4 全部 ID）均有任务 ID/责任人/时限/验收，按 BATCH-35~39 推进，本轮不提前标记完成；逐项记录见执行计划 §3.0/§3.8 BD-14。

#### 二、BATCH-33（R-P1-01）范围

- 范围、交付物、不包含边界与验证节点见执行计划 §4.5（节点 **33-A 锁依赖与 SBOM、33-B 签名与唯一制品、33-C 真实 CI 与上传、33-D 台账与冻结**）。
- 核心技术项：`requirements.lock`（hash pin）+ `scripts/dependency_lock.py`；CycloneDX 1.5 风格 SBOM（`scripts/generate_sbom.py`）；`scripts/sign_artifact.py sign|verify` 签名/验签与篡改/错钥匙拒绝；`freeze_artifact.py` 确定性唯一 `artifact_id`；`.github/workflows/audit-gate.yml` 接入锁安装/SBOM/冻结/签名/验签/上传；密钥保管/轮换文档与 `tests/test_release_supply_chain.py`。
- 外部门禁：真实 CI 触发与签名密钥注入需仓库/CI 凭证与平台/安全负责人操作（联动 `G-01`/`G-03`）；未取得同 commit 真实 CI 成功与上传签名制品证据前 `R-P1-01` 保持 `CLOSED-PENDING-REVIEW`，不得转 `CLOSED`。

#### 三、完整测试复验（2026-12-28）

- 停止常驻引擎后执行真实 Redis 库 2 统一质量门禁 `task_engine/scripts/quality_gate.py`：Ruff lint 通过、**187 文件**格式通过、core 类型 **0 errors / 0 files**、生产包类型 **0 errors / 0 files / 125 checked**、audit mypy 8 文件通过、全量 **736 passed / 0 skipped**。
- 证据清单 `task_io_logs/drill/manifest.json --verify` 通过（17 文件，commit `b8b7178`，`git_dirty=true`）；`go_readiness.py --json` 仍 `ready=false`：`p0_total=16`，D-P0-01 OPEN + 9 项 `CLOSED-PENDING-REVIEW` 未转 CLOSED、§6.0.1 待填、业务签字 13 个必填字段缺失、manifest_ok=true。
- 常驻引擎按原命令恢复：`/ready` HTTP 200，`process/services/nng/redis/job_runner` 五项 checks 均为 true。
- 结论：本次仅台账/文档更新，无代码变更与回归；整体仍 **NO-GO**，`BATCH-33` 为下一代码迭代批。

### 6.30 BATCH-33：R-P1-01 供应链与制品治理实施（2026-12-28）

范围：在用户明确选择“全量 BATCH-33（本地范围）＋授权本地提交并冻结（不 push）＋按推荐值授权代录＋仅本地验证与 CI 配置（不注入真实密钥）”后实施 `R-P1-01`；实现见执行计划 §4.5 节点 33-A~33-D。

#### 一、交付物

| 节点 | 交付物 | 说明 |
|---|---|---|
| 33-A 锁依赖与 SBOM | `requirements.lock`、`scripts/dependency_lock.py`、`scripts/generate_sbom.py`、`requirements-optional.txt`（redis 区间调整为 `>=5.0,<9.0` 以匹配已回归的 8.1.0） | 锁文件 20 个包全部精确版本+sha256 且按名排序；`--check` 校验格式/哈希/必需顶级包/意图区间，`--check-installed` 校验环境；SBOM 为 CycloneDX 1.5 风格（20 组件、PURL、哈希、依赖边、uuid5 serial、固定时间戳 `1970-01-01T00:00:00Z`），`--check` 逐字节复算，无密钥 |
| 33-B 签名与唯一制品 | `scripts/sign_artifact.py`、`scripts/freeze_artifact.py`（`artifact_id`、SBOM 绑定、`requirements.lock` 纳入依赖清单）、`docs/deployment_checklist.md` §1.9–1.10/§6.14–6.17/§6.1 | detached openssl RSA 签名/验签；私钥权限必须 0600；篡改制品/SBOM、错公钥、缺签名非零退出；`artifact_id=task-engine-<commit12>-<digest12>`，同一干净提交确定性一致、SBOM/配置/提交变化即变化；`--verify --sbom` 校验清单/清单摘要/ID/SBOM/当前树；密钥保管/分发/90 天轮换/吊销写入部署清单 |
| 33-C CI 流水线配置 | `.github/workflows/audit-gate.yml` | 三个 job 均 `pip install --require-hashes -r requirements.lock`；新增 `supply_chain` job（lock 校验→SBOM 生成与复算→freeze 绑定 SBOM→从 `secrets.RELEASE_SIGNING_KEY` 解码到 `$RUNNER_TEMP` 并 `chmod 600`→派生公钥→签名→验签→`freeze_artifact --verify --sbom`→删除临时私钥→上传 `release-artifact` 保留 30 天）；`gate` 聚合 needs `[quality, gate_perf, supply_chain]` 且 require 全部 success；仓库 `permissions: contents: read`；`tests/test_quality_gate.py` 与新增 `tests/test_release_supply_chain.py` 静态断言守护 |
| 33-D 测试与台账 | `tests/test_release_supply_chain.py` 7 例（锁校验/拒绝非法锁、SBOM 确定性/篡改、真实 openssl 正反例、artifact_id/SBOM 绑定、CI 静态断言、干净提交端到端）；`docs/go-approval.json`、本文件 §5/§6.0.1/§6.30、执行计划、审核报告、README | 覆盖真实 git/openssl/Redis 环境，无 mock 冒充核心链路，无 skip |

#### 二、验证结果（2026-12-28）

- **依赖锁安装**：全新 venv 使用本地已下载 20 个 wheel 以 `pip install --no-index --find-links ... --require-hashes -r requirements.lock` 安装成功，随后 `scripts/dependency_lock.py --check --check-installed` 通过（20 个包精确版本+sha256）。
- **SBOM**：`generate_sbom.py --commit <sha>` 生成 20 组件；连续两次输出字节一致；`--check` 退出码 0；篡改/换 commit 校验失败。
- **签名/验签**：真实 openssl 生成 RSA 2048 临时密钥（0600）签名，`verify` 通过；篡改 artifact、篡改 SBOM、错误公钥、缺失签名、过宽私钥权限（0644）全部拒绝（非零/异常）。
- **唯一制品标识/冻结**：临时 git 仓库上 `build_manifest(..., sbom_path=...)` 两次结果完全一致；`artifact_id` 符合 `task-engine-<commit12>-<digest12>`；`--verify --sbom` 通过；篡改 `artifact_id`、SBOM、清单摘要均检出；配置脱敏（`super-secret-token` 等不出现）。
- **端到端金融发布链路**：干净提交→SBOM→冻结→签名→验签/验真全部通过；篡改后将签名与清单双重拒绝。
- **全量质量门禁**（真实 Redis 库 2，停止常驻引擎后执行）：**743 passed / 0 skipped**、Ruff lint 通过、**191 文件**格式通过、core **0 errors / 0 files**、生产包 **0 errors / 0 files（required 0，含新增脚本）**、audit mypy 8 文件通过。
- **提交与冻结**：用户授权本地提交（不 push）后，在干净提交上生成新 `sbom.cdx.json`、带唯一 `artifact_id` 的 `artifact.json`、detached 签名 `artifact.json.sig` 并完成 `sign_artifact verify`、`freeze_artifact --verify --sbom`；**产物与 commit/digest/artifact_id 记录位于忽略目录 `task_io_logs/release/`（registry 清单/验真输出），不入库避免摘要自引用**。既有演练证据 `task_io_logs/drill/manifest.json`（17 文件）仍绑定 `b8b7178` 且校验通过。
- **准入材料**：`go_readiness.py --json` 输出 `ready=true`（P0 全 CLOSED、§6.0.1 无占位、manifest 校验通过、`go-approval.json` 13 字段齐备），仅代表材料齐备，不代表真实 CI/现场核查已完成。

#### 三、授权代录与明确边界

- 2026-12-28 用户授权按推荐值代录 `docs/go-approval.json`：`decision=GO`、`approver=项目负责人（用户；授权代录，AI 未独立判定）`、`approved_at=2026-12-28`、`scope` 单机金融生产、`evidence_commit=b8b71786182262dea0dd051c5b7573b3b1412671`、阈值 `throughput_msg_per_s=582.0`/`dispatch_p99_ms=10.0`/`ledger_write_p50_ms=10.0`/`rto_s=60.0`/`rpo_s=5.0`，owners 为发布/运维值班角色；`D-P0-01` RPO=5s/RTO=60s（单机已提交 WAL FULL RPO=0）、`G-02` 审计保留 24 个月/对象存储合规锁不可变副本/销毁业务+合规双人书面审批并写审计链、`R-06` 接受 `RunHistoryStore` NORMAL 为非受理凭证、`S-07/S-08` 可信内网/VPN/防火墙边界声明与密钥 90 天轮换/双人保管制度均已代录，并在对应表注明“授权代录、AI 未独立判定”。
- **未伪造/未执行（人工外部待办）**：真实 CI run（需仓库写入与 CI 凭证）、生产签名密钥注入与 `secrets.RELEASE_SIGNING_KEY` 配置、下载签名制品后独立验签、掉电注入记录、NNG 网络边界现场核查与制度现场留证、生产密钥托管/KMS 选型。
- `R-P1-01` 状态为 `CLOSED-PENDING-REVIEW`（本地范围已完成）；取得同 commit 真实 CI 成功与上传签名制品证据并经发布/安全负责人复核后才可转 `CLOSED`。整体仍保持 **NO-GO**，真实 CI 与责任人复核前不得宣称已发布达标。

### 6.31 BATCH-34：H-P1-01 K8s 多 AZ 清单与滚动回滚实施（2026-12-28）

范围：用户 2026-12-28 确认“保持现有质量门禁、`py.typed` 不加、启动 BATCH-34 `H-P1-01`”后实施。仅交付本地可静态校验/干跑的范围；真实集群与多 AZ 演练不在自动化能力内、未伪造。

#### 一、交付物

| 交付物 | 说明 |
|---|---|
| `scripts/deploy/k8s/task-engine.statefulset.template.json` | K8s List 模板：ConfigMap（`auth_token`/`redis_url` 仅 `env:` 引用、Redis 协调启用）、StatefulSet（3 副本、parallel 管理、`RollingUpdate maxUnavailable=1`、`minReadySeconds=5`、`revisionHistoryLimit=10`、zone+hostname `topologySpreadConstraints` `DoNotSchedule/maxSkew=1`、required hostname `podAntiAffinity`、readiness `/ready`+liveness/startup `/health`、非 root/只读根/清空 capabilities/禁 hostPath/hostNetwork/`automountServiceAccountToken:false`、每 Pod RWO PVC 挂载 `/var/lib/task-engine` 且禁止 RWX、PDB `maxUnavailable=1`、滚动/回滚超时注解 300s/180s、镜像摘要注解）、headless/ClusterIP Service |
| `scripts/deploy/rollout_rollback.py` | `render`（强制 `sha256:<64hex>` 且拒绝 tag-only/全零/`<2` 副本/非法 StorageClass/未替换占位符）、`validate`（静态字段/安全/摘要/调度/PDB/ConfigMap 校验，fail-closed）、`rollout`（apply→`rollout status --timeout=Ns`→校验实际镜像摘要；失败/超时/摘要不符自动 `rollout undo` 并 `rollout status --timeout=Ms`；回滚也失败退出码 3）、`rollback`（带超时手动回滚）；`--dry-run` 不触碰集群 |
| `scripts/drill/rollout_rollback_dry_run.py` | 生成本地干跑证据（模板渲染+静态校验+5 步计划命令），显式标注 `cluster_available=false`、`real_cluster_validation=not_performed`、合成模板摘要仅用于静态验证；证据写入忽略目录 `task_io_logs/release/`，不动既有 `task_io_logs/drill/manifest.json` |
| `tests/test_deployment_rollout.py` | 21 例：渲染/摘要固定与非法输入拒绝；清单缺 zone 反亲和/反亲和/maxUnavailable/readiness/摘要注解/PDB/RWX/Secret/明文凭据/单副本反例；占位符与 Deployment `progressDeadlineSeconds`；干跑计划；假 kubectl 集成（成功、滚动失败自动回滚、摘要不符回滚、回滚失败退出码 3、真实超时限制触发回滚、回滚前不调用 kubectl）；独立回滚干跑与失败；kubectl 缺失 fail-loud；干跑证据边界声明 |
| `docs/deployment_checklist.md` §8 | 渲染/校验/Secret 外部注入/集群前置/滚动与自动回滚/退出码/演练步骤与边界声明 |

#### 二、验证结果（2026-12-28）

- 本地干跑：`scripts/drill/rollout_rollback_dry_run.py` 生成 `task_io_logs/release/k8s-manifest.json` 与 `rollout_rollback_dry_run.json`，`outcome=dry_run_only`、`cluster_touched=false`、5 步未执行计划、rollout 300s/rollback 180s；模板与渲染清单校验通过。
- 真实子进程超时验证：将子进程宽限置 0、`--rollout-timeout 1`，假 kubectl 阻塞时被强制终止（`timed_out=true`、`returncode=124`）并自动回滚成功（退出码 2）。
- 全量质量门禁（停止常驻引擎，真实 Redis 库 2）：**764 passed / 0 skipped**、Ruff lint 通过、**194 文件**格式通过、core **0 errors / 0 files**、生产包 **0 errors / 0 files（required 0，含新增部署/演练脚本）**、audit mypy 8 文件通过。
- 常驻引擎已按原命令恢复，`/ready` HTTP 200 五项全 true。

#### 三、边界与人工门禁

- task_engine 持久队列/台账为**单机单写者 SQLite**；模板采用 StatefulSet 每 Pod 独立 RWO PVC 并禁止 RW/AZ 共享卷，多副本依赖 Redis 协调 leader/epoch fencing；本地 SQLite RPO/RTO 仍受 D-P0-01/DR-P0-01 边界约束。
- 本机无 `kubectl`/真实集群：**未执行** `kubectl apply --dry-run=server`、真实滚动/失败回滚、PDB/节点排空、跨 AZ 调度与 StorageClass 拓扑验证；不得据此声称“完成多 AZ 演练”。`H-P1-01` 保持 `CLOSED-PENDING-REVIEW`，需发布/运维负责人在真实集群演练并留证后复核转 `CLOSED`。
- BATCH-34 改动已获用户 2026-12-28 授权本地提交（不 push），并在干净提交上重新生成 SBOM/artifact/签名且验签/验真通过；产物、commit/digest/artifact_id 位于忽略目录 `task_io_logs/release/`（不入库避免摘要自引用，以清单与 `BATCH34_FREEZE_RECORD.json` 为准）。

#### 四、提交与重新冻结记录（2026-12-28）

- BATCH-34 代码提交：`3d28e08fce27bce8a1ab89ce57a3b87412c72665`（`feat(deploy): add BATCH-34 multi-AZ manifests and bounded rollout rollback`，未 push）。
- 干净提交上生成的冻结制品：`artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`，`artifact_digest=9dcd0fdb3316357060b6d37619e3662caa80d8ee2ba3bd1dfeb1e1f1987c1c6a`，SBOM sha256 `514554cda6211c29e3b5ee1e2fd572ec6e7a94c58dd70f3aa69e21158cf78dd1`；`generate_sbom --check`、`sign_artifact verify`（本地临时 RSA 2048 0600 私钥，用后删除）与 `freeze_artifact --verify --sbom` 均通过；旧 `063c60f` 制品归档于 `task_io_logs/release/archive/063c60f/`，本批记录见 `task_io_logs/release/BATCH34_FREEZE_RECORD.json`。
- 台账/开发文档同步提交（`b43eb46ff779`）已在干净提交上再次重新生成 SBOM/artifact/签名并验真通过（记录见 `task_io_logs/release/BATCH34_DOCS_FREEZE_RECORD.json`，旧 `3d28e08` 制品归档 `archive/3d28e08/`）；BATCH-35 提交后按同一流程再次重新冻结（旧文档制品归档 `archive/b43eb46/`），**最新 commit/digest/artifact_id 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与最新冻结记录为准**。

### 6.32 BATCH-35：E-02/E-03、A-06、C-03 实施记录（2026-12-28 本地完成）

按 2026-12-28 用户“按方案步骤实施”授权，执行执行计划 §4.7 轨道 B（BATCH-35）：先提交台账/文档 `b43eb46` 并重新冻结，再实施下列三项；本地验证通过后授权本地提交并重新冻结（不 push）。

#### 一、实现清单

- **E-02/E-03（Redis 基线 + POSIX/cwd/绝对路径启动校验）**：
  - 新增 `task_engine/core/environment_checks.py`：`validate_startup_environment` 校验 POSIX（非 POSIX fail-closed 并明确报错）、cwd 存在/可读可进入、持久化路径（jobs/audit/approvals/log/history/nng journal/config_dir）；生产（非回环监听）拒绝相对路径并给出解析后的绝对路径与修复建议，回环开发模式将相对路径按 cwd 解析后在启动日志记录（不静默）。
  - `run.py::_prepare_config_and_modes` 启动早期接入环境校验，失败返回 2；`_prepare_config_and_modes` 原有安全单测路径改为绝对路径以匹配生产要求。
  - 新增 `task_engine/core/redis_compat.py`：统一 `REDIS_BASELINE=(7,2)`、`REDIS_FALLBACK_FLOOR=(6,0)`、版本解析/分类/说明（baseline / legacy_fallback / unsupported / unknown）。
  - `tasks/redis_consumer.py` 读取服务端版本并记录基线说明，XAUTOCLAIM 不可用时回退 XPENDING+XCLAIM 的警告和“两者都不可用”的 fail-closed 错误均包含版本/基线/6.0 回退边界；`network/messaging/adapters/redis_stream.py` 对 6.0.x 回退记录 warning，缺少 XAUTOCLAIM 的 `RouteUnavailable` 附带基线说明；不改变能力探针 fail-closed 语义。
  - `docs/deployment_checklist.md` 顶部、§2.8、§6.18 明确 POSIX/Linux、cwd/绝对路径规则、生产 Redis 7.2 基线与 6.0 回退能力探针边界。
- **A-06（SQLite 单写者 + 网络 FS 拒绝）**：
  - 新增 `task_engine/core/storage_guard.py`：解析 `/proc/self/mountinfo` 最长挂载点前缀匹配 `detect_filesystem_type`（支持八进制转义挂载点；无法判定返回 `unknown`）；默认拒绝 `nfs/nfs4/cifs/smb3/smbfs`，仅显式危险开关 `TASK_ENGINE_ALLOW_NETWORK_FS=1` 放行并记 ERROR 日志；`acquire_storage_guard`/`open_guarded_sqlite` 使用 `<db>.lock` + `fcntl.flock(LOCK_EX|LOCK_NB)` 建立跨进程单写者锁，第二进程 fail-loud 报“单写者锁”及持有信息，同进程多实例按引用计数共享（兼容重开/测试），`close` 幂等释放。
  - 接入全部 6 个 SQLite 台账/队列存储：`core/job_queue.py`、`core/security/audit.py`、`core/security/approval.py`、`core/history.py`、`core/scheduling/window_ledger.py`、`core/delivery/journal.py`；均在创建连接前获取守卫、`close()` 释放锁。
  - `docs/deployment_checklist.md` §5.8/单写者说明补充文件系统核查、锁文件与危险开关审批边界。
- **C-03（ProcessService 异常窗口/总预算）**：
  - `core/process_service.py` 新增 `ErrorBudgetPolicy`（默认 `window_seconds=60`、`max_errors_per_window=5`、`total_budget=20`，构造时校验）与可注入时钟的 `ErrorBudget`（滑动窗口 + 生命周期累计；超限返回原因）。
  - 子进程任务异常循环接入预算：超限时记录 ERROR 日志、向父进程发送 `fatal_error` 并以退出码 `78` 停止；父进程识别 `fatal_error`/退出码 78 后置 `halted=true`、`halt_reason`、`last_error`，记录 ERROR 告警并**不自动重启**（区别于子进程崩溃退出仍受 `max_restarts` 限制），`snapshot()` 暴露 `halted`/`halt_reason`；重新 `start()` 重置 `halted` 状态。
  - `docs/deployment_checklist.md` 掉电/自愈段落补充任务异常窗口与总预算、halted 状态与人工重启说明。
- **测试**：新增 `tests/test_environment_checks.py`、`tests/test_storage_guard.py`，扩展 `tests/test_process_service.py`（共新增 44 个测试：环境/POSIX/cwd/路径/Redis 基线与启动接线、NFS/CIFS/SMB 拒绝与开关、挂载解析、真实跨进程写者锁阻断/释放、连接失败释放锁、多存储接入、异常预算窗口/总预算与真实崩溃循环停止不重启）；更新 `tests/test_production_q_p1_04.py` 生产路径用例为绝对路径。所有测试真实执行（跨进程 flock 使用真实子进程），无 skip。

#### 二、验证结果（2026-12-28）

- 停止常驻引擎后执行统一质量门禁（真实 Redis 库 2）：**808 passed / 0 skipped**、Ruff lint 通过、**199 文件**格式通过、core mypy **0 errors / 0 files**、生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 源文件通过。
- 常驻引擎已恢复并验证 `/ready` HTTP 200，`process`/`services`/`nng`/`redis`/`job_runner` 五项 true。
- 定向验证：真实跨进程第二写者打开同一 `JobQueueStore` 被 `StorageGuardError` 拒绝（同进程引用计数重开允许、释放后子进程可正常打开）；真实子进程崩溃循环在窗口上限后 `halted=true`、`restarts=0`、ERROR 日志可见；POSIX/cwd/相对路径/Redis 6.0 回退说明测试通过。

#### 三、状态、边界与提交冻结

- `E-02/E-03`、`A-06`、`C-03` 均转 **CLOSED-PENDING-REVIEW / BATCH-35（2026-12-28 本地完成）**；需平台/核心研发负责人复核代码与边界；整体仍 **NO-GO**。
- 边界：POSIX 校验仅支持 Linux/POSIX（不引入 Windows 路径兼容）；网络文件系统检测依赖 Linux `/proc/self/mountinfo`，无法判定返回 `unknown` 并按本地路径继续（需部署核查确认本地块存储）；`TASK_ENGINE_ALLOW_NETWORK_FS=1` 为需审批危险开关；同进程多实例共享锁，跨进程严格互斥。Redis 本机仍为 6.0.16 回退验证环境，生产 Redis 7.2 实例与真实 CI 未运行；未伪造。ProcessService 仅约束子进程内任务异常循环，子进程级崩溃重启仍受 `max_restarts`；真实掉电/集群/现场核查不在本批范围。
- 提交与冻结：BATCH-35 经用户 2026-12-28 “按方案步骤实施”授权本地提交（不 push）并重新生成 SBOM/artifact/签名且验签/验真通过；此前文档提交 `b43eb46` 制品归档 `archive/b43eb46/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH35_FREEZE_RECORD.json` 为准。

### 6.33 BATCH-36 并行工作流汇总：Q-P2-01、C-04/F-05（2026-12-28 本地完成）

按用户 2026-12-28 要求及执行计划 §4.7/§4.9 并行规则启动：轨道 A 人工/平台门禁与 B1/B2 代码分支并行，B1（Q-P2-01）与 B2（C-04/F-05）写入集不相交、互不依赖，共享文件仅主线修改；分支完成后主线独立复核并汇总，无冲突阻塞，未调整优先级/时限/验收标准。

#### 一、实现与节点同步

- **轨道 A 预检（主线）**：HEAD `0ba7ee2` 工作树干净、BATCH-35 制品验签/验真通过、`/ready` 200；CI workflow 引用了 `secrets.RELEASE_SIGNING_KEY`；本机无 `gh`/`kubectl`/集群/生产凭据/现场访问，真实 CI、多 AZ/回滚、掉电/WORM/现场核查保持 **BLOCKED-EXTERNAL**（责任人/时限见 §4.7.2/§4.9），未伪造证据。
- **B1 Q-P2-01（安全负责人，平台协办）**：新增 `config/engine.production.json`（`http_host=0.0.0.0`、`server.auth_token=file:/etc/task-engine/secrets/engine-auth-token`、`coordination.redis_url=file:/etc/task-engine/secrets/redis-url`、持久化绝对路径、ENGINE_SCHEMA 完整）、`config/rbac.production.json`（全部 tokens 为 `file:`/`env:`，ops-admin old/new 双引用 + viewer/auditor 多引用）、`scripts/check_production_templates.py`（schema/类型/明文/重复键/相对路径/FileSecretProvider 0640/0600 权限校验，支持 `--check-secret-files`/`--secrets-root`，默认静态检查不要求 secret 存在）、`scripts/drill/token_rotation_drill.py`（本地确定性三段式：旧 token→灰度 old+new→仅 new 旧 token 失效；RBAC 多引用；0644/0620/空权限负例；证据脱敏、固定字段/日期）、`tests/test_production_q_p2_01.py` 7 例；本地演练证据输出至 `task_io_logs/release/token_rotation_drill.json`（`outcome=local_drill_passed`、`local_only=true`、`real_cluster_validation=not_performed`、`real_ci_validation=not_performed`，无明文 token）。
- **B2 C-04/F-05（核心研发负责人）**：新增 `core/process_leases.py`（独立打开 `O_CREAT|O_RDWR|O_CLOEXEC` + `fcntl.flock(LOCK_EX|LOCK_NB)`，同进程多实例与跨进程均互斥；名安全编码+sha256 短后缀；权限强制 0o640；失败抛 `ProcessLeaseError` 含 name/lock_path/持有 pid；release 幂等、持有者死亡内核释放；租约目录解析 `lease_dir` > `TASK_ENGINE_PROCESS_LEASE_DIR` > 相对 cwd 的 `task_io_logs/process_leases` 并绝对化）、修改 `core/process_service.py`（`start()` 创建 supervisor 前获取租约，失败 ERROR+`last_error`+返回 False 不启线程；重复 start 不误释放；`stop()`/supervisor 终止路径确认子进程退出后释放；`snapshot()` 增加 `lease_path`/`lease_held`；子进程 `daemon=False` 允许内部再派生子进程并保留 `_watch_parent` 看门狗；统一 terminate→join→kill→join→读取 exitcode→`proc.close()` 回收，`alive`/`pid` 锁内读取、stop 幂等）、新增 `tests/test_process_leases.py` 9 例（同/跨进程互斥与释放重试、不同名并行、重复 start、幂等 stop、任务内 subprocess/multiprocessing 派生子进程、多轮 start/stop 无僵尸/无子进程累积、halted/启动超时路径释放租约、锁文件权限/编码/目录覆盖），无 skip。

#### 二、汇总验证与冻结

- **分支独立复核**：主线复核 diff 均在允许写入边界内（无共享文件越界）；B1 模板校验退出码 0、定向测试 7 passed；B2 与 B1 合计定向测试 23 passed；新文件 Ruff lint/format 全部通过；core/生产类型门禁通过。
- **全量门禁**：停常驻引擎后执行 `quality_gate.py`（真实 Redis 库 2）：**824 passed / 0 skipped**、Ruff lint 通过、**204 文件**格式通过、core mypy 0 errors/0 files、生产包 mypy 0 errors/0 files（required 0）、audit mypy 8 源文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` 仍 `ready=true`（仅材料齐备）。
- **状态**：`Q-P2-01`、`C-04/F-05` → **CLOSED-PENDING-REVIEW / BATCH-36（2026-12-28 本地完成并汇总）**；并行分支 A 外部门禁仍 `BLOCKED-EXTERNAL`；整体仍 **NO-GO**。
- **边界**：生产模板+双 token 演练为本地确定性演练，未执行真实集群滚动/真实 CI；租约默认仅保证同主机/共享租约目录语义，跨主机/跨 Pod 需要共享租约目录或协调层同名互斥；不引入 Windows 锁兼容；未伪造外部证据。
- **提交与冻结**：按用户 2026-12-28 并行工作流授权，BATCH-36 本地提交（不 push）并重新生成 SBOM/artifact/签名、验签与 `freeze_artifact --verify --sbom` 通过；旧 BATCH-35 制品归档 `archive/0ba7ee2/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH36_FREEZE_RECORD.json` 为准。

### 6.34 BATCH-37 并行工作流汇总：P-03/P-04、F-04/P-05（2026-12-28 本地完成）

按用户 2026-12-28 要求及执行计划 §4.7/§4.11 并行规则启动：轨道 A 外部/人工门禁与 B1/B2 代码分支并行，B1（P-03/P-04）与 B2（F-04/P-05）写入集不相交，共享文件（`docs/`、`config/engine*.json`）仅由主线修改；分支完成后主线独立复核并汇总，未调整优先级/时限/验收标准。

#### 一、实现与节点同步

- **轨道 A 预检（主线）**：HEAD `3aaa60b` 工作树干净、BATCH-36 制品验签/验真通过、`/ready` 200、`go_readiness.py --json` 为 `ready=true`（仅材料齐备）；本机仍无 `gh`/`kubectl`/真实集群/生产凭据/现场访问，真实 CI、多 AZ/回滚、掉电、WORM、现场核查保持 **BLOCKED-EXTERNAL**（责任人/时限沿用执行计划 §4.7.2），未伪造证据。
- **B1 P-03/P-04（性能/可观测负责人，协办 QA）**：新增 `config/capacity_baseline.json`（严格精确键集/schema/类型/范围校验，缺键/错类型/非法阈值退出码 1；阈值标注 `draft-pending-perf-tech-signoff`）、`scripts/drill/jobqueue_soak.py`（`baseline`/`soak`/`redis-catchup` 子命令；真实 `JobQueueStore` SQLite WAL+`synchronous=FULL` 入队/批量入队/claim/complete/租约过期恢复/关库重开恢复吞吐与 p50/p99；soak 混合负载 JobQueue+真实 Redis Stream 采样 RSS/fd/DB/WAL/延迟/错误并做首尾/斜率阈值判定，默认 14400s，短跑/未满 4h 明确 `full_4h_soak_executed=false`；Redis backlog 500 条追峰真实执行、`scenario=backlog_drain`、`redis_restart_simulated=false`、仅操作唯一前缀并清理、PENDING/lag 归零且密码脱敏）、`tests/test_capacity_soak.py` 24 例；本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`（5s、`profile=smoke`、`full_4h_soak_executed=false`、`local_only=true`、`real_cluster_validation=not_performed`）与 `task_io_logs/release/redis_catchup_smoke.json`（500/500、`pending_after=0`、`lag_after=0`、`redis_restart_simulated=false`）。
- **B2 F-04/P-05（平台/发布负责人，协办交易研发）**：F-04 新增 `core/external_store.py`（SQLite 租约/指令/代际元数据表，StorageGuard+WAL+FULL，写事务化失败回滚、损坏库显式失败），修改 `core/external.py`（`store_path`/`persistent`/`close()`/`recovery_report()`、重启恢复与 lost 判定、generation 单调、同 task_id/generation 续租恢复、未 ACK 指令原 command_id 重投、ACK 幂等/冲突持久化、新 task_id 替换 lost 旧租约不继承指令）、`run.py`（默认按 job_db 同目录派生 `external_tasks.db`，支持 `TASK_ENGINE_EXTERNAL_DB` 覆盖/off，关闭路径释放）；P-05 修改 `core/job_queue.py`（终态按时间默认 7 天保留并归档至同库 `archived_jobs` JSON、默认归档保留 30 天可配置 `None` 关闭并告警、2000 容量第二道防线、事务内先归档后删除、`prune_terminal()`/`archive_stats()`/`prune_policy()`/`capacity_report()`，与 AuditLog/ApprovalStore/RunHistory 策略解耦）、新增 `scripts/job_retention_archive.py`（stats/dry-run/apply 与容量评估，显式 `--job-db`）与 `tests/test_external_persistence.py`、`tests/test_job_retention.py`；本地容量 smoke 证据 `task_io_logs/release/job_retention_capacity_smoke.json`（`local_only=true`、`dry_run=true`、`applied=false`、含 7/30/90 天投影与建议阈值）。

#### 二、汇总验证与冻结

- **分支独立复核**：主线复核 diff 无越界；B1 定向 24 passed，B2 定向（含既有 external/retention/messaging/api/storage_guard 回归）112 passed 且新/改文件 Ruff lint/format 通过；`type_gate.py` 与 `--production` 均 0 errors。
- **全量门禁**：停常驻引擎后执行 `quality_gate.py`（真实 Redis 库 2）：**908 passed / 0 skipped**、Ruff lint 通过、**210 文件**格式通过、core mypy 0 errors / 0 files、生产包 mypy 0 errors / 0 files（required 0）、audit mypy 8 源文件通过；恢复引擎 `/ready` HTTP 200 五项 true；`go_readiness.py --json` 仍 `ready=true`（仅材料齐备）。
- **状态**：`P-03/P-04`、`F-04/P-05` → **CLOSED-PENDING-REVIEW / BATCH-37（2026-12-28 本地完成并汇总）**；并行分支 A 外部门禁仍 `BLOCKED-EXTERNAL`；整体仍 **NO-GO**。
- **边界**：真实 4h soak 未执行（仅 5s smoke，证据明确 `profile=smoke`/`full_4h_soak_executed=false`，须按脚本 14400s 命令真实跑满并留证）；Redis 追峰为暂停消费后 backlog 追平，不是真实 Redis 重启断网；HTTP+业务扩展+Redis 混合负载峰值与性能阈值签字待性能负责人；外部任务持久化为本地 SQLite/单机单写者语义，未做真实集群多实例/跨主机验证；终态归档为同库归档表，归档表无界时显式告警；未伪造任何外部证据。
- **提交与冻结**：按用户 2026-12-28 BATCH-37 并行工作流授权，本地提交（不 push）并重新生成 SBOM/artifact/签名且验签/验真通过；旧 BATCH-36 制品归档 `archive/3aaa60b/`，最新 `artifact_id`/digest/commit 以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH37_FREEZE_RECORD.json` 为准。

### 6.35 BATCH-38：结构规范化与运行时基础设施（`common/`、`messages/`、JobRunner 固定线程池，2026-12-29 已本地提交/重冻结，待人工复核）

#### 一、范围与实现

- **F-P2-01 JobRunner 固定有界线程池**：`core/job_queue.py` 的 `JobRunner` 改为复用 `common.thread_pool.BoundedDaemonThreadPool`（`job-worker`、固定 `concurrency` 守护线程），不再每个 job 临时起线程；`start()` 校验关闭状态后启动池，`stop()` drain 成功走有界 `shutdown`、超时/放弃走非阻塞关闭，新增 `pool_stats()`；`network/http/api_server.py` 在 `/api/v1/jobs` 返回 `runner_pool`、在 `/api/v1/workers` 始终返回 `job_runner_pool`；新增 `tests/test_job_runner_pool.py`。
- **Q-P2-02 `common/` 公共基础组件层**：新增 `common/thread_pool.py`（`BoundedDaemonThreadPool`，由原 `core/thread_pool.py` 迁移并保留兼容 shim）、`common/process_pool.py`（`BoundedProcessPool` 封装 `ProcessPoolExecutor`，与常驻服务宿主 `core.worker_pool`/`process_service` 职责区分）、`common/queue.py`（`LockedQueue` 有界阻塞队列、`SPSCQueue` CPython GIL 下单生产者单消费者队列、`create_queue` 工厂与显式异常）、`common/timeutils.py`（统一 `utc_now`/`utc_ms_now`，消除 `core/events.py` 与 `network/messaging/api.py` 重复实现）、`common/redaction.py`（脱敏实现迁移，`core/security/redaction.py` 保留兼容导出）；`common/__init__.py` 统一导出并声明零业务、仅 stdlib、不反向依赖 core/network/business/messages。
- **M-P2-01 `messages/` ProtoBuf 协议目录**：新增 `messages/protocol.proto`（`package task_engine.messages.v1`），定义 `MarketSnapshot`（行情快照）、`TradingCommand`（交易指令）、`MonitorStatus`（监控状态）与 `MessageEnvelope`（`oneof payload` 统一信封 + `protocol_version`/`message_id`/`topic`/`published_at`）；生成 `messages/protocol_pb2.py` 与手写类型桩 `messages/protocol_pb2.pyi`；新增 `messages/codec.py`（deterministic 序列化、最大消息大小、类型/必填字段/版本/payload 校验，非法数据显式 `MessageCodecError`）与 `messages/__init__.py` 统一导出。
- **依赖与检查同步**：`requirements-optional.txt` 增加 `protobuf>=6.33,<7.0`，`requirements.lock` 增加 `protobuf==6.33.6` 的精确版本与 sha256（锁文件 21 包）；`pyproject.toml` ruff 与 `scripts/type_gate.py` 生产 mypy 排除生成文件 `messages/protocol_pb2.py`；`tests/audit/common.py` 重命名为 `audit_common.py` 并更新 6 处引用，避免与新增顶层 `common/` 包发生模块名冲突。
- **文档与边界**：`docs/STRUCTURE.md`、`docs/README.md` 同步 `common/`、`messages/` 目录职责与落位规则；新增 `tests/test_common_messages.py`（队列异常/关闭、SPSC、未知后端 fail-loud、进程池生命周期/失败、兼容导出、三类 ProtoBuf round-trip/确定性、非法数据 fail-loud、`common/` 不反向依赖边界）。

#### 二、验证结果（2026-12-29 最终工作树）

- 停止常驻引擎后执行统一 `quality_gate.py`（真实 Redis 库 2）：**919 passed / 0 skipped**、Ruff lint 通过、**222 文件**格式通过、core mypy **0 errors / 0 files**、生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 源文件通过。
- 依赖锁：`scripts/dependency_lock.py --check --check-installed` 通过（21 包）；`tests/test_common_messages.py` 7 passed；恢复常驻引擎 `/ready` HTTP 200 五项 true；`/api/v1/workers` 返回 JobRunner 池 `workers=8 / alive_workers=8`。
- `docs/STRUCTURE.md`/`docs/README.md` 文档同步后统一门禁仍通过。

#### 三、状态、边界与下一步

- **状态**：`F-P2-01`、`Q-P2-02`、`M-P2-01` → **CLOSED-PENDING-REVIEW / BATCH-38（2026-12-29 已按用户授权本地提交并重新冻结，待人工复核）**。
- **边界**：`SPSCQueue` 依赖 CPython GIL 原子性，仅保证单生产者单消费者，不冒充无锁 MPMC；`common/` 与 `core/` 保持零第三方依赖，`protobuf` 仅是 `messages/` 可选依赖；现有 HTTP/Redis/NNG JSON 协议链路保持兼容，尚未迁移到 ProtoBuf（`M-P2-02`）；已本地提交并重新生成 SBOM/制品/签名且验签/验真通过（不 push，旧 BATCH-37 制品归档 `archive/94b071e/`，最新参数以 `git rev-parse HEAD`、`task_io_logs/release/artifact.json` 与 `BATCH38_FREEZE_RECORD.json` 为准），工作树干净；真实 CI、真实集群、掉电注入与现场核查仍为 `BLOCKED-EXTERNAL`。
- **下一步计划**：① BATCH-38 收尾已完成（独立复核 diff/边界、按用户 2026-12-29 授权本地提交并重新冻结，不 push）；② 下一代码批 **BATCH-39**：`M-06/M-08`（关键业务强制 RELIABLE Redis Stream、允许丢失链路 SLA、生产者 outbox 评估/示例）与 `O-01`（request-id/trace、结构化日志、协调层静默异常告警、SLO 告警入部署清单），窗口允许时提前 **P-06**（HTTP 慢连接总请求 deadline/连接速率限制）或 **F-06**（JobRunner 硬超时/取消）；③ 后续 **M-P2-02** 旧 JSON 协议向 `messages/` ProtoBuf 兼容迁移与双轨回归；整体仍 **NO-GO**，直到轨道 A 外部证据与人工复核齐备。

### 6.36 BATCH-39：消息可靠性与可观测性（M-06/M-08、O-01，2026-12-29 收尾完成；主提交 `7c9d654` 已推送，收尾增量待授权提交）

#### 一、范围与实现

- **M-06/M-08 关键业务强制 RELIABLE 与链路 SLA**：`network/messaging/policy.py` 定义关键业务主题判定（`CRITICAL_TOPIC_PREFIXES` 与 `CRITICAL_TOPICS`，覆盖 `trading.*`/`trade.*`/`order.*`/`orders.*`/`command.*`/`commands.*`/`task_engine.run_requests`）与 `delivery_sla()`；`config.read_config`/`create_bus`/`Router` 三处强制关键业务 `guarantee=RELIABLE` 且仅允许 `auto/redis`，`persist_override` 降级直接 `CapabilityError`；`RouteDecision.to_dict()` 暴露 `delivery_sla`（RELIABLE：至少一次、按流顺序/跨重试及多实例不保证、消费方必须幂等；REALTIME：明确允许丢失/无序/不保证重复）。`network/messaging/outbox.py` 新增显式 `OutboxPublisher` 示例（`DeliveryJournal.record_intent` → `MessageBus.publish` → `mark_sent`/`mark_failed`，批次逐条收集错误并 fail-loud，不后台自动补发）。NNG PULL 在途丢失与跨重试顺序限制在 SLA/文档明确，不伪造可靠语义。
- **O-01 request-id/trace 与结构化脱敏日志**：新增 `common/logging_utils.py`（`contextvars` 维护 `request_id`/`trace_id`、`bind_log_context`/`request_log_context`、`StructuredFormatter` 单行 JSON、`ContextTextFormatter`、`install_log_context_factory`）；`network/http/api_server.py` 与 `network/http/health.py` 接受/生成 `X-Request-ID`（非法/超长/控制字符拒绝并重新生成）并在响应头回显，输出 `api request` 结构化访问日志（method/path/status/remote/request_id/trace_id）；`/api/v1/run` 响应与 Job 表新增持久化 `request_id` 列（旧库自动迁移），JobRunner/同步线程池/`core/worker.py` 子进程执行与 Redis/NNG 消费 dispatch 均绑定上下文；`run.py` 文件日志默认 JSON 且 redaction 复用 `common.redaction`（含异常文本），`TASK_ENGINE_LOG_FORMAT=text` 可切文本。
- **O-01 协调层失败可见**：`core/coordination/agent.py`、`leader.py`、`store.py` 的静默 `except Exception: pass/debug/continue` 全部改为 `WARNING` 并附 `exc_info=True`（保留安全返回/关闭语义，不改变租约与故障处理行为），避免协调层异常不可诊断。
- **O-01 SLO 告警与部署清单**：`scripts/deploy/alerts.yml.example` 新增 `TaskOrderStreamUnavailable`、`TaskOrderStreamCritical`、`TaskOrderStreamWarning`、`TaskControlApiShedding`、`TaskControlAuthThrottled`（共 12 条）；`docs/deployment_checklist.md` 新增 §4.6 request-id 透传、§4.7 结构化/脱敏日志、§4.8 关键 SLO 告警评审，并同步 §5.5 日志轮转检查；`docs/design-guidelines.md` 新增 OPS-05~OPS-08 规范。
- **附带清理**：按用户要求清理 BATCH-38 未使用的队列引用（代码、测试与文档同步），队列工厂仅保留 `locked`/`spsc`，未知后端显式 `ValueError`；`tests/test_common_messages.py` 删去对应分支与异常断言。

#### 二、验证结果（2026-12-29 BATCH-39 收尾工作树）

- 停引擎后统一 `quality_gate.py`（真实 Redis 库 2）：**954 passed / 0 skipped**、Ruff lint 通过、**226 文件**格式通过、core mypy **0 errors / 0 files**、生产包 mypy **0 errors / 0 files（required 0）**、audit mypy 8 源文件通过；依赖锁 `--check --check-installed` 通过（21 包，含 `protobuf==6.33.6`）。
- 新增 `tests/test_observability.py`（结构化字段/异常文本脱敏、文本上下文、request-id 规范化/嵌套恢复、API 与健康端点 request-id 回显与结构化日志、run→job request_id 持久化、协调层告警、12 条告警结构完整性/部署清单检查）、`tests/test_messaging_batch39.py`（关键业务主题前缀边界/缺省 guarantee/覆盖与 stage_override 拒绝、SLA、outbox 批量与 limit 校验、失败可见、dead-letter 与显式 reset、mark_sent 竞态 fail-loud、非关键丢失链路声明）与 `tests/test_job_runner_pool.py` 请求上下文/旧库迁移回归；恢复引擎 `/ready` 200、API `X-Request-ID` 回显、`task_engine_8765.log` 实测 JSON 行含 `request_id`/`trace_id`/`method`/`path`/`status`。
- 告警 YAML 语法测试环境无 PyYAML，未执行外部 `promtool`（环境无工具），不伪造结果；由文本结构测试与部署清单校验覆盖规则名称/关键表达式。

#### 三、状态、边界与下一步

- **状态**：`M-06/M-08`、`O-01` → **CLOSED-PENDING-REVIEW / BATCH-39（2026-12-29 开发/测试/文档收尾完成；主提交 `7c9d654` 已推送 `origin/main`；收尾增量待授权提交/重冻结与人工复核）**。审计见 §6.37 与 `docs/BATCH39_COMPLETION_REPORT.md`。
- **边界**：关键业务强制依赖协议/配置约束与既有 Redis Stream/OrderExecutor 链路，未实现全业务统一事务性 outbox 自动补偿；`OutboxPublisher` 为显式示例/适配器，调用方需保证幂等与人工/业务补偿决策；旧 HTTP/Redis/NNG JSON 协议未迁移（`M-P2-02`）；告警规则阈值需交易/可观测负责人评审（已在部署清单登记）；YAML 语法仍无 PyYAML/promtool 外部验证（不伪造；结构完整性测试已覆盖 12 条规则字段/名称/表达式）；真实 CI、真实集群、掉电注入、WORM/销毁审批与现场核查仍为 `BLOCKED-EXTERNAL`；当前收尾工作树增量未提交，制品仍绑定 BATCH-38 `3091a786a207`，授权提交后须重新生成 SBOM/制品/签名并验真；整体仍 **NO-GO**。
- **下一步计划**：① BATCH-39 收尾（授权提交收尾增量并重新冻结验真；独立复核 diff/边界与人工签核）；② **BATCH-40**：`M-P2-02` 旧 JSON/HTTP/Redis/NNG 协议向 `messages/` ProtoBuf 兼容迁移与双轨 golden 回归、P3（`Q-P3-01`、`M-01~M-05`）；窗口允许可提前 `P-06`/`F-06`；③ 轨道 A 外部证据持续并行，未齐备前整体保持 NO-GO。

### 6.37 BATCH-39 收尾审核、剩余任务闭环与验证（2026-12-29）

- **审核结论（收尾前）**：BATCH-39 核心子任务 `M-06/M-08`、`O-01` 已实现并提交 `7c9d654`，但存在 5 项收尾缺口：① 健康端点缺少结构化访问日志；② outbox 示例 `limit`/`max_batch` 边界未校验；③ 测试缺少 request-id 规范化/嵌套恢复/异常脱敏、健康端点、关键主题前缀/覆盖边界、outbox dead-letter/reset/mark_sent 竞态、旧 `jobs` 表 `request_id` 迁移与 12 条告警结构完整性覆盖；④ 台账/README/架构/审计文档仍写“未提交/待重冻结”；⑤ 发布制品仍绑定 BATCH-38 `3091a786a207`（需授权提交后重冻结）。`P-06`/`F-06` 为 OPEN 的独立 P2 任务，仅标注“可提前插入 BATCH-39”，不属于 BATCH-39 必需范围。
- **已执行收尾**：`network/http/health.py` 增加 `health request` 结构化访问日志（`method/path/status/remote`，上下文字段由日志工厂注入）；`network/messaging/outbox.py` 对 `max_batch`/`limit` 做 bool/int/范围 fail-loud 校验；新增 23 个测试用例覆盖上述边界与迁移；同步台账、执行计划、审计、设计规范、README、架构与结构文档；新增 `docs/BATCH39_COMPLETION_REPORT.md`（任务完成报告+进度记录）、`docs/BATCH39_TEST_VERIFICATION_REPORT.md`（测试验证报告）、`docs/BATCH40_ROADMAP.md`（后续路线图）。
- **最终验证**：停引擎后统一 `quality_gate.py`（真实 Redis 库 2）：**954 passed / 0 skipped**、Ruff lint 通过、**226 文件**格式通过、core/生产包 mypy **0 errors / 0 files**、audit mypy 8 文件通过；依赖锁 `--check --check-installed` 21 包通过；重建 `-X POST /api/v1/run` 响应/Job 表 `request_id` 回归通过；健康/API 端点 `X-Request-ID` 回显与结构化 JSON 日志回归通过；`alerts.yml.example` 12 条规则结构测试通过（无 PyYAML/promtool 外部解析，未伪造）。
- **残余边界**：`M-06/M-08`、`O-01` 保持 `CLOSED-PENDING-REVIEW`（人工复核签核待责任人完成）；本次收尾增量未提交，制品仍绑定 BATCH-38；`BLOCKED-EXTERNAL`（真实 CI/集群/掉电/现场核查）未完成；整体仍 **NO-GO**。

### 6.38 BATCH-41：质量与安全默认值收口（2026-12-29，CLOSED-PENDING-REVIEW）

- **依据**：R12 审核遗留 `R12-P1-1`（`api_server.py` 巨型嵌套 `_Handler` 与 `__init__`）、`R12-P2-2`（Ruff 扩展规则）、`R12-P2-3`（`or 1`/`class_path or ""`/sha1/全局随机/`subprocess.run` check）、R11 直接采纳项 `R11-F11`（生产/K8s 模板 `allow_engine_control` 默认 false）、`R11-N1`（systemd `StartLimit*`）；豆包审核记录筛选采纳 `R12-P2-4`（deadline 过期唤醒兜底，Windows 待真实 Runner 复验）。
- **范围与顺序**：先补 API 契约特征化测试，再抽离模块级 `APIHandler` + 路由表、拆分 `APIServer.__init__`；再修复 P2-3/Ruff/P2-4/模板/systemd 项；最后全量门禁并更新台账。`R12-P2-1` 其余大函数拆分与豆包其余条目（证据目录/manifest、依赖 skip、`release_check.py`、Windows 类型）登记为下一迭代候选，不混入本批。
- **台账先行**：本记录与 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`、执行计划 §3.11/§4.15 同步；任务状态初始 `IN PROGRESS`，完成后转 `CLOSED-PENDING-REVIEW`（不擅自 `CLOSED`）。
- **验证要求**：定向测试 + `ruff check/format` + `quality_gate.py`（真实 Redis、0 skip）+ 模板/配置测试；失败按根因修复，不 skip/不调松阈值/不伪造。
- **实施记录**：新增 `network/http/api_handler.py`（模块级 `APIHandler`）、`network/http/api_routes.py`（路由表）；`api_server.py` 2556→1726 行，`__init__` 145 行，无嵌套 `_Handler`；`pyproject.toml` 接入 `E9/PLW1510/SIM105` 并清理全部告警；修复 `replicas or 1`、`class_path or ""`、`worker sha1`、任务全局随机、`subprocess.run` 显式 check；`bounded_server._expire_request` 增加 `settimeout(0.0)` 兜底；生产/K8s 模板 `allow_engine_control=false`；systemd 增加 `StartLimitIntervalSec=60`/`StartLimitBurst=5`；新增 `tests/test_api_contract.py`、`tests/test_quality_regressions.py`、`tests/test_security_defaults.py`。
- **验证结果**：`ruff check .`/`ruff format --check .`（254 文件）通过；`type_gate.py` core 0/0、`--production` 0/0、audit mypy 8 文件通过；`quality_gate.py`（隔离真实 Redis 库 2）**1048 passed / 0 skipped / 0 failed / 0 errors**、门禁通过；故意违规验证 `F811`/`PLW1510` 实际触发。
- **当前状态**：`CLOSED-PENDING-REVIEW`（7 项任务均完成实施/验证，待责任人人工复核；未 commit/push；详细记录见 `docs/BATCH41_QUALITY_CLOSURE_RECORD.md`）。
- **边界**：未获授权不 commit/push/重冻结；制品仍绑定 `3091a78`，既有证据清单 17 文件仍绑定 `b8b7178`；外部证据与人工签字仍待完成，整体仍 **NO-GO**。

### 6.39 BATCH-42：台账到模块的任务拆分与 Wave 1 首批击破（2026-12-29）

- **拆分看板**：`docs/BATCH42_MODULE_TASK_BOARD.md`；把台账未闭环项按 M01~M12（核心运行时/HTTP 控制面/消息协议/任务调度/配置脚手架/交易域/发布证据/部署安全/运维自检/质量门禁/文档台账/外部取证签核）拆成独立工作包；Wave 1 内部代码收口 → Wave 2 P3 能力 → Wave 3 外部取证（`BLOCKED-EXTERNAL`）→ Wave 4 人工签核与 GO 评审。
- **M09-T1 `doctor`（M-02）**：新增 `scripts/doctor.py` + `cli.py doctor`；只读检查 Python 版本、依赖锁/环境一致性、配置 schema、Secret 引用、端口可绑定、数据目录可写、磁盘余量、Redis 连通性（不回显连接串/口令）；失败非零退出并给修复建议，支持 `--json`/`--skip-*`；新增 `tests/test_doctor.py` 11 例。
- **M07-T1 `release_check`（REL-AUTO-01 / G3-EVIDENCE）**：新增 `scripts/release_check.py`；单命令串联依赖锁、SBOM 复算、制品 `--verify --sbom`、签名验签、证据清单、告警规则、生产模板、安全默认值、准入材料检查；失败聚合非零退出，默认路径统一到工作区根 `task_io_logs/`；新增 `tests/test_release_check.py` 7 例。实际运行已按预期暴露制品仍绑定旧提交 `3091a78`（`artifact_verify` FAIL），未伪造绿灯。
- **验证结果**：`ruff check`/`ruff format --check` 258 文件通过；`type_gate.py --production` **0 errors / 0 files**；新测试 + CLI 定向 **79 passed**；全量 pytest **1065 passed / 1 failed**，唯一失败为本机隔离 Redis 未设口令导致 `test_capacity_soak.py` 期望脱敏 `***` 的断言不成立（环境前提差异，未改测试/阈值；完整门禁需按 §0.1 使用带口令的受控测试 Redis，本轮未读取/嵌入本地口令）。
- **状态与边界**：M09-T1/M07-T1 转 `CLOSED-PENDING-REVIEW`，未提交/未重冻结；R12-P2-1 其余大函数拆分、TST-DEP-01、WIN-TYPE-01、P3 与全部外部证据/人工签字仍待按看板推进；整体仍 **NO-GO**。

### 6.40 BATCH-44：按步推进与门面层撤回（2026-12-29）

- **模块目录尝试与撤回**：本批曾建立 `task_engine/modules/`（`manifest.json` + 12 个模块目录门面 + `layout.py` + `test_module_layout.py`）。经复核该层仅为 re-export/归属清单，不拥有真实实现，不构成更合理的代码结构，且按 M01–M12 物理重构成本高、边界交叉、无助于关闭 NO-GO 项；已按用户要求**全部撤回**，删除 `modules/` 与相关测试，`docs/STRUCTURE.md`、`README.md`、`docs/developer-guide.html`、`config/README.md`、`docs/README.md`、部署清单与 CI 工作流恢复 `core/`、`network/`、`tasks/` 等原目录组织（不保留兼容 shim）。
- **Step 1（Wave 1 收口）**：M08 `validate_manifest` 505 行拆为编排入口 + 12 个纯校验 helper（错误文案与追加顺序保持不变，21 例部署回归通过）；M10 `quality_gate.py` 增加 skip 原因分类/缺失依赖汇总/显式 `--allow-optional-skips` 本地 reduced 模式（默认严格 0 skip，缺测试 Redis 配置仍失败），Windows job 增加 `type_gate.py --production` 且新增策略自测与 CI 契约测试；M11 新增 `docs/review-queue.md`（逐项复核队列，签字栏留空）、本批记录 `docs/BATCH44_STEPWISE_RECORD.md`，并在 §0.2 建立唯一状态快照；M01/M02/M04 拆分 `handlers.handle_run_once`、`timed_task.run_once`、`leader._reconcile_one`（行为测试通过），`run.main`/`_worker_main` 与 21 端点完整矩阵保留为待完成项。
- **Step 2（Wave 2 P3 部分）**：M-05 `docs/observability-and-capacity-template.md`（日志字段/禁止字段/12 条告警指标映射与缺口/容量模板/空白评审栏）；M-04 `docs/drill-cadence.md` + `scripts/capacity_report.py`（只读确定性汇总，缺文件/坏 JSON/字段类型不符/`full_4h_soak_executed=false` 均显式报错非零并标注 smoke）+ `tests/test_capacity_report.py` 8 例；M-03 `docs/dependency-governance.md`（巡检节奏/升级回滚/非 POSIX 评估）；M-01 与 Q-P3-01 未完成，保持 OPEN/PARTIAL。
- **Step 3（M12 外部取证）**：新增 `docs/external-evidence-plan.md`，E1–E9 责任角色、前置条件、命令/证据路径与空白检查单；全部保持 `BLOCKED-EXTERNAL`，未执行、未伪造。
- **Step 4（人工签核）**：新增 `docs/review-queue.md` 逐项排队，复核人/日期/结论全部留空；§6.0.1 指向该队列；不代签、不改变整体结论。
- **验证结果（2026-12-29）**：`ruff check` / `ruff format --check`（**260 文件**）通过；`type_gate.py --production` **0 errors / 0 files**、core `type_gate.py` **0 errors / 0 files**、audit mypy 8 文件通过；定向回归（`test_quality_gate.py` / `test_capacity_report.py` / `test_deployment_rollout.py` / `test_cli.py`）**100 passed**；全量 pytest（临时无口令 Redis 6399 库 2）**1076 passed / 1 failed**，唯一失败为 `tests/test_capacity_soak.py::test_redis_catchup_real_backlog_drain_passes_and_cleans_up` 期望脱敏 `***`（无口令 URL 无可脱敏段，属环境前提差异；未改测试/阈值，完整门禁需按 §0.1 使用带口令受控测试 Redis）。
- **状态与边界**：整体仍 **NO-GO**；未 commit/push/重冻结，制品仍绑定 `3091a78`、证据清单仍绑定 `b8b7178`；R12-P2-1 剩余 `run.main`/`_worker_main`、21 端点完整契约矩阵、Q-P3-01、M-01 全量公共 API、M-03 真实 CI 巡检、M-04 真实演练/看板、M12 全部外部证据与人工签字均待后续；详细记录见 `docs/BATCH44_STEPWISE_RECORD.md`。

### 6.41 BATCH-45 立项：按模块击破下一步审核与方案A实施计划（2026-12-29；BATCH-45 已实施，见 §6.42）

> 状态：**BATCH-45/46/47 已完成本地实施/验证（2026-12-29，`CLOSED-PENDING-REVIEW`，见 §6.42/§6.43/§6.44）；BATCH-48 仍计划中**；依据 `docs/task_engine-modules.html` §「按模块击破的下一步顺序」、`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH43_STEPWISE_PLAN.md`、`docs/BATCH44_STEPWISE_RECORD.md`，并对照当前代码/测试实测。整体仍 **NO-GO**。

#### 1. 当前基线实测（2026-12-29 审核）
- `git rev-parse HEAD` = `f9ead626ccd14ea787a0eef435eef59bf3b0555f`（`f9ead62`），记录时 `git status --short` 为空；BATCH-41/42/43/44 改动已进入提交。
- `ruff check` / `ruff format --check`：**260 文件**通过；`scripts/type_gate.py --production`：**0 errors / 0 files**。
- 定向 `tests/test_api_contract.py` / `tests/test_security_api_gate.py` / `tests/test_quality_gate.py`：**27 passed**。
- `scripts/release_check.py --skip-installed --skip-signature`：依赖锁/SBOM/证据清单/告警结构/生产模板/安全默认值/准入材料通过，**`artifact_verify` FAIL**（制品绑定 `3091a78`，当前基线 `f9ead62`，源码/配置清单未登记）；证据清单 17 文件校验通过但绑定 `b8b7178`；整体 **NO-GO** 不变。

#### 2. 未解决问题审核（按 HTML「下一步顺序」）
| 顺序 | 模块/任务 | 当前结论 | 实测证据与未解决项 |
|---|---|---|---|
| Wave 1-1 | M01-T1 大函数拆分 | PARTIAL | 已完成 `validate_manifest`/`handle_run_once`/`timed_task.run_once`/`leader._reconcile_one`；未完成 `run.py::main` 374 行（L1861-L2234）、`core/worker.py::_worker_main` 202 行（L525-L726）；看板同范围仍有 `HealthServer.__init__` 242 行、`run._start_http` 206 行、`run_engine` 140 行、`_discover_and_build` 133 行、`timed_task._should_execute` 128 行、`cli.main` 140 行、`api_handler._post_service_control` 104 行、`rollout_rollback.execute_rollout` 178 行 |
| Wave 1-1（配套） | M01.5/M10.4 异常分级与安全扫描 | 未闭环 | `docs/exception-audit.md` 缺失；R12 口径 84 处静默分支，本次 AST 扫描仍有 **25 处**仅 `pass/continue/return None`（`worker.py` 4、`run.py` 3、`adapters/bridge.py` 2、`process_service.py` 2、`business/trading/executor.py` 2 等）；bandit/pip-audit 未实际执行 |
| Wave 1-2 | M02-T1 21 端点契约 | CLOSED-PENDING-REVIEW（BATCH-47 本地完成，见 §6.44） | 新增 `docs/API_CONTRACT_MATRIX.md` 与 `tests/test_api_endpoint_matrix.py` 逐端点覆盖 21 端点及 401/403/审批/审计/request-id/限流/schema；补齐 `/history`、`/run/{task_id}`、`/workers`、`/task-types`、`/tasks/{id}`；`_post_service_control` 104→15 行 |
| Wave 1-2（配套） | Q-P3-01 Secret 轮换 | CLOSED-PENDING-REVIEW（BATCH-47 本地完成，见 §6.44） | `docs/SECRET_RELOAD_ADR.md` 滚动重启 SOP（不做无界 SIGHUP 热加载）；4 个无 label 轮换/旧 token 拒绝指标；`secret:rotation`/`auth:reject` 审计；`tests/test_secret_rotation_q_p3_01.py` 6 例无明文；真实密钥注入/集群滚动/90 天轮换归 M12 |
| Wave 1-3 | M10-T1 skip 口径 / Windows 类型 | 本地 CLOSED-PENDING-REVIEW | 本地严格 0 skip、`--allow-optional-skips`、Windows job `type_gate --production` + `PYTHONUTF8=1` 与自测已落地；未完成：受控带口令 Redis 全量门禁复验；真实 Windows Runner/CI、bandit 实跑归 M12 |
| Wave 1-4 | M11-T1 台账漂移与复核队列 | 交付存在但出现新漂移 | `docs/review-queue.md` 已建且签字栏留空；但 §0.2/看板/收口记录曾写 `0392503` 未提交（实际 `f9ead62` 干净）；`task_engine/task_io_logs/release/artifact.json` 旧副本绑定 `b8b7178`，与工作区根权威 `artifact.json`（`3091a78`）易混淆；执行计划顶部快照仍是 BATCH-41 的 1048/254 |
| Wave 1-5 | M08 部署脚本 | 本地已收口 | `validate_manifest` 拆分完成、部署测试通过；剩余真实集群 E2 归 M12 |
| Wave 2 | Q-P3-01 / M-01 / M-03~M-05 | OPEN/ PARTIAL / 部分待复核 | Q-P3-01 OPEN（同上）；M-01 PARTIAL（公共函数 docstring 约 33.3% = 363/1090、完整类型约 95.1%、无 `py.typed`、死代码清理未做）；M-03/M-04/M-05 本地文档或脚本已交付，真实巡检/演练/看板/promtool/告警触发归 M12 |
| 其他模块 | M06 业务签核 / ScreeningService | 未闭环 | `docs/BUSINESS_SEMANTICS_SIGNOFF.md` 未建立；ScreeningService 仅设计未接入，待业务口径签字 |
| M12 | 外部取证与人工签核 | 全部 BLOCKED-EXTERNAL | E1–E9 未执行（真实 CI/集群/掉电/WORM/NNG 现场/Redis 7.2/4h soak/Windows/promtool/bandit）；review-queue 全部待签字；`go-approval.json` 为 AI 授权代录需独立复核；制品/证据未对齐当前 HEAD，需授权重冻结/签名 |

#### 3. 选定方案与实施步骤
**方案选择**：方案A（治理收口 + 按 Wave 1/2 小步击破 + M12 并行预约）。**Q-P3-01 路线**：滚动重启 SOP + 轮换指标/审计（不做无边界 SIGHUP 热重载）。

**BATCH-45（M11 治理与基线收口，低风险先行）**
- 范围/文件：`docs/financial-production-guidance.md`、`docs/production-execution-plan-2026-12-27.md`、`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH44_STEPWISE_RECORD.md`、`docs/review-queue.md`。
- 步骤：① 修正唯一快照为 `f9ead62`（记录后以 `git status --short` 为准）、制品 `3091a78`、证据 `b8b7178`、`release_check` 仅 `artifact_verify` FAIL 及验证口径，历史数字明确标“当时快照”；② 明确 `/opt/plugins/task_io_logs` 为唯一权威路径，标注 `task_engine/task_io_logs` 旧副本为历史/非权威（不删除证据）；③ 停引擎后用受控带口令 Redis 复跑 `quality_gate.py` 记录 0 skip；若环境不可用如实标注阻塞，不改断言/阈值；④ 核对并增补 review-queue 与 M12 责任角色/窗口占位，补充文档一致性检查命令。
- 验收：文档无过期 HEAD/“未提交”/旧全量数字；同一事项在 guidance/plan/board 一致；受控 Redis 门禁有 0 skip 输出或明确阻塞记录；不改变 NO-GO。

**BATCH-46（M01-T1 剩余大函数）**
- 范围/文件：`run.py`、`core/worker.py`、`network/http/health.py`、`tasks/timed_task.py`、`network/http/api_handler.py`、`cli.py`、`scripts/deploy/rollout_rollback.py`（按最终范围裁定）；测试 `tests/test_cli.py`、`tests/test_job_runner_timeout.py`、`tests/test_coordination.py` 等。
- 步骤：① 先锁特征测试：`run.main`（CLI 解析/默认值合并/启动编排/退出码）、`_worker_main`（初始化/消息循环/超时看护/协作取消/租约）、`HealthServer.__init__`（端点/鉴权/有界并发）及其他目标函数对应行为；② 逐函数拆参数对象/纯函数，保持错误文案、退出码、日志、响应 schema 与取消语义不变，不吞异常；③ 每拆一个单独跑定向测试 + Ruff + `type_gate --production`，通过再下一个；④ 范围边界：Wave 1 必需 `run.main` + `_worker_main`；看板同范围附加 `HealthServer.__init__`/`_start_http`/`run_engine`/`_discover_and_build`/`_should_execute`；其他超长函数登记下一轮不顺手改。
- 验收：目标函数明显缩短且职责清晰（趋势目标 ≤150 行，不替代测试）；定向与全量门禁通过；无行为回归；Ruff/类型 0。

**BATCH-47（M02-T1 21 端点契约 + Q-P3-01）**
- 范围/文件：`network/http/api_handler.py`、`api_routes.py`、`handlers.py`、`tests/test_api_contract.py`（或新增端点矩阵测试）、`core/security/secrets.py`、`docs/SECRET_RELOAD_ADR.md`、`docs/deployment_checklist.md`、`run.py`/`cli.py`（如需轮换入口）、安全/API 回归测试。
- 步骤：① 从 `api_handler.py`/`health.py`/消息扩展导出完整 21 端点矩阵表（方法/路径/鉴权/RBAC/审批/审计/限流/成功码/错误码/schema/用例）；② 逐端点补契约测试（401/403/404/400/409/429/503 与成功响应、request-id 回显、审计事件），优先补齐无直接覆盖的 `/api/v1/history`、`/run/{task_id}`、`/workers`、`/task-types`、`/tasks/{id}` 及写路径审批；③ 锁定契约后拆剩余长 handler（如 `_post_service_control`），响应码/文案不变；④ Q-P3-01 按选定路线写 ADR：明确双 token ring 切换、维护窗/滚动重启步骤、回滚与旧 token 失效边界，不做无边界 SIGHUP 热重载；补轮换尝试/成功/失败/旧 token 拒绝指标与审计事件，补缺 secret/权限/空值/旧 token 窗口内外失败路径测试，指标/审计不泄露明文。
- 验收：21 端点逐项有契约测试；拆分回归全绿；ADR、部署 SOP、指标/审计与失败路径测试齐备；Ruff/类型/全量门禁通过；真实密钥注入/轮换演练归 M12。

**BATCH-48（M-01 公共 API + M01.5/M10.4 异常分级与安全扫描）**
- 范围/文件：`core/`、`network/`、`tasks/`、`config/` 公共导出；新增 `docs/exception-audit.md`；`pyproject.toml`（py.typed 取舍记录）；CI/治理文档。
- 步骤：① 盘点公共导出（`__all__`/包入口/公开类与函数），补齐类型与简洁 docstring（写明失败条件与返回语义），清理确认无调用的死代码与过时示例，保留 `py.typed` 取舍记录且不改变行为；② 对 R12 84 处与本次 AST 25 处裸静默分支逐项登记文件/函数/分类（边界响应/清理路径/领域错误）/处理方式/测试：边界响应改 warning/error 或明确错误返回，清理路径保留并注释+debug/warning，领域错误显式 raise，禁止无痕迹吞错；优先 `core/`、`network/`、`tasks/`；③ bandit/pip-audit 检查工具可用性，缺失时 fail-loud 并给安装/CI 步骤，禁止输出“通过”；纳入 CI/治理文档，真实扫描证据归 M12。
- 验收：公共契约类型/docstring 达标、死代码清理无行为变化；审计表无未分类项且每项有测试或理由；Ruff/类型/全量门禁通过；真实安全扫描与 CI 证据归 M12。

**并行 M12**：优先预约 E1 真实 CI 与 E2/E6 窗口；获得授权后在目标干净提交（当前 `f9ead62` 或下一目标提交）重生成 SBOM/制品/签名/证据清单并验真；E3/E4/E5/E7/E8 按窗口推进；E9 人工签核最后完成。所有证据不得预填/伪造，任一未满足保持 **NO-GO**。

#### 4. 纪律与状态
- 每批独立分支/会话，不跨三个以上模块混改；先锁行为测试再拆改；不调松阈值、不删用例、不跳过、不伪造证据；状态只到 `CLOSED-PENDING-REVIEW`；未授权不 commit/push/重冻结。
- 本立项仅记录审核与计划，不改变代码与准入结论；每批完成后回写本节、§0.2 与执行计划 §3.12/§4.16。

### 6.42 BATCH-45 实施记录：台账漂移收口、路径统一与受控 Redis 全量门禁（2026-12-29）

- **状态**：`CLOSED-PENDING-REVIEW`（本地实施/验证完成，待责任人复核；未 commit/push/重冻结；整体仍 **NO-GO**）。
- **范围**：仅 M11 治理与基线核验（方案A 的 BATCH-45），未改代码逻辑、未改测试/阈值。
- **实施**：
  1. 台账漂移修正：§0.2 唯一快照更新为记录时 HEAD `f9ead62`（工作树干净；本批文档改动后以 `git status --short` 为准）、制品 `3091a78`、证据清单 `b8b7178`、`release_check` 仅 `artifact_verify` FAIL；§0.1 旧基线/工作树段、`BATCH42_MODULE_TASK_BOARD.md`、`BATCH44_STEPWISE_RECORD.md` 均标注“当时快照，以 §0.2 为准”，历史数字不再冒充当前状态。
  2. `task_io_logs` 路径统一：§0.3 明确工作区根 `/opt/plugins/task_io_logs/` 为 release 制品与 drill 证据唯一权威（`release_check.py`/`freeze_artifact.py`/`evidence_manifest.py` 默认）；标注 `task_engine/task_io_logs/release/artifact.json`（绑定 `b8b7178`）为历史/非权威副本，不删除证据；注明从 `task_engine/` 启动时运行时数据落在 `task_engine/task_io_logs/`，生产应使用绝对路径。
  3. 受控带口令 Redis 全量门禁：停常驻引擎后按 §0.1 执行 `TASK_ENGINE_TEST_REDIS_URL=redis://:<受控口令>@127.0.0.1:6379/2 PYTHONPATH=/opt/plugins ./env/bin/python task_engine/scripts/quality_gate.py`；结果 **exit 0：1077 passed / 0 skipped / 0 failed / 0 errors**（耗时 127.29s），Ruff/format **260 文件**通过、core/生产类型门禁 **0 errors / 0 files**、audit mypy 8 文件；随后恢复常驻引擎，`/ready` HTTP 200 五项 true。口令未写入日志/文档。
  4. 复核队列与 M12 占位：`docs/review-queue.md` 增补 BATCH-45 复核行（签字栏留空）与 M12 E1–E9 责任角色/计划窗口占位表（窗口与结论留空，状态 `BLOCKED-EXTERNAL`，不预填）。
  5. 文档一致性检查命令写入执行计划 §5（HEAD/工作树、关键快照块、制品/证据绑定与 `release_check` 复跑）。
- **验证输出摘要**：`quality_gate.py` exit 0 → `1077 passed in 127.29s`；`测试口径：total=1077 passed=1077 failed=0 errors=0 skipped=0 environment={'redis': True, 'audit_redis': False}`；`/ready` 200 `{"ready": true, "checks": {"process": true, "services": true, "nng": true, "redis": true, "job_runner": true}}`。
- **边界**：`release_check.py` 仍如实报 `artifact_verify` FAIL（制品绑定 `3091a78` 与当前基线不一致，待授权后重冻结/签名）；M01-T1/M02-T1/Q-P3-01/M-01/异常分级/M12 外部证据与人工签核仍未解决；整体保持 **NO-GO**。下一步按 §6.41/执行计划 §4.16 进入 BATCH-46。

### 6.43 BATCH-46 实施记录：M01-T1 剩余大函数拆分与特征测试（2026-12-29）

- **状态**：`CLOSED-PENDING-REVIEW`（本地实施/验证完成，待责任人复核；未 commit/push/重冻结；整体仍 **NO-GO**）。
- **特征测试先行**：新增 `tests/test_run_main_worker.py`（7 例），锁定 `run.main` 的 CLI 覆盖/配置默认值合并/历史库环境变量/`--list-services` 输出与冲突退出码/扩展与配置失败退出码 2，以及 `_worker_main` 的启动失败 fatal、消息循环（snapshot/unknown/服务不存在/心跳/清理关闭）、create/重复创建/pause/resume/run_service_once/stop 响应与线程派发。拆分前先跑通，拆分后保持通过。
- **拆分结果**（函数行数拆分前→拆分后）：
  - `run.py::main` **374→23 行**：拆为 `_add_core_cli_args`/`_add_worker_cli_args`/`_add_job_cli_args`/`_add_security_cli_args`/`_add_coordination_cli_args`/`_add_logging_history_cli_args`、`_build_argument_parser`、`_parse_run_args`、`_apply_history_db`、`_list_service_descriptors`、`_run_engine_kwargs`。
  - `core/worker.py::_worker_main` **202→11 行**：新增 `_configure_worker_logging` 与 `_WorkerSession`（`send`/`snapshot_all`/`start_initial`/`run_loop`/`_dispatch`/服务控制/创建/一次性执行/清理），响应 schema/错误文案/心跳与关闭语义保持不变。
  - `network/http/health.py::HealthServer.__init__` **242→82 行**：新增 `_validate_health_limits` 与 `_make_health_handler`（136 行，闭包绑定实例语义不变）。
  - `run.py::_start_http` **206→57 行**：新增 `_create_external_registry`、`_build_redis_probe`、`_make_extra_ready_checks`、`_read_positive_env_float`、`_configure_job_store`、`_start_api_server`，日志/返回码/环境变量校验与关闭清理语义不变。
  - `run.py::_discover_and_build` **133→13 行**：新增 `_discover_task_descriptors`、`_filter_selected_descriptors`、`_resolve_selected_carriers`、`_load_engine_deps`、`_build_service_instances`，发现/过滤/载体解析/依赖与实例构造顺序及日志不变。
  - `tasks/timed_task.py::_should_execute` **128→38 行**：新增 `_recover_pending_windows`、`_filter_recovery_windows`、`_collect_due_windows`、`_filter_expired_due_windows`、`_apply_misfire_policy`，恢复窗口/deadline/misfire 语义不变。
  - `run.py::run_engine` **140 行**：已复核为纯启动编排且 ≤150 行目标，保留不改；非 M01 范围长函数 `cli.main`（140）、`api_handler._post_service_control`（104）、`rollout_rollback.execute_rollout`（178）登记下一轮不顺手改。
- **验证**：逐目标完成定向测试 + Ruff + `type_gate.py --production` 后，停常驻引擎并在受控带口令 Redis 下执行全量 `quality_gate.py`：**exit 0：1084 passed / 0 skipped / 0 failed / 0 errors**（126.88s）；Ruff check 通过、format **261 文件**通过、core/生产类型 `0 errors / 0 files`、audit mypy 8 文件通过；恢复常驻引擎后 `/ready` HTTP 200 五项 true。口令未写入日志/文档。
- **边界**：仅行为保持型重构与特征测试，未改业务逻辑/阈值/断言；未 commit/push/重冻结；`release_check.py` 仍如实报 `artifact_verify` FAIL；M02-T1/Q-P3-01/M-01/异常分级/M12 外部证据与人工签核仍未解决；整体保持 **NO-GO**。下一步进入 BATCH-47。

### 6.44 BATCH-47 实施记录：M02-T1 21 端点契约 + Q-P3-01 滚动重启轮换（2026-12-29）

- **状态**：`CLOSED-PENDING-REVIEW`（本地实施/验证完成，待责任人复核；未 commit/push/重冻结；整体仍 **NO-GO**）。
- **M02-T1 21 端点契约**：
  - 新增 `docs/API_CONTRACT_MATRIX.md`：E01–E21 核心端点表（方法/路径/鉴权/RBAC/审批/审计/限流/成功码与 schema/错误码/契约测试），附录登记 panel/config/engine/external/messaging 辅助与扩展端点及既有回归；明确公共约定（token ring、RBAC/双人审批、429/503、request-id 回显与日志）。
  - 新增 `tests/test_api_endpoint_matrix.py`：矩阵自检（21 行唯一、测试函数存在）；全受保护端点无 token 401 + `X-Request-ID` 回显；10 个写端点 viewer 403 + 审计 denied；2 次失败→429 + `Retry-After`；E01–E21 逐项成功/错误/审计/审批/schema 断言（覆盖 `/history` 未启用/启用/400/503，`/run/{task_id}`，`/workers`，`/task-types` reflection/hot_registry，`/tasks` 与 `/tasks/{id}`、`/jobs` retry/priority、审批终止/删除、discover 等）；另加 coordination 模式 pause/resume/404/501/terminate 202 分支特征测试。
  - 拆分 `network/http/api_handler.py::_post_service_control` **104→15 行**，新增 `_post_service_control_coord`、`_coord_toggle_service`、`_local_service_toggle`、`_local_service_terminate`，响应码/文案/顺序/锁移除语义保持不变。
- **Q-P3-01 Secret 滚动重启轮换**：
  - 新增 `docs/SECRET_RELOAD_ADR.md`：决策为「双 token 重叠窗口 + 逐实例滚动重启」SOP，显式拒绝无界 SIGHUP 热加载；含前置双人复核、阶段 A/B 步骤、回滚、旧 token 失效边界与可观测契约。
  - `core/security/secrets.py` 新增进程内 `SecretRotationMetrics`（4 个无 label 计数，不含任何 token/secret 标签）与 `record_*`/`reset_*`/`snapshot`/`prometheus`；`config/store.py` 在存在 secret 引用时统计解析尝试/成功/失败；`run.py` 在 RBAC token 解析/网关构建记录指标与 `secret:rotation` allowed/denied 审计（detail 仅 scope/result/reason/ring_size/principal_count，键名避开敏感词且不含明文），`_engine_metrics` 在存在 health/api 时输出轮换指标；`api_server.py`/`health.py` 记录 ring 激活指标与 401 旧 token 拒绝计数；`api_handler.py`/`health.py` 在鉴权失败路径累计 `task_auth_old_token_rejected_total`；`core/security/gate.py` 新增 `record_system_event`。
  - 新增 `tests/test_secret_rotation_q_p3_01.py` 6 例：明文不计数与 env 成功指标；缺失 env/空白/非法 scheme/0644/0620/空文件/缺失文件失败计数与无泄漏；RBAC 成功审计（ring_size/principal_count）；RBAC 缺失/权限/非法角色失败审计且无明文；滚动重启窗口内旧 token 200、窗口外 401+指标+`auth:reject` 审计无明文；HealthServer 旧 token 401 指标与 `/metrics`/`_engine_metrics` 输出。
  - 更新 `docs/deployment_checklist.md` §4.3（指标族）、§6.8（滚动重启 SOP/指标/审计/无明文）、新增 §6.22；更新 `docs/observability-and-capacity-template.md` 指标字典。
- **验证**：定向 API/安全/轮换/HTTP 峰值 69 passed；停常驻引擎后在受控带口令 Redis 下执行全量 `quality_gate.py`：**exit 0：1116 passed / 0 skipped / 0 failed / 0 errors**（150.59s）；Ruff check 通过、format **263 文件**通过、core/生产类型 `0 errors / 0 files`、audit mypy 8 文件通过；恢复常驻引擎后 `/ready` HTTP 200 五项 true；`release_check.py --skip-installed --skip-signature` 仅 `artifact_verify` FAIL（制品旧绑定 `3091a78`，证据清单 `b8b7178` 通过）。口令未写入日志/文档。
- **边界**：未改业务语义/阈值/既有断言（唯一既有断言兼容调整：`_engine_metrics` 仅在存在 health/api 资源时追加轮换指标，保持空 state 返回空串）；未 commit/push/重冻结；真实密钥管理系统注入、真实集群滚动、90 天轮换双人保管证据归 M12；M-01/异常分级与 bandit/M12 外部证据与人工签核仍未解决；整体保持 **NO-GO**。下一步进入 BATCH-48。

### 6.45 BATCH-48 实施记录：M01/M03/M04 收口（M-01 公共 API + 异常分级 + 长函数拆分，2026-12-29）

- **状态**：`CLOSED-PENDING-REVIEW`（本地实施/验证完成，待责任人复核；未 commit/push/重冻结；整体仍 **NO-GO**）。
- **M-01 公共导出 API 契约**：对 `core/`、`network/`、`tasks/`、`config/` 模块级非下划线 `def`/`class` 扫描，补全 44 个 docstring/类型缺失项（含 `core/events.py`、`core/security/{gate,rbac,secrets}.py`、`network/http/{api_routes,handlers,sse}.py`、`network/messaging/{bus,config,router,policy}.py` 与 adapters、`network/pubsub.py`、`tasks/{hello_world,timed_task}.py`），`network/http/sse.py` 补 `Any` 类型；覆盖率 80.9%→**100%（231/231）**；新增 `docs/public-api-audit.md`（记录 `py.typed` 边界与口径）。
- **M01.5/M10.4 静默异常分级**：修复原 AST 裸静默 23 处（协调事件 payload、历史 result_json、参数 Union 匹配、平台锁可选导入、子进程父管道关闭、Redis 版本解析、注册表属性、worker CPU/父连接/可选 mock、API Content-Length/模块导入/过载断开、Redis stream id、file_io 轮转、NNG 超时、run PID/fuser/KeyboardInterrupt/清理），分别改为 `logger.debug` 或 `warning` 并保持返回/退出语义不变；运行时代码范围 AST 裸静默 **0**；`contextlib.suppress` 仅保留幂等清理并注释；新增 `docs/exception-audit.md`（分级规则、23 行点位清单、验证命令）。
- **长函数拆分**：`cli.main` **140→29** 行（`_build_parser` 81 / `_dispatch_pre_client` 43，帮助文本与命令语义不变）；`tasks/redis_consumer.py::RedisConsumerTask.__init__` **137→76** 行（`_init_journal` / `_connect_redis`，台账三态与连接预检语义不变）；`network/messaging/config.py::create_bus` **73→15** 行（`_parse_channel_policies` / `_build_default_adapters`，关键通道强制 RELIABLE 与失败关闭语义不变）。
- **新增测试**：`tests/test_m01_m03_m04_quality_contracts.py` 5 例（模块级公共 API 契约、运行时无裸静默异常、CLI help 与废弃命令退出码、审计文档存在）；定向 CLI/messaging/consumer 99 passed（其中 2 例需受控 Redis 时跳过，全量门禁 0 skip）。
- **验证**：停常驻引擎后在受控带口令 Redis（DB 2）下执行全量 `quality_gate.py`：**exit 0：1121 passed / 0 skipped / 0 failed / 0 errors**（154.95s）；Ruff check/format **264 文件**通过；core/生产类型 0/0、audit mypy 8 通过；恢复常驻引擎 `/ready` HTTP 200 五项 true；口令未写入日志/文档。
- **模块进度联动**：`docs/task_engine-modules.html` 更新 M01 ~90%、M03 ~90%、M04 ~91%，内部开发完成度估算 ~85%；Wave 2 的 M-01 转 `CLOSED-PENDING-REVIEW`，Q-P3-01/M-01/M-03/M-05 均已本地收口，M-04 本地演练/容量报告已交付（真实 4h/容量看板归 M12）。
- **边界**：未改业务语义/阈值/既有断言；类内方法与私有 helper 的 docstring 不计入本轮 100% 口径；bandit/pip-audit 未安装仍未执行；`execute_rollout` 178 行等非本轮长函数登记后续；真实 CI/集群/外部组件/人工签核仍归 M12；未 commit/push/重冻结，整体保持 **NO-GO**。

## 7. 调度整改契约

| 项目 | BATCH-1 约定 | BATCH-3A 后 |
|---|---|---|
| 到期判断 | 目标时点前不执行；同一窗口只推进一次 | 持久窗口台账防止跨重启重复（INV-9） |
| 唤醒间隔 | 60 秒仅为最大轮询，不改变到期状态 | 可配置且有调度延迟指标 |
| 错过窗口 | 默认 `collapse_to_latest`：跳过旧窗口、只执行最近已到期窗口，并累计 `missed_windows` | 三种策略可选：`collapse_to_latest`（默认）/ `skip` / `backfill`，均需幂等 |
| 时间基准 | 保持现有本地时间语义，不在本批隐式改变 | 显式 `timezone`（zoneinfo）处理 DST：跳过窗口不产生 fire_id（INV-10），重复窗口以 UTC offset 区分（INV-11） |
| deadline | 无 | `deadline_seconds` 过期窗口标为 `skipped` 并计数，不静默丢弃（INV-12） |
| 重叠 | 沿用单服务串行，不新增后台并发 | 单写者/锁/deadline 与超时处置（BATCH-3 fencing） |
| 完成证据 | 快照暴露下一窗口和错过数 | 持久 `fire_id`、`applied_windows` 查询、`skipped_windows` 计数和缺跑告警 |

## 8. 消息保留与能力契约（BATCH-2A 冻结）

以下语义一经冻结，后续批次只能在其上扩展，不得回退：

| 项目 | 冻结语义 | 禁止做法 |
|---|---|---|
| 发布保留 | `XADD` 不携带 `MAXLEN`；正文只能由后续安全回收删除；Redis 任务入口结果/死信流默认也不携带 `MAXLEN`（显式配置才启用上限） | 用近似裁剪“控制内存” |
| 容量水位 | `maxlen` 表示水位；达到水位且无法安全回收时返回背压错误 | 静默丢最旧消息、无限扩内存 |
| 安全回收 | 仅删除严格早于“最早未确认 ID”的条目；无未确认时以 `last-delivered-id` 为界；**多消费组必须取全部组安全边界的最小值**；需服务端支持 `XTRIM MINID` | 用 `MAXLEN` 裁剪代替边界计算、只看单组边界 |
| 能力预检 | 探测 `XAUTOCLAIM` 前确保探测组存在；**任何探测异常都 fail-closed**（仅明确 unknown command 才转 XPENDING+XCLAIM 回退，回退也不可用则启动失败） | 把“连接成功/非 unknown 错误”当成“可靠语义可用” |
| 版本要求 | 生产部署基线 **Redis 7.2**；RELIABLE 订阅 + Redis 需 >= 6.2（PENDING 可接管，实际能力探针 fail-closed）；任务入口在 Redis 6.0 回退路径使用 XPENDING+XCLAIM 等价回收（仅能力探针通过后降级），两项能力都没有即 fail-closed；日志/错误统一标明当前版本、7.2 基线与 6.0 回退边界（E-02/E-03） | 在 6.0/6.1 上宣称 at-least-once 却静默跳过 PENDING 回收；把 6.0 回退当默认生产基线或仅凭版本字符串放行 |
| 错误可见性 | 背压、能力缺失、回收失败都进入 `status()`/`health()`；`RedisConsumerTask.init_error`/`delivery.reclaim_mode` 暴露初始化失败与回收路径 | 只写日志后继续运行 |
| 幂等责任 | 仍为 at-least-once；业务必须自带幂等键（BATCH-2B 建台账） | 把传输层当 exactly-once |
| 消费去重 | 三个入口（Redis / NNG / 订阅）共用 `InboxGuard`：`applied` 只重放、`in_flight` 不执行不确认、失败先释放租约；启用台账后缺幂等键即拒绝；`run.py` 默认给 Redis/NNG 分别注入持久台账（`--redis-ingest-journal` / `--nng-ingest-journal`） | 各入口自己拼流程、无台账时假装有去重、把重放结果当新执行 |

## 9. 每批提交检查表

- [ ] 变更只落在声明的模块与问题 ID 内。
- [ ] 按 §4.3 给出架构/功能/金融/性能/消息五维结论，并与问题 ID 一一对应。
- [ ] 未越过 §4.4 的依赖顺序；未在前置批次语义冻结前扩展后继能力。
- [ ] 先写或同步更新能区分旧错误与新行为的回归测试。
- [ ] 测试验证正常、边界、异常和“未到期/未提交”路径，不只断言调用发生。
- [ ] 公共状态快照包含必要的新状态，不泄露 secret。
- [ ] 配置错误在启动前给出可操作信息。
- [ ] 无隐式降级、无空成功、无新增不可停止后台任务。
- [ ] 更新相关现有文档、问题状态和剩余风险。
- [ ] 运行模块纯度、Ruff、格式、相关测试和适用的全量回归。
- [ ] 未通过的门禁如实记录，不通过更新基线或放宽断言制造绿灯。
- [ ] 保留回退方式；金融生产 NO-GO 状态只能由验收证据改变。

## 10. 当前实测证据索引

- 严格 full SLO 门禁：21 项阈值通过；两个 must-encode 指标有抖动提示，不能替代金融容量验证。
- 持久队列：入队约 2754.7 ops/s，claim+succeed 约 1017.9 组/s。
- HTTP：8 客户端端到端约 271.4 runs/s，p99 约 20.50 ms。
- Redis 正确性（BATCH-2A 后）：6.0.16 上探测到 `XAUTOCLAIM` 不可用，健康/订阅 fail-closed；容量压力下 PENDING 正文未被裁剪，发布按背压拒绝；`XTRIM MINID` 需 >= 6.2，6.0 上按设计跳过该用例。
- 持久幂等台账（BATCH-2B 后）：`synchronous=FULL` 下的意图/outbox/inbox 状态机用例 16 项通过；交易侧跨重启去重与“重启不重放未发布意图”用例通过。
- Redis 任务入口 inbox（BATCH-2C 后）：真实 Redis 6.0.16 上注入“结果 XADD 失败”“XACK 未完成”，重投均只执行 1 次、重放结果、PENDING 清零；临时 Redis 故障/台账故障路径均不 ACK。NNG 入口与订阅链路的同等证据见下方 BATCH-18 条。
- 调度窗口台账（BATCH-3A 后）：跨重启不重复执行、DST 跳过/重复窗口处理、deadline 过期标为 skipped、backfill 逐个补跑且各自幂等；`synchronous=FULL` 下窗口状态机用例 14 项通过；多实例 fencing 待 BATCH-3。
- HA / 故障域（BATCH-3 后）：Leader epoch fencing 拒绝陈旧写者（8 项用例通过）；Agent 看门狗在协调失联时停止所有本地任务并清除心跳；`_reconcile`/`_ensure_running` fail-closed。真实网络分区测试仍待基础设施支持。
- 安全与审计（BATCH-4/5 后）：API 写路径默认拒绝未登记动作；viewer 写 403、admin 高风险无审批 403、审批通过后 202、审批重放/跨动作复用被拒；审计哈希链可定位被改写/删除的行，`synchronous=FULL` 落库前已脱敏；共 38 项用例。**进程内**渗透/回放演练通过（BATCH-5）；真实 HTTP 重放与限速演练待补（R-9）。
- 金融生产演练（BATCH-6/7 后）：故障注入四场景为真实注入（SQLITE_FULL / 双实例分区 / 注入时钟），SIGKILL 仍为 mock；灾备为 `VACUUM INTO` 在线备份 + 异地目录 + 冷启动 RTO **0.115s**；安全为真实 HTTP（重放/越权/弱 token/落库扫描）；容量为真实 Redis 6.0.16、4 并发、**296 msg/s**（PEL=0），瓶颈是每条消息两次 fsync。证据与 sha256 清单：`task_io_logs/drill/{fault_injection,recovery,security,capacity,manifest}.json`。
- 落盘成本上界（BATCH-12 预案期）：同一代码换 tmpfs 台账后 816~829 msg/s（dispatch 口径 P99 0.16ms），磁盘台账 291 → 差值即 fsync 成本；`rss_delta_mb=0` 说明吞吐瓶颈不在内存。证据：`task_io_logs/drill/capacity_tmpfs.json`（仅上界参考，不能当作可达指标）。
- 分组提交（BATCH-13 后）：真实 Redis 4 并发 1000 条，同拓扑对照 176.7 → 分组提交（0.05ms 窗口）**345.9 msg/s**（≈1.96×），端到端 P50 8.98ms / P99 16.69ms，PEL=0，2002 次写合并为 749 次 commit。证据：`task_io_logs/drill/{capacity_group_commit,capacity_group_commit_control}.json`。
- 跨消息提交流水线（BATCH-14 后）：同一 4 并发场景，`pipelined_commit + 共享台账 + 0.3ms 窗口 + poll=50` 达 **547.6 msg/s**（5 轮中位数；最快单轮 620.0），同参数无流水线为 392.0、无分组提交为 176.7；端到端 P50 5.36ms / P99 15.03ms，PEL=0，2002 次写合并为 339 次 commit。证据：`task_io_logs/drill/{capacity_group_commit_pipeline,capacity_group_commit_pipeline_control}.json`。
- 合并 XACK（BATCH-15 后）：在上述配置上再加 `ack_batch_size=64`，达 **607.6 msg/s**（5 轮：586.1/606.1/608.1/606.6/607.6，中位数 607.6），同参数逐条 ACK 为 542.7；端到端 P50 5.01ms / P99 13.23ms，PEL=0，2002 次写 / 288 次 commit。相对 BATCH-12 基线 290.4 → **2.09×**，相对同拓扑对照 176.7 → **3.44×**。证据：`task_io_logs/drill/{capacity_ack_batch,capacity_ack_batch_control}.json`。
- 审计留存（BATCH-16 后）：125 条审计 → 3 个按月只读文件/120 条 → 裁撤 120 条后链仍完整 → 篡改 1 字节被 sha256 与逐行哈希链检出并写入审计链 → 异地副本 3 文件独立校验通过。证据：`task_io_logs/drill/audit_retention.json`（归档与副本产物在 `task_io_logs/drill/audit_retention/{archive,replica}/`）。
- 归档存储能力基线（BATCH-17 后）：1200 条 → 3 个月度文件，归档 240,000 条/s、校验 134,831 条/s、387.8 B/条；XOR 4+1 冗余 1.25×（整份副本 2.00×，省 37.5%）；单分片丢失检出并 0.5ms 恢复、字节一致。证据：`task_io_logs/drill/archive_storage_baseline.json`。
- NNG 入口幂等（BATCH-18 后）：真实 pynng PULL 连发同一 `request_id` → 副作用 1 次、第二次 `replayed=true`；换 id → 2 次；缺 id → `MissingRequestId` 拒绝；租约被占 → `skipped` 不执行。证据：`task_io_logs/drill/nng_inbox.json`。
- 生命周期与停机（BATCH-19 后）：`stop()` 超时产生的僵尸线程会让同名新实例 `start()` 返回 `False`（进程内租约，覆盖摘表再重建的 4 条路径）；`JobRunner.stop()` 正常路径 `drained=True` 且任务已落 `done`，`drain_timeout` 用尽时返回 `drained=False` + `abandoned` 并在 `APIServer.stop()` 记 ERROR；关库后读写抛 `JobQueueClosed`（不再撞 `sqlite3.ProgrammingError`），租约保留待重启恢复。证据：`task_engine/tests/test_pytest_core.py` 4 个新增用例 + 全量 637 passed（本批未新增证据 JSON，`manifest.json` 仍 16 文件）。
- 外部控制指令 ACK（BATCH-20 后）：未 ACK 按同一 `command_id` 重投、重复 ACK 不覆盖首次结果、过期不交付、失败必须显式 error；结果查询与 enqueue/deliver/ack 审计已接通。真实脚手架 mount 验证 pause 执行后结果为 `succeeded`。证据：`tests/test_external.py`、`tests/test_security_api_gate.py`、`tests/test_scaffold_mount.py` 与全量 **643 passed**；未新增演练 JSON，`manifest.json` 仍 16 文件。
- 数据面聚合（BATCH-21 后）：真实 external project 进程随心跳上报 `channels`（含 `generation`），控制面按「实例+代际+topic」聚合；同 topic 双实例 `sources=2`、重复键 `complete=false`、旧代际 409、缺代际 400、未绑定租约表 `available=false`。证据：`tests/test_messaging_dataplane.py`（13 用例）、`tests/test_scaffold_mount.py` 真实挂载 + 全量 **656 passed**；未新增演练 JSON，`manifest.json` 仍 16 文件。
- 配置/连接串脱敏（BATCH-22 后）：`auth_token`、`coordination.redis_url` 密码段、任务 `params` 中的 token 在快照与三个 HTTP 读接口一律显示为 `***`（协议/用户名/主机保留）；面板「读-改-写」把 `***` 还原为原值。证据：`tests/test_config.py`（2 例）、`tests/test_security_rbac_approval.py`（1 例）、`tests/test_panel.py`（真实 HTTP 1 例）+ 全量 **660 passed / 662 collected**；本地文件仍 0640 明文，Secret 后端与轮换未落地（`SEC-P1-01` 仍为 PARTIAL）。
- 统一强制质量门禁（BATCH-23 后）：`quality_gate.py` 实跑 Ruff lint、core 类型、audit mypy 与全量 pytest；**669 passed / 0 skipped**，金融/核心 SKIP 由 JUnit 检出并非零退出。CI 移除 report-only，full 性能启用真实 Redis + strict + forbid-skip，唯一 `gate` 聚合状态 fail-closed。quick 诊断另有 2 项阈值 FAIL（未调阈值）；真实 required 设置与 full CI 运行待复核。证据：`tests/test_quality_gate.py`（5 例）、`tests/test_audit_gate.py`（2 个新增例）、两个 Redis 6.0 有效断言 + 全量输出；未新增演练 JSON，`manifest.json` 仍 16 文件。
- 数据面复核与质量债清理（BATCH-24 后）：O 数据面/HTTP/真实 project 挂载专项 **21 passed**，`dataplane.py` 包级 mypy 0 errors；28 个格式漂移文件已清理并纳入统一门禁，core **0 errors / 35 files**、baseline `{}`。全量 **670 passed / 0 skipped**，Ruff lint、174 文件格式、audit mypy 均通过。生产包（排除 tests）仍 **330 errors / 33 files**，Q-P1-03 保持 IN PROGRESS；未新增演练 JSON，`manifest.json` 仍 16 文件。
- CI 契约与远端可验证性（BATCH-25/26 后）：本地新增 full strict/jitter/repeat 和最终 success 聚合的精确断言，专项 **45 passed**，相关 lint/格式通过。源码 `5b7f578` 已推送并与 origin/main 一致；workflow 仅监听 PR/手动 dispatch，推送后 Actions 仍 `total_count=0`，branch protection 读取仍需认证，故真实 CI 与 required 设置均无通过证据。Q-P1-02 仍待复核；开发文档已同步这些边界，未新增演练 JSON。
- 演练脚本回归（BATCH-8/16/17/18 后）：`tests/test_drill_scripts.py` **10 个用例**覆盖 9 个演练/基准脚本 + 清单篡改检测；带真实 Redis 时 10 passed，无 Redis 时 2 skip。
- 本地备份恢复：新路径可恢复 pending job；异地、协调状态恢复与真实 RTO/RPO **仍未验证**（BATCH-5 只做了单机同目录拷贝骨架）。
- 静态质量：BATCH-32 后 core 类型门禁为 **0 errors / 0 files**（`type_baseline.json={}`）、生产包类型门禁 **0 errors / 0 files / 125 checked**（`type_gate.py --production`，排除 tests/scaffold/templates，无 baseline），Ruff lint 与 **187 文件**格式检查通过。BATCH-0/24 的“286/330 错误、32/33 文件”与 BATCH-28 的“208 errors/17 files”是历史口径，不能与当前数字直接作同范围比较。公共函数 docstring 约 29.8%，参数/返回标注率约 93.1%（后两项为历史快照，本批未重测）。
- BATCH-27 审核与 P0 修复：全量质量门禁通过（真实 Redis 6.0.16 库 2，**696 passed / 0 skipped**，175 文件格式、core 0/0、audit mypy 8 文件）；修复 job queue `NORMAL→FULL`、JobRunner 活跃 job 本地重回收、Redis 任务入口结果/死信 MAXLEN 盲裁剪与 6.0 PENDING 回退、NNG inbox 接线缺失、RBAC 写路由与扩展鉴权、审计 detail 非法 JSON、服务停机假成功、交易执行器静默死亡/停机发单/订单流裁剪、TimedTask 台账生命周期与 pending 恢复、RedisStream 适配器能力探针 fail-open 与多组安全裁剪边界。新增 `tests/test_production_p0_audit.py` **26 用例**；未新增/重写演练 JSON，`manifest.json` 仍 16 文件并绑定旧提交。完整审核报告与 P0–P3 待办见 `docs/financial-production-audit-2026-12-27.md`。
- BATCH-28 P1 完善：全量质量门禁通过（真实 Redis 库 2，**706 passed / 0 skipped**，176 文件格式、core 0/0、audit mypy 8 文件）；落地 HTTP 并发预算 503/认证失败限速 429/读超时/`budget_stats`（`security_drill.py` 实测 429 且移除 gap），`/ready` 接入 Redis ping、扩展健康与 `job_runner` 存活检查，面板轮询读审计豁免，ProcessService 监督线程存活拒绝重复 start，`run.py` 停机顺序调整为服务→API→扩展，TimedTask 增加 `execute_window` 业务钩子与失败 `fail_window`/backfill 业务执行/恢复重试。新增 `tests/test_production_p1_batch28.py` **10 用例**；未改类型 baseline、未重写演练 JSON。
- BATCH-29 Q-P1-03：生产包 mypy 从 208 errors/17 files 收敛到 **0 errors / 0 files / 119 checked**，`type_gate.py --production` 以无 baseline 方式纳入 `quality_gate.py`、Makefile 与文档；新增 `scripts/freeze_artifact.py`（脏工作树拒绝、依赖与配置哈希/脱敏、确定性 `artifact_digest`、`--verify`）及 `tests/test_artifact_freeze.py` 5 例、type/quality gate 4 例，全量 **715 passed / 0 skipped**、**178 文件**格式、core/production 类型均 0、audit mypy 8 文件通过；已授权提交 `b8b7178` 并在干净提交上生成 `task_io_logs/release/artifact.json`、`--verify` 通过，Q-P1-03 转 CLOSED-PENDING-REVIEW 待人工复核。
- BATCH-30 Q-P1-04/SEC-P1-01：新增 `core/security/secrets.py`（env:/file: Provider 协议、文件权限/空值/大小校验）、ConfigStore 解析与写回保留引用、换行多 token ring 与恒时比较、RBAC token 引用/灰度/重复拒绝、非回环与 `--require-rbac` 缺 RBAC/缺 token 启动 fail-closed、Health 恒时鉴权；新增 `tests/test_production_q_p1_04.py` 5 例，全量 **720 passed / 0 skipped**、**180 文件**格式、core/production 类型均 0（120 checked）、audit mypy 8 文件通过；新增执行计划附件 `docs/production-execution-plan-2026-12-27.md`；BATCH-30 未提交，制品清单仍绑定 `b8b7178`，提交后需重新冻结。
- 2026-12-28 台账更新（非代码批，代码同 BATCH-32）：完成全部未关闭边界项闭环/转交登记（执行计划 §3.8 BD-01~BD-15）：`D-P0-01`/`G-01`/`G-02`/`G-03`/§6.0.1 复核/`PERF-P1-01` SLO 签字/`R-06` 业务签核/`S-07/S-08` 部署与制度留证标记为**非自动化范围**并转交责任人（交接时间 2026-12-28，时限 2026-12-29~2027-01-31）；BATCH-32 边界慢连接总请求时限登记为新 P2 `P-06`（2027-02-05），混合负载与 4h+ 浸泡并入 `P-03/P-04`；BATCH-31 订单流操作约束闭环为部署门禁（§6.9–6.11）；BATCH-30 Vault/热重载映射 `Q-P2-01`/`Q-P3-01`；下一代码批 **BATCH-33 `R-P1-01`** 范围锁定（执行计划 §4.5：锁依赖 `requirements.lock`、CycloneDX SBOM、`scripts/sign_artifact.py` 签名/验签、唯一 `artifact_id`、真实 CI 流水线配置与签名制品上传、密钥保管/轮换文档与测试）；复验全量门禁 **736 passed / 0 skipped**、187 文件、core/production mypy 0/0（125 checked）、audit mypy 8 文件，证据清单 17 文件 `--verify` 通过，`go_readiness.py --json` 仍 `ready=false`（D-P0-01 OPEN + 9 项待复核 + §6.0.1 待填 + 13 个签字字段缺失）；本轮未改代码、未提交，整体仍 **NO-GO**；其余确认见 §6.29。
- BATCH-32 PERF-P1-01 HTTP 峰值/慢连接/限速/恢复追峰 SLO：新增共享 `network/http/bounded_server.py`（并发预算 503 + Retry-After、线程峰值统计、listen backlog 放大修复）；`api_server.py`/`health.py` 统一有界并补齐 429/过载统计；`run.py` 暴露 `task_http_*`/`task_health_*` 指标；新增真实 HTTP/socket 演练 `scripts/drill/http_peak_slo.py`（独立客户端子进程、token 脱敏）与 `tests/test_http_peak_slo.py` 9 例 + drill 冒烟 1 例；证据 `task_io_logs/drill/http_peak_slo.json`（sha256 `71a11e70ac33…`）14/14 通过：20 并发 p99 5.425ms、100 并发 p99 37.503ms、慢连接 64/64 槽位 5.004s 超时释放并恢复、认证失败 5×401→429 锁定后 200、恢复追峰 100% 成功；全量 **736 passed / 0 skipped**、**187 文件**格式、core/production 类型均 0（125 checked）、audit mypy 8 文件通过；证据清单重生成 17 文件校验通过；BATCH-32 未提交，制品清单仍绑定 `b8b7178`，BATCH-30/31/32 提交后需重新冻结；SLO 阈值为草案待业务/技术签字。
- BATCH-31 M-P1-04 订单流安全保留/归档/容量监控：新增 `business/trading/order_stream.py`（跨消费组最小安全边界、先归档后 XDEL、fail-closed、dry-run、容量/最老消息/PENDING/内存/驱逐策略告警、Prometheus 指标）、`TradingRuntime` 后台采样与 `state.order_stream`、`TradingExtension` CLI 参数与 `metrics()`、`Extension.metrics()` 接入 `/metrics`、运维脚本 `scripts/order_stream_maintenance.py` 与演练脚本 `scripts/drill/order_stream_retention.py`；新增 `tests/test_order_stream_retention.py` 6 例；真实 Redis 6.0.16 演练 2000 条 ACK/归档裁剪 1999 条、保留最后锚点 1 条、PENDING 0、0.1381s；全量 **726 passed / 0 skipped**、**184 文件**格式、core/production 类型均 0（123 checked）、audit mypy 8 文件通过；BATCH-31 未提交，制品清单仍绑定 `b8b7178`，BATCH-30/31 提交后需重新冻结。
- BATCH-33 R-P1-01 供应链与制品治理（详见 §6.30）：新增 `requirements.lock`（20 包精确版本+sha256）、`scripts/dependency_lock.py`、`scripts/generate_sbom.py`（确定性 CycloneDX 1.5 风格 SBOM，20 组件）、`scripts/sign_artifact.py sign|verify`（真实 openssl detached RSA 签名，篡改/错钥匙/缺签名/过宽权限拒绝），扩展 `scripts/freeze_artifact.py` 生成唯一 `artifact_id=task-engine-<commit12>-<digest12>` 并绑定 SBOM/依赖锁摘要；`.github/workflows/audit-gate.yml` 三个 job 使用 `pip install --require-hashes -r requirements.lock`，新增 `supply_chain` job 完成 lock 校验/SBOM/freeze/签名/验签/上传 `release-artifact`（密钥仅 `secrets.RELEASE_SIGNING_KEY`，0600 临时落盘用后删除，保留 30 天），`gate` 聚合需三类 job 全 success；`docs/deployment_checklist.md` 新增发布/密钥保管/90 天轮换/吊销与 G-02/S-07/S-08 条款；新增 `tests/test_release_supply_chain.py` 7 例与 `test_quality_gate.py`/`test_go_readiness.py` 同步；全新 venv `--require-hashes -r requirements.lock` 安装通过；全量 **743 passed / 0 skipped**、**191 文件**格式、core/production 类型均 **0 errors / 0 files**、audit mypy 8 文件通过；用户授权本地提交并冻结新签名制品（忽略目录 `task_io_logs/release/`，不入库避免摘要自引用），`go_readiness.py --json` 经授权代录后 `ready=true`；真实 CI run、生产密钥注入与现场核查未伪造，`R-P1-01` 保持 `CLOSED-PENDING-REVIEW` 待真实 CI 复核。

- BATCH-36 并行工作流（详见 §6.33 与执行计划 §4.9/§4.10）：B1 新增 `config/engine.production.json`、`config/rbac.production.json`、`scripts/check_production_templates.py`、`scripts/drill/token_rotation_drill.py`、`tests/test_production_q_p2_01.py` 7 例；本地演练证据 `task_io_logs/release/token_rotation_drill.json`（`local_drill_passed`、`local_only=true`、无明文、未伪造真实集群/CI）；B2 新增 `core/process_leases.py`、修改 `core/process_service.py`（租约 + `daemon=False` + 回收/校验）、`tests/test_process_leases.py` 9 例；全量 **824 passed / 0 skipped**、**204 文件**格式、core/生产 mypy 0/0、audit mypy 8 文件；`/ready` 200 五项 true；`Q-P2-01`/`C-04/F-05` 为 `CLOSED-PENDING-REVIEW`；轨道 A 仍 `BLOCKED-EXTERNAL`；本地提交并重冻结/签名（最新以 release 记录为准）。
- BATCH-35 E-02/E-03/A-06/C-03（详见 §6.32 与执行计划 §4.8）：新增 `core/environment_checks.py`（POSIX/cwd/绝对路径启动校验并接入 `run.py`）、`core/redis_compat.py`（Redis 7.2 基线/6.0 回退说明并接入 redis_consumer 与 RedisStreamAdapter）、`core/storage_guard.py`（NFS/CIFS/SMB 拒绝 + 显式危险开关 + `<db>.lock` 跨进程单写者锁，接入 6 个 SQLite 存储）、`core/process_service.py` ErrorBudgetPolicy/ErrorBudget（窗口 60s/5 次、总预算 20，超限/退出码 78/halted 不自动重启并告警）；新增/扩展 44 个测试；全量 **808 passed / 0 skipped**、**199 文件**格式、core/生产 mypy **0 errors / 0 files**、audit mypy 8 文件通过；`/ready` 200 五项 true；`E-02/E-03`/`A-06`/`C-03` 为 `CLOSED-PENDING-REVIEW`；本地提交并重新冻结/签名（最新以 release 记录为准）。
- BATCH-34 H-P1-01 K8s 多 AZ 清单与滚动回滚（详见 §6.31）：新增 `scripts/deploy/k8s/task-engine.statefulset.template.json`（StatefulSet + ConfigMap + Service + PDB，zone/hostname 反亲和、readiness `/ready`、`maxUnavailable=1`、镜像 `@sha256` 与注解摘要绑定、每 Pod RWO PVC、非 root/只读根/无 hostPath/secretKeyRef）、`scripts/deploy/rollout_rollback.py`（render/validate/rollout/rollback，失败/超时/摘要不符自动回滚，退出码 2/3 fail-loud）、`scripts/drill/rollout_rollback_dry_run.py`（本地干跑证据 `rollout_rollback_dry_run.json`：`cluster_touched=false`、`outcome=dry_run_only`、`real_cluster_validation=not_performed`）、`tests/test_deployment_rollout.py` 21 例；`docs/deployment_checklist.md` §8 与验收汇总更新；全量 **764 passed / 0 skipped**、**194 文件**格式、core/production 类型 **0 errors / 0 files**、audit mypy 8 文件通过；`H-P1-01` 为 `CLOSED-PENDING-REVIEW`；未执行真实集群/多 AZ 演练（本机无 kubectl/集群），未伪造；BATCH-34 已获用户 2026-12-28 授权本地提交（`3d28e08fce27`，不 push）并重新冻结签名制品（`artifact_id=task-engine-3d28e08fce27-9dcd0fdb3316`，产物位于忽略目录 `task_io_logs/release/`；后续台账文档同步提交后再次重新冻结，最新以 release record 为准）。

- BATCH-37 并行工作流（详见 §6.34 与执行计划 §4.11/§4.12）：B1 新增 `config/capacity_baseline.json`、`scripts/drill/jobqueue_soak.py`、`tests/test_capacity_soak.py` 24 例；本地 smoke 证据 `task_io_logs/release/jobqueue_soak_smoke.json`（5s、`profile=smoke`、`full_4h_soak_executed=false`、`growth_ok=true`、`local_only=true`）与 `redis_catchup_smoke.json`（500/500、`pending_after=0`、`lag_after=0`、`redis_restart_simulated=false`、`local_only=true`）；B2 新增 `core/external_store.py`、`scripts/job_retention_archive.py`、`tests/test_external_persistence.py`、`tests/test_job_retention.py`，修改 `core/external.py`、`core/job_queue.py`、`run.py`（外部任务 SQLite 持久化/重启补偿契约、终态 job 时间保留/归档与审计策略解耦、容量评估）；证据 `task_io_logs/release/job_retention_capacity_smoke.json`（`local_only=true`、`dry_run=true`、`applied=false`）；全量 **908 passed / 0 skipped**、**210 文件**格式、core/生产 mypy 0/0、audit mypy 8 文件、`/ready` 200；`P-03/P-04`/`F-04/P-05` 为 `CLOSED-PENDING-REVIEW`；真实 4h soak、真实 Redis 重启、真实集群/CI/掉电/现场未执行且未伪造；轨道 A 仍 `BLOCKED-EXTERNAL`。

- BATCH-38 结构与基础设施（详见 §6.35 与执行计划 §4.13）：`F-P2-01` JobRunner 复用 `common.thread_pool.BoundedDaemonThreadPool`（固定 `concurrency` 线程池，`/api/v1/jobs` 暴露 `runner_pool`、`/api/v1/workers` 暴露 `job_runner_pool`，新增 `tests/test_job_runner_pool.py`）；`Q-P2-02` 新增 `common/`（thread_pool/process_pool/queue/timeutils/redaction，旧路径兼容，`common/` 不 import core/network/business/messages 边界测试）；`M-P2-01` 新增 `messages/protocol.proto`（`MarketSnapshot`/`TradingCommand`/`MonitorStatus`/`MessageEnvelope`）、生成绑定与 `protocol_pb2.pyi`、`codec.py`（deterministic、fail-loud）；`requirements-optional.txt`/`requirements.lock` 增加 `protobuf==6.33.6`（21 包）；`tests/audit/common.py` → `audit_common.py` 避免模块名冲突；`tests/test_common_messages.py` 7 例；全量 **919 passed / 0 skipped / 222 文件**、core/生产 mypy 0/0、audit mypy 8、依赖锁 `--check-installed` 通过、`/ready` 200 五项 true；**边界**：`SPSCQueue` 仅 CPython GIL SPSC 非真 MPMC、旧 JSON 协议未迁移、已按用户授权本地提交并重冻结（不 push），整体仍 **NO-GO**。
- BATCH-39 可靠性与可观测性收尾（详见 §6.36/§6.37、`docs/BATCH39_COMPLETION_REPORT.md` 与 `docs/BATCH39_TEST_VERIFICATION_REPORT.md`）：`M-06/M-08` 关键业务主题强制 RELIABLE+Redis（配置/`create_bus`/`Router`/覆盖与 `stage_override` 均拒绝降级）、SLA 声明、`OutboxPublisher` 显式 outbox（含 `limit`/`max_batch` 边界、dead-letter 显式 reset、`mark_sent` 竞态 fail-loud）；`O-01` `common/logging_utils.py`、API 与健康端点 `X-Request-ID`/结构化访问日志、Job `request_id` 迁移与执行/消费上下文、JSON 脱敏日志、协调层 WARNING、12 条 SLO 告警结构校验；全量 **954 passed / 0 skipped / 226 文件**、core/生产 mypy 0/0、audit mypy 8、依赖锁 21 包、`/ready` 200；**边界**：主提交 `7c9d654` 已推送 `origin/main`，收尾增量待授权提交/重冻结，人工复核与外部 CI/集群/掉电/现场仍待补齐，整体仍 **NO-GO**。

这些证据用于确定整改优先级，不作为金融生产达标证明。
