# P0/P1 代码质量迭代优化记录（2026-12-29）

基线：`main` 285f245；本轮修改未提交。
验证：全量 `quality_gate.py` **1006 passed / 0 skipped / 244 files**；Ruff lint/format 通过；core/生产 mypy 0；audit mypy 8 文件通过；引擎重启 `/ready` 200 且 `X-Request-ID`/JSON 日志正常。

## P0

### 1. `RunHistoryStore` 生命周期缓存修复
- **文件**：`core/history.py`；新增 `tests/test_history_lifecycle.py`
- **问题根源**：`close()` 只关闭 SQLite 连接，`_CACHE` 仍保存已关闭实例；`from_env()` 之后返回坏对象，操作时报连接关闭错误。
- **优化点**：增加 `_closed`/`closed`、`_ensure_open()`；`close(evict=False)` 幂等并支持缓存驱逐；`from_env()` 发现缓存实例已关闭时移除并重建；`__exit__` 使用 `close(evict=True)`；`record/recent/last_result/stats` 在关闭后显式抛 `RuntimeError`。
- **收益**：消除已复现的关闭后复用 bug；生命周期语义显式、可测试，避免依赖注入拿到坏实例。
- **验证**：关闭后重开、上下文退出驱逐、关闭实例拒绝操作、8 线程并发 from_env 同实例共 4 个测试通过；定向套件 123 passed。

### 2. 替换全部生产 `assert`
- **文件**：`run.py`、`tasks/redis_consumer.py`、`tasks/timed_task.py`；新增 `tests/test_invariant_guards.py`
- **问题根源**：`assert` 在 `python -O`/`PYTHONOPTIMIZE=1` 下会被移除，关键配置/健康/台账不变量失去保护，错误后移成 AttributeError 或更隐蔽状态。
- **优化点**：`run.py` 新增 `_require_config_store()`/`_require_health()` 显式抛 `RuntimeError`；`RedisConsumerTask` 新增 `_require_journal()` 显式抛 `RuntimeError`；`TimedTask.idle_seconds()` 改为局部变量检查并抛 `RuntimeError`；新增 AST 守卫测试禁止 core/network/tasks/business/common/run.py/cli.py 出现 assert。
- **收益**：fail-loud 不依赖解释器优化开关；异常信息可诊断；防止回归。
- **验证**：`python -O` 实测两个显式 guard 均抛预期 RuntimeError；定向测试通过；全量 1006 passed。

## P1

### 3. `tasks/file_io_task.py` 规范化
- **文件**：`tasks/file_io_task.py`、`core/platform_locks.py`；新增 `tests/test_file_io_task.py`
- **问题根源**：重复实现 fcntl/msvcrt 锁、锁文件 `open(..., "a+")` 无编码、naive 本地时间、`max_bytes` 无校验、`_start_time` 用 hasattr 补丁式初始化、`_seq` 语义不清晰。
- **优化点**：`platform_locks` 增加 `lock_exclusive_blocking`；`_FileLock` 改用统一适配层/文件描述符模式并显式关闭；时间改 UTC ISO `Z`；`max_bytes` 严格校验正整数；`_start_time` 在 `__init__` 明确初始化；保留 `_seq` 进程内序号并注明跨实例边界。
- **收益**：消除重复锁实现与编码隐患；文件时间统一 UTC；非法配置启动即失败；跨平台锁语义集中于适配层。
- **验证**：新增轮转/UTC 时间戳/非法 max_bytes 参数化测试；原 `test_consumers_and_tasks` FileIOTask 测试通过；全量通过。

### 4. `window_ledger` limit 校验与 SQL 静态化
- **文件**：`core/scheduling/window_ledger.py`；新增 `tests/test_window_ledger_limits.py`
- **问题根源**：`limit` 未校验，SQLite `LIMIT -1` 会无界读取；`applied_windows`/`prune_applied` 使用 f-string 拼 WHERE，触发 B608 且未来易误用。
- **优化点**：新增 `_validate_limit()` 限制为 `[1, 1000]` 且拒绝 bool；`pending_windows`/`applied_windows` 校验；`applied_windows` 四种时间范围组合和 `prune_applied` 改为静态 SQL 分支+绑定参数。
- **收益**：防止负值/异常上限导致无界查询；消除动态 SQL 拼接，行为保持一致，提升审计可读性。
- **验证**：参数化非法 limit 测试（-1/0/True/"10"/1001）及静态分支查询测试通过；定时窗口原回归通过。

### 5. `audit.events` SQL 静态化、drill PRAGMA 清理
- **文件**：`core/security/audit.py`、`scripts/drill/fault_injection.py`
- **问题根源**：`audit.events` 用 f-string 拼 WHERE（虽有固定片段+参数绑定）；drill 磁盘满脚本仍保留旧动态 PRAGMA 字符串，与既有校验 helper 不一致。
- **优化点**：`audit.events` 改为 4 个静态 SQL 分支并保持原 limit 1..1000 行为；`fault_injection.py:402` 改用 `_pragma_max_page_count(int(page_count))`。
- **收益**：消除剩余动态 SQL 拼接；PRAGMA 入口统一正整数校验，降低安全扫描噪声。
- **验证**：审计/安全/保留策略定向测试通过；AST 扫描应用代码动态 SQL 归零（仅剩已白名单校验的 db_maintenance PRAGMA 和 helper 自身）。

### 6. 收窄 Redis 能力探针异常并补齐诊断
- **文件**：`network/messaging/adapters/redis_stream.py`；更新 `tests/test_messaging_redis_safety.py`
- **问题根源**：`xgroup_create` 捕获所有 `Exception` 并 `pass`，把连接/ACL/超时错误也当作“组已存在”继续，违背 fail-closed。
- **优化点**：仅 `BUSYGROUP` 可继续；其他异常记录 `capability_detail`、WARNING 并将 `xautoclaim=false` 后返回，不静默吞错。
- **收益**：能力探针失败原因可诊断，可靠订阅不会错误放行。
- **验证**：新增 `xgroup_create` 抛 `NOPERM` 时不调用 `xautoclaim`、能力为 false 且 detail 保留的测试；原缺失 XAUTOCLAIM 等回归通过。

### 7. 日志工厂安装竞态治理
- **文件**：`common/logging_utils.py`；新增 `tests/test_logging_factory.py`
- **问题根源**：`_FACTORY_INSTALLED` 布尔无锁检查，多线程首次初始化可能重复包装 `LogRecordFactory`。
- **优化点**：增加模块级 `_FACTORY_LOCK` 与双检查。
- **收益**：并发安装只生效一次，避免全局 logging 工厂链重复。
- **验证**：8 线程 Barrier 并发 `install_log_context_factory` 仅调用一次 `setLogRecordFactory`；可观测日志测试通过。

### 8. `hot_registry` 包解析诊断
- **文件**：`core/hot_registry.py`
- **问题根源**：`_resolve_package_root` 宽捕获后静默返回 None，配置包导入错误无日志。
- **优化点**：保留返回 None 语义，但记录 package 与异常 WARNING；包无 `__file__` 时也给出明确 warning；移除无依据 type ignore。
- **收益**：不改变热加载行为，异常可诊断，符合“清理失败也不得无痕迹”原则。
- **验证**：全量测试通过。

## 行为一致性与残余边界
- 所有改动保持原公开 API/返回语义；仅明确错误路径由 assert 改为 RuntimeError/精确异常，以及非法 limit/配置从隐式行为改为 fail-loud。
- 未提交本轮改动；未执行外部 Windows CI/promtool/bandit/集群证据验证，仍为 `BLOCKED-EXTERNAL`。
- 总体发布结论继续 NO-GO；后续建议按 R12 报告处理 P1-1 `api_server` 巨型嵌套 Handler 与 P2 复杂度/Ruff 治理。
