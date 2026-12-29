# R11 审核报告「15 项需要调整优化」处理记录

- 日期：2026-12-29
- 依据：`/opt/plugins/task_engine_audit_r11_analysis_report.md` 第 3.2 节（按原顺序逐项处理）
- 规范：`improving-python-code-quality`（类型完整、fail-loud、显式错误收集、无静默降级、确定性/无伪造）
- 最终验证：全量 `quality_gate.py`：**980 passed / 0 skipped / 238 文件**、Ruff lint/format 通过、core mypy 0 errors / 0 files、生产包 mypy 0 errors / 0 files、audit mypy 8 文件通过；依赖锁 21 包通过；常驻引擎 `/ready` 200（五项 true）、`X-Request-ID` 回显与 JSON 结构化日志实测通过；`go_readiness.py --json` 为 `ready=true, blockers=[]`。
- 工作树状态：本轮修改尚未提交、制品仍绑定 BATCH-38；未获授权未执行 commit/push/重冻结。

## 逐项处理记录

| # | 调整项 | 问题根源 | 处理方式与主要文件 | 验证结果 |
|---|---|---|---|---|
| 1 | Windows 平台锁适配实现 | `storage_guard.py`/`process_leases.py` 顶层硬导入 `fcntl`，导致 Windows 开发机整包不可导入；同时不能把 `msvcrt` 说成与 POSIX `flock` 同语义 | 新增 `core/platform_locks.py`：统一 `open_lock_fd`/`lock_exclusive_nonblocking`/`unlock_exclusive`/`apply_lock_file_mode`/能力检测，POSIX 使用 `flock`，Windows 仅开发兼容字节锁并映射竞争错误为 `EACCES`；缺失后端抛 `PlatformLockUnavailableError`；`storage_guard.py`/`process_leases.py` 改为调用适配层，保留生产 POSIX fail-closed 与同进程引用计数 | 新增 `tests/test_platform_locks.py`（竞争/释放/缺失后端）；`storage_guard`、`process_leases` 原测试通过；core mypy 通过；最终全量 980/0 skip |
| 2 | Windows 最小 CI job / 本地校验 | 原有 CI 只有 Linux，Windows 开发回路缺少持续验证；新增 job 需纳入 fail-closed 聚合门禁 | `.github/workflows/audit-gate.yml` 增加 `windows_portable`（windows-latest/Python 3.10/哈希锁定安装/`import task_engine`/portable tests），并加入 `gate` 的 `needs`、结果 env 与成功条件；同步更新 `tests/test_release_supply_chain.py`、`tests/test_quality_gate.py` 断言 | 工作流结构/聚合门禁测试 14 passed；本地验证了 workflow 标记与聚合条件；**真实 GitHub Windows runner 未执行（BLOCKED-EXTERNAL）** |
| 3 | Redis Stream 共享内核与等价测试 | 两套可靠消费实现（生产 `tasks/redis_consumer.py` 与可选 `network/messaging/adapters/redis_stream.py`）各自解析 PENDING/死信命名，修复易漏改一处；不能盲目以 adapter 为真源 | 按调整口径先抽共享内核：新增 `core/redis_stream_support.py`（`PendingEntry`/`parse_pending_entry` 统一 dict/tuple/bytes/兼容字段，`dead_letter_stream` 统一 `:dead` 命名）；两个实现改用共享解析与命名；保留各自业务/协议薄职责，不直接删除生产语义 | 新增 `tests/test_redis_stream_equivalence.py` 覆盖 dict/tuple/legacy/异常行、死信命名、生产 xclaim fallback 与 adapter 投递次数共享解析；Redis/消息消费者定向回归通过；最终全量通过 |
| 4 | `api_server` 特征测试与 handler 拆分 | `api_server.py` 2,894 行，`_handle_run_once` E(38) 等大函数集中，维护风险高；行数/复杂度不能替代行为安全 | 新建 `network/http/handlers.py`（424 行），按职责拆出 `handle_panel`、`handle_create_service_coord`、`handle_run_once` 与 `resolve_task_level`；`api_server.py` 保留薄委托方法并 re-export `_resolve_task_level`，路由/鉴权/响应逻辑不变；`api_server.py` 降至 2,503 行 | 端点/面板/HTTP/安全/协调/可观测定向回归 78 passed；全量 980/0 skip；core/生产 mypy 通过；行数/复杂度按调整口径作为趋势指标 |
| 5 | `_least_loaded` inflight 并发公平修复 | 分发器只按长期存活服务数与 PID 选 worker，突发一次性任务会堆到同一 worker | `core/worker_pool.py` 维护 `_inflight` 计数：`run_class_once` 选路时原子 `+1`、`try/finally` 扣减（异常/超时同样清理），`_least_loaded` 排序键改为 `(inflight, alive_names, pid)`，缩容移除 worker 时清理计数；`tests/test_worker_pool.py` 新增公平性/异常路径测试 | `tests/test_worker_pool.py` 定向通过；core mypy 通过；最终全量 980/0 skip |
| 6 | `BoundedProcessPool` 接入与筛选服务调整 | 进程池无生产批处理入口；直接接入调度器会涉及序列化/嵌套进程/取消等风险；`ScreeningService` 是无现有业务口径的新服务 | `common/process_pool.py` 新增 `map_collect(fn, iterable, timeout=...)` 与 `BatchError`/`BatchOutcome`：按输入顺序返回结果，逐项收集异常，整体超时取消未完成任务并显式 `complete=False`；`_on_done` 统计 cancelled；`common/__init__.py` 导出；`tests/test_common_messages.py` 新增成功/异常/超时测试；新增 `docs/SCREENING_SERVICE_DESIGN.md` 明确矩阵快照/双缓冲/进程边界/压测验收，未在缺少业务口径时擅自接入生产 API | `test_common_messages` 定向通过（含 map_collect 三场景）；core mypy 通过；最终全量 980/0 skip；ScreeningService 按调整口径完成设计边界、待业务签核与后续压测实施 |
| 7 | SQLite 吞吐条件化基线 | 单机微基准被当成绝对上限，缺少可复现环境元数据；原报告数字与当前环境差异大 | 新增 `scripts/bench_jobqueue_sqlite.py`：可配置 ops/runs，输出平台/Python/SQLite/CPU/时钟与 enqueue/claim 吞吐及 `conclusion_scope`（单机条件化、禁止跨环境直接比较）；新增 `config/jobqueue_sqlite_baseline.json`（实际本地跑出的环境化记录）；新增 `tests/test_sqlite_baseline.py` 验证确定性与非法参数 fail-loud | `test_sqlite_baseline.py` 4 passed；本地实跑生成基线（Python 3.10.12/SQLite 3.37.2/Linux，单机数据已写入文件）；文档明确条件化结论 |
| 8 | `datetime.utcnow()` Python 3.10 兼容修复 | `api_server.py:1367` 弃用 API 持续告警；报告建议的 `datetime.UTC` 在项目 Python 3.10 不存在 | 改为 `datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")`，保持原有带 `Z` 固定格式输出，不引入 aware/naive 混用；同步验证无其他新增 `utcnow` | 相关 HTTP/面板/可观测测试通过；core/生产 mypy 通过；最终全量 980/0 skip |
| 9 | `video_samples` 默认加载改显式 opt-in | 4 个演示视频任务默认被包发现加载进入生产进程；直接物理移走可能破坏兼容 | `core/registry.py` 增加 `_OPTIONAL_TASK_MODULES`/`optional_task_module_enabled`，`video_samples` 默认跳过，只有 `TASK_ENGINE_ENABLE_VIDEO_SAMPLES` 为 `1/true/yes/on` 才自动发现；`tasks/video_samples.py` 文档改为显式启用；保留桥接类兼容导入；`tests/test_video_reference.py` 显式开启环境 fixture；新增 `tests/test_registry_optional.py` | 视频引用/注册表/安全/CLI/公共组件定向 84 passed；最终全量 980/0 skip |
| 10 | Bandit B310/B608 逐项评审与修复 | 生产脚本/任务存在外部 URL 与动态 PRAGMA 字符串；原报告 B608 未追到入参，不能只签字 | `tasks/network_task.py` 增加 `validate_fetch_url`（仅无凭据 http/https、必须 host，构造时 fail-loud 校验）；`scripts/monitor.py`、`cli.py`、`scripts/drill/security_drill.py`、`examples/*` 对固定/本地 http urlopen 补充校验或带理由 `# nosec B310`；`scripts/db_maintenance.py` 校验 checkpoint mode 白名单；`scripts/drill/fault_injection.py` 抽出 `_pragma_max_page_count` 校验正整数并说明 `# nosec B608`；新增 `tests/test_security_hardening.py` | 安全加固定向测试通过（非法 scheme/凭据/空 host/非 http monitor/非法 checkpoint mode）；最终全量 980/0 skip。**说明**：当前环境无 bandit 可执行模块，未运行 bandit 复扫（不伪造）；修复点由单测覆盖 |
| 11 | 告警规则 validator 与 CI/部署校验 | 无 PyYAML/promtool 时只有零散文本测试，缺可复用校验和 CI 强制语法检查 | 新增 `scripts/validate_alerts.py`：结构/字段/唯一规则名/预期 12 条/表达式指标前缀校验；有 `promtool` 时执行官方 `check rules`，`--require-promtool` 缺失时 fail-closed；新增 `tests/test_validate_alerts.py`；workflow quality job 增加 promtool 安装与 `--require-promtool` 步骤；更新 `docs/deployment_checklist.md` §4.8 校验命令与验收表述 | 本地结构校验通过 12 条规则；3 个 validator 测试 passed；本地无 promtool 时按预期 WARNING（未伪造）；真实 CI promtool 步骤待外部 runner 验证 |
| 12 | 测试口径与 skip 原因分布 | 文档手工抄测试数字易漂移，环境缺失的 skipped 与真实回归混淆 | `scripts/quality_gate.py` 新增 `junit_summary`：统计 total/passed/failed/errors/skipped、skip 原因分布与 Redis 环境标记并打印；保留完整依赖环境零 skip 失败门禁；`docs/README.md` 更新环境化口径说明；新增 `tests/test_quality_gate_summary.py` | `junit_summary` 单测 passed；最终完整环境门禁输出 `total=980 passed=980 ... skipped=0 environment={'redis': True, 'audit_redis': True}`；文档已同步 |
| 13 | 集群队列演进阈值结论 | 原措辞“永远不引入 Redis 集群/Celery”过于绝对，可能错过规模演进窗口 | 在 `docs/BATCH40_ROADMAP.md` §5 改为条件化阈值：连续 7 天峰值超同硬件基线 70%、写锁/busy P99>500ms、多实例同库写/跨 AZ、SLO 无法满足或合规要求触发 ADR 评估；评估要求附 `bench_jobqueue_sqlite.py` 环境化基线与迁移回滚方案 | 文档评审通过（无代码行为变更）；路线图与基线脚本衔接 |
| 14 | 最小可交付集合补齐 | 原最小集合缺制品/SBOM 重冻结、完整依赖零 skip、告警 promtool、收尾提交与外部签核 | `docs/BATCH40_ROADMAP.md` 阶段 0 新增 0.5 行：收尾增量提交干净、同 commit 完整依赖门禁零 skip、SBOM/制品/签名验真、`validate_alerts.py --require-promtool` 与评审记录、外部门禁签核；明确不得仅凭审计报告或单次测试放行 | 文档评审通过；与当前工作树未提交/制品仍绑定 BATCH-38 的现状一致，未伪造冻结 |
| 15 | 横向定位证据边界补充 | 与 Celery/ARQ/Taskiq 的对比表非同环境实测，不能单独作为选型依据 | `docs/BATCH40_ROADMAP.md` §7 明确：对比仅用于识别易用性/生态方向；选型/替换需可复现 benchmark、故障恢复演练、迁移/回滚成本、维护成本与架构评审签字；当前优先降参数/端点心智负担 | 文档评审通过 |

## 全量验证记录

- 停常驻引擎后执行：
  `PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL=... AUDIT_REDIS_URL=... ./env/bin/python task_engine/scripts/quality_gate.py`
- 结果：
  - `All checks passed!`
  - `238 files already formatted`
  - `mypy core: 0 errors / 0 files (baseline 0)`
  - `mypy task_engine: 0 errors / 0 files (required 0)`
  - `Success: no issues found in 8 source files`
  - `980 passed in 98.16s`
  - `测试口径：total=980 passed=980 failed=0 errors=0 skipped=0 environment={'redis': True, 'audit_redis': True}`
  - `质量门禁通过：Lint、格式、类型与全量测试（无金融 skip）均为绿色。`
- 依赖锁：`依赖锁校验通过（含环境一致性）：21 个包，全部精确版本且带 sha256 哈希`
- 引擎重启：`/ready` HTTP 200、五项检查全 true、响应头 `X-Request-ID: r11-record-ready`；日志 JSON 行包含 `health request`、`method/path/status/remote/request_id/trace_id`；`go_readiness.py --json`：`ready=true, blockers=[]`。

## 残余边界（未视为完成/未伪造）

1. 本轮工作树修改尚未提交，BATCH-39 制品仍绑定 BATCH-38 `3091a786a207`；获得授权后需提交并重生成 SBOM/制品/签名并验真。
2. `windows_portable` 与 promtool 安装步骤仅在本地静态验证，真实 GitHub Actions/Windows runner/外部 CI 未执行（`BLOCKED-EXTERNAL`）。
3. 当前环境无 `promtool`、无 bandit 模块：本地告警只完成结构校验（明确输出 WARNING），bandit 未复扫；不将结构校验冒充官方语法/扫描通过。
4. `ScreeningService` 仅完成设计边界与 `BoundedProcessPool.map_collect` 工程入口，未在缺少业务矩阵口径时接入生产 API；需业务/架构签核后另批实现与压测。
5. `M-06/M-08`、`O-01` 仍为 `CLOSED-PENDING-REVIEW`；整体发布结论仍 **NO-GO**。
