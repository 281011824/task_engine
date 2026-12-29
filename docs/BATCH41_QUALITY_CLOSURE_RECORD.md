# BATCH-41 质量与安全默认值收口记录（2026-12-29）

> 状态：**CLOSED-PENDING-REVIEW（实施与验证完成，待责任人人工复核）**
> 依据：`task_engine_r12_code_quality_audit_report.md`、`task_engine_p0_p1_optimization_record.md`、`task_engine_audit_r11_analysis_report.md`、`docs/BATCH40_ROADMAP.md`、`improving-python-code-quality`
> 代码基线：`main` @ `0392503a274e252bcd8486f8bc2ebaf56a16cfcc`（开工时工作树干净）
> 纪律：先立项台账、测试先行、小步实施、全量门禁、台账同步；未获授权不 commit/push/重冻结；状态只到 `CLOSED-PENDING-REVIEW`

## 1. 本轮计划（开工先行登记）

| 任务ID | 来源 | 修改计划 | 验收标准 | 状态 |
|---|---|---|---|---|
| `R12-P1-1` | R12 审核 P1-1 / P2-1（api_server 部分） | 特征化 API 契约测试 → 抽离模块级 `APIHandler` + 路由表 → 拆解 `APIServer.__init__`，保持端点行为/鉴权/审计顺序不变 | 21 端点契约与安全测试通过；无嵌套 `_Handler`；`__init__` ≤150 行；全量门禁 0 skip | CLOSED-PENDING-REVIEW |
| `R12-P2-2` | R12 审核 P2-2 | 接入 `E9`/`PLW1510`/`SIM105` Ruff 规则并修复全部告警；临时违规验证规则会触发 | `ruff check .`/`ruff format --check .` 通过；无无理由 noqa/全局 ignore | CLOSED-PENDING-REVIEW |
| `R12-P2-3` | R12 审核 P2-3 | 修复 `or 1` truthiness、`class_path or ""`、sha1 别名、任务全局随机、`subprocess.run` 显式 check | 定点测试通过；无静默吞错/吞合法假值 | CLOSED-PENDING-REVIEW |
| `R12-P2-4` | 豆包审核记录 S1-1（筛选采纳） | `BoundedThreadingHTTPServer._expire_request` 增加兜底唤醒（`settimeout(0.0)`）并在测试中验证过期释放槽位/新请求 200；Linux 实测，Windows 留待真实 Runner 复验 | `test_http_total_deadline.py` 通过；不改变正常请求路径 | CLOSED-PENDING-REVIEW |
| `R11-F11` | R11 直接采纳项第 6 条 | `config/engine.production.json` 与 K8s 模板内置 `engine.json` 的 `panel.allow_engine_control` 默认 `false`；补模板测试与部署清单说明；保留开发默认 | 模板默认最小权限；模板校验/配置测试通过 | CLOSED-PENDING-REVIEW |
| `R11-N1` | R11 直接采纳项 systemd 加固 | `scripts/deploy/task-engine.service.example` 增加 `StartLimitIntervalSec=60`、`StartLimitBurst=5` 并补静态测试 | 模板含两项限制；静态测试通过 | CLOSED-PENDING-REVIEW |
| `DOC-01` | 台账纪律 | 更新 guidance §0.2/§6.38、执行计划 §3.11/§4.15/§4.2、路线图 P-06 状态；本记录与部署清单同步 | 各文档状态一致、无过期描述、无未复核 `CLOSED` | CLOSED-PENDING-REVIEW |

本轮不做：`R12-P2-1` 其余大函数拆分（登记下一迭代）、P3（`Q-P3-01`、`M-01~M-05`）、外部 CI/集群/现场证据、未授权提交/重冻结。

## 2. 豆包审核记录筛选（来源：`app_17mxchdd1gs`）

筛选原则：只采纳可核验、与当前台账不冲突、符合 `improving-python-code-quality`（fail-loud、确定性、不跳过/不放松门禁）且不超本批范围的条目。

| 条目 | 处理 | 依据/说明 |
|---|---|---|
| S1-1 慢连接 deadline 槽位释放（Windows `shutdown` 不保证唤醒） | **采纳进本轮（R12-P2-4）** | 代码 `_expire_request` 当前仅 `shutdown+close`；增加 `settimeout(0.0)` 兜底尝试，Linux 回归验证，Windows 待真实 Runner 复验；避免跨平台预算泄漏 |
| S1-2/S1-3 证据目录统一 + manifest 入库 + 红灯语义升级 | **登记下一迭代（G3-EVIDENCE）** | 当前 `go_readiness.py` 默认 `ENGINE_ROOT.parent/task_io_logs/drill`，与部署清单相对路径在不同 cwd/clone 下存在不一致风险；但涉及现有 17 文件证据位置与 `.gitignore` 白名单，需单独方案与清理，不在本轮混改 |
| S1-4 依赖缺失统一 skip（干净环境 0 红/生产 runner 0 skip） | **登记下一迭代（TST-DEP-01）** | 有利于跨平台诊断，但必须保证生产门禁仍 0 skip、不掩盖真实失败；需逐文件梳理 `pynng`/`redis`/`promtool` 用例与 `quality_gate` 口径后实施 |
| S1-5 单命令 `scripts/release_check.py` | **登记下一迭代（REL-AUTO-01）** | 与路线图横向建议“发布前检查脚本”一致；本轮先闭合 P1/P2 代码项，避免脚本串联在门禁未稳时引入新失败面 |
| S1-6 Windows 类型门禁收口 | **登记为跨平台候选（WIN-TYPE-01）** | 当前环境无 Windows 实测数据；需在真实 Windows runner 复核 `type_gate.py` 后再改，不能凭单份报告盲改类型 |
| S1 报告中“991 passed/11 failed/29 skipped、仅剩目录不存在 blocker” | **不采纳为当前基线** | 数值来自不同环境/依赖状态；本机当前 `go_readiness.py --json` 为 `ready=true`（17 文件 manifest 通过，commit `b8b7178`），与报告环境口径不同。以实际命令输出为准，不跨环境比较 |
| S2 外部证据冲刺（真实 CI/Redis 7.2/4h/掉电/WORM/NNG/集群/密钥轮换） | **已在本台账轨道 A/§3.8，继续按原计划推进** | 与本报告 BATCH-41 范围一致：属于 `BLOCKED-EXTERNAL`，不伪造、不以代码替代 |
| S3 人工签字冲刺（12 条告警阈值、RPO/RTO、decision、责任人实名） | **已在台账 `go-approval.json`/§6.0.1；待责任人独立签核** | 当前为授权代录；不擅自改签名，保持 NO-GO 直至责任人签字与真实证据齐备 |
| “不调松阈值、不删用例” | **采纳为红线** | 与 `<improving-python-code-quality>` fail-loud 及台账门禁一致；所有失败按根因修复 |

## 3. 实施记录

> 实施过程中逐项补充实际修改文件、命令输出与测试结果。

> 实际实施完成；所有任务状态转 `CLOSED-PENDING-REVIEW`，未转 `CLOSED`。

### 3.1 R12-P1-1（API Handler/路由表/APIServer.__init__ 拆分）

- 变更文件：
  - 新增 `network/http/api_handler.py`：模块级 `APIHandler(BaseHTTPRequestHandler)`，通过 `server.api_server` 注入 `APIServer`（无闭包/类级全局状态）；读超时在 `setup()` 通过 `connection.settimeout(api._read_timeout_seconds)` 设置，支持多实例隔离；保留原 `task_engine.network.http.api_server` 日志通道。
  - 新增 `network/http/api_routes.py`：`Route`/`build_routes`/`match_route` 轻量路由表。
  - 修改 `network/http/api_server.py`：删除嵌套 `_Handler`；`__init__` 从 220 行起至 364 行（约 145 行，≤150），拆出 `_validate_limits`、`_init_http_server`；`BoundedThreadingHTTPServer` 注入 `api_server=self`；文件 **2556 → 1726 行**（-830）。
  - 修改 `network/http/bounded_server.py`：增加 `api_server: Any = None` 类型声明（R12-P2-4 兜底唤醒同文件）。
- 路由行为：`do_GET`/`do_POST`/`do_DELETE` 仅做 path 解析、鉴权/扩展分发与路由表匹配；原分支逻辑迁入 `_get_*`/`_post_*`/`_delete_*` 方法，鉴权→RBAC→审批→审计顺序与错误体保持；`_resolve_task_level` 从 `handlers` 显式导入。
- 测试：新增 `tests/test_api_contract.py`（模块级 Handler/无嵌套类、公开根端点与 404、401/Token、路由分发、`class_path` 400、多实例隔离）；全量既有 API/安全/面板/观测/限流/峰值测试通过。

### 3.2 R12-P2-2（Ruff 扩展规则）

- `pyproject.toml`：`select = ["E","W","F","I","B","C4","UP","E9","PLW1510","SIM105"]`（保留既有 `dummy-variable-rgx = "^_$"`）。
- 修复全部新增告警（跨 cli/run/scripts/tasks/core/network/scaffold/tests）：`PLW1510` 探测/可选命令显式 `check=False`（如 `fuser`/`ss`/`git describe`/测试子进程），`SIM105` 改用 `contextlib.suppress(具体异常)`（保留清理语义），并同步 Ruff 格式化/导入排序。
- 规则触发验证：临时文件故意写入重复 `_helper` 与未指定 `check` 的 `subprocess.run`，`ruff check` 实际报出 `F811` 与 `PLW1510`（文件已删除，未入库）。
- 结果：`ruff check .` **All checks passed!**；`ruff format --check .` **254 files already formatted**。

### 3.3 R12-P2-3（残余健壮性/确定性）

- `core/coordination/models.py`：`replicas=max(1, _as_int(d.get("replicas"), 1))`，不再用 `or 1` 吞合法 0/False。
- `network/http/handlers.py`：保留缺失 `need 'service' or 'class'` 文案；对非空但非字符串/空白 `class_path` 返回 400 `invalid class_path`；`class_path_str = str(class_path)`。
- `core/worker.py`：私有模块别名由 `sha1(..., usedforsecurity=False)` 改为 `sha256(...).hexdigest()[:12]`。
- `tasks/network_task.py` / `tasks/weather_task.py`：增加可选 `rng: random.Random | None`，实例独立 `self._rng`；`_MockWeatherAPI` 接受 rng 注入；移除任务内全局 `random.random()`。
- `cli.py` / `run.py` / 其他脚本：所有 `subprocess.run` 显式 `check=False` 并保留 returncode 判断。
- 测试：新增 `tests/test_quality_regressions.py`（replicas 0/字符串/负数/None 归一、固定种子 NetworkTask/WeatherTask 可复现、无 `random.random()` 源码检查）；`tests/test_api_contract.py` 覆盖 `class_path` 400。

### 3.4 R12-P2-4（豆包审核采纳：deadline 过期唤醒兜底）

- `network/http/bounded_server.py::_expire_request`：在 `shutdown/close` 前增加 `contextlib.suppress(OSError)` 包裹的 `state.request.settimeout(0.0)`，促使阻塞读退出、及时释放槽位。
- 验证：`tests/test_http_total_deadline.py` 通过（慢连接 deadline 驱逐、槽位释放/后续请求 200、响应头后取消 deadline 等）；Linux 实测，Windows 真实 Runner 复验仍为外部边界。

### 3.5 R11-F11（生产/K8s 模板默认最小权限）

- `config/engine.production.json`：`panel.allow_engine_control=false`。
- `scripts/deploy/k8s/task-engine.statefulset.template.json`：内置 `engine.json` 的 `panel.allow_engine_control=false`。
- 兼容：`config/engine.json` 保持 `true`（与代码默认一致，`test_shipped_engine_json_matches_code_defaults` 通过）；生产需显式开启并具备鉴权/审计。
- 测试：新增 `tests/test_security_defaults.py`（生产/K8s 默认 false、开发默认一致）；`tests/test_production_q_p2_01.py` 模板校验通过。

### 3.6 R11-N1（systemd 崩溃循环防护）

- `scripts/deploy/task-engine.service.example` `[Unit]` 增加 `StartLimitIntervalSec=60`、`StartLimitBurst=5`（保留 `WatchdogSec=60`/`Restart=always`/`RestartSec=3`）。
- 测试：`tests/test_security_defaults.py` 静态断言两项限制位于 `[Unit]` 段且不在 `[Service]` 段。


## 4. 验证结果

- 命令与结果（2026-12-29 实测）：
  - `ruff check .`：**All checks passed!**
  - `ruff format --check .`：**254 files already formatted**
  - `scripts/type_gate.py`：`mypy core: 0 errors / 0 files (baseline 0)`
  - `scripts/type_gate.py --production`：`mypy task_engine: 0 errors / 0 files (required 0)`
  - `quality_gate.py`（`PYTHONPATH=/opt/plugins`，`TASK_ENGINE_TEST_REDIS_URL`/`AUDIT_REDIS_URL` 指向本机临时隔离 Redis 6.0.16 实例 `127.0.0.1:6391/2`，临时口令用后即销毁，未使用生产凭据）：
    - mypy audit：`Success: no issues found in 8 source files`
    - pytest：`total=1048 passed=1048 failed=0 errors=0 skipped=0 environment={'redis': True, 'audit_redis': True}`
    - `质量门禁通过：Lint、格式、类型与全量测试（无金融 skip）均为绿色。`
  - 新增测试 14 项：`test_api_contract.py`（6）、`test_quality_regressions.py`（4）、`test_security_defaults.py`（4）；全量由 1034 → 1048 passed，仍 0 skipped。
  - 规则触发验证：`F811`/`PLW1510` 故意违规均被 ruff 实际报告（临时文件已清理）。
- 环境边界：本次全量门禁使用本机临时隔离 Redis 6.0.16（非生产 Redis 7.2）；未执行外部真实 CI、真实集群、Windows 真实 Runner、掉电/WORM/NNG 现场/4h soak/人工签字；未伪造。

## 5. 残余边界

- `R12-P2-1` 其余大函数拆分、豆包 S1-2/S1-3/S1-4/S1-5/S1-6 仅登记为下一迭代候选，不冒充完成。
- 未获授权：未 commit/push、未重冻结/签名；`artifact.json` 仍绑定 `3091a78`，证据清单仍绑定 `b8b7178`。
- 外部真实 CI/集群/掉电/WORM/NNG 现场/真实 Redis 7.2/4h soak/混合负载与人工签字仍待完成；整体仍 **NO-GO**。
