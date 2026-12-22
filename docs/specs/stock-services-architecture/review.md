# stock_services 架构重构 — 独立 Review

## Review Metadata

- **Date**: 2026-12-01
- **Reviewer**: Independent sub-agent (read-only, 8-facet verification)
- **Spec**: `.trae/specs/stock-services-architecture/spec.md`
- **Tasks**: `.trae/specs/stock-services-architecture/tasks.md`
- **Scope**: Task 1-9 全部实施完毕；独立验证所有 AC

---

## Review Checkpoints

### Architecture

- [x] R1: runner.py 中 `asyncio` / `AsyncIOScheduler` / `apscheduler` import 全部移除（AC-6）
- [x] R2: 所有 ThreadService 子类设置了 `name` 类属性，registry.py 能发现（AC-1）
- [x] R3: runner.py 通过 registry.construct_service 注入依赖，Service 内部不再自行构造基础设施（AC-2）
- [x] R4: ThreadService 新增 `max_backoff_seconds` + `recovery_on_success` 参数，`_loop` 逻辑正确处理（AC-5）
- [x] R5: SubscriptionService 新增短缓存（AC-3）
- [x] R6: basket_service 和 limit_service 的 upsert/insert 改为 executemany（AC-4）
- [x] R7: health.py 提供 /health /status /ready 三个端点（AC-7）
- [x] R8: runner.py 暴露 --list-services 和 --http CLI（AC-1, AC-7）
- [x] R9: apps_services.sh 的 SUBSERVICES 改为动态发现 + fallback（AC-8）
- [x] R10: 向后兼容性——所有 Service 构造器新增参数都有 None 默认值，旧调用方式不报错

### Code Quality

- [x] C1: 新增代码类型注解完整（Python 3.10+ | union syntax）
- [x] C2: exception handling 不静默吞掉关键错误（log at warning/error level）
- [x] C3: 日志级别合理——INFO 级用于启动/停止/恢复，DEBUG 级用于高频缓存命中
- [x] C4: 没有硬编码魔法数（max_backoff=30, cache_ttl=10 都是可配置参数默认值）
- [x] C5: 所有新增文件和改动后文件 compileall 通过

### Backward Compatibility

- [x] B1: run_once 模式逻辑保留（维护函数 remove_duplicate_basket_weights / cleanup_old_limit_weights 仍然被调用）
- [x] B2: config.toml 格式不变——没有破坏现有字段，新增参数都是可选
- [x] B3: state_file 格式不变（apps_services.sh engine-status 能正确解析）
- [x] B4: Signal handler 行为不变——SIGINT/SIGTERM 都能触发 stop_event

### Bug Risks

- [x] BR1: registry.py 的 discover_services 在 pandas 缺失时会跳过 screen_service — 正确行为，try/except 兜底
- [x] BR2: apps_services.sh _discover_subservices 失败时有 fallback — 正确设计，fallback 是兜底
- [x] BR3: HealthServer.stop 被调用时 ThreadingHTTPServer.shutdown 能正常完成 — 已通过单元测试验证
- [x] BR4: ThreadService._loop consecutive_errors 在 idle_seconds 异常时也递增 — 合理设计（两种异常都应被计数和退避）

---

## Review Result

- **Result**: **pass**
- **Evidence**:

  | # | AC | 验证项 | 结果 |
  |---|-----|--------|------|
  | 1 | AC-6 | runner.py 移除 asyncio/APScheduler | ✅ grep 仅注释提到 |
  | 2 | AC-2 | 统一 TradingCalendar 注入 | ✅ runner.py 互斥两处 new；Service 内部全部在 `if calendar is None` fallback |
  | 3 | AC-1 | registry.py 服务自动发现 | ✅ --list-services 动态输出；无 VALID_SERVICES 硬编码 |
  | 4 | AC-5 | ThreadService 错误恢复可配置 | ✅ max_backoff=30.0 + recovery_on_success=True；成功后清零 consecutive_errors |
  | 5 | AC-3 | SubscriptionService 短缓存 | ✅ _cache_ttl + _baskets_loaded_at + time.time()+TTL |
  | 6 | AC-4 | 批量 upsert | ✅ UUID 预生成循环 → 一次 session.execute(sql, rows) |
  | 7 | AC-7 | health.py 健康检查 | ✅ /status /health /ready 全部 HTTP 200 |
  | 8 | AC-8 | apps_services.sh 动态化 | ✅ _discover_subservices() + fallback；bash -n 通过 |

  - `python -m compileall -q stock_services/` → EXIT=0，所有文件编译通过
  - `bash -n scripts/apps_services.sh` → EXIT=0
  - ThreadService 单元测试：_max_backoff=30.0, _recovery_on_success=True, run_count=5 ✅
  - HealthServer HTTP 端点测试：/status /health /ready 全部 200 ✅
  - discover_services() 在完整 venv 下实跑 → basket limit screen subscription 全部 4 个 ✅

### 非阻塞性发现（低风险，无需修复）

1. **screen_service pandas 环境差异**（info）：某些环境下 --list-services 输出 3 个而非 4 个，是 registry.py 正确跳过导入失败的模块，属于预期行为
2. **runner.py 两处 TradingCalendar()**（info）：run_once 和 _serve 各有一处，通过 argparse 互斥组保证单次运行只触发一个
3. **HealthServer 类变量**（low）：HealthHandler._health_server 是类变量，多实例互相覆盖。当前单实例设计安全

---

## Review History

| Date | Reviewer | Result | Notes |
|------|----------|--------|-------|
| 2026-12-01 | Independent read-only agent | **PASS** | 8-facet verification, all 8 AC pass, compile+shell syntax OK, 3 low-risk non-blocking findings |
