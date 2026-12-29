# task_engine 金融生产准入 NO-GO 状态专项分析报告

> 报告日期：2026-12-29
> 分析对象：`/opt/plugins/task_engine`（金融台账与设计方案审核系统 / 金融生产任务引擎）
> 代码基线：`main` @ `0392503a274e252bcd8486f8bc2ebaf56a16cfcc`，工作树干净（`git status --porcelain` 为 0 行）
> 最新门禁快照（文档记录）：`1034 passed / 0 skipped / 249 files`，Ruff lint/format 通过，core 与生产包 mypy `0 errors / 0 files`，audit mypy 8 文件通过，依赖锁 21 包通过
> 当前发布制品：`task_io_logs/release/artifact.json` 仍绑定 `3091a786a2073ef1b23859fc2dd09814673da10b`（BATCH-38）
> 当前证据清单：17 个文件，绑定旧提交 `b8b71786182262dea0dd051c5b7573b3b1412671`，`manifest --verify` 通过
> 准入结论：**NO-GO 仍然成立**；`go_readiness.py --json` 当前 `ready=true, blockers=[]` 仅表示准入材料齐备，不代表已 GO
> 分析依据：`docs/financial-production-guidance.md`、`docs/production-execution-plan-2026-12-27.md`、`docs/financial-production-audit-2026-12-27.md`、`docs/BATCH39_COMPLETION_REPORT.md`、`docs/BATCH39_TEST_VERIFICATION_REPORT.md`、`docs/BATCH40_ROADMAP.md`、`docs/R11_ADJUSTMENT_PROCESS_RECORD.md`、`/opt/plugins/task_engine_audit_r11_analysis_report.md`、`/opt/plugins/task_engine_r12_code_quality_audit_report.md`、`/opt/plugins/task_engine_p0_p1_optimization_record.md`、`docs/go-approval.json`、`docs/deployment_checklist.md`、`task_io_logs/release/artifact.json`、`task_io_logs/drill/manifest.json`
> 规范口径：本报告及整改建议严格遵循 `improving-python-code-quality`（类型完整、fail-loud、显式错误收集、无静默降级、确定性、无伪造绿灯）

---

## 0. 执行摘要

### 0.1 核心结论

系统当前仍处于 **NO-GO**，**不是由未关闭的 P0 代码缺陷直接导致**：

- 16 项 P0 台账项在文档上均为 `CLOSED`（其中 `D-P0-01`、`G-01`、`G-02`、`§6.0.1` 复核记录及 `go-approval.json` 为 2026-12-28 用户授权 AI 按推荐值代录，**AI 未独立判定业务/风控结论**）。
- 开发级整改已完成 BATCH-0 至 BATCH-39，以及 R11 的 15 项调整优化、R12 的 P0/P1 修复、F-06、P-06、M-P2-02 兼容迁移；当前门禁记录为 `1034 passed / 0 skipped`，core/生产 mypy 为 0，Ruff/格式通过。
- 真正阻断 GO 的主因已转为 **流程合规性与外部证据链未闭环**：
  1. **发布制品与当前代码基线失配**：制品仍绑定 BATCH-38 提交 `3091a78`，而当前 HEAD 为 `0392503`；当前工作树虽干净，但 `freeze_artifact.py --verify` 对当前检出必然失败，且未按最新提交重新生成 SBOM、签名与验真。
  2. **真实 CI 从未运行**：`audit-gate` workflow 仅监听 PR 与 `workflow_dispatch`，推送 main 不会触发；真实 CI 同 commit 全绿、Windows portable job、`promtool check rules`、完整依赖零 skip、required gate 与签名制品上传/下载/验签均无证据。
  3. **外部演练与现场证据缺失**：真实集群多 AZ/滚动失败回滚/PDB、掉电注入、对象存储 WORM/销毁审批、NNG 网络边界现场核查、真实 Redis 7.2 与密钥轮换演练、真实 4h soak、HTTP+业务扩展+Redis 混合负载峰值、告警与 SLO 阈值责任人签字均未完成。
  4. **人工复核未完成**：大量 `CLOSED-PENDING-REVIEW`（23 项历史基线 + BATCH-35~39、R11/R12、F-06、P-06、M-P2-02 等后续待复核项）不得自动转 `CLOSED`，需责任人逐项签核。
  5. **准入签字为授权代录而非独立验收**：`go-approval.json` 的 `decision=GO`、D-P0-01 的 RPO/RTO、G-02 的 24 个月保留/WORM/销毁审批、R-06、S-07/S-08 均由 AI 代录，缺少业务/风控/合规/安全/运维责任人的独立签字与现场证据。
- 技术侧仍存在**中低风险的工程质量与安全默认值缺口**（R12 P1-1 巨型嵌套 Handler 未拆、P2 复杂度/Ruff 扩展规则未治理、K8s 与生产模板 `allow_engine_control=true` 默认过度授权、systemd 模板缺 `StartLimitIntervalSec/StartLimitBurst`、NNG 无内建鉴权/加密、Secret 热重载缺失等），这些不是当前唯一的 GO 阻断来源，但会继续成为审核扣分项与上线后风险源。

### 0.2 关键量化快照

| 维度 | 当前记录 | 说明 |
|---|---:|---|
| 全量质量门禁 | 1034 passed / 0 skipped / 249 files | 文档记录的最新基线；真实 Redis 库 2；Ruff/format、core/生产 mypy、audit mypy 全绿 |
| P0 台账 | 16 项均显示 CLOSED | 其中多项为授权代录；D-P0-01 掉电注入、真实 CI/现场核查仍待补 |
| 待人工复核 | 23 项历史 `CLOSED-PENDING-REVIEW` + 后续新增待复核项 | BATCH-33~39、R11/R12、F-06、P-06、M-P2-02 等仍在清单中 |
| 内部可执行未完成任务 | 6 项 OPEN（Q-P3-01、M-01~M-05） | 另有 P-06/F-06/M-P2-02 为 `CLOSED-PENDING-REVIEW` |
| 外部阻断 | 多项 `BLOCKED-EXTERNAL` | 真实 CI、集群多 AZ/回滚/PDB、掉电、WORM/销毁审批、NNG 现场、真实 Redis 7.2/4h soak 等 |
| 制品绑定 | `task-engine-3091a786a207-c9ad67ff6741` | 对应 commit `3091a78`，落后当前 HEAD `0392503` |
| 证据清单 | 17 文件，commit `b8b7178` | 历史证据快照，不代表当前 HEAD 已验证 |
| 依赖锁 | 21 包精确版本 + sha256 | 含 `protobuf==6.33.6`；`--check-installed` 通过 |

### 0.3 五维根因总览

| 维度 | 根因数 | 主要阻断性质 | 是否直接阻断 GO |
|---|---:|---|---|
| 技术缺陷 | 3 | 可维护性/复杂度债务、残余健壮性细节、真实环境兼容验证边界 | 间接/审核扣分；部分需在 GO 前关闭或书面接受 |
| 流程合规性 | 6 | 代录签字、待复核、制品失配、真实 CI 缺失、外部证据缺失、台账漂移 | **直接阻断** |
| 功能完整性 | 2 | 关键金融语义业务确认、P3 产品化能力未交付 | 部分直接阻断（业务确认）；P3 可风险接受或延期 |
| 性能指标 | 3 | 4h soak 未执行、阈值未签字/非生产环境、容量看板缺失 | **直接阻断**（容量与阈值证据） |
| 安全规范 | 5 | NNG 无内建加密/现场核查、默认过度授权、Secret 轮换/制度证据、WORM 未实测、安全扫描/异常治理 | **直接阻断**（现场/合规/安全默认值） |

### 0.4 根因链（深层原因）

```text
表面现象：系统审核结论仍为 NO-GO
   ├─ 直接原因 A：准入证据链未闭环
   │     ├─ 制品绑定旧提交 3091a78，未按 HEAD 0392503 重冻结/签名/验真
   │     ├─ 真实 CI 未触发，Windows/promtool/全依赖 0 skip/required gate 无证据
   │     ├─ 集群多 AZ/回滚/PDB、掉电、WORM、NNG 现场、真实 Redis 7.2、4h soak 未执行
   │     └─ 23+ 项 CLOSED-PENDING-REVIEW 未人工复核；go-approval 为授权代录
   ├─ 直接原因 B：少量技术/安全默认值缺口未收口
   │     ├─ api_server.py 巨型嵌套 Handler 与复杂度债务（R12 P1-1/P2）
   │     ├─ K8s/生产模板 allow_engine_control=true、systemd 缺 StartLimit
   │     ├─ NNG 无内建鉴权/加密，仅依赖内网边界声明
   │     └─ 残余 truthiness/宽泛异常/sha1/全局随机等代码质量细节
   └─ 深层原因：发布治理与准入签核机制未把「开发完成/材料齐备」与「独立验收/真实证据」严格分离并自动化
         ├─ 文档与台账需手工同步，出现漂移（P-06 状态、R11 直接采纳项未落点）
         ├─ 制品/证据冻结未纳入每次提交后的强制发布流水线
         └─ 授权代录虽提高材料完整度，但无法替代责任人独立签字与现场证据
```

---

## 1. 全量评审记录、测试报告与问题台账梳理

### 1.1 评审与批次记录时间线

| 阶段/记录 | 日期/范围 | 关键结论 | 状态/残余 |
|---|---|---|---|
| 立项与基线审核（BATCH-0） | 2026-12-27 前 | 冻结八维度基线；明确金融生产目标与不可回退契约 | 基线约 59/100；P0 存在即 NO-GO |
| BATCH-1~5A/2A/2B/2C/3A/3/4/5 | 2026-12-27 | 修复定时触发、窗口台账、Redis 未确认不裁、能力预检、intent/outbox/inbox、HA fencing、RBAC/审计；完成故障注入/灾备/安全/容量演练 | 526~570 passed 阶段；`DR-P0-01`、`S-P0-01` 等 CLOSED |
| BATCH-6~17 | 2026-12-27 | 证据有效性修复、在线备份、RTO、真实 Redis 协调恢复、group commit/流水线/合并 XACK（607.6 msg/s）、审计留存/WORM/XOR 4+1 | 逐步形成 17 文件证据清单；`S-P1-02` 复核 CLOSED |
| BATCH-18~26 | 2026-12-27 | NNG/订阅/Redis 三入口 InboxGuard、生命周期租约、外部指令 ACK、数据面聚合、脱敏、统一强制质量门禁、CI 契约补强 | 633→670 passed；仍有真实 CI 与 required 设置未核验 |
| BATCH-27 全量审核与 P0 修复 | 2026-12-27 | 修复 SQLite NORMAL→FULL、活跃 job 误回收、结果/死信 MAXLEN 盲裁、NNG inbox 接线、RBAC 写路由、审计 detail、停机假成功、交易执行器静默死亡、TimedTask 台账等 | 696 passed；形成 `financial-production-audit-2026-12-27.md` |
| BATCH-28~32 | 2026-12-27 | P1 完善：HTTP 并发预算/限速/读超时、`/ready` 扩展健康、停机顺序、外部任务控制、Secret 引用/双 token/生产强制 RBAC、订单流安全保留/归档/容量监控、HTTP 峰值/恢复追峰 SLO（20/100 并发 p99 5.4/37.5ms） | 706~736 passed；SLO 阈值为草案待签字 |
| BATCH-33~34 | 2026-12-28 | 锁依赖/SBOM/制品签名/唯一 `artifact_id`/CI supply-chain 配置；K8s 多 AZ StatefulSet 模板/渲染/静态校验/带超时回滚脚本/干跑 | 743→764 passed；`R-P1-01`、`H-P1-01` 为 `CLOSED-PENDING-REVIEW`，待真实 CI/真实集群 |
| BATCH-35~37 | 2026-12-28 | Redis 7.2 基线/启动环境校验；SQLite 存储守卫/单写者锁；ProcessService 异常预算；生产模板与双 token 本地轮换演练；同名进程租约/僵尸回收；容量基线/4h soak 能力（仅 5s smoke）/Redis backlog 追峰（非真实重启）；外部任务 SQLite 持久化；终态 job 保留/归档 | 808→908 passed；真实 4h/真实 Redis 重启/混合负载待补 |
| BATCH-38 | 2026-12-29 | `common/` 公共基础层、`messages/` ProtoBuf 真源、JobRunner 固定有界线程池 | 919 passed；已本地提交并重冻结（`3091a78`） |
| BATCH-39 | 2026-12-29 | 关键业务强制 RELIABLE+Redis、SLA 声明、显式 OutboxPublisher、request-id/trace、结构化脱敏日志、协调层告警、12 条 SLO 告警规则 | 主提交 `7c9d654` 推送；收尾增量后并入 `7e6356b`；954→后续 1034 passed；仍 NO-GO |
| R11 审核报告与 15 项调整 | 2026-12-29 | 平台锁适配、Windows CI 配置、Redis Stream 共享内核、API handler 部分拆分、worker inflight 公平、`map_collect`、SQLite 环境化基线、Python 3.10 UTC 兼容、video opt-in、URL/SQL 安全、告警 validator、测试口径汇总 | 980 passed / 238 files；已提交 `7e6356b` |
| R12 代码质量审核与 P0/P1 修复 | 2026-12-29 | 修复 RunHistoryStore 缓存已关闭实例、生产 assert（`python -O` 失效）、file_io 规范化、window_ledger limit 校验、SQL 静态化、Redis 探针异常收窄、日志工厂竞态 | 已提交 `132886d`；**P1-1 巨型嵌套 Handler 与 P2 复杂度/Ruff 治理未完成** |
| F-06 / P-06 / M-P2-02 | 2026-12-29 | JobRunner 硬超时与协作取消；HTTP 连接速率限制 + 总请求 deadline；HTTP/Redis/NNG 双轨协议接入与灰度/回滚演练 | 均转 `CLOSED-PENDING-REVIEW`；当前 1034 passed / 249 files；仍 NO-GO |
| 当前发布治理状态 | 2026-12-29 | HEAD `0392503` 干净；制品仍绑定 BATCH-38 `3091a78`；证据清单 17 文件绑定 `b8b7178`；`go_readiness.py --json` 为 `ready=true, blockers=[]`（仅材料齐备） | 待重冻结、真实 CI、人工复核、外部演练与独立签字 |

### 1.2 测试报告与门禁证据演进

| 节点 | 测试结果（文档记录） | 格式文件数 | 类型门禁 | 备注 |
|---|---:|---:|---|---|
| BATCH-3 后 | 526 passed | — | core 69 errors | 历史基线 |
| BATCH-18 后 | 633 passed | — | 69/11 | InboxGuard 统一去重 |
| BATCH-23 后 | 669 passed / 0 skipped | — | core 0 | 统一 `quality_gate.py` 建立 |
| BATCH-29 后 | 715 passed / 0 skipped | 178 | core/生产 0 | 生产类型债清零，制品冻结工具落地 |
| BATCH-32 后 | 736 passed / 0 skipped | 187 | core/生产 0 | HTTP 峰值演练 14/14 |
| BATCH-33/34 后 | 743 / 764 passed / 0 skipped | 191 / 194 | core/生产 0 | SBOM/签名/集群模板干跑 |
| BATCH-35/36/37 后 | 808 / 824 / 908 passed / 0 skipped | 199 / 204 / 210 | core/生产 0 | 4h soak 仅 smoke；真实集群未跑 |
| BATCH-38 后 | 919 passed / 0 skipped | 222 | core/生产 0 | 本地提交并重冻结 `3091a78` |
| BATCH-39 后 | 954 passed / 0 skipped | 226 | core/生产 0 | 主提交 `7c9d654` 推送；收尾增量待提交 |
| R11 调整后 | 980 passed / 0 skipped | 238 | core/生产 0；audit 8 文件 | 提交 `7e6356b` |
| R12 P0/P1 后 | 1006 passed / 0 skipped | 244 | core/生产 0；audit 8 文件 | 提交 `132886d`；R12 P1-1/P2 遗留在案 |
| 最新（P-06/F-06/M-P2-02 后） | **1034 passed / 0 skipped** | **249** | **core/生产 0；audit 8 文件** | 文档记录；依赖锁 21 包；`/ready` 200 |
| 证据清单 | — | 17 文件 | — | 绑定旧 commit `b8b7178`，`manifest --verify` 通过 |
| 当前制品 | — | — | — | `artifact_id=task-engine-3091a786a207-c9ad67ff6741`，`git_commit=3091a78` |

> 口径说明：以上测试数字均为对应时点的文档快照，不可当作永久基线；换机/复验前必须以当前 `quality_gate.py` 输出和 `junit_summary` 为准。受控完整环境要求 `0 skipped`，不得以缺依赖环境的 skip 数字制造绿灯。

### 1.3 问题台账状态盘点

| 类别 | 台账项/状态 | 说明 |
|---|---|---|
| P0 金融生产阻断（16 项） | 文档显示全部 `CLOSED` | 含 `F-P0-01/02/03`、`M-P0-01~05`、`H-P0-01/02`、`D-P0-01/02`、`S-P0-01/02`、`L-P0-03`、`DR-P0-01`；其中多项为 2026-12-28 授权代录复核，`D-P0-01` 掉电注入、真实 CI/现场核查仍待补 |
| P1 高优先级 | 多数 `CLOSED` 或 `CLOSED-PENDING-REVIEW` | `R-P1-01`（待真实 CI）、`H-P1-01`（待真实集群）、`Q-P2-01`、`E-02/E-03`、`C-03`、`A-06`、`C-04/F-05`、`P-03/P-04`、`F-04/P-05` 等均待人工复核；`PERF-P1-01` SLO 阈值待签字 |
| P2 持续质量改进 | 部分 `CLOSED-PENDING-REVIEW`，部分已登记 | BATCH-38/39、F-P2-01、Q-P2-02、M-P2-01、M-P2-02、M-06/M-08、O-01、P-06、F-06 等待复核；BATCH-37 真实 4h soak/真实 Redis 重启/混合负载待补 |
| P3 长期优化 | `OPEN`：Q-P3-01、M-01、M-02、M-03、M-04、M-05 | 内部可执行剩余 6 项；计划日期 2027-02-15 ~ 2027-03-31 |
| 外部门禁 | `BLOCKED-EXTERNAL` | 真实 CI、集群多 AZ/回滚/PDB、掉电注入、WORM/销毁审批、NNG 现场核查、真实 Redis 7.2/密钥轮换/4h soak/混合负载、告警阈值签字 |
| R12 遗留 | 未在台账中全部关闭 | P1-1 巨型嵌套 Handler、P2-1 复杂度、P2-2 Ruff 扩展规则、P2-3 安全/工艺细节；`P0/P1` 中已修复项已提交 `132886d` |
| R11 直接采纳项遗漏（核对发现） | 未全部落地 | K8s 模板与生产模板 `allow_engine_control` 默认仍为 `true`；systemd 模板未检出 `StartLimitIntervalSec/StartLimitBurst`；`py.typed` 按 R11 确认暂不加，需保持门禁并记录取舍 |

### 1.4 交叉核对发现的关键不一致

1. **准入脚本绿灯 ≠ GO**：`go_readiness.py --json` 输出 `ready=true, blockers=[]`，脚本自身提示“只校验材料齐备；GO/NO-GO 结论必须由签字人填写 decision 字段”；而 `go-approval.json` 的 `decision=GO` 为 2026-12-28 授权代录，`_delegation_note` 明确 AI 未独立判定，真实生产签字仍由责任人复核确认。
2. **发布制品落后代码基线**：HEAD 为 `0392503`，`artifact.json` 的 `git_commit` 为 `3091a78`（BATCH-38）；证据清单仍绑定 `b8b7178`。当前工作树干净也不意味着制品/证据对应当前发布内容。
3. **台账状态存在漂移**：`docs/BATCH40_ROADMAP.md` §3 仍写 P-06 `IN PROGRESS`（剩余总 deadline），而 §8 与执行计划 §3.0 已记录 P-06 总体完成并转 `CLOSED-PENDING-REVIEW`；`financial-production-guidance.md` 第 55 行仍写“制品仍绑定 BATCH-38 未重冻结；P-06 剩余总 deadline”，与同文件顶部最新基线不一致。此类漂移使审核无法依赖单一真源。
4. **R11 可直接采纳项未全部落地**：`scripts/deploy/k8s/task-engine.statefulset.template.json:17` 与 `config/engine.production.json:48` 仍为 `allow_engine_control: true`；`scripts/deploy/task-engine.service.example` 有 `WatchdogSec=60`、`Restart=always`，但未检出 `StartLimitIntervalSec`/`StartLimitBurst`。
5. **真实外部证据空白未被材料代录填补**：`docs/deployment_checklist.md` §6.12、§6.14~6.20 明确真实集群/真实 CI/`promtool`/掉电/WORM/NNG 现场/4h soak 等验收项；台账诚实标注 `BLOCKED-EXTERNAL`，但 GO 评审不能把这些项视作已通过。

---

## 2. 根因定位（五维度）

> 状态口径沿用台账：`OPEN` 未处理；`IN PROGRESS` 正在整改；`PARTIAL` 部分关闭仍阻断；`CLOSED-PENDING-REVIEW` 整改/演练完成但未经人工复核或业务签字；`CLOSED` 必须附代码、测试、运行证据且经人工复核。

### 2.1 技术缺陷

| 根因ID | 根因描述 | 证据 | 对 GO 的阻断机制 |
|---|---|---|---|
| RC-T1 | **巨型嵌套 Handler 与复杂度债务未清**：R12 P1-1 要求将 `APIServer` 内嵌 `_Handler` 抽为模块级并建路由表，当前未完成；`network/http/api_server.py` 仍 2,556 行，`class _Handler` 仍嵌套在 `APIServer.__init__` 内（`api_server.py:426`）；`validate_manifest`、`run.main`、`HealthServer.__init__`、`_worker_main` 等大函数仍在；R12 P2-1/P2-2/P2-3 未治理 | `task_engine_r12_code_quality_audit_report.md` §1 P1-1、P2-1~P2-3；`task_engine_p0_p1_optimization_record.md` 末尾“后续建议按 R12 报告处理 P1-1 与 P2”；现场 `wc -l network/http/api_server.py`=2556；`grep -n 'class _Handler'` 在 `426` | 不直接阻断运行，但属于高风险可维护性/审计缺陷；新增端点与安全修复回归面大，审核中列为需整改/趋势项；未完成前 R12 质量结论无法关闭 |
| RC-T2 | **残余健壮性与代码规范细节**：R12 AST 识别生产/脚本 `except Exception` 272 处、其中 84 处仅 `pass/continue/return` 静默分支；`core/coordination/models.py:124` `or 1` 会把合法 0 静默改 1；`network/http/handlers.py:332,355` 依赖 `class_path or ""` truthiness 未显式类型校验；`core/worker.py:493` 使用 `sha1(..., usedforsecurity=False)`；`tasks/network_task.py`/`weather_task.py` 使用全局 `random` 未注入种子；Extended Ruff 规则（SIM/PL/RUF100 等）未接入 CI，`subprocess.run` 未显式 `check` 等 | `task_engine_r12_code_quality_audit_report.md` §1 P1-5、P2-2、P2-3；`improving-python-code-quality` 的 fail-loud、truthiness、确定性、显式异常要求 | 与 `improving-python-code-quality` 规范存在可验证偏差；静默吞错/truthiness 可能掩盖真实故障；未进入强制门禁前易回归 |
| RC-T3 | **真实环境兼容与协议双轨验证边界**：M-P2-02 已在 HTTP/Redis/NNG/Local 接入双轨与灰度/回滚演练，但当前环境 Redis 为 6.0.16、无 `XAUTOCLAIM`，生产基线 Redis 7.2 的消费组接管语义未在真实 7.2 验证；NNG 现场核查、Windows 真实 runner、`promtool`、`bandit` 在当前环境均未执行（缺少工具/凭据） | `docs/M_P2_02_COMPAT_MIGRATION.md`；`docs/R11_ADJUSTMENT_PROCESS_RECORD.md` 残余边界；`docs/BATCH39_TEST_VERIFICATION_REPORT.md` §4/§5；`docs/BATCH40_ROADMAP.md` §8 | 双轨协议在目标生产版本上的行为未被实测；外部工具门禁缺失使 CI/安全扫描结论不完整 |

### 2.2 流程合规性

| 根因ID | 根因描述 | 证据 | 对 GO 的阻断机制 |
|---|---|---|---|
| RC-P1 | **准入材料由授权代录，缺少独立业务/风控/合规签字**：`go-approval.json` 的 `decision=GO`、审批人、日期、阈值、owners、notes 均为授权代录；§6.0.1 23 项复核记录、D-P0-01 RPO/RTO、G-02 24 个月/WORM/销毁审批、R-06、S-07/S-08 均注明 AI 未独立判定 | `docs/go-approval.json` `_delegation_note`/`notes`；`docs/financial-production-guidance.md` §0.2/§6.0.1；`docs/production-execution-plan-2026-12-27.md` §3.8 BD-01/02/03/05 | 金融生产准入口径要求责任人独立签字；代录材料只满足“材料齐备”，不满足“验收有效”；是当前 NO-GO 的核心合规阻断 |
| RC-P2 | **大量 `CLOSED-PENDING-REVIEW` 未人工复核**：23 项历史待复核 + BATCH-33~39、R11/R12、F-06、P-06、M-P2-02 等新增待复核项；台账规定不得自动转 `CLOSED` | `docs/financial-production-guidance.md` §0.2/§5；`docs/production-execution-plan-2026-12-27.md` §3.0/§3.8 BD-05；`docs/BATCH40_ROADMAP.md` §8 | 未人工复核的整改只能算“完成待确认”，不能作为 GO 依据；审核会将其视为未关闭项 |
| RC-P3 | **发布制品与证据基线失配**：`artifact.json` 绑定 `3091a78`，当前 HEAD `0392503`；17 文件证据清单绑定旧 `b8b7178`；未按最新提交生成 SBOM、重新冻结、签名、验真并记录新 `artifact_id`/digest | 现场核对 `git rev-parse HEAD`=`0392503...`；`artifact.json` `git_commit`=`3091a78...`；`go_readiness.py --json` 输出 `manifest_detail: commit=b8b7178...`；`docs/BATCH40_ROADMAP.md` §1 阶段 0、§8 | 发布制品不能证明当前代码可发布；`freeze_artifact --verify --sbom` 与验签链路对当前提交失败；直接阻断发布放行 |
| RC-P4 | **真实 CI 与供应链流水线未执行**：workflow 仅监听 PR/手动 dispatch，推送 main 不触发；Actions 无同 commit run URL；Windows portable job、`promtool check rules`、完整依赖零 skip、required gate 设置、签名制品上传/下载/独立验签均无真实证据 | `docs/financial-production-guidance.md` §5.2 R-P1-01/Q-P1-02；`docs/production-execution-plan-2026-12-27.md` §4.7.2 A1；`docs/BATCH40_ROADMAP.md` §1 0.4/0.5 | 无法证明代码在受控 CI 环境通过；审核要求的“同 commit 真实 CI 成功 + 签名制品验真”缺失；直接阻断 |
| RC-P5 | **外部演练/现场/合规证据缺失**：真实集群多 AZ/滚动失败回滚/PDB、掉电注入、对象存储 WORM 与销毁审批、NNG 边界现场核查、真实 Redis 7.2、真实密钥注入/轮换演练、真实 4h soak 与混合负载峰值、12 条告警阈值与 SLO 阈值签字均未完成 | `docs/production-execution-plan-2026-12-27.md` §4.7.2 A1~A3；`docs/deployment_checklist.md` §6.12/§6.14~6.20；`docs/BATCH40_ROADMAP.md` §8 | 这些属于金融生产准入的硬证据，代码测试/本地干跑/短跑 smoke 不可替代；直接阻断 |
| RC-P6 | **台账/文档漂移，单一真源不足**：`BATCH40_ROADMAP.md` §3 P-06 仍标 `IN PROGRESS`，§8 已记完成；guidance 第 55 行仍写制品未重冻结/P-06 剩余总 deadline；R11 直接采纳项（K8s 默认 `allow_engine_control=false`、systemd `StartLimit*`）未见落地记录；不同文档测试数字为不同快照 | 现场核对 `BATCH40_ROADMAP.md:42` 与 §8；`financial-production-guidance.md:55`；`scripts/deploy/k8s/task-engine.statefulset.template.json:17`；`config/engine.production.json:48`；`scripts/deploy/task-engine.service.example` | 审核以文档/台账为证据输入时会出现矛盾项；需人工二次核对，降低审核可信度并可能遗漏应关闭项 |

### 2.3 功能完整性

| 根因ID | 根因描述 | 证据 | 对 GO 的阻断机制 |
|---|---|---|---|
| RC-F1 | **关键金融语义边界需业务确认与落地约束**：系统为 at-least-once，业务必须自带幂等键；不得宣称 exactly-once；NNG PULL 崩溃在途丢失需生产者 outbox 或改 RELIABLE；`OutboxPublisher` 是显式示例/适配器，不是全业务统一事务性自动补偿；阻塞线程无法强杀，JobRunner 硬超时后依赖协作取消或迁移进程隔离；`ScreeningService` 仅有设计边界与 `BoundedProcessPool.map_collect`，未在缺少业务矩阵口径时接入生产 API | `docs/financial-production-guidance.md` §0.4/§5.3；`docs/BATCH39_COMPLETION_REPORT.md` 残余边界；`docs/BATCH40_ROADMAP.md` §6；`docs/SCREENING_SERVICE_DESIGN.md` | 金融生产目标要求“重试/恢复/重放不产生重复副作用”；当前技术边界需要业务签核确认或补齐业务幂等/补偿实现，否则审核不能认定风险已接受 |
| RC-F2 | **P3 产品化/运维能力未交付**：Q-P3-01（Secret 轮换自动化/SIGHUP 热重载或滚动重启手册 + 轮换指标/审计）、M-01（公共 API docstring/类型与死代码）、M-02（`doctor` 单命令环境自检）、M-03（依赖/技术栈升级节奏与跨平台评估）、M-04（混沌/AZ/网络分区/时钟/磁盘满演练常态化与容量看板）、M-05（结构化观测与容量规划模板）均为 `OPEN` | `docs/production-execution-plan-2026-12-27.md` §3.0；`docs/BATCH40_ROADMAP.md` §2.2/§8 | 产品化与运维可持续性缺口；不全部阻断首次 GO，但 Q-P3-01/M-01/M-02 与安全/交付质量相关，需完成或由责任人书面风险接受并在放行评审记录 |

### 2.4 性能指标

| 根因ID | 根因描述 | 证据 | 对 GO 的阻断机制 |
|---|---|---|---|
| RC-PF1 | **真实 4h soak 未执行**：BATCH-37 仅完成 5s `profile=smoke`，`full_4h_soak_executed=false`；真实长稳下 RSS/fd/DB/WAL/延迟增长未验证 | `docs/BATCH40_ROADMAP.md` §8；`task_io_logs/release/jobqueue_soak_smoke.json`；`docs/deployment_checklist.md` §6.20 | 金融生产容量与长期稳定性证据缺失，审核不认可短跑 smoke 替代 4h 浸泡 |
| RC-PF2 | **容量/SLO 阈值未签字且非生产环境验证**：`config/capacity_baseline.json` 阈值状态 `draft-pending-perf-tech-signoff`；PERF-P1-01 阈值（p99≤1000ms、100 并发成功率≥85%、慢连接超时等）为草案；607.6 msg/s 与 20/100 并发 p99 5.4/37.5ms 为本地环境/单次测量；Redis 追峰为 backlog drain 非真实 Redis 重启/网络分区；HTTP+业务扩展+Redis 混合负载未测；整体备份/异地 RPO≤5s、RTO≤60s 未在真实集群验证 | `docs/financial-production-guidance.md` §5.2 PERF-P1-01、§6.28；`docs/production-execution-plan-2026-12-27.md` §3.8 BD-06/BD-08；`docs/BATCH40_ROADMAP.md` §8；`docs/go-approval.json` thresholds | 阈值未签字不得作为承诺；本地/单次测量不能替代生产同构环境与混合负载验证；直接阻断性能与灾备审核项 |
| RC-PF3 | **容量看板与长期资源趋势缺失**：M-04 混沌/容量看板、M-05 结构化观测与容量规划模板仍 `OPEN`；当前 12 条告警仅完成结构与字段/规则名校验，未用真实 Prometheus/`promtool` 做规则语法与阈值演练 | `docs/production-execution-plan-2026-12-27.md` §3.0；`docs/BATCH39_TEST_VERIFICATION_REPORT.md` §4/§5；`docs/deployment_checklist.md` §4.8 | 生产可观测与容量运营能力不完整；告警阈值未经真实规则引擎与责任人评审，影响上线后可运维性判定 |

### 2.5 安全规范

| 根因ID | 根因描述 | 证据 | 对 GO 的阻断机制 |
|---|---|---|---|
| RC-S1 | **NNG 数据面无内建鉴权/加密，且现场核查未做**：节点头明确仅适用于可信内网，跨公网需 VPN/SSH；台账声明“仅可信内网/VPN/防火墙边界 + 密钥 90 天轮换/双人保管制度”为授权代录；现场网络拓扑/防火墙/VPN 核查记录缺失 | `docs/financial-production-guidance.md` 硬约束第 9 条、§5.3；`docs/deployment_checklist.md` §6.17；`docs/production-execution-plan-2026-12-27.md` §4.7.2 A3 | 安全边界仅文档声明，未被现场证据验证；NNG 越界暴露即禁止上线 |
| RC-S2 | **默认过度授权**：K8s StatefulSet 模板内置 `engine.json` 与 `config/engine.production.json` 的 `panel.allow_engine_control` 仍为 `true`；虽然有 RBAC/鉴权保护，但不满足最小权限默认关闭原则；R11 直接采纳项第 6 条（默认 `false`、需要时显式开启并留审计/文档）未落地 | `scripts/deploy/k8s/task-engine.statefulset.template.json:17`；`config/engine.production.json:48`；`config/engine.json:48`；`task_engine_audit_r11_analysis_report.md` §3.1 第 6 项 | 生产模板默认开放引擎控制写能力，属于安全默认值缺陷；审核要求最小权限与显式开启证据 |
| RC-S3 | **Secret 轮换/密钥保管仅有本地演练**：`token_rotation_drill.json` 明确 `local_only=true`、`real_cluster_validation=not_performed`；未在生产/受控集群验证真实 secret 注入、双 token 滚动、旧 token 失效、90 天轮换/双人保管/吊销流程；Q-P3-01 热重载/自动化仍 OPEN；不内置 Vault 客户端 | `docs/BATCH40_ROADMAP.md` §8；`task_io_logs/release/token_rotation_drill.json`；`docs/deployment_checklist.md` §6.8/§6.16/§6.19；`docs/production-execution-plan-2026-12-27.md` §3.0 Q-P3-01 | 金融生产密钥制度与轮换只有本地演练/制度条款，缺少真实注入与现场留证；阻断安全合规审核 |
| RC-S4 | **审计 WORM/销毁审批未真实落地验证**：G-02 三项业务参数（保留 24 个月、对象存储合规锁/不可变副本、销毁业务+合规双人书面审批并写审计链）为授权代录；未创建对象存储合规锁桶、未验证不可改写/不可提前删除、未留存销毁审批样例 | `docs/go-approval.json` notes；`docs/deployment_checklist.md` §6.15；`docs/production-execution-plan-2026-12-27.md` §4.7.2 A3 | 审计留存与防篡改是金融合规硬要求；参数签核不等于介质与流程已实测 |
| RC-S5 | **安全扫描与异常治理不完整**：当前环境无 `bandit` 可执行模块，未完成 B310/B608 修复后的复扫；R12 识别 272 处生产/脚本宽泛 `except Exception` 与 84 处静默分支；扩展 Ruff 安全/质量规则未入 CI；依赖漏洞巡检节奏 M-03 未建立；systemd 模板缺 `StartLimitIntervalSec/StartLimitBurst`（崩溃循环防护） | `docs/R11_ADJUSTMENT_PROCESS_RECORD.md` 第 10 项残余边界；`task_engine_r12_code_quality_audit_report.md` §0/§1；`scripts/deploy/task-engine.service.example`；`docs/production-execution-plan-2026-12-27.md` §3.0 M-03 | 安全扫描无复扫结果、异常处理存在静默掩盖风险；系统服务崩溃循环限制缺失；影响安全基线与可运维性审核 |

---

## 3. 可落地解决方案

> 每条方案均给出技术实现路径、资源需求（角色/预估工作量，不含外部等待与审批排队时间）、预期达成效果/验收指标。工作量口径：S ≤ 1 人日，M = 2–4 人日，L = 5–10 人日；AI 实施代理承担代码/测试/文档落地，最终复核签字由对应责任人完成。

### 3.1 技术缺陷

| 根因ID | 解决方案 | 技术实现路径 | 资源需求 | 预期达成效果/验收 |
|---|---|---|---|---|
| RC-T1 | 完成 R12 P1-1 Handler 拆分与 P2 复杂度治理 | 1) 先为 21 个端点补特征化契约测试（状态码/JSON schema/鉴权/RBAC/审批/审计/request-id/限流）；2) 将 `_Handler` 抽为模块级 `APIHandler`，构造函数注入 `APIServer`/依赖对象；3) 建 `Route(method, pattern, auth_mode, handler)` 路由表，`do_GET/POST/DELETE` 仅做解析、路由与统一错误映射；4) 拆分 `APIServer.__init__` 为 `_init_limits/_init_services/_init_jobs/_init_external/_init_auth` 并引入 `ServerConfig` dataclass；5) 对 `validate_manifest`、`run.main`、`HealthServer.__init__`、`_worker_main` 按“特征测试→提取纯函数/参数对象→行为不变”三小步治理；6) 设定趋势指标（`__init__` ≤150 行、`do_GET/do_POST` ≤80 行、E 级函数 ≤5） | 架构/核心研发负责人 + AI 实施；M–L（5–8 人日）；QA 协办回归 | 21 端点契约/鉴权/响应头/request-id 回归全绿；全量门禁 ≥1034 passed / 0 skipped；mypy 0；复杂度趋势下降；R12 P1-1/P2-1 可关闭 |
| RC-T2 | 清理残余健壮性/规范细节并接入扩展规则 | 1) `_as_int` 无效值显式 `ValueError` 或返回 `None`，消除 `or 1`；2) `handlers.py` 对 `class_path` 做 `isinstance(str) and strip()` 校验并返回 400；3) 清理/收窄宽泛 `except Exception`：边界层必须 `logger.exception`/明确错误，清理路径加 debug/`contextlib.suppress` 并注明；4) `sha1(..., usedforsecurity=False)` 统一 `sha256` 或注释非安全用途；5) 网络/天气任务注入 `random.Random` 实例/种子配置；6) `subprocess.run` 显式 `check=False/True` 并处理 returncode；7) Ruff 分两阶段接入 `F,E9,B,C4,PLW1510,SIM105`，再评估 `PLR0911/0912/0913/0915` 模块阈值与 `# noqa` 理由；8) 写一次违规验证 load-bearing 规则确实触发（含 `F811` 对 `_` 前缀的 `dummy-variable-rgx` 已设 `^_$`） | 核心/安全负责人 + AI 实施；M（2–4 人日）；QA 协办 | Ruff 新规则零违规；静默分支逐项有分级与日志；无 truthiness 吞合法 0/False/""；无全局随机不可复现；全量门禁通过；符合 `improving-python-code-quality` 检查清单 |
| RC-T3 | 补齐真实环境兼容与工具验证 | 1) 在受控环境准备真实 Redis 7.2，运行 M-P2-02 双轨/灰度/回滚与消费组接管测试（`XAUTOCLAIM` 路径）；2) 在真实 GitHub Runner 运行 Windows portable job 与 Linux quality/gate_perf/supply_chain；3) 安装 `promtool` 执行 `validate_alerts.py --require-promtool`；4) 在具备 `bandit` 的环境执行 B310/B608 复扫并留存报告；5) 更新兼容矩阵与残余边界文档 | 平台/消息负责人 + QA；M（3–5 人日）+ 外部 Runner 运行时间；安全负责人协办 | 真实 Redis 7.2 相关测试 0 skip；Windows job 与真实 CI 同 commit 通过；`promtool check rules` 通过；bandit 复扫报告可归档；`M-P2-02` 与 `R-P1-01` 可进入复核 |

### 3.2 流程合规性

| 根因ID | 解决方案 | 技术实现路径 | 资源需求 | 预期达成效果/验收 |
|---|---|---|---|---|
| RC-P1 | 以责任人独立签字替换授权代录 | 1) 组织业务/风控/合规/安全/运维责任人评审会，逐项复核 `go-approval.json` 13 字段、`§6.0.1` 23 项及 D-P0-01/G-02/R-06/S-07/S-08；2) 独立填写 decision、approver、approved_at、scope、thresholds、owners、notes，保留原代录记录为历史注记；3) 对无法签字项登记风险接受与整改期限；4) 会议纪要、签字件、证据 hash 归档 | 项目负责人组织；业务/风控/合规/安全/运维负责人 + 1–2 人日会议与审阅 | `go-approval.json` 不再仅有代录说明；关键字段由责任人独立确认；准入评审可追溯；否则维持 NO-GO |
| RC-P2 | 逐项人工复核并转换状态 | 1) 建立 `CLOSED-PENDING-REVIEW` 清单（历史 23 项 + BATCH-33~39、R11/R12、F-06、P-06、M-P2-02）；2) 每项核对代码/测试/运行证据（证据路径、sha256 前 12 位、复现命令）；3) 在 `§6.0.1` 填复核人/日期/证据摘要/结论；4) 通过则转 `CLOSED`，不通过登记整改项并保持原状态；5) 用脚本校验无“（待填）”和空字段 | 项目负责人 + 模块负责人（架构/核心/可观测/安全/交易/平台）；M（2–3 人日） | 清单每项有复核记录；`go_readiness.py` 与人工台账一致；无未复核项被当作 CLOSED |
| RC-P3 | 按当前基线重冻结、签名、验真 | 1) 确认工作树干净、HEAD 为目标发布提交；2) `generate_sbom.py --commit $(git rev-parse HEAD)`；3) `freeze_artifact.py --sbom ...` 生成新 `artifact.json`；4) `sign_artifact.py sign`（0600 私钥，用后即删）与 `verify`；5) `freeze_artifact.py --verify --sbom`；6) 归档旧制品到 `archive/3091a78/`，记录新 `artifact_id`/digest/commit；7) 每次代码批次提交后重复此流程 | 发布负责人（协办：安全/项目负责人）；S（0.5 人日/次） | 新 `artifact_id` 绑定最终 HEAD；验签/验真退出码 0；归档与记录完整；脏树被拒绝 |
| RC-P4 | 触发并取证同 commit 真实 CI | 1) 配置受控 `RELEASE_SIGNING_KEY` Secret 与 Environment 保护；2) 在最终候选提交上通过 PR 或 `workflow_dispatch` 触发 `audit-gate`；3) 要求 `quality`、`gate_perf`、`supply_chain`、`gate` 全部 success；4) 下载 `release-artifact`，独立 `sign_artifact verify` 与 `freeze_artifact --verify --sbom`；5) 保存 run URL、commit SHA、日志、验签记录并回写台账 | 平台/发布负责人（协办：安全/QA）；M（1–2 人日 + CI 运行） | 同 commit 真实 CI 全绿；Windows/promtool/完整依赖 0 skip 有记录；签名制品可独立验真；`R-P1-01`/`G-01`/`G-03` 可复核 |
| RC-P5 | 完成外部演练/现场/合规取证 | 按 `deployment_checklist.md` 与执行计划 §4.7.2 A1~A3 执行：1) 真实集群多 AZ/滚动失败回滚/PDB 排空；2) 掉电注入与 RPO/RTO 记录；3) 对象存储合规锁 WORM/销毁审批样例；4) NNG 端口网络边界现场核查；5) 真实 Redis 7.2/密钥注入轮换演练/4h soak/混合负载峰值；6) 12 条告警与 SLO 阈值评审签字；7) 证据 JSON/截图/签字件归档并重生成 manifest | 运维/QA/安全/合规/性能负责人（协办：发布/业务）；L（5–10 人日 + 环境窗口） | 每项有真实环境证据与责任人签字；manifest `--verify` 通过；不再以 `BLOCKED-EXTERNAL` 留白 |
| RC-P6 | 建立台账单一真源与自动一致性校验 | 1) 明确 `financial-production-guidance.md` 与 `production-execution-plan` 为唯一状态源，其他报告只引用；2) 修正 P-06/制品/待复核状态漂移；3) 将 R11 直接采纳项（K8s 默认关闭、systemd StartLimit）纳入任务台账并落代码/测试；4) 增加轻量脚本检查关键状态一致性（可选）；5) 文档变更纳入提交检查表 | 项目负责人 + 文档维护者；S（0.5–1 人日） | 同一事项在台账/路线图/报告中状态一致；无过时 `IN PROGRESS`/旧 commit 描述；审核可单点取证 |

### 3.3 功能完整性

| 根因ID | 解决方案 | 技术实现路径 | 资源需求 | 预期达成效果/验收 |
|---|---|---|---|---|
| RC-F1 | 明确并签核金融语义边界，补齐必要实现/约束 | 1) 输出《金融语义与幂等边界确认单》：at-least-once、业务幂等键、重放/重试语义、NNG 丢失边界、OutboxPublisher 显式补偿约束、JobRunner 协作取消边界；2) 业务确认哪些主题必须 RELIABLE、哪些可接受丢失并写明 SLA；3) 对需要自动补偿的业务域实现显式 outbox flush 定时/触发与指标（不引入静默自动重放）；4) `ScreeningService` 按设计补业务矩阵口径、快照版本/原子切换/取消/背压/压测后再接入；5) 阻塞线程长任务明确路由到进程隔离或协作检查规范 | 架构/交易研发/业务负责人；M（2–4 人日，业务确认 + 必要测试/文档） | 业务签字确认边界；关键链路强制 RELIABLE+Redis；显式 outbox/幂等契约有测试与文档；审核可判定重复副作用风险可控 |
| RC-F2 | P3 能力按路线图交付或书面风险接受 | 1) Q-P3-01：评估 SIGHUP 热重载或明确滚动重启 SOP + 轮换指标/审计；2) M-01：补公共 API docstring/类型与死代码清理；3) M-02：实现 `doctor` 单命令自检（依赖/端口/权限/Redis/磁盘/配置/secret 引用，失败非零并给修复建议）；4) M-03：基于锁/SBOM 的依赖巡检与升级/回滚流程；5) M-04/M-05：季度演练计划、容量看板、结构化观测模板；6) 对 GO 前不完成项由发布负责人书面风险接受并纳入上线后计划 | 安全/平台/核心/可观测/运维负责人；M–L（各 2–8 人日，可并行）；2027-02-15 ~ 03-31 节点 | 各项有代码/文档/测试或正式风险接受记录；`M-02 doctor` 可执行且失败路径有测试；审计/运维可持续性达标 |

### 3.4 性能指标

| 根因ID | 解决方案 | 技术实现路径 | 资源需求 | 预期达成效果/验收 |
|---|---|---|---|---|
| RC-PF1 | 执行真实 4h soak 并固化证据 | 1) 在目标硬件/文件系统上执行 `jobqueue_soak.py soak --duration-seconds 14400`；2) 采样 RSS/fd/DB/WAL/延迟增长，要求 `full_4h_soak_executed=true`、`growth_ok=true`；3) 与 `jobqueue_soak.py baseline` 同环境基线对比；4) 证据 JSON 写入发布证据目录并纳入 manifest；5) 同步覆盖 HTTP+业务扩展+Redis 混合负载峰值与真实 Redis 重启追峰 | 性能/可观测负责人 + QA；4h 运行窗口 + M（1–2 人日） | 真实 4h 证据可复核；无资源泄漏/异常增长；混合负载峰值有边界声明；真实 Redis 重启/追峰证据完整 |
| RC-PF2 | 容量/SLO 阈值评审签字并生产同构验证 | 1) 组织性能/技术/业务评审 `capacity_baseline.json` 与 PERF-P1-01 SLO 阈值；2) 未达阈值不得调松，整改后重跑；3) 在生产同构硬件/Redis 7.2 上重测吞吐、dispatch p99、台账写 p50、RTO/RPO；4) 将阈值、测量环境、复现命令、结论写入 `go-approval.json` 与台账；5) 整体备份/异地 RPO≤5s、RTO≤60s 用真实灾备演练验证 | 性能/可观测负责人（协办：业务/技术/运维）；M（2–3 人日 + 环境窗口） | 阈值有责任人签字；生产同构数据与本地基线一致或差异有解释；RTO/RPO 有真实演练记录；可支撑 GO 决策 |
| RC-PF3 | 建立容量看板、观测模板与告警真实校验 | 1) M-04：容量趋势看板与季度混沌/AZ/分区/时钟/磁盘满演练计划；2) M-05：统一结构化观测字段/脱敏审计/容量规划模板；3) 安装 `promtool` 验证 12 条告警规则语法与表达式；4) 用真实故障注入验证关键告警（`TaskEngineDown`、`TaskEngineNotReady`、`TaskOrderStreamUnavailable` 等）可触发；5) 告警阈值由业务/可观测负责人评审 | 可观测/运维/QA 负责人；M–L（3–8 人日） | 看板/模板上线；`promtool` 通过；关键告警真实触发记录；阈值评审签字；容量趋势可追踪 |

### 3.5 安全规范

| 根因ID | 解决方案 | 技术实现路径 | 资源需求 | 预期达成效果/验收 |
|---|---|---|---|---|
| RC-S1 | 落实 NNG 网络边界并完成现场核查 | 1) 保持系统不宣称内建加密/鉴权，明确仅可信内网/VPN/防火墙运行；2) 运维输出网络拓扑/防火墙/VPN 策略与端口开放清单；3) 现场/外部扫描确认 NNG 端口不可从非可信网段直达；4) 核查记录签字并纳入部署清单 §6.17；5) 跨公网场景明确强制 VPN/SSH 隧道约束 | 安全/运维负责人；S–M（1–2 人日） | 现场核查记录与网络边界证据齐备；无越界暴露；安全声明与现场一致 |
| RC-S2 | 收紧默认权限：`allow_engine_control` 默认 false | 1) 将 K8s StatefulSet 模板内置 `engine.json`、`config/engine.production.json` 的 `panel.allow_engine_control` 改为 `false`；2) 更新模板测试与部署文档，说明显式开启方式、鉴权与审计要求；3) 评估 `config/engine.json` 出厂配置兼容性（按需保留开发默认但生产模板必须 false）；4) 加回归断言生产模板/渲染结果默认 false | 安全/平台负责人 + AI 实施；S（0.5–1 人日） | 生产/K8s 模板默认最小权限；显式开启有文档/审计；测试覆盖默认 false 与开启路径；R11 直接采纳项闭环 |
| RC-S3 | 真实 Secret 注入/轮换演练与密钥制度留证 | 1) 在受控环境创建 Secret（env:/file:，权限 0640/0600），执行双 token 滚动、旧 token 失效、审计查询；2) 记录操作人/时间/指纹/轮换窗口，验证 90 天轮换与双人保管/吊销流程；3) 明确热重载缺失时的滚动重启维护窗口 SOP（或实施 Q-P3-01）；4) 检查 `config/engine.production.json`/`rbac.production.json` 无明文引用 | 安全/平台负责人；M（1–3 人日） | 真实注入/轮换证据齐备；旧 token 失效可审计；无明文 secret；`Q-P2-01` 可复核、`Q-P3-01` 有方案或完成 |
| RC-S4 | 真实对象存储 WORM 与销毁审批演练 | 1) 创建符合保留 24 个月的合规锁/不可变副本桶；2) 写入审计归档并验证不可改写/不可提前删除；3) 准备并演练业务+合规双人书面销毁审批单与审计链写入；4) 留存配置/截图/审批样例并回写 `G-02` 证据 | 合规/安全/业务负责人；S–M（1–2 人日） | 对象存储合规锁配置与验证记录齐备；销毁审批样例完整；与代码/部署清单参数一致 |
| RC-S5 | 安全扫描、异常治理与 systemd 崩溃循环防护 | 1) 在具备 `bandit` 环境复扫并归档 B310/B608 结果；2) 按 RC-T2 清理/分级宽泛异常；3) 扩展 Ruff 安全/质量规则入 CI；4) 建立 M-03 依赖锁/SBOM 巡检与漏洞升级流程；5) systemd 模板增加 `StartLimitIntervalSec`/`StartLimitBurst` 并验证崩溃循环不会无界重启；6) 添加相应测试/检查 | 安全/平台负责人 + AI 实施；M（2–4 人日） | bandit 报告可归档；扩展 Ruff 零违规；systemd 模板具备崩溃循环限制；依赖巡检节奏建立；安全基线与门禁可信 |

---

## 4. 分阶段实施步骤

### 4.1 阶段总览

| 阶段 | 时间节点 | 核心目标 | 责任人 | 验收标准 | 主要风险与应对预案 |
|---|---|---|---|---|---|
| 阶段 0：基线止血与制品重冻结 | 2026-12-29 ~ 2026-12-31 | 对齐当前 HEAD 的制品/证据；修正台账漂移；确认当前门禁 | 发布负责人 + 项目负责人 | 当前 HEAD `0392503` 上生成 SBOM/artifact/签名并验真通过；旧制品归档；P-06/制品/待复核等台账描述一致；`quality_gate.py` 复验 0 skip | 风险：无签名私钥/权限；应对：受控环境使用既有密钥流程，0600 临时落盘用后删除，不伪造签名；若密钥不可用则保持 NO-GO 并升级安全负责人 |
| 阶段 1：治理签核与真实 CI 首轮 | 2026-12-30 ~ 2027-01-05 | 真实 CI 同 commit 全绿；责任人独立签字替换代录；SLO/告警阈值签审 | 项目负责人（组织）、平台/发布、业务/风控/合规/安全/运维 | 同 commit `quality/gate_perf/supply_chain/gate` 全部 success；下载制品独立验签/验真通过；`go-approval.json`/§6.0.1 独立签字完成；SLO/告警阈值签字 | 风险：外部 Runner/Secret/签字人档期不可控；应对：提前锁定窗口，先以 PR/dispatch 触发；无法完成时如实保持 NO-GO，不用代录或伪造证据替代 |
| 阶段 2：代码收口与安全默认值加固 | 2027-01-05 ~ 2027-01-20 | 关闭 R12 P1-1/P2、残余健壮性项、K8s/生产模板默认最小权限、systemd StartLimit、P3 中 GO 前必需项 | 核心/架构/安全/平台负责人 + AI 实施 | 21 端点契约测试全绿；扩展 Ruff/bandit 通过；生产模板/K8s 默认 `allow_engine_control=false`；systemd StartLimit 生效；全量门禁 ≥1034 passed / 0 skipped、mypy 0；文档/台账同步 | 风险：Handler 拆分引入回归；应对：先特征化测试、分步小提交、保持路由/鉴权/响应行为不变，必要时回退单个重构提交；风险：安全默认值变更影响运维；应对：提供显式开启说明/迁移提示与测试 |
| 阶段 3：外部演练与性能安全取证 | 2027-01-06 ~ 2027-02-15（与阶段 2 并行） | 完成真实集群/掉电/WORM/NNG 现场/真实 Redis 7.2/密钥轮换/4h soak/混合负载/告警触发等硬证据 | 运维/QA/安全/合规/性能/可观测负责人（发布协办） | 每项证据 JSON/截图/日志/签字件归档；manifest `--verify` 通过；4h soak `full_4h_soak_executed=true`；集群多 AZ/回滚/PDB 有记录；阈值签字完毕 | 风险：集群/外网/动力环境窗口不可用；应对：提前预约维护窗，准备可复现脚本与回滚预案；环境不可用则任务保持 `BLOCKED-EXTERNAL`，不得以干跑/smoke 冒充 |
| 阶段 4：P3 收口或书面风险接受 | 2027-02-01 ~ 2027-03-31（按到期日并行） | 完成 Q-P3-01、M-01~M-05，或对 GO 前不完成项取得责任人风险接受 | 安全/核心/平台/可观测/运维负责人 | 各项有代码/测试/文档或正式风险接受；`doctor`、观测模板、容量看板等验收通过 | 风险：P3 周期与 GO 目标冲突；应对：区分“GO 前必须”与“上线后计划”，由发布负责人/业务负责人书面接受；未接受则 GO 评审顺延至 2027-03-31 后 |
| 阶段 5：最终验证与 GO 评审 | 2027-02-20 ~ 2027-03-05（目标窗口，取决于阶段 1/3 完成；若 P3 风险接受未完成则顺延） | 最终候选提交全量回归、重冻结/验真、独立审核、GO 评审签字 | 项目负责人/发布负责人/独立审核人/业务/风控 | 最终 HEAD 制品验真/验签通过；全量门禁 0 skip；证据 manifest 校验通过；所有 GO 阻断项关闭或风险接受；审批人独立签 GO 决策；上线回滚预案演练通过 | 风险：最后阶段发现遗漏/签字未齐；应对：预审清单逐项打勾，发现缺口立即冻结发布并回到对应阶段；回滚预案未通过则不进入 GO |

### 4.2 各阶段任务分解

#### 阶段 0：基线止血与制品重冻结（2026-12-29 ~ 2026-12-31）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 0.1 | 停常驻引擎，按完整依赖运行 `quality_gate.py` 复验当前 HEAD `0392503`，记录 `junit_summary`、Redis 环境、格式/类型结果 | 平台/QA 负责人 | 2026-12-29 | `1034 passed / 0 skipped` 或差异有明确解释；Ruff/format/core+生产 mypy/audit mypy 全绿 |
| 0.2 | 在干净 HEAD 上生成 SBOM、`artifact.json`，签名（0600 私钥用后删）并执行 `sign_artifact verify` + `freeze_artifact --verify --sbom` | 发布负责人 | 2026-12-30 | 新 `artifact_id` 绑定 `0392503`；验签/验真退出码 0；旧 `3091a78` 制品归档；记录 `BATCH40_FREEZE_RECORD.json` |
| 0.3 | 修正台账漂移：P-06 状态、制品绑定、guidance 第 55 行、R11 直接采纳项任务化 | 项目负责人/文档维护者 | 2026-12-31 | 同一事项在 guidance/plan/roadmap/report 状态一致；无过期描述 |
| 0.4 | 复核 `go_readiness.py --json` 输出与台账状态，确认 `ready=true` 仅作为材料齐备提示，不替代 GO 评审 | 项目负责人 | 2026-12-31 | 输出与人工台账一致；在评审材料中明确区分“材料齐备”与“GO 批准” |

**风险与应对**：无可用签名私钥或权限不足 → 不生成伪造签名，升级安全/发布负责人，保持 NO-GO；工作树出现新改动 → 先评审提交/回退，保持冻结只针对干净提交；复验测试失败 → 按 fail-loud 定位根因，不以 skip/放宽阈值消除失败。

#### 阶段 1：治理签核与真实 CI 首轮（2026-12-30 ~ 2027-01-05）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 1.1 | 配置受控 `RELEASE_SIGNING_KEY` Secret/Environment，发起 PR 或 `workflow_dispatch` 同 commit CI | 平台/发布负责人（协办安全） | 2026-12-30 ~ 2027-01-02 | `quality`、`gate_perf`、`supply_chain`、`gate` 全部 success；保存 run URL/commit/日志 |
| 1.2 | 下载 CI 签名制品，独立执行 `sign_artifact verify`、`freeze_artifact --verify --sbom`，核对 `git_commit`/`artifact_id`/digest | 发布负责人 | CI 成功后当日 | 退出码 0；制品与目标提交一致；结果归档 |
| 1.3 | 组织业务/风控/合规/安全/运维责任人评审并独立填写 `go-approval.json`、§6.0.1 23 项与后续待复核项、SLO/告警阈值 | 项目负责人组织 | 2026-12-30 ~ 2027-01-05 | 责任人独立签字/日期/证据 hash/结论；无空字段；保留原授权代录历史注记 |
| 1.4 | 评审 `D-P0-01` RPO/RTO、`G-02` 保留/WORM/销毁、`R-06`、`S-07/S-08` 业务参数，确认或调整 | 业务/合规/安全负责人 | 2026-12-30 ~ 2027-01-05 | 书面确认件与部署清单/代码参数一致；未确认项登记整改/维持 NO-GO |
| 1.5 | 更新 `go_readiness.py` 与证据 manifest 引用，复核无空签字字段 | 项目负责人/QA | 2027-01-05 | 材料齐备但 GO 仍由阶段 5 评审决定 |

**风险与应对**：真实 Runner 排队/失败 → 保留日志并按日志修复后重跑，不绕过、不删除检查；签字人档期冲突 → 分批签核，GO 评审只接受已签项；签字人对阈值/参数有异议 → 登记为整改项并调整计划，不得默认沿用代录值。

#### 阶段 2：代码收口与安全默认值加固（2027-01-05 ~ 2027-01-20）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 2.1 | 为 21 个 HTTP 端点补特征化契约测试（状态码/schema/鉴权/RBAC/审批/审计/request-id/限流） | QA + 核心研发负责人 | 2027-01-05 ~ 01-08 | 测试先于重构通过并锁定现有行为 |
| 2.2 | 拆分 `APIHandler`/路由表/`APIServer.__init__`；治理 `validate_manifest`、`run.main`、`HealthServer.__init__`、`_worker_main` | 架构/核心研发负责人 + AI | 2027-01-08 ~ 01-15 | 21 端点契约测试全绿；`__init__` ≤150 行、`do_GET/do_POST` ≤80 行（趋势目标）；全量门禁通过 |
| 2.3 | 修复 RC-T2 残余项（`or 1`、`class_path`、宽泛异常分级、sha1、随机注入、subprocess check、扩展 Ruff） | 核心/安全负责人 + AI | 2027-01-08 ~ 01-15 | 新 Ruff 规则零违规；无 truthiness 吞合法值；异常路径有日志/明确错误；测试通过 |
| 2.4 | 修改 K8s/生产模板 `allow_engine_control` 默认 `false`，补开启文档与测试；systemd 模板补 `StartLimitIntervalSec/StartLimitBurst` 并测试 | 安全/平台负责人 + AI | 2027-01-12 ~ 01-16 | 模板默认最小权限；显式开启有文档/审计；崩溃循环限制生效；测试覆盖 |
| 2.5 | 明确并签核金融语义/幂等边界；按需补 outbox/幂等文档与测试；评估 ScreeningService 接入条件 | 架构/交易/业务负责人 | 2027-01-12 ~ 01-20 | 业务签字确认单；关键链路 RELIABLE+幂等契约明确；`ScreeningService` 不擅自接入 |
| 2.6 | 同步台账/文档，停止引擎跑全量门禁，提交并重冻结 | 项目/发布负责人 | 2027-01-20 | 全量 0 skip；Ruff/mypy 通过；新制品绑定新 HEAD；R12 P1-1/P2 可复核关闭 |

**风险与应对**：重构引入行为回归 → 特征测试先行、拆分提交、逐端点对比，必要时回退单个提交；安全默认值影响现有运维面板 → 文档/迁移提示 + 显式开启开关；门禁新规则产生大量噪声 → 分阶段启用（先高价值低噪声集合），不一次性引入数百条告警，也不放宽断言制造假绿。

#### 阶段 3：外部演练与性能安全取证（2027-01-06 ~ 2027-02-15，并行）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 3.1 | 真实集群多 AZ 部署/`kubectl apply --dry-run=server`/滚动失败自动回滚/PDB 节点排空演练 | 基础设施/运维负责人（协办发布） | 2027-01-06 ~ 01-20 | 集群版本/节点/AZ/StorageClass 记录；滚动成功与失败回滚退出码/证据；PDB 生效；Pod 跨 AZ 分布 |
| 3.2 | 掉电注入：已提交事务不丢失、整体备份/异地 RPO≤5s、RTO≤60s 实测 | 运维/业务负责人 | 2027-01-12 ~ 01-22 | 操作记录/时间线/窗口/结论签字；达标或整改后复测 |
| 3.3 | 对象存储 WORM 合规锁、不可变副本、销毁审批演练 | 合规/安全/业务负责人 | 2027-01-15 ~ 01-25 | 合规锁配置/截图/不可改写验证；双人审批样例写入审计链 |
| 3.4 | NNG 网络边界现场核查（可信内网/VPN/防火墙）与密钥 90 天轮换/双人保管制度留证 | 安全/运维负责人 | 2027-01-15 ~ 01-31 | 现场核查记录签字；端口不可越界；制度与记录留证 |
| 3.5 | 真实 Redis 7.2：双轨协议灰度/回滚/消费组接管、密钥注入与双 token 滚动轮换、真实重启/追峰 | 平台/消息/安全负责人 | 2027-01-20 ~ 02-05 | 真实 7.2 测试 0 skip；轮换旧 token 失效可审计；真实重启/追峰证据 |
| 3.6 | 真实 4h soak、容量基线重测、HTTP+业务扩展+Redis 混合负载峰值、RTO/RPO 复核 | 性能/可观测负责人 + QA | 2027-01-24 ~ 02-10 | `full_4h_soak_executed=true`、`growth_ok=true`；混合负载峰值与边界声明；阈值评审签字 |
| 3.7 | `promtool check rules`、12 条告警真实触发演练、Windows 真实 Runner、bandit 复扫 | 平台/可观测/安全负责人 | 2027-02-01 ~ 02-15 | 工具校验通过；关键告警 firing 记录；Windows job 通过；bandit 报告归档 |
| 3.8 | 重生成证据 manifest 并 `--verify`，归档全部外部证据 | QA/发布负责人 | 2027-02-15 | 证据清单与最终候选提交对应；`--verify` 通过；无伪造/占位证据 |

**风险与应对**：外部环境/凭据不可用 → 提前预约窗口、准备备选环境；确实不可用则保持 `BLOCKED-EXTERNAL`，不得以本地干跑/短跑 smoke 冒充；演练失败 → 按 fail-loud 记录并整改后重跑，不调松阈值/跳过检查；演练影响生产 → 维护窗口、备份、回滚脚本与人工应急待命。

#### 阶段 4：P3 收口或书面风险接受（2027-02-01 ~ 2027-03-31）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 4.1 | Q-P3-01：SIGHUP 热重载或滚动重启 SOP + 轮换指标/审计 | 安全/平台负责人 | 2027-02-28 | 方案与实现/手册评审通过；轮换可观测、失败显式；测试覆盖失败路径 |
| 4.2 | M-01 公共 API docstring/类型与死代码清理；M-02 `doctor` 环境自检 | 核心/平台负责人 | 2027-02-15 / 02-20 | 公开契约有类型/docstring；`doctor` 缺失项非零退出并给修复建议；测试覆盖失败路径 |
| 4.3 | M-03 依赖/升级节奏；M-04 混沌/AZ 演练常态化与容量看板；M-05 观测与容量规划模板 | 平台/运维/可观测负责人 | 2027-03-10 / 03-31 / 03-20 | 巡检节奏/演练计划/看板/模板评审通过并上线 |
| 4.4 | 对 GO 前未完成项取得书面风险接受或明确延期计划 | 发布负责人 + 业务负责人 | GO 评审前 | 风险接受记录含责任人/期限/补偿措施；未接受则不得 GO |

**风险与应对**：P3 周期与 GO 时间冲突 → 区分 GO 前必需与上线后计划，由发布/业务负责人书面接受；不接受则 GO 评审顺延；`doctor`/观测模板实现出现假绿 → 遵守 fail-loud，失败路径测试必须覆盖。

#### 阶段 5：最终验证与 GO 评审（2027-02-20 ~ 2027-03-05，视前置完成情况顺延）

| 步骤 | 内容 | 责任人 | 时间节点 | 验收标准 |
|---|---|---|---|---|
| 5.1 | 冻结最终候选提交，运行全量 `quality_gate.py`（真实 Redis/NNG/ProtoBuf 完整依赖 0 skip）与定向回归 | 平台/QA 负责人 | 2027-02-20 ~ 02-24 | 全量通过、0 skip；Ruff/format/core+生产 mypy/audit mypy 通过；`/ready` 200 五项 true |
| 5.2 | 在最终提交上生成 SBOM/artifact/签名，执行验真/验签；归档旧制品 | 发布负责人 | 2027-02-24 ~ 02-26 | 新 `artifact_id` 绑定最终 HEAD；`--verify --sbom` 与 `sign_artifact verify` 通过 |
| 5.3 | 重生成证据 manifest 并 `--verify`；核对所有外部证据/签字件/风险接受记录 | QA/项目负责人 | 2027-02-26 ~ 02-28 | 证据完整且与最终提交一致；无空签字；无过期状态 |
| 5.4 | 独立审核/GO 评审会：逐项核对 GO 准出清单，业务/风控/合规/安全/运维签字 | 项目负责人组织；独立审核人 + 各责任人 | 2027-02-28 ~ 03-03 | 审批人独立签 GO 决策；无代录替代；风险接受记录齐备 |
| 5.5 | 上线前回滚预案演练与上线后观察（canary/72h） | 运维/发布负责人 | 2027-03-03 ~ 03-05 | 回滚脚本/步骤验证；上线后关键指标/告警/日志正常；异常可回滚 |

**风险与应对**：最终阶段发现缺口 → 立即冻结发布，回到对应阶段整改并重新验证，不得带病放行；签字人未齐 → 保持 NO-GO 直至齐备；上线后异常 → 按回滚预案恢复，保留证据并复盘。

---

## 5. 验证方案

### 5.1 回归测试范围

| 验证层级 | 范围/用例 | 执行命令或证据 | 通过标准 |
|---|---|---|---|
| 统一质量门禁 | Ruff lint/format、core mypy、生产 mypy、audit mypy、全量 pytest（真实 Redis 库 2） | `PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL=... AUDIT_REDIS_URL=... ./env/bin/python task_engine/scripts/quality_gate.py` | 退出码 0；`total=1034+ passed / failed=0 / errors=0 / skipped=0`；Ruff/format/mypy 全绿 |
| 类型门禁 | core `type_gate.py`、生产 `type_gate.py --production`、audit mypy | `scripts/type_gate.py`; `scripts/type_gate.py --production`; `python -m mypy` | core `0 errors / 0 files`（baseline `{}`）；生产 `0 errors / 0 files`；audit `Success: no issues found in 8 source files` |
| R12 P0/P1 回归 | `test_history_lifecycle.py`、`test_invariant_guards.py`、`test_file_io_task.py`、`test_window_ledger_limits.py`、`test_security_hardening.py`、`test_logging_factory.py`、`test_messaging_redis_safety.py` | pytest 定向 + `PYTHONOPTIMIZE=1` 守护测试 | 关闭后重开/上下文驱逐/并发获取通过；`python -O` 下显式 RuntimeError 生效；limit/文件/锁/日志/Redis 探针通过 |
| API 契约与安全 | 21 端点状态码/JSON schema/鉴权/RBAC/双人审批/审计/request-id/限流；`test_api_services.py`、`test_security_api_gate.py`、`test_http_peak_slo.py`、`test_panel.py`、`test_observability.py` | 重构前后契约对比 + 真实 HTTP/socket | 所有端点行为一致；越权/无审批被拒绝；审计哈希链可校验；503/429 带 `Retry-After`；request-id 日志一致 |
| 消息可靠性与协议 | `test_messaging_batch39.py`、`test_protocol_gray_integration.py`、`test_messaging_dataplane.py`、`test_inbox_contract.py`、真实 Redis/NNG/HTTP 双轨灰度回滚 | 真实 Redis 7.2/6.0 能力范围说明；`test_protocol_gray_integration.py` | RELIABLE 强制 Redis 不降级；重投只执行一次；JSON↔ProtoBuf 语义一致；畸形帧显式 422/死信 |
| 性能与容量 | `jobqueue_soak.py baseline/soak/redis-catchup`、`http_peak_slo.py`、容量基线校验 | 真实 4h soak + 混合负载；证据 JSON | `full_4h_soak_executed=true`、`growth_ok=true`；20/100 并发 p99 ≤1000ms、成功率达标；`pending_after=0`；阈值签字 |
| 外部与部署 | 真实集群多 AZ/滚动失败回滚/PDB；掉电注入；WORM/销毁审批；NNG 现场；真实 Redis 7.2/密钥轮换；Windows Runner；`promtool`；`bandit` | `deployment_checklist.md` 命令与证据归档 | 每项有真实环境输出/截图/日志/签字；manifest `--verify` 通过；无 `BLOCKED-EXTERNAL` 遗留（或已书面风险接受） |
| 发布制品 | SBOM/制品/签名/验真；依赖锁；证据清单 | `dependency_lock.py --check --check-installed`、`generate_sbom.py --check`、`freeze_artifact.py --verify --sbom`、`sign_artifact.py verify`、`evidence_manifest.py --verify` | 全退出码 0；`artifact_id` 绑定最终 HEAD；篡改/错钥/缺签名非零退出 |

### 5.2 审核校验流程

```text
① 开发自检与批次验证
   生产/测试/文档变更 → module purity + Ruff/format + core/生产 mypy + 定向 pytest + 台账/五维设计结论
        ↓
② 强制 CI 门禁（同 commit）
   quality（Ruff/类型/全量 pytest 0 skip/Windows portable/promtool）
   gate_perf（性能/容量门禁） + supply_chain（锁/SBOM/freeze/签名/验签/上传制品）
   gate 聚合：上游失败/取消则整体失败
        ↓
③ 发布制品冻结与验真（干净提交）
   SBOM → freeze_artifact → sign_artifact → verify → freeze_artifact --verify --sbom
        ↓
④ 证据与人工复核
   演练证据 manifest --verify → §6.0.1 逐项复核（复核人/日期/hash/结论）
   → 业务/风控/合规/安全/运维独立签字（go-approval.json 等）
        ↓
⑤ GO 准出校验
   go_readiness.py（材料齐备检查） + 人工 GO 评审会核对准出清单
   → 授权签字人独立填写 GO 决策（非 AI 代录）
        ↓
⑥ 上线与回滚验证
   部署 → /ready 200 五项 true → 关键指标/告警/日志观察（canary/72h）
   异常触发回滚预案并保留证据
```

**校验要点**：
- 任何一阶段失败均 fail-closed：不放宽阈值、不跳过测试、不更新 baseline 接纳新错误、不伪造证据或签字。
- 每次代码提交/合并后，制品与证据清单必须与当前 HEAD 一致；否则发布冻结失效。
- 审批记录一次性核销，禁止自审；审计链写入失败则请求失败，禁止静默降级。
- 文档/台账状态与代码/证据同步；发现漂移先修正再评审。

### 5.3 根因—验证追溯矩阵

| 根因ID | 对应验证/证据 | 准出门禁 |
|---|---|---|
| RC-T1 | 21 端点契约回归、复杂度趋势、全量门禁、R12 报告复核 | CI `quality` + 人工复核 |
| RC-T2 | 扩展 Ruff/bandit、定向单测、静默分支审计记录、确定性测试 | CI `quality` + 安全复核 |
| RC-T3 | 真实 Redis 7.2 双轨灰度/接管、Windows Runner、`promtool`、bandit 报告 | CI + 外部证据 |
| RC-F1 | 业务签字确认单、RELIABLE/幂等契约测试、outbox 显式补偿/文档 | 业务/架构复核 |
| RC-F2 | Q-P3-01/M-01~M-05 验收或书面风险接受 | 发布/业务风险接受 |
| RC-P1 | `go-approval.json` 独立签字、会议纪要、§6.0.1 记录 | GO 评审会 |
| RC-P2 | `CLOSED-PENDING-REVIEW` 清单复核记录、`go_readiness` 无空字段 | 人工复核 |
| RC-P3 | 最终 HEAD 的 SBOM/artifact/签名/验真记录、旧制品归档 | 发布冻结门禁 |
| RC-P4 | 同 commit 真实 CI run URL/日志、签名制品下载验签、required gate | CI `gate` |
| RC-P5 | 集群/掉电/WORM/NNG/Redis 7.2/4h soak/阈值签字证据与 manifest | 外部证据审核 |
| RC-P6 | 台账/路线图/报告一致性核对记录、脚本检查 | 文档/发布复核 |
| RC-PF1 | 真实 4h soak JSON（`full_4h_soak_executed=true`）、容量基线对比 | 性能门禁 |
| RC-PF2 | 生产同构环境测量、RTO/RPO 演练、阈值签字件 | 性能/业务签字 |
| RC-PF3 | `promtool` 输出、告警触发记录、容量看板/观测模板验收 | 可观测复核 |
| RC-S1 | NNG 现场核查记录、网络拓扑/防火墙证据 | 安全/运维签字 |
| RC-S2 | K8s/生产模板 `allow_engine_control=false` 测试、显式开启文档 | 安全复核 |
| RC-S3 | 真实 Secret 注入/轮换演练证据、权限检查、滚动重启 SOP | 安全/运维签字 |
| RC-S4 | 对象存储合规锁配置/截图、销毁审批样例、审计链记录 | 合规/安全签字 |
| RC-S5 | bandit 报告、异常治理记录、Ruff 规则门禁、systemd StartLimit 验证 | 安全/平台复核 |

### 5.4 GO 准出条件清单

- [ ] 最终 HEAD 工作树干净，制品 `artifact.json` 的 `git_commit`/`artifact_id`/`artifact_digest` 与最终提交一致，`freeze_artifact --verify --sbom` 与 `sign_artifact verify` 通过。
- [ ] 同 commit 真实 CI：`quality`（含 Windows portable、`promtool check rules`、完整依赖 0 skip）、`gate_perf`、`supply_chain`、`gate` 全部 success，run URL/日志归档。
- [ ] 全量统一质量门禁：Ruff/format、core/生产 mypy 0、audit mypy 8 文件、pytest 0 skipped；无金融/核心 skip。
- [ ] 所有 P0 与 GO 阻断项：`CLOSED` 或书面风险接受；`CLOSED-PENDING-REVIEW` 已由责任人独立复核；无空签字字段。
- [ ] `go-approval.json` 由业务/风控/发布/运维责任人独立签字（非 AI 代录替代）；D-P0-01/G-02/R-06/S-07/S-08 有真实证据/现场记录。
- [ ] 外部证据齐备并 `manifest --verify` 通过：真实集群多 AZ/回滚/PDB、掉电注入、WORM/销毁审批、NNG 现场、真实 Redis 7.2/密钥轮换、真实 4h soak/混合负载/灾备 RTO/RPO。
- [ ] 12 条告警规则 `promtool` 通过并经业务/可观测负责人签字；关键告警真实触发验证通过。
- [ ] 安全默认值：生产/K8s 模板 `allow_engine_control=false`；无明文 secret；网络边界核查通过；bandit 复扫与异常治理完成。
- [ ] 文档/台账/路线图状态一致；上线/回滚预案已演练；上线后 canary/观察计划明确。
- [ ] 以上任一未满足：**保持 NO-GO**，不得以 `go_readiness.py ready=true`、单份审计报告或单次测试数字替代放行评审。

### 5.5 验证失败处置

1. 任一测试/门禁失败：保留完整日志与失败用例，按 fail-loud 定位根因；禁止放宽断言、更新 baseline、跳过测试或调整阈值消除失败。
2. 真实环境/外部证据缺失：维持 `BLOCKED-EXTERNAL`，在台账中明确责任人与新期限；不得以本地干跑/smoke/模拟数据冒充。
3. 发布制品验真失败：阻断发布，回到干净提交重新生成/签名；严禁绕过验签。
4. 上线后发现严重缺陷：按回滚预案恢复，保留现场证据，完成根因分析与回归测试后再评估重新上线。

---

## 6. 与 `improving-python-code-quality` 规范一致性对照

| 规范条款 | 项目落地要求 | 本次报告/整改方案对应 | 当前状态 |
|---|---|---|---|
| Ruff lint + format，`target-version = "py310"`，`select = ["E","W","F","I","B","C4","UP"]` | `ruff check` 与 `ruff format --check` 必须通过；新增规则先验证再接入 | RC-T2 分阶段接入扩展规则；全量门禁强制 Ruff | 当前 lint/format 通过；扩展规则待接入 |
| mypy 类型完整、生产包 0 错误、不设 baseline 豁免 | core 0 errors / 0 files；生产 `--production` 0 errors；audit mypy 8 文件 | RC-T1/R12 修复保持类型 0；T-2 修复不用 `type: ignore` 掩盖 | 当前通过 |
| 公共 API 类型标注/docstring | 公共契约有类型与 docstring，清理死代码 | RC-F2 M-01 | OPEN |
| 禁止可变默认参数、使用具体异常 | 新增/修改代码不得引入可变默认；异常处理按具体类型，边界层必须记录上下文 | RC-T2 清理 84 处静默分支；异常分级 | 部分待治理 |
| Fail loud：不静默降级、不伪造 fallback、不混淆成功/错误哨兵、部分结果显式标记、批处理收集逐项错误 | 失败必须抛出/记录/返回可区分哨兵；禁止伪造样本数据/静默截断/`except: pass` | 全报告验证方案、RC-T2、阶段 0/2/3 门禁；演练/证据不得伪造 | 已有基础；残余宽泛异常待清理 |
| Truthiness 守卫只在 None/空容器场景；合法 `0/False/""` 不得被吞 | 使用 `is None` 判断，禁止 `x or default` 吞掉合法假值 | RC-T2 修复 `_as_int(...) or 1`、`class_path or ""`；测试覆盖 0/False/"" | 待修复 |
| 禁止 `is`/`is not` 与字面量比较 | 使用 `==`/`!=` | RC-T2 规则检查与回归 | 由 Ruff/测试守护 |
| Load-bearing lint 规则必须验证会触发（含 F811 与 `dummy-variable-rgx`） | 当前 `pyproject.toml` 已设 `dummy-variable-rgx = "^_$"`；引入违规验证 F811 等会报告 | RC-T2 增加“故意违规→确认报错”验证；检查重复 module-level def/class | 已有配置；验证流程待固化 |
| 确定性：序列化前排序、所有 RNG 可注入/播种、格式与 locale 固定 | 输出确定性；测试可复现；禁止全局随机不可控 | RC-T2 为 network/weather 注入 `random.Random`；证据 JSON 确定性；测试固定种子 | 待修复/固化 |
| py.typed 标记 | R11 确认暂不添加 `py.typed`（保持现有门禁）；需记录取舍并持续以生产类型门禁守护 | 报告保留说明；不因不添加而降低 mypy 要求 | 按决策执行；门禁已强制 |
| 测试确定性、不得 skip 金融/核心测试、不得用 mock 数据冒充真实证据 | `quality_gate.py` 完整依赖 0 skip；真实 Redis/HTTP/socket/集群证据；JUnit 异常失败 | 5.1 验证范围；阶段 3 真实环境取证；失败处置 | 当前 0 skip；外部证据待补 |

**一致性结论**：现有整改批次（R11/R12/BATCH-39/40）整体遵循该技能规范的方向（类型零错误、fail-loud、显式错误、无伪造证据），但 RC-T2 所列 truthiness/宽泛异常/确定性/sha1/随机注入等问题与技能检查清单仍有可验证差距；已纳入阶段 2 的代码收口计划，并以扩展 Ruff、定向单测与门禁守护确保不回归。

---

## 7. 结论与决策建议

### 7.1 结论

1. **NO-GO 的直接原因集中在发布治理与外部证据链，而非未关闭的 P0 代码缺陷**：制品未绑定当前 HEAD、真实 CI 未运行、外部集群/掉电/WORM/NNG/4h soak 证据缺失、23+ 项待人工复核、准入签字为授权代录。
2. **技术/安全仍有需收口的中低风险项**：R12 P1-1 巨型嵌套 Handler 与 P2 复杂度/Ruff 治理未完成；K8s/生产模板 `allow_engine_control=true` 默认过度授权；systemd 缺崩溃循环限制；NNG 无内建鉴权/加密且现场核查未做；Secret 轮换/密钥制度与 WORM 仅本地/代录；残余 truthiness/宽泛异常/sha1/全局随机等。
3. **性能与功能边界需要业务确认**：4h soak 未执行、容量/SLO 阈值未签字、混合负载/真实 Redis 重启未测、RTO/RPO 未在真实集群验证；at-least-once/幂等、NNG 丢失边界、Outbox 显式补偿、阻塞线程取消、ScreeningService 接入条件需业务签核。
4. **`go_readiness.py ready=true` 与 `go-approval.json decision=GO` 不能作为放行依据**：二者分别是材料齐备脚本输出与授权代录；按台账与 `_delegation_note`，真实 GO 必须由责任人在独立复核、真实外部证据齐备后签字确认。

### 7.2 建议的立即行动（按优先级）

1. **今天内**：在干净 HEAD `0392503` 上重生成 SBOM/制品/签名并验真，归档旧 `3091a78` 制品；修正台账中 P-06/制品/待复核状态漂移（阶段 0）。
2. **本周内**：配置受控签名密钥并触发同 commit 真实 CI，下载签名制品独立验签；组织业务/风控/合规/安全/运维责任人独立复核 `go-approval.json`、§6.0.1 与关键阈值（阶段 1）。
3. **1 月中旬前**：完成 R12 P1-1/P2 收口、残余健壮性修复、K8s/生产模板默认 `allow_engine_control=false`、systemd StartLimit；补金融语义业务确认（阶段 2）。
4. **2 月中旬前**：完成真实集群/掉电/WORM/NNG/Redis 7.2/密钥轮换/4h soak/混合负载/告警触发取证，并通过 manifest 校验（阶段 3）。
5. **GO 评审前**：完成 P3 收口或书面风险接受，最终全量回归 + 重冻结/验真 + 独立审核 + 签字放行；任何条件不满足则继续保持 NO-GO（阶段 4/5）。

### 7.3 证据边界声明

- 本报告基于上述文档、台账、审计报告及现场只读核对（git 状态、HEAD、制品字段、模板配置、目录与脚本存在性、`go_readiness.py` 输出）；测试数字采用文档记录的最新快照，未在本报告内重新执行全量测试与外部演练。
- 报告中标注“待补/未执行/BLOCKED-EXTERNAL”的事项均未伪造为已通过；所有“预期达成效果”均为验收目标，需在对应阶段以真实证据确认。
- 时间节点为项目建议计划，实际排期需结合责任人档期、外部环境窗口与审批进度调整；调整不得降低验收标准或跳过门禁。

---

## 附录 A：主要证据来源索引

| 路径 | 用途 |
|---|---|
| `task_engine/docs/financial-production-guidance.md` | NO-GO 结论、不可回退契约、问题台账、批次验收记录、当前状态速览 |
| `task_engine/docs/production-execution-plan-2026-12-27.md` | 标准化任务台账、责任人/时限/验收、边界闭环、轨道 A 人工门禁 |
| `task_engine/docs/financial-production-audit-2026-12-27.md` | 八维度审核发现、P0–P3 待办与最新进度 |
| `task_engine/docs/BATCH39_COMPLETION_REPORT.md` | BATCH-39 审核范围、收尾缺口 R1–R5、残余边界 |
| `task_engine/docs/BATCH39_TEST_VERIFICATION_REPORT.md` | 954 passed 验证命令、测试矩阵、真实 HTTP 验证、环境限制 |
| `task_engine/docs/BATCH40_ROADMAP.md` | 阶段 0 发布收尾、最小可交付集合、BATCH-40 与 P3 路线、当前 NO-GO 差距 |
| `task_engine/docs/R11_ADJUSTMENT_PROCESS_RECORD.md` | R11 15 项调整处理记录、980 passed 验证、残余边界 |
| `/opt/plugins/task_engine_audit_r11_analysis_report.md` | R11 报告逐条分类（直接采纳/需要调整/不建议）、直接采纳项与局限 |
| `/opt/plugins/task_engine_r12_code_quality_audit_report.md` | R12 P0/P1/P2 问题清单、证据行号、修复方案与验收 |
| `/opt/plugins/task_engine_p0_p1_optimization_record.md` | R12 P0/P1 修复记录、1006 passed 验证、残余 P1-1/P2 |
| `task_engine/docs/go-approval.json` | 准入决策字段、授权代录说明、阈值与 owners |
| `task_engine/docs/deployment_checklist.md` | 部署前代码/门禁/启动/监控/安全/外部演练验收清单 |
| `task_io_logs/release/artifact.json` | 当前制品绑定 commit/digest/artifact_id |
| `task_io_logs/drill/manifest.json` | 17 文件证据清单及绑定 commit |
| `task_engine/docs/M_P2_02_COMPAT_MIGRATION.md` | 协议兼容迁移范围、灰度/回滚、边界 |
| `task_engine/docs/SCREENING_SERVICE_DESIGN.md` | ScreeningService 设计边界与未接入生产原因 |

## 附录 B：状态与术语

- `OPEN`：未处理。
- `IN PROGRESS`：正在分批整改。
- `PARTIAL`：仅部分风险关闭，仍阻断金融生产。
- `CLOSED-PENDING-REVIEW`：整改与演练已完成，但证据尚未通过人工复核或业务签字，不得据此宣称达标。
- `CLOSED`：必须附代码、测试和运行证据，且经人工复核确认。
- `BLOCKED-EXTERNAL`：依赖外部环境/凭据/责任人动作，无法由代码批次替代，不得伪造。
- `at-least-once`：可靠链路语义，允许重复投递，业务必须实现幂等键；不得宣称 exactly-once。
- `RELIABLE`：可靠链路语义，固定走 Redis Stream，至少一次投递、按流顺序、业务幂等；`REALTIME` 默认 NNG，允许丢失/无序。
