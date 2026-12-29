# BATCH-44 收口记录：按步推进与门面层撤回

> 日期：2026-12-29
> HEAD（当时实施基线）：`0392503`（BATCH-41/42/43/44 当时未提交）。**后续状态**：BATCH-41~44 已提交为 `f9ead62`（记录时工作树干净），最新唯一状态以 `docs/financial-production-guidance.md` §0.2/§6.42 为准；未获授权不 push/重冻结。
> 状态：**CLOSED-PENDING-REVIEW**（仅代表本地实施/验证完成，待责任人复核；整体仍 **NO-GO**）
> 关联：`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/BATCH43_STEPWISE_PLAN.md`、`docs/financial-production-guidance.md` §0.2/§6.40、`docs/review-queue.md`、`docs/external-evidence-plan.md`

## 1. 模块目录层：尝试后全部撤回

- 曾新增 `task_engine/modules/`（`manifest.json`、12 个模块门面目录及 README、`layout.py`/`--main`、`tests/test_module_layout.py`）。
- 复核结论：该层实际仅做 re-export / 归属清点，不拥有实现；按 M01–M12 做全面物理重构存在模块边界交叉（M01/M02/M04）、依赖方向重构、路径/import 与持久化 class 路径迁移等大成本，且不解决 NO-GO 阻断项。
- 处理：**已删除 `task_engine/modules/` 与 `tests/test_module_layout.py`**，撤回所有门面/清单/布局校验；代码组织恢复为 `core/`、`network/`、`tasks/`、`messages/`、`business/`、`adapters/`、`config/`、`scaffold/`、`scripts/`、`docs/`、`tests/` 原结构。
- 开发框架文件同步恢复：`docs/STRUCTURE.md`、`README.md`、`docs/developer-guide.html`、`config/README.md`、`docs/README.md`、`docs/deployment_checklist.md`、`.github/workflows/audit-gate.yml` 均不再引用 `modules/` 或 `task_engine.modules`；README/STRUCTURE 中原有 `core/` 结构说明保持不变。

## 2. 四步推进（保留项）

### 第一步：Wave 1 剩余项（部分完成）

| 项 | 结果 | 边界 |
|---|---|---|
| M08 `validate_manifest` 拆分 | 505 行拆为编排入口 + 12 个纯校验 helper；`tests/test_deployment_rollout.py` 21 例通过 | 未改校验顺序/文案 |
| M01 `run.main` / `_worker_main` | **未完成** | 保留待后续 |
| M01/M04/M02 `handle_run_once` / `timed_task.run_once` / `leader._reconcile_one` | 已拆为小函数/参数对象，相关测试通过 | 行为不变 |
| M02-T1 21 端点契约 | 回归锁定 API/安全/服务用例；完整 21 端点状态码/RBAC/审计矩阵未全量补齐 | 保持 PARTIAL |
| M10-T1 skip 口径 / Windows 类型 | `quality_gate.py` skip 归类 + 缺失依赖汇总 + 显式 `--allow-optional-skips`（默认严格）；Windows job 增加 `type_gate.py --production` + `PYTHONUTF8=1`；新增门禁策略/CI 契约自测 | 真实 Windows Runner/CI 归 M12 |
| M11-T1 台账漂移与复核队列 | `docs/review-queue.md` 逐项队列（签字栏留空）；guidance §0.2 唯一快照、§6.40、§6.0.1 引用；看板状态同步 | 人工复核未完成 |

### 第二步：Wave 2 P3（部分完成）

| 项 | 结果 | 边界 |
|---|---|---|
| M-05 观测与容量模板 | `docs/observability-and-capacity-template.md`（日志字段与禁止字段、12 条告警指标映射与缺口、容量输入/升级路径、空白评审栏）；部署清单/设计准则链接 | 真实看板/promtool/告警触发归 M12 |
| M-04 演练常态化与容量看板 | `docs/drill-cadence.md`（D1–D8 季度演练/证据命名/空白结论模板）；`scripts/capacity_report.py` + `tests/test_capacity_report.py` 8 例（确定性、缺文件/坏 JSON/类型错误/非 4h smoke 显式非零） | 真实演练/看板部署归 M12 |
| M-03 依赖/SBOM 治理 | `docs/dependency-governance.md`（巡检节奏、升级回滚、非 POSIX 评估、异常跟踪表空白） | 真实 CI 定时巡检证据归 M12 |
| M-01 公共 API | 未完成 | 保持 PARTIAL |
| Q-P3-01 Secret 轮换 | 未实现 | 保持 OPEN |

### 第三步：M12 外部取证

新增 `docs/external-evidence-plan.md`：E1–E9 责任角色、前置条件、命令/证据路径、验收标准与空白检查单；全部标记 `BLOCKED-EXTERNAL`，未执行、未伪造。

### 第四步：人工签核

新增 `docs/review-queue.md`，汇总 §6.0.1 23 项（24 行）与 BATCH-33~44、R11/R12、F-06、P-06、M-P2-02、M-02/M-07 等 `CLOSED-PENDING-REVIEW` 项；复核人/日期/结论全部留空；不代签、不改整体 **NO-GO** 结论；§6.0.1 已指向该队列。

## 3. 验证与提交边界（当时快照）

- `ruff check` / `ruff format --check`：**260 文件**通过。
- `type_gate.py --production`：**0 errors / 0 files**；core `type_gate.py`：**0 errors / 0 files**；audit mypy：8 文件通过。
- 定向回归（`test_quality_gate.py` / `test_capacity_report.py` / `test_deployment_rollout.py` / `test_cli.py`）：**100 passed**。
- 全量 pytest（临时无口令 Redis 6399 库 2）：**1076 passed / 1 failed**；唯一失败为 `tests/test_capacity_soak.py::test_redis_catchup_real_backlog_drain_passes_and_cleans_up`（无口令 URL 无 `***` 可脱敏，环境前提差异；未改测试/阈值；完整门禁需按 guidance §0.1 使用带口令受控 Redis）。
- 当时未 commit/push/重冻结；后续 BATCH-41~44 改动已提交为 `f9ead62`（未 push/重冻结）；`task_io_logs/release/artifact.json` 仍绑定 `3091a78`，证据清单仍绑定 `b8b7178`；`docs/go-approval.json` 未改动。

## 4. 下一步

1. 完成剩余大函数拆分：`run.py::main`、`core/worker.py::_worker_main`；补 M02 21 端点完整契约矩阵。
2. Q-P3-01 Secret 轮换 ADR/指标/审计与失败路径测试；M-01 公共 API 全量 docstring/类型与死代码确认清理。
3. M12：预约真实 CI/集群窗口，按 `docs/external-evidence-plan.md` E1–E9 逐项执行并归档；E9 人工复核按 `docs/review-queue.md` 签字。
4. 获授权后再进行提交、重生成 SBOM/制品/签名与 `release_check.py` 闭环；未获授权保持当前工作树状态。
