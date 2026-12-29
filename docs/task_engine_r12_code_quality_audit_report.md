# task_engine R12 全面代码质量审核与改进报告

- 审核日期：2026-12-29
- 当前基线：`main` = `285f245`（工作树干净）；全量门禁此前实测 **985 passed / 0 skipped / 239 文件**；core/生产 mypy 0，audit mypy 8 文件通过
- 审核规范：`improving-python-code-quality`（类型完整、fail-loud、边界验证、显式错误、确定性测试、无静默降级、PEP 8/可读/可测/可扩展）
- 审核方法：扩展 Ruff（B/C4/UP/SIM/PL/PT/RUF100）、AST 复杂度/异常/动态 SQL/编码扫描、源码逐点核查、定向复现实验；**本报告只输出审核结论与可直接执行方案，本轮未修改代码**。

## 0. 总体结论

代码主路径质量总体较高：现有 985 个测试全绿，基础 Ruff/E9/mypy 门禁通过，未发现 `shell=True`、`eval/exec`、`pickle.loads`、`yaml.load` 等直接高危调用。但从"长期可维护、可审计、抗异常输入"的标准看，仍存在 **1 个可复现生命周期 bug、1 类生产 assert 失效风险、若干防御性/安全细节、一个 1,030 行嵌套构造器和大量可维护性债务**。建议按 P0 → P1 → P2 顺序处理：先修可复现缺陷与生产不变量，再做安全防御/IO 规范化，最后拆巨型构造器与清理风格告警。

### 关键量化事实

| 指标 | 实测结果 | 说明 |
|---|---|---|
| 全量质量门禁 | 985 passed / 0 skipped / 239 文件 | 当前已有回归保护良好 |
| 生产/脚本 `except Exception` | 272 处 | 多数是边界日志/清理；AST 识别出 84 处仅 pass/continue/return 的静默分支，需逐点分级 |
| 生产 `assert` | 13 处（run.py 8、redis_consumer.py 4、timed_task.py 1） | `python -O` 会整体移除校验，属于不变量风险 |
| 动态 SQL f-string | AST 5 处 | 2 处仅拼接内部固定条件（当前参数已绑定，非直接注入）；1 处 drill 仍为旧写法；2 处 PRAGMA 已白名单/正整数校验 |
| 最长函数 | `APIServer.__init__` 1,030 行 / 近似复杂度 166；嵌套 `_Handler` 849 行 | `api_server.py:409-1256` 整个 Handler 类嵌套在 `__init__` 内 |
| 其他热点 | `validate_manifest` 505 行、`main` 374 行、`do_POST` 325 行、`do_GET` 277 行、`handle_run_once` 248 行、`HealthServer.__init__` 220 行、`_worker_main` 206 行 | 可读性/可测试性/变更风险集中 |
| 动态 PRAGMA 残留 | `scripts/drill/fault_injection.py:402` | 之前已加 `_pragma_max_page_count`，但该处漏替换 |
| 无 encoding 的文本 open | AST 检出 1 处：`tasks/file_io_task.py` `_FileLock` | 锁文件打开方式为文本默认编码 |

---

## 1. 问题清单（按优先级）

### P0：严重缺陷（应最先修复并补回归测试）

#### P0-1 `RunHistoryStore` 缓存会返回已关闭实例（可复现 bug）
- **证据**：`core/history.py:191-194` 的 `close()` 只关闭 SQLite 连接，但 `_CACHE`（`:236`）不移除条目；`from_env()`（`:216-230`）只要 key 存在就返回缓存实例。定向复现结果：`same_object_after_close = True`，关闭后再次 `from_env()` 拿到同一对象，后续查询报 SQLite `ProgrammingError`（连接已关闭）。
- **根因**：单例缓存没有"关闭/失效"状态，也没有容量/显式驱逐；`__exit__` 退出上下文后缓存仍指向已关闭对象，后续依赖注入会拿到坏实例。
- **修复方案**：
  1. `RunHistoryStore` 增加 `_closed: bool` 与 `closed` 属性；`close()` 置位且幂等。
  2. `from_env()` 命中缓存时若 `store.closed` 为真，重新打开并替换缓存；`close()` 不自动弹出（保留显式复用）或新增 `close(evict=False)` + `evict()`，推荐 `__exit__` 走 `evict`（上下文结束不再复用，后台常驻实例由显式注入持有）。
  3. 给 `_CACHE` 加显式上限/关闭清理（如按路径显式 close 时移除；多路径长期运行按 LRU 或增加 `close_all()`，避免无界增长）。
- **验证**：新增单测：`from_env -> stats -> close -> from_env -> stats` 不抛错且返回新实例；上下文 `with from_env() as s` 结束后再次获取仍可用；并发获取/关闭不产生半关闭对象。

#### P0-2 生产代码依赖 `assert` 保障关键不变量（`python -O` 下失效）
- **证据**：
  - `run.py:547,587,625,1004,1397,1463,1483,1573` 使用 `assert config_store is not None` / `assert health is not None`；
  - `tasks/redis_consumer.py:552,562,572,583` 使用 `assert self._journal is not None`；
  - `tasks/timed_task.py:532` 使用 `assert self._next_fire_at is not None`。
- **影响**：生产若以 `python -O`/`PYTHONOPTIMIZE=1` 启动，校验被编译移除，None 会继续流入 `sync()`、`begin_inbox()`、`idle_seconds()` 等路径，产生 AttributeError 或更隐蔽的错误状态，而不是具体、可诊断的 fail-loud 错误。
- **修复方案**：抽出显式校验函数（返回非 None 类型，兼顾 mypy narrowing），例如：
  ```python
  def require_config_store(state: AppState) -> ConfigStore:
      if state.config_store is None:
          raise RuntimeError("config_store required for this operation")
      return state.config_store
  ```
  `redis_consumer` 用 `_require_journal()` 抛 `TransientDeliveryError("inbox journal not configured")`；`timed_task` 用局部计算并直接返回，不依赖 assert。全部 13 处替换为 `if ... is None: raise ...`。
- **验证**：在 `PYTHONOPTIMIZE=1` 下运行相关定向测试 + 单元测试断言缺失依赖抛明确异常；ruff 增加禁止生产 assert 的自定义规则/CI grep（`B011` 只覆盖 assert False，需额外检查）。

### P1：高风险/重要缺陷与安全防御（第二批）

#### P1-1 `api_server.py` 巨型嵌套 Handler 与 1,030 行构造函数（架构可维护性主热点）
- **证据**：`network/http/api_server.py:227-1256` 的 `APIServer.__init__` 长 1,030 行、近似复杂度 166；`class _Handler(BaseHTTPRequestHandler)` 整个定义在 `:409-1256` 嵌套在构造函数内部，闭包捕获 `server_ref` 与大量局部变量；`do_GET`（`:616-892`，277 行）、`do_POST`（`:895-1219`，325 行）集中路由、鉴权、审计、JSON 序列化与业务调用。`network/http/handlers.py:177-424` 的 `handle_run_once` 248 行。
- **影响**：任何新增端点都修改构造函数；嵌套类无法被独立导入/子类/单测/mock；事务边界、异常处理、请求上下文生命周期混杂；代码审查与回归成本高。
- **重构方案（严格行为不变，先测试后搬迁）**：
  1. 将 `_Handler` 抽为模块级 `APIHandler(BaseHTTPRequestHandler)`，构造函数注入 `server: APIServer`（或 `ServerCore` 依赖对象），通过类属性/工厂创建；`BoundedThreadingHTTPServer` 用 `functools.partial` 或自定义 `server_bind` 注入，避免全局变量。
  2. 建路由表：`Route(method, pattern, auth_mode, handler)`；`do_GET/do_POST/do_DELETE` 只做请求解析/路由匹配/统一错误映射，业务分发到 `APIServer` 现有 `_handle_*` 或 `handlers` 模块。
  3. 拆分 `APIServer.__init__` 为 `self._init_limits`, `_init_services`, `_init_jobs`, `_init_external`, `_init_auth` 等小构造函数；为公共依赖定义 `@dataclass`（如 `ServerConfig`）避免 30+ 参数。
  4. 补特征化测试：在拆分前为全部 21 个端点固化状态码/响应 JSON schema/鉴权/RBAC/审批/审计/request-id/限流行为；拆分后逐端点对比；验收是行为契约测试全绿 + `__init__ ≤150 行` + `do_GET/do_POST ≤80 行`（趋势目标，不替代测试）。
- **验证**：`test_api_services.py`、`test_security_api_gate.py`、`test_http_peak_slo.py`、`test_observability.py`、`test_panel.py` 全绿 + 新端点契约测试；mypy 0。

#### P1-2 `tasks/file_io_task.py` 仍重复实现平台锁，且存在编码/时间/校验问题
- **证据**：
  - `_FileLock.__enter__/__exit__` 自行实现 `fcntl`/`msvcrt`，与已统一的 `core/platform_locks.py` 重复；Windows `msvcrt.locking(LK_LOCK, 1)` 未显式定位/统一竞争错误语义；锁文件 `open(self._path, "a+")` 未指定编码；
  - `datetime.now().isoformat()` 使用本地 naive 时间，与其他模块使用 UTC 不一致；
  - `max_bytes` 未校验正整数（0/负值导致每次写入即轮转）；`self._seq` 仅进程内递增且多实例可能重复；`hasattr(self, "_start_time")` 先构造记录再补赋值，逻辑绕；
  - 每条记录 `os.fsync` 是正确持久化选择，但应明确可配置/文档化性能代价。
- **修复方案**：改用 `core/platform_locks.open_lock_fd/lock_exclusive_nonblocking/unlock_exclusive`（必要时升级为上下文管理器 `platform_lock(path)`）；锁文件用 `open_lock_fd` 或二进制模式；时间改 `datetime.now(timezone.utc)` 并统一 ISO `Z`；`__init__` 校验 `max_bytes` 为正整数、`log_dir` 合法；`_start_time` 在 `super().__init__` 后显式初始化；序列号如需跨实例唯一改为 `uuid4().hex` 或锁内读取/时间戳，不要宣称 `_seq` 全局递增。
- **验证**：新增单测覆盖非法 `max_bytes`、轮转边界、锁竞争、输出为带时区时间戳；Linux 现有文件任务回归。

#### P1-3 `core/scheduling/window_ledger.py` 查询 limit 未校验，负值可变成无界读取
- **证据**：`pending_windows(task_name, limit=50)` 与 `applied_windows(..., limit=100)` 直接把 `limit` 绑定 SQLite `LIMIT ?`；SQLite `LIMIT -1` 语义为不限制，`0` 或负数未 fail-loud，异常大 limit 可造成内存/延迟放大；对比 `core/security/audit.py:events` 已对 limit 做 `max(1,min(int(limit),1000))`。
- **修复方案**：在 `window_ledger` 统一 `_validate_limit(value, default/bounds)`：拒绝 bool、非 int、`<=0`、`>MAX_QUERY_LIMIT`（如 1000）并抛 `ValueError`；`pending_windows/applied_windows` 复用；补边界单测（-1/0/True/超上限）。
- **验证**：新增参数化测试；现有调度台账测试通过。

#### P1-4 动态 SQL 字符串（防御性重构）与 drill 残留
- **证据（AST 5 处）**：
  - `core/security/audit.py:381` `SELECT * FROM audit_events {where} ORDER BY ...`，`where` 仅由内部固定 `action = ?`/`actor = ?` 拼成且参数化绑定（当前无直接注入）；
  - `core/scheduling/window_ledger.py:292,329` 同样只拼内部固定条件和 `?` 占位符（当前无直接注入）；
  - `scripts/drill/fault_injection.py:402` 仍为 `f"PRAGMA max_page_count={audit_conn.execute('PRAGMA page_count').fetchone()[0]}"`，与已加的 `_pragma_max_page_count` 不一致；
  - `scripts/db_maintenance.py:40` 已白名单校验；`_pragma_max_page_count` 已校验正整数。
- **风险**：当前输入被参数化/数字校验，不构成可利用注入；但 f-string 拼接触发 Bandit B608、未来维护者可能把外部值塞进 `conditions`，且不利审计。
- **修复方案**：改为**静态 SQL 分支**（不是动态拼接）：
  ```python
  if action is not None and actor is not None:
      sql = "SELECT * FROM audit_events WHERE action = ? AND actor = ? ORDER BY seq DESC LIMIT ?"
      params = [action, actor]
  elif action is not None:
      sql = "SELECT * FROM audit_events WHERE action = ? ORDER BY seq DESC LIMIT ?"
      params = [action]
  elif actor is not None:
      sql = "SELECT * FROM audit_events WHERE actor = ? ORDER BY seq DESC LIMIT ?"
      params = [actor]
  else:
      sql = "SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?"
      params = []
  params.append(limit)
  ```
  `window_ledger` 三种 since/until 组合静态分支同理；`fault_injection:402` 改用 `_pragma_max_page_count(int(...))`。
- **验证**：新增/保持同条件组合结果测试；Bandit B608 复扫目标为 0（需在有 bandit 环境执行，当前环境未安装，不伪造）。

#### P1-5 宽泛 `except Exception` 掩盖非预期错误（需分级收窄）
- **证据**：
  - `network/messaging/adapters/redis_stream.py:395` `except Exception: pass` 包住 `xgroup_create`，注释称仅 BUSYGROUP 可继续，但连接错误/ACL/超时也被吞掉，直到后续步骤才以不精确错误失败；
  - `core/hot_registry.py:319` 宽捕获后返回 `None`，导入失败原因丢失（至少应 warning 含异常类型/模块名，便于诊断配置错误）；
  - 关闭/清理路径 `tasks/nng_consumer.py:299`、`tasks/nng_control.py:284,292`、`run.py:1538`、`core/storage_guard.py:155` 使用 `pass`：清理可幂等，但应 `logger.debug(..., exc_info=True)` 或 `contextlib.suppress` 并注明，避免排查时无痕迹；
  - 272 处中多数为边界统一错误响应/日志记录（如 `handlers.py:146` `logger.exception` + 返回明确 4xx/5xx，属于合理边界），不应机械地全部删除。
- **修复方案**：建立分级规则：边界层可捕获宽异常但必须记录 `exc_info` 并产生明确错误；内部基础设施优先捕获具体异常（如 redis `ResponseError` 且消息含 `BUSYGROUP`），其余重新抛出或转为领域错误；清理路径保留静默但加 debug 日志；给 `hot_registry` 增加可观测 warning（限频）。禁止无日志 pass/return 默认值。
- **验证**：用假 Redis 客户端注入 connection error/ACL error 验证 `_probe` 不再误判可继续而成功；失败路径测试断言日志/异常类型。

#### P1-6 `common/logging_utils.install_log_context_factory` 并发安装竞态
- **证据**：`common/logging_utils.py:213-233` 通过全局 `_FACTORY_INSTALLED` 布尔值无锁判断，多线程首次调用（HTTP 请求/JobRunner 并发）可能同时通过检查，重复包装 `logging.getLogRecordFactory()`；虽幂等结果通常不崩，但会造成工厂链重复/测试间状态污染，且 `PLW0603` 已提示全局可变状态。
- **修复方案**：模块级 `threading.Lock()` 双检查，或更简单地在模块导入时一次性安装；提供 `reset_log_context_factory_for_tests` 或在 pytest fixture 中恢复；避免持有 Python logging 内部全局锁时死锁（先取自身锁，安装时短临界区）。
- **验证**：并发线程 20 个同时调用只安装一次（monkeypatch 计数）；重复调用不再套娃；现有日志格式/脱敏测试全绿。

### P2：代码风格、复杂度与工程化改进（第三批）

#### P2-1 函数/文件复杂度债务（渐进拆分，不建议一次性大刀重构）
- **证据**：除 P1-1 外，`scripts/deploy/rollout_rollback.py:265-769 validate_manifest`（505 行/154 复杂度）、`run.py:1815-2188 main`（374 行）、`network/http/health.py:52-271 __init__`（220 行）、`core/worker.py:530-735 _worker_main`（206 行）、`core/coordination/leader.py:221-390 _reconcile_one`（170 行）、`tasks/timed_task.py:381-525 run_once`（145 行）；语法分支维度上 `business/trading/api.py`、`order_stream.py`、`runtime.py` 存在 PLR0911/0912/0913/0915。
- **方案**：只对**高变更频率/高风险**函数做"特征化测试 → 提取纯函数/参数对象 → 保持行为"三小步；`validate_manifest` 抽章节校验器；`_worker_main` 抽初始化和消息循环；`run.main` 抽 CLI 参数解析/启动/关闭；热点并发函数优先于低风险脚本；对新增函数设复杂度预算（如 C901 ≤10/近似分支 ≤12），不要批量重写稳定代码。
- **验证**：每步对公开行为做 golden/契约测试，并记录复杂度趋势；全量 985 基线不下降。

#### P2-2 Ruff 扩展规则治理（避免一次引入 280 条噪声）
- **发现类别**：`PLR0911/0912/0913/0915`（分支/参数/return/语句过多）、`PLR2004`（魔法常量）、`PLC0415`（函数内 import）、`PLW1510`（`subprocess.run` 未显式 `check`：`cli.py:923,937`、`run.py:178,287,1016` 等）、`SIM105`（可用 `contextlib.suppress`：`cli.py:831,907,962,972`）、`RUF100`（无效 noqa），以及 `common/logging_utils.py:216 PLW0603`。
- **方案**：分两阶段接入 CI：
  1. 立即启用低噪声高价值集合：`F,E9,B,C4,PLW1510,SIM105`（先 `--fix` 安全项，再人工修 `check=False/True` 语义：`fuser`/`git describe` 显式 `check=False`，发布类命令按失败处理）；
  2. 第二期评估 `PLR0911/0912/0913/0915` 仅对 `core/network/tasks` 设定逐模块阈值或 `# noqa` 需附理由，测试目录不强制；魔法常量通过命名常量修（`HTTP_OK = 200` 等，仅高复用状态码/阈值），不要机械为每个数字造常量。
  3. 修复无效 `# noqa`、`contextlib.suppress` 仅用于确实只忽略该异常的清理路径（如 `SIM105` 提示的 `except Exception: pass` 应先判断是否应记录日志，不能一 suppress 了之）。
- **验证**：`ruff check --select ...` 通过并写入 CI；保留全量现有 gate 985 不变。

#### P2-3 安全与工艺细节
- **`core/worker.py:493`** `hashlib.sha1(..., usedforsecurity=False)` 仅用于文件路径摘要，非密码学场景；建议统一 `sha256` 或保留并注释"非安全用途"，避免安全扫描误报。
- **`cli.py` small fixes**：nested `if` 合并（SIM102）、重复分支合并（SIM114）、子进程显式 `check=False` 并处理 returncode/超时输出，避免静默失败；保留用户可读错误。
- **`core/coordination/models.py:124`** `_as_int(..., 1) or 1` 会把合法 0（若业务错误值应为非法）静默改 1；建议 `_as_int` 明确无效抛 `ValueError` 或返回 `None` 后判断，不用 truthiness 混淆 0/None。
- **`network/http/handlers.py:332,355`** `class_path or ""` 对非字符串 truthy 值未显式类型校验；建议统一 `isinstance(class_path, str) and class_path.strip()` 校验后返回 400，不依赖 truthiness。
- **`tasks/network_task.py` / `tasks/weather_task.py`** 使用全局 `random` 模拟故障，建议注入 `random.Random` 实例或种子配置，提升可测性/可复现性（生产安全无直接影响，仅可测试性）。

---

## 2. 可直接执行的优化步骤（按顺序）

### 步骤 1（P0，先做）：修复历史缓存与生产 assert
1. 修改 `core/history.py`：`_closed` 状态、`from_env` 命中已关闭重建、`close`/`__exit__` 缓存驱逐、`close_all()`；新增 `tests/test_history_lifecycle.py`（关闭后重开、上下文退出、并发 get）。
2. 修改 `run.py`、`tasks/redis_consumer.py`、`tasks/timed_task.py`：全部 assert 换成 `if ... is None: raise RuntimeError/TransientDeliveryError`；加 `PYTHONOPTIMIZE=1` 测试命令。
3. 验证：
   - `PYTHONOPTIMIZE=1 PYTHONPATH=/opt/plugins pytest -q tests/test_history_lifecycle.py tests/test_redis_consumer_inbox.py tests/test_timed_task.py ...`
   - 全量 `quality_gate.py` 保持 0 skip。

### 步骤 2（P1，安全与稳定性）：IO、limit、SQL、except 与日志锁
1. `tasks/file_io_task.py` 接入 `core/platform_locks.py`，显式编码、UTC、`max_bytes` 校验、启动时间初始化、seq 设计说明；新增测试。
2. `core/scheduling/window_ledger.py` 统一 limit 校验并补参数化边界测试。
3. `audit.py`/`window_ledger.py` 改静态 SQL 分支；`fault_injection.py:402` 换 `_pragma_max_page_count`；在具备 bandit 的环境执行针对性 B608 复扫（当前环境无 bandit，报告中标注未执行，不伪造）。
4. `redis_stream._probe` 收窄 `xgroup_create` 异常为 BUSYGROUP 才忽略，其余记录/抛出；清理路径 pass 加 debug；`hot_registry` 日志化；`logging_utils` 加锁安装 factory。
5. 验证：新增/定向单测 + 全量 985 基线 + mypy 0。

### 步骤 3（P1，架构）：`api_server` Handler 外提与路由表
1. 先为现有端点补特征化测试（状态码/JSON/headers/auth/RBAC/audit/request-id/限流）；测量当前端点行为快照。
2. `_Handler` 从 `APIServer.__init__` 搬到模块级 `APIHandler`，明确 server 依赖协议（`Protocol`）和构造注入；拆分 `__init__` 为子初始化函数 + dataclass 配置。
3. `do_GET/do_POST/do_DELETE` 改路由表分发（先保持路径匹配顺序完全一致）；`handlers.handle_run_once` 抽验证/入队/同步执行子函数。
4. 验收：端点契约测试全绿、`__init__` 行数显著下降（目标 ≤150 行）、`do_GET/do_POST` ≤80 行、复杂度趋势下降；不改变默认行为/SLO。

### 步骤 4（P2，工程化）：Ruff 增量规则与安全工艺
1. 修复 `PLW1510/SIM105/RUF100` 与 `logging_utils` 全局锁；子进程调用显式 `check=False` 并检查返回码。
2. CI 启用 `F,E9,B,C4,PLW1510,SIM105`；对 `PLR*` 设定分阶段基线（新增代码不得新增；存量热点逐步拆）。
3. 修复 `models.py` truthiness、`handlers.py` class_path 类型校验、`random` 注入、`sha1` 注释/替换。
4. 验证：focused Ruff 清零（除明确基线/豁免），全量质量门禁 985/0 skip 不退化。

---

## 3. 建议的验收命令与门槛

```bash
# 1) 定向回归（按改动模块）
PYTHONPATH=/opt/plugins /opt/plugins/env/bin/python -m pytest -q tests/test_history_lifecycle.py tests/test_platform_locks.py tests/test_common_messages.py tests/test_api_services.py

# 2) 低噪声静态规则（建议纳入 CI）
/opt/plugins/env/bin/python -m ruff check core network tasks business common run.py cli.py scripts \
  --select F,E9,B,C4,PLW1510,SIM105

# 3) 类型与全量门禁（停引擎后）
cd /opt/plugins
PW=$(sed -n 's/^-a //p' ~/.rediscli)
PYTHONPATH=/opt/plugins TASK_ENGINE_TEST_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
AUDIT_REDIS_URL="redis://:$PW@127.0.0.1:6379/2" \
./env/bin/python task_engine/scripts/quality_gate.py
```

验收原则：每个 P0/P1 项必须有新增回归测试；修复不得通过扩大 `except`、降低断言、skip 测试或改宽限流阈值绕过；全量 985/0 skip 作为不回归底线，P1-1 迁移前后需端点行为同等；外部 bandit/promtool/真实 Windows CI/集群证据如未执行，必须继续标注 `BLOCKED-EXTERNAL`，不得写成已验证。

---

## 4. 结论

当前项目代码质量基础良好（985 测试全绿、基础静态门禁通过），但本轮审核发现的 **`RunHistoryStore` 已关闭实例缓存复用** 与 **生产 assert 在 `-O` 下失效** 应在下一轮最先修复；随后处理 `api_server` 巨型嵌套 Handler、`file_io_task` 重复/不规范 IO、动态 SQL 防御性重构、limit 校验、静默异常和日志工厂竞态；最后按小步可验证方式清理复杂度与扩展 Ruff。按上述顺序执行可保持现有 985 测试全绿并逐步降低维护与运行风险，但整体发布结论仍需外部证据与人工复核，不能仅凭本次代码审核放行。
