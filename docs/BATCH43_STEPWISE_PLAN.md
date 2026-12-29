# BATCH-43 分步实施计划（按模块完成度从低到高击破）

> 日期：2026-12-29
> 依据：`docs/BATCH42_MODULE_TASK_BOARD.md`、`docs/financial-production-guidance.md`、`task_engine_module_report` 12 模块盘点
> 原则：遵循 `improving-python-code-quality`——先锁行为测试再重构、fail-loud、不伪造回退、确定性输出、类型/格式门禁不倒退；每次只打穿一个模块，禁止跨三个以上模块混改。
> 边界：未获授权不 commit/push/重冻结；状态只到 `CLOSED-PENDING-REVIEW`；不调松阈值、不删用例、不以本地干跑替代真实证据。

## 0. 优先级排序与理由

M12 完成度最低（约 5%），但它是外部取证与人工签核轨道，不能由代码批次替代；因此把它作为**并行外部轨道**从 Step 0 起同步启动负责人与环境排期，而不阻塞内部最低模块的击破。内部模块严格按完成度从低到高排序：

| 顺序 | 模块 | 当前完成度（估） | 目标（本计划完成后） | 说明 |
|---|---|---:|---:|---|
| 并行轨道 | M12 外部取证与人工签核 | ~5% | 真实证据与签字闭环 | 不可代码替代；立即启动排期与责任人，最终阻断所有放行 |
| Step 1 | M09 运维自检与可观测性 | ~60% | ~85% | 内部完成度最低；`doctor` 已落地，补 M-05/M-04 与告警映射 |
| Step 2 | M11 文档与台账治理 | ~65% | ~85% | 纯文档/治理，低成本消除状态漂移与复核空洞 |
| Step 3 | M08 部署与安全默认值 | ~70% | ~85% | 拆 `validate_manifest` 505 行；整理外部演练包 |
| Step 4 | M01 核心运行时 + M10 质量门禁与测试工程 | ~75% | ~90% | 大函数拆分、公共 API、异常分级、skip/Windows 类型口径 |
| Step 5 | M02 HTTP 控制面 + M06 业务交易域 + M07 发布与证据治理 | ~80% | ~90% | 端点契约、Q-P3-01、业务签核包、制品对齐与 M-03 |
| Step 6 | M03 消息协议 + M04 任务调度 + M05 配置与脚手架 | ~85–90% | 内部收口 | 仅剩拆分、文档、模板同步；真实环境证据归 M12 |

优先顺序判断规则：先看**内部可实施模块的完成度**；同一档位内优先低风险（文档/模板/脚本）→ 再动高风险（并发、交易、发布），且必须带特征化测试进入。

## 1. Step 0：统一基线（开始任何改动前一次性完成）

**动作**

1. 记录工作树与制品基线，不清理、不提交：
   - `git -C /opt/plugins/task_engine rev-parse HEAD`
   - `git -C /opt/plugins/task_engine status --short`
   - 记录 `task_io_logs/release/artifact.json` 的 `git_commit`（当前仍为 `3091a78`）与证据 manifest 的 commit（当前 `b8b7178`）。
2. 停止常驻引擎，准备隔离、带口令的受控测试 Redis（按 guidance §0.1；口令只放运行环境，不写入报告/日志/证据）。
3. 跑一遍基线并保存命令与摘要（不保存含密输出）：
   - `./env/bin/python -m ruff check task_engine`
   - `./env/bin/python -m ruff format --check task_engine`
   - `cd task_engine && PYTHONPATH=/opt/plugins ../env/bin/python scripts/type_gate.py --production`
   - `PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL=<受控地址> ../env/bin/python scripts/quality_gate.py`
   - `PYTHONPATH=/opt/plugins ../env/bin/python cli.py doctor --skip-installed --skip-ports --json`
   - `PYTHONPATH=/opt/plugins ../env/bin/python scripts/release_check.py --skip-installed --skip-signature`（预期 `artifact_verify` FAIL，作为基线记录，不掩盖）
4. 每个模块独立分支/会话；每轮只允许改本模块边界内文件；改动前先写或锁定行为测试。

**退出条件**：基线命令与摘要记录完毕；工作树未混入新改动；受控 Redis 可用；外部轨道 M12 已明确责任人角色与窗口排期占位（未执行前保持 `BLOCKED-EXTERNAL`）。

## 2. Step 1：M09 运维自检与可观测性（60% → 85%）

**目标**：把 `doctor` 从“已实现待复核”变成可复用的部署前置检查；补齐 M-05 结构化观测/容量模板与 M-04 演练计划、本地容量报告；告警规则与指标建立可核对映射。真实 promtool/告警触发/4h soak 仍归 M12。

### 1.1 doctor 复核与前置接入（M09.1 / M-02 收口）

- 文件：`scripts/doctor.py`、`tests/test_doctor.py`、`cli.py`、`docs/deployment_checklist.md`、`.github/workflows/audit-gate.yml`
- 步骤：
  1. 重跑 `tests/test_doctor.py` 与 `cli.py doctor` 健康/失败样例，确认输出不含明文 Secret。
  2. 在 `docs/deployment_checklist.md` 启动前检查加入 `python cli.py doctor`（本地与 CI 模式说明 `--skip-installed`/`--skip-ports` 的适用场景）。
  3. 在 CI `quality` job 增加 doctor 冒烟（真实配置目录 + `--skip-ports`，不跳安装依赖校验），失败非零。
  4. 在 BATCH-42 看板标注复核状态；不自动转 `CLOSED`。
- 验收：`test_doctor.py` 11 例 + CLI 冒烟通过；部署清单包含 doctor 命令与修复建议说明；CI 工作流契约测试通过。

### 1.2 M-05 结构化观测与容量规划模板

- 文件：`docs/observability-and-capacity-template.md`（新增）、`docs/deployment_checklist.md`、`docs/design-guidelines.md`
- 步骤：
  1. 盘点现有事实源：`common/logging_utils.py` 的 JSON 字段与 `redact/redact_text` 脱敏入口；`/metrics`、`/health`、`/ready`、`/status` 及任务、Redis/NNG、交易订单流指标；`scripts/deploy/alerts.yml.example` 12 条规则。
  2. 编写模板，至少包含：
     - **统一日志字段**：`timestamp/level/logger/message/request_id/trace_id` 必填字段与模块扩展字段；禁止记录字段（token、口令、连接串、密钥、敏感业务数据）；异常文本脱敏规则；缺失上下文时的显式占位与排查方法。
     - **指标字典**：指标名、类型、标签、单位、采集来源、对应告警规则；12 条告警逐条映射，发现指标不存在的列“缺口”而不是模糊描述。
     - **容量规划模板**：输入（峰值 QPS、任务吞吐、终态 job 日增、WAL/DB 水位、Redis 内存、日志/证据保留、磁盘余量）、估算方法、阈值来源 `config/capacity_baseline.json`、触发升级路径；禁止调松阈值消除失败。
     - **评审栏**：责任人角色、评审日期、结论、遗留项（空白留给人工，不代签）。
  3. 在 `deployment_checklist.md` §4.6–4.8 与 `design-guidelines.md` OPS-05~08 链接模板，删除重复且易漂移的字段列表。
- 验收：模板字段与代码/告警规则一致；12 条告警逐条有映射或缺口；文档状态同步；提交可观测负责人评审（`CLOSED-PENDING-REVIEW`）。

### 1.3 M-04 演练常态化与容量看板（本地可交付部分）

- 文件：`docs/drill-cadence.md`（新增）、`scripts/capacity_report.py`（新增）、`tests/test_capacity_report.py`（新增）、`docs/deployment_checklist.md`
- 步骤：
  1. 编写季度演练计划：AZ 故障、网络分区、时钟漂移、磁盘满、Redis 接管、掉电恢复；每类写明目标、前置条件、执行角色、进入/中止/回滚条件、证据文件命名与 manifest 更新步骤、结论模板；当前执行状态统一标记“待外部执行”，不预填结果。
  2. 实现 `scripts/capacity_report.py`（只读、纯聚合）：
     - 输入：`--input-dir` 下的容量基线/soak/HTTP 峰值等证据 JSON；显式 `--output` 输出确定性 JSON 与可选 HTML/Markdown 摘要。
     - 校验：文件缺失、字段缺失/错类型、计时不足（如 `full_4h_soak_executed=false` 必须标注为 smoke 而非 4h）均明确输出并返回非零；不得生成假数据。
     - 确定性：输出按 key 排序、时间/条目稳定排序；不读系统时钟生成易变内容。
     - 面板内容：各演练项 profile/commit/关键阈值/是否达标/缺口，形成可复核容量趋势摘要。
     - 测试：正常、缺文件、畸形 JSON、smoke 误当 4h、确定性重复输出一致。
  3. 真实 Grafana/Prometheus 面板部署与真实演练归 M12；文档与脚本只交付可复核本地报告，不冒充“看板已上线”。
- 验收：`tests/test_capacity_report.py` 通过；Ruff/format/生产 mypy 通过；演练计划与容量报告用法写入部署清单；看板状态写 `CLOSED-PENDING-REVIEW` 或按实际标 `PARTIAL`。

### 1.4 M09 出口门禁

- 跑 `ruff check` / `ruff format --check` / `type_gate.py --production` / 定向 `test_doctor.py test_capacity_report.py test_alerts*.py`。
- 更新 `BATCH42_MODULE_TASK_BOARD.md`：M09 进度、子任务状态、验证命令与日期；真实 promtool/告警触发/4h soak 保持 M12 `BLOCKED-EXTERNAL`。
- M09 目标完成度约 85%（本地文档/脚本部分全收口；剩余均为外部证据）。

## 3. Step 2：M11 文档与台账治理（65% → 85%）

**目标**：消除“同一状态在多份文档写法不同”的漂移，建立可逐项签核的复核队列，不修改任何结论为 CLOSED。

### 2.1 建立唯一状态快照并清理漂移（M11.1）

- 文件：`docs/financial-production-guidance.md`（§0.2/§5.2/§6）、`docs/production-execution-plan-2026-12-27.md`、`docs/BATCH40_ROADMAP.md`、`docs/BATCH41_QUALITY_CLOSURE_RECORD.md`
- 步骤：
  1. 用 grep 盘点过期/冲突表述：`P-06` 仍写 OPEN、`artifact.json` 绑定提交、证据 manifest commit、BATCH-41/42 验证数字与文件数、未提交/未重冻结状态。
  2. 在 guidance §0.2 保留一份**唯一状态快照**（HEAD、工作树脏状态、当前制品 commit、证据 manifest commit、最新全量验证数字与受控 Redis 前提、整体 NO-GO）；其余文档只引用该节，不再复制整段会过期的状态句。
  3. 历史批次记录保留为历史快照，明确标注“当时快照，以 §0.2 为准”。
- 验收：四份文档对同一事项描述一致；无过期 OPEN/旧 commit 未标注；整体结论仍 NO-GO。

### 2.2 复核队列与发布记录（M11.3/M11.4）

- 文件：`docs/review-queue.md`（新增）、`docs/BATCH42_MODULE_SPLIT_RECORD.md`（新增）、`docs/financial-production-guidance.md` §6.0.1 引用
- 步骤：
  1. `review-queue.md` 汇总全部 `CLOSED-PENDING-REVIEW` 项（§6.0.1 23 项 + BATCH-33~42、R11/R12、F-06、P-06、M-P2-02、M-02/M-07 新项），列：ID、复核对象、证据路径/摘要、复核角色、状态（待复核）、复核人/日期/结论（留空）。不预填任何签字。
  2. 新增 BATCH-42 收口记录：`doctor`/`release_check`/看板/验证结果（18 新测、定向 89 passed、全量 1065 passed/1 环境前提失败、ruff 258 文件、生产 mypy 0）与未提交/制品旧 commit 边界。
  3. 在 guidance §6.0.1 指向复核队列，说明 2026-12-28 代录记录与待独立复核项的关系。
- 验收：队列覆盖所有待复核项、无空责任人角色、无 AI 代签；收口记录与看板数字一致。

### 2.3 M11 出口门禁

- 文档链接/锚点与状态关键字静态检查；grep 无“P-06 OPEN”等过期描述；更新看板 M11 进度至约 85%（剩余为责任人独立复核与签字）。

## 4. Step 3：M08 部署与安全默认值（70% → 85%）

**目标**：拆分 `validate_manifest` 505 行、补齐清单校验特征测试与 CLI 冒烟、整理外部演练包；真实集群/掉电/WORM/NNG 仍归 M12。

### 3.1 先锁 `validate_manifest` 特征测试（M08.3 前置）

- 文件：`tests/test_deployment_rollout.py`
- 步骤：
  1. 按 `scripts/deploy/rollout_rollback.py` 第 265–769 行校验段落列出清单：顶层类型/可序列化/占位符/资源列表/禁止内嵌 Secret/唯一 Workload/apiVersion/名称与命名空间注解/副本与更新策略/容器镜像 digest/env/卷挂载/探针/资源限制/securityContext/亲和与拓扑/PDB/ConfigMap 与 Service/安全默认值等。
  2. 对每一段补“合法通过 + 对应违规返回明确问题”的用例；断言错误文案关键片段而非只断言非空，确保拆分前后顺序与文案不变。
- 验收：现有测试全绿 + 新增分支用例覆盖各校验段落；失败用例均为具体可诊断信息。

### 3.2 拆分 `validate_manifest`

- 文件：`scripts/deploy/rollout_rollback.py`
- 步骤：
  1. 保留 `validate_manifest(manifest: Any) -> list[str]` 作为编排入口；拆出纯函数校验器（如 Workload 元数据/更新策略、Pod 模板与容器安全、存储与调度、支撑资源），统一通过参数传入 `problems` 或返回问题列表，保持追加顺序不变。
  2. 不得新增宽泛 `except` 或静默跳过；输入异常必须返回明确问题或抛出领域错误；所有函数加类型注解与必要 docstring。
  3. 拆分后运行 skill 检查：`grep -oE '^(def|class) [A-Za-z_][A-Za-z0-9_]*' scripts/deploy/rollout_rollback.py | sort | uniq -d` 无重复定义；`ruff check`、`type_gate.py --production` 通过。
- 验收：`validate_manifest` 行数显著下降（目标 ≤80 行编排）；每个 helper 聚焦单一校验域；全部部署/回滚测试通过。

### 3.3 部署前置校验与外部演练包

- 文件：`scripts/deploy/rollout_rollback.py`、`tests/test_deployment_rollout.py`、`docs/deployment_checklist.md`、`docs/external-evidence-plan.md`（与 M12 共用，见 Step 7）
- 步骤：
  1. 核对 `rollout_rollback.py validate --manifest <渲染清单>` CLI：补成功/失败退出码冒烟测试（坏清单非零、渲染模板通过），写入部署清单快速核验命令。
  2. 外部演练包按 M12.2–M12.5 列模板：集群版本/节点/AZ/StorageClass、`kubectl apply --dry-run=server`、滚动失败回滚与 PDB 排空记录字段；掉电注入时间线与 RPO/RTO 记录表；WORM/销毁审批证据字段；NNG 边界核查字段。全部留空待外部执行，预填视为伪造。
- 验收：CLI 冒烟通过；部署清单可复现；外部证据模板字段齐全；M08 看板状态更新（外部项保持 `BLOCKED-EXTERNAL`）。

## 5. Step 4：M01 核心运行时 + M10 质量门禁（75% → 90%）

两模块共享测试/门禁，按“先补测试再拆、门禁口径先定”的顺序推进。

### 4.1 M01 三处大函数拆分（R12-P2-1）

- 文件与顺序：`run.py::main`（374 行）→ `core/worker.py::_worker_main`（206 行）→ `core/coordination/leader.py::_reconcile_one`（170 行）；测试：`tests/test_cli.py`、超时/协调相关测试。
- 步骤：
  1. 每个函数先补/锁定特征测试（CLI 解析/默认值合并/启动编排；worker 初始化/消息循环/超时看护/协作取消；leader 租约/状态迁移/动作执行）。
  2. 提取小函数/参数对象，保持错误文案、退出码、日志与取消语义不变；不引入全局可变状态；新增分支不得吞异常。
  3. 每拆完一个函数单独跑定向测试 + 类型门禁，再进入下一个；禁止三个函数同轮混改。
- 验收：三处函数均明显缩短且职责清晰；CLI/超时/协调测试全绿；Ruff/生产 mypy 0。

### 4.2 M01.5 静默异常分级（skill fail-loud）

- 文件：`docs/exception-audit.md`（新增）、`core/`、`network/http/`、`tasks/` 相关源文件
- 步骤：
  1. 按 R12 记录的 84 处仅 `pass/continue/return` 的异常分支建立审计表：文件、函数、当前行为、分类（边界响应 / 清理路径 / 领域错误）、处理方式、测试。
  2. 分类处理：
     - 边界响应：转为明确错误返回/状态码或 `logger.warning/error(exc_info=True)`，不得伪装成功；
     - 清理路径：保留继续执行但记录 debug/warning，注释理由；
     - 领域错误：显式 raise 或向上传播，不以通用字符串折叠。
  3. 优先收口 core/network/http/tasks；其余按文件登记后续批次，不一次性大改；每类补失败路径测试。
- 验收：审计表无未分类项；已改分支均有失败路径测试或理由；未降低任何既有错误可见性。

### 4.3 M-01 公共 API docstring/类型与死代码

- 文件：`core/`、`network/`、`tasks/`、`config/` 公开导出接口；`docs/` 过时示例
- 步骤：
  1. 盘点公共导出（`__all__`/包入口/公开类与函数），补齐类型注解与简洁 docstring（写清楚失败条件与返回语义，不写空话）。
  2. 清理确认无调用的死代码与过时示例；删除前用 grep/测试确认，不保留兼容别名。
  3. `py.typed` 取舍沿用既有记录说明；所有改动不改变行为。
- 验收：公开契约有类型与 docstring；`type_gate.py --production` 0 errors；全量测试通过。

### 4.4 M10.3 TST-DEP-01 依赖缺失 skip 口径

- 文件：`tests/conftest.py` 或现有测试辅助、`scripts/quality_gate.py`、相关测试
- 步骤：
  1. 盘点 `pytest.importorskip`/条件 skip 用例；统一区分“干净开发环境缺可选依赖”与“生产门禁缺依赖”。
  2. 生产 `quality_gate.py` 中任何 skip 都必须非零退出并输出缺失依赖清单；本地 reduced 模式只能显式开启，不得默认。测试门禁策略函数本身（模拟带 skip 的 JUnit/输出应判失败），而非只测业务代码。
  3. 用受控 Redis 跑完整门禁确认 0 skipped；本机曾出现“Redis 未设口令导致脱敏断言失败”，属于测试环境前提差异，需在门禁文档中写明受控 Redis 前提，不改断言/阈值。
- 验收：完整依赖环境 `quality_gate.py` 0 skipped 真实通过记录；缺依赖环境输出明确清单并非零；门禁策略有自测。

### 4.5 M10.2 WIN-TYPE-01 与 M10.4 安全扫描

- 文件：`.github/workflows/audit-gate.yml`、`scripts/type_gate.py`、CI 契约测试、`docs/deployment_checklist.md`
- 步骤：
  1. Windows job 明确运行 `type_gate.py --production`（及必要路径/编码设置）；本地测试工作流契约；真实 Runner 结果归 M12。
  2. bandit/pip-audit 类扫描：检查工具可用性，缺失时显式失败并给安装/CI 步骤，禁止输出“通过”；把扫描纳入 CI/定时任务与升级节奏文档，真实运行证据归 M12。
- 验收：工作流契约测试通过；工具缺失时 fail-loud；真实 CI 证据在 M12 归档。

### 4.6 Step 4 出口门禁

- 跑完整门禁（受控 Redis）：`ruff check`、`ruff format --check`、`type_gate.py --production`、`quality_gate.py`（0 skipped）。
- 更新看板 M01/M10 进度至约 90%；记录产物与未提交工作树边界；制品重冻结推迟到 Step 5（需授权）。

## 6. Step 5：M02 + M06 + M07（80% → 90%）

### 5.1 M02：21 端点契约与 `handle_run_once` 拆分 + Q-P3-01

- 文件：`network/http/api_routes.py`、`network/http/handlers.py`、`tests/test_api_contract.py`、`core/security/`、`docs/`
- 步骤：
  1. 从 `api_routes.py` 列出全部 21 端点，建表（方法/路径/鉴权/RBAC/审批/审计/限流/状态码/schema）；为每个端点补契约用例，覆盖 401/403/404/400/409/429/503 与关键成功响应。
  2. 锁定契约后拆分 `handlers.handle_run_once`（248 行）：校验、任务解析、提交、错误映射分函数；响应码与文案不变。
  3. Q-P3-01：先写 ADR（`docs/SECRET_RELOAD_ADR.md`）二选一并说明理由——实现不中断重启的 secret 重载（SIGHUP/显式 reload，需证明线程安全与双 token 窗口）或明确仅支持滚动重启的 SOP。无论选哪条，都补轮换指标与审计事件（尝试/成功/失败/旧 token 失效），测试失败显式、旧 token 窗口；不实现无边界热重载。
- 验收：21 端点逐项有契约测试；拆分回归全绿；ADR 与实现/SOP、指标/审计、测试通过。

### 5.2 M06：业务语义签核包与低风险复杂度治理

- 文件：`business/trading/runtime.py`、`business/trading/order_stream.py`、`docs/BUSINESS_SEMANTICS_SIGNOFF.md`（新增）、`docs/SCREENING_SERVICE_DESIGN.md`
- 步骤：
  1. 编写业务语义签核包，列清待确认项：at-least-once 与业务幂等键、重启补发边界、Outbox 补偿运行化是否接入、订单流保留/删除窗口、rearm 不自动补发确认；责任角色与签字栏留空，不代签。
  2. 在测试保护下做低风险复杂度治理（提取纯函数/减少分支嵌套），不改变交易语义；每处单独提交级验证。
  3. ScreeningService 保持“设计已给出、未接入生产调度”；仅在业务口径签字后再立项实现，不在本步擅自编码接入。
- 验收：签核包评审记录（未签则标待复核）；runtime/order_stream 复杂度下降且交易回归全绿；ScreeningService 边界明确。

### 5.3 M07：制品对齐、发布检查接入与 M-03 依赖治理

- 前置：取得用户对提交、签名/重冻结、证据清单更新的授权；无授权则保持现状并记录阻塞，不制造新制品。
- 文件：`task_engine/docs`、`scripts/freeze_artifact.py`、`scripts/sign_artifact.py`、`scripts/generate_sbom.py`、`scripts/drill/evidence_manifest.py`、`scripts/release_check.py`、`docs/dependency-governance.md`（新增）、CI 工作流
- 步骤：
  1. 授权后在干净目标提交上重新生成 SBOM → 冻结制品 → 受控私钥签名 → `--verify --sbom` 验真 → 验签；归档旧制品（旧 `3091a78` / 证据 `b8b7178` 索引）。
  2. 在最终候选提交上重生成证据 manifest（只在真实证据就绪后更新，不伪造），并运行完整 `release_check.py`；失败项必须如实列出并跟进，不跳过签名。
  3. M-03：编写依赖治理文档（锁/SBOM 自动安全巡检、升级与回滚步骤、非 POSIX 评估）；在 CI 增加定时/触发式安全巡检（工具缺失 fail-loud）；产出依赖异常跟踪表。
  4. 把 `release_check.py` 接入发布/CI 文档；确认默认路径统一指向工作区根 `task_io_logs/`。
- 验收：新制品绑定目标 commit 且验真/验签成功；证据 manifest 与最终提交一致；`release_check` 本地可过项全过、外部依赖项诚实失败并列清单；M-03 文档+CI 契约通过。

## 7. Step 6：M03 + M04 + M05（85–90% → 内部收口）

- **M04**：拆 `tasks/timed_task.py::run_once`（145 行），保持窗口/DST/backfill/fire_id 语义；整理 `redis_consumer.py` 重复路径；补公开 API 文档；4h soak/真实 Redis 重启归 M12。
- **M03**：补 M-01 公共 API docstring/类型；核对双轨协议文档与代码一致；真实 Redis 7.2 接管/重启、NNG 现场核查归 M12。
- **M05**：生产/开发模板与文档同步；加模板默认值漂移测试（配置默认值与 `engine.production.json`/K8s 内嵌配置一致，`allow_engine_control=false`）；跨平台验收准备；不新增功能。
- 验收：各模块定向测试 + 完整门禁通过；看板更新；无新增内部 OPEN 项，剩余全部为外部证据/人工复核。

## 8. Step 7：M12 外部取证与人工签核（并行轨道，最终放行门）

**从 Step 0 起并行启动**：在 `docs/external-evidence-plan.md` 中为每项填写责任角色、前置条件、命令/检查单、证据路径与 manifest 字段、验收标准；执行前保持空白，执行后由责任人填写真实结果。

| 证据 ID | 内容 | 前置条件 | 证据与验收 |
|---|---|---|---|
| E1 真实 CI | 同 commit quality/gate_perf/supply_chain/gate；Windows portable、promtool、完整依赖 0 skip、签名制品上传/下载验签 | Step 5 干净提交 + 受控签名密钥/Secret | 四个 job 全 success、run URL/日志、独立验签退出码 0 |
| E2 集群容灾 | 多 AZ 部署、server dry-run、滚动失败自动回滚、PDB 节点排空 | 集群访问与窗口 | 版本/节点/AZ/StorageClass/回滚/PDB 记录 |
| E3 掉电 | 掉电注入实测 RPO≤5s、RTO≤60s | 隔离环境与动力窗口 | 时间线/窗口/结论签字（达标或整改复测） |
| E4 合规存储 | 对象存储 WORM/合规锁/不可变副本/销毁审批演练 | 合规环境与审批 | 合规锁证据、审批链、业务/合规/安全签字 |
| E5 安全现场 | NNG 边界现场核查、密钥 90 天轮换/双人保管 | 现场访问与安全制度 | 边界核查记录、轮换制度与留证 |
| E6 真实 Redis 7.2 | 双轨灰度/回滚、消费组接管、密钥轮换、真实重启/追峰 | 真实 7.2 隔离环境 | 0 skip 测试证据、接管/重启记录 |
| E7 性能与容量 | 真实 4h soak、容量基线重测、HTTP+业务扩展+Redis 混合负载峰值 | 性能环境与受控 Redis | `full_4h_soak_executed=true`、`growth_ok=true`、阈值签字 |
| E8 工具与告警 | `promtool check rules`、12 条告警真实触发、Windows Runner、bandit | CI/可观测环境 | 工具退出码 0、firing 记录、报告归档 |
| E9 人工签核 | 23+ 待复核队列独立复核、go-approval 13 字段、RPO/RTO/保留/WORM/SLO 阈值、P3 风险接受、最终候选重冻结/验签/manifest、独立审核与 GO 评审 | E1–E8 与全部内部步骤完成 | 责任角色独立签字无空字段、无 AI 代录；任一未满足保持 **NO-GO** |

**执行顺序**：E1（真实 CI）与 E2/E6 环境预约并行最早启动；E3/E4/E5/E7/E8 按窗口推进；E9 最后，前置全部完成。每次外部执行后运行 `evidence_manifest.py` 更新清单并记录 commit/hash；不得改写证据。

## 9. 每步通用完成定义（DoD）与快速命令

**DoD**

1. 改动前行为测试已锁定；新增测试在修复前能失败（或证明旧缺陷），修复后通过。
2. 实现遵循 `improving-python-code-quality`：无可变默认参数、异常不静默吞、返回/失败哨兵不混淆、不伪造回退、无字面量 `is`、序列化排序确定性、必要处校验 lint 规则实际会触发、冲突解决后查重复模块级定义。
3. 停常驻引擎后验证：`ruff check`、`ruff format --check`、`type_gate.py --production`、定向 pytest、受控 Redis 下 `quality_gate.py` 0 skipped；需要时再跑 `doctor` 与 `release_check`；恢复引擎后 `/ready` 200 五项 true。
4. 文档同步：更新 `BATCH42_MODULE_TASK_BOARD.md` 对应任务状态/验证/日期与唯一状态快照；状态只到 `CLOSED-PENDING-REVIEW`；未授权不 commit/push/重冻结。
5. 不跨模块混改；单个模块失败先回退或修复自身，不放宽门禁、不删除用例、不改阈值。

**快速核验命令（在 `/opt/plugins`）**

```bash
./env/bin/python -m ruff check task_engine
./env/bin/python -m ruff format --check task_engine
cd task_engine
PYTHONPATH=/opt/plugins ../env/bin/python scripts/type_gate.py --production
PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL="<受控测试Redis>" ../env/bin/python scripts/quality_gate.py
PYTHONPATH=/opt/plugins ../env/bin/python cli.py doctor --skip-installed --skip-ports --json
PYTHONPATH=/opt/plugins ../env/bin/python scripts/release_check.py --skip-installed --skip-signature
```

## 10. 回退与风险约束

- 每个 Step 独立分支/会话；失败即回退该步骤改动，不带病进入下一步。
- 大函数拆分以特征测试为护栏，任何行为差异先停下查明，不“顺手”改逻辑。
- 外部证据缺口不得用 mock、干跑、样例数据或 AI 签字补齐；本计划所有目标完成度均区分“内部开发”与“真实交付”。
- 无论内部步骤全部完成与否，只要 E1–E9 未闭环，整体结论保持 **NO-GO**。
