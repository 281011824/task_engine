# stock_services 选股服务模块 — 实施计划

## Task 1: ThreadService 基类增强 — 错误恢复可配置化
- **Status**: `pending`
- **Priority**: high
- **Depends On**: None
- **Description**:
  - ThreadService 构造器新增参数：`max_backoff_seconds`（默认 30.0）、`recovery_on_success`（默认 True）
  - `_loop` 方法：连续错误时退避到 max_backoff_seconds 后封顶；成功 run_once 一次后立即清零 consecutive_errors
  - 现有 4 个 Service 的 ThreadService 构造调用点保持兼容（不传新参数时行为与现在一致）
  - 在 runner.py 中为 limit_service 设置 max_backoff_seconds=30.0，basket/screen/subscription 保持默认
- **Acceptance Criteria Addressed**: AC-5
- **Test Requirements**:
  - `rule` TR-1.1: ThreadService 连续 5 次异常 → 第 6 次退避 delay = max(max(interval,1)*2^5, max_backoff)；第 6 次成功 → consecutive_errors 清零 → 下一轮按正常 interval 休眠
  - `rule` TR-1.2: 不传新参数的旧 Service 行为与重构前完全一致（backoff 上限 30s）
  - `rubric` TR-1.3: 错误恢复速度；scale 1-5；anchors 1 = 恢复慢（≥10s）；3 = ≤3s；5 = ≤1 个 interval；threshold >= 4；evidence: 日志、engine-status 观测

---

## Task 2: TradingCalendar 统一实例化注入
- **Status**: `pending`
- **Priority**: high
- **Depends On**: None
- **Description**:
  - runner.py 创建 TradingCalendar（传入 limit_schedule 的 work_windows、idle_interval、trading_day_only 以及 trade_cal_file），然后注入给所有 Service
  - BasketWeightService/ScreenService/SubscriptionService/LimitWeightService 构造器新增 calendar 参数（type=TradingCalendar | None），None 时自动按 settings 构造（保持向后兼容）
  - 验证：4 个 Service 实例内部持有同一个 TradingCalendar 对象（id() 相同）
  - Service 内部不再自行 `TradingCalendar(...)`
- **Acceptance Criteria Addressed**: AC-2
- **Test Requirements**:
  - `rule` TR-2.1: runner.py 中只出现一次 TradingCalendar() 构造；4 个 Service 实例的 calendar 属性 id() 全部相同
  - `rule` TR-2.2: 不传 calendar 参数（None）时 Service 行为与旧版一致（独立构造）
  - `rubric` TR-2.3: 代码重复消除程度；scale 1-5；anchors 1 = 保留了多处重复构造；3 = 部分消除；5 = 100% 统一注入；threshold >= 4；evidence: grep TradingCalendar 结果、代码审查

---

## Task 3: 服务自动注册/发现机制
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 1, Task 2
- **Description**:
  - 实现 `services/registry.py`：
    - `discover_services()`: 扫描 services/*.py，查找所有 ThreadService 子类
    - `ServiceDescriptor`: dataclass，包含 name（= ThreadService.name）、import_path、默认 enabled
  - runner.py:
    - 移除 VALID_SERVICES 硬编码
    - 改为 discover_services() 动态发现
    - 构造函数参数按 descriptor.name 匹配 config.toml 段
    - 构造实例时按 Service.__init__ 签名反射注入依赖（db/snapshots/outputs/calendar/settings）
  - 新增 `--list-services` CLI，输出 JSON `[{"name": "...", "status": "enabled|disabled"}]`
  - apps_services.sh: SUBSERVICES 改为 `$(python -m stock_services.runner --list-services | jq -r '.[].name')`
- **Acceptance Criteria Addressed**: AC-1, AC-8（apps_services.sh 动态化）
- **Test Requirements**:
  - `rule` TR-3.1: discover_services() 返回 4 个现有 Service（basket/limit/screen/subscription）
  - `rule` TR-3.2: 在 services/ 新建 monitor_service.py（ThreadService 子类）+ config.toml 新增 [monitor] 段 → runner 自动发现并启动 → engine-status 显示 monitor
  - `rule` TR-3.3: runner.py 和 apps_services.sh 中不再有硬编码的服务名列表
  - `rubric` TR-3.4: 新增服务接入摩擦度；scale 1-5；anchors 1 = 需改 5+ 文件；3 = 需改 2-3 文件；5 = 新建文件即可；threshold >= 4；evidence: 接入清单对比

---

## Task 4: SubscriptionService 短缓存
- **Status**: `pending`
- **Priority**: medium
- **Depends On**: None
- **Description**:
  - SubscriptionService 新增两个缓存字段：`_basket_cache`（Dict[str, List[str]] | None）、`_groups_cache`（Dict[...] | None），以及各自的 `_loaded_at` 时间戳
  - `run_once` 中 load_basket_codes / load_limit_groups 改为先查缓存，缓存过期（≥ settings.subscription_reload_interval，新增配置项默认 10s）才查 DB
  - DB 读失败时沿用上一次成功缓存（与 limit_service 行为一致）
  - settings 新增 `subscription_reload_interval: float = 10.0` 字段
  - config.toml 可在 [subscription] 段增加 `reload_interval_seconds = 10`（可选）
- **Acceptance Criteria Addressed**: AC-3
- **Test Requirements**:
  - `rule` TR-4.1: subscription 每轮 run_once 发起 DB 查询频率从每 20s 降为每 reload_interval（默认 10s），总查询次数减少约 50%
  - `rule` TR-4.2: DB 短暂不可用时（模拟 run_with_retry 返回 None），subscription 沿用上一次成功缓存继续输出 Redis limit_stocks，不是直接跳过
  - `rubric` TR-4.3: 缓存一致性与性能权衡；scale 1-5；anchors 1 = 缓存导致数据明显陈旧；3 = 偶尔延迟但可接受；5 = 10s 缓存且数据一致性无感知退化；threshold >= 4；evidence: DB 查询频率日志、实际行为观测

---

## Task 5: basket_service upsert 批量优化
- **Status**: `pending`
- **Priority**: medium
- **Depends On**: None
- **Description**:
  - BasketWeightService._upsert: 当前 `for row in rows: session.execute(sql, row); commit 一次` 改为 `session.execute(sql, rows); commit 一次`（SQLAlchemy 自动用 executemany 或 client-side bulk）
  - 验证：rows 循环改为 dict list 直接传入 session.execute
  - LimitWeightService._insert 同理优化
- **Acceptance Criteria Addressed**: AC-4
- **Test Requirements**:
  - `rule` TR-5.1: 10 个篮子权重 upsert → SQL round-trip 从 10 降为 1；执行耗时 P50 减少 ≥ 50%
  - `rule` TR-5.2: ON DUPLICATE KEY UPDATE 逻辑不变，结果数据完全一致（行数、字段值）
  - `rubric` TR-5.3: 批量优化覆盖度；scale 1-5；anchors 1 = 只优化了一个服务；3 = 两个服务都优化但效果一般；5 = 所有 SQL 写入都用批量；threshold >= 4；evidence: profile 输出、行数对比

---

## Task 6: 消除 asyncio 入口层
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 1, Task 2
- **Description**:
  - runner.py 移除所有 asyncio import
  - _serve 函数改为纯同步：
    - 用 threading.Event 替代 asyncio.Event
    - 用 threading.Thread(target=_serve_sync) 注册信号处理器（SIGINT/SIGTERM），直接 set stop_event
    - 用 threading.Event.wait() 替代 await stop_event.wait()
    - 移除 AsyncIOScheduler；task_state 写状态文件改为独立 ThreadService（StateReporterService，继承 ThreadService）
  - ThreadService.stop() 调用改为直接调用（不再 await asyncio.to_thread）
  - main() 改为直接调用 _serve_sync(settings, only)
  - 验证：grep runner.py 无 asyncio.run / AsyncIOScheduler / apscheduler import
- **Acceptance Criteria Addressed**: AC-6
- **Test Requirements**:
  - `rule` TR-6.1: runner.py grep 结果中无 asyncio、AsyncIOScheduler、apscheduler
  - `rule` TR-6.2: 信号处理器能正确 set stop_event；优雅停机流程与现在等价
  - `rule` TR-6.3: StateReporterService 每 10s 写一次状态文件，格式与现在完全一致
  - `rubric` TR-6.4: 入口层模型简化度；scale 1-5；anchors 1 = asyncio 和线程继续混用；3 = 部分移除；5 = 纯 threading 入口；threshold >= 4；evidence: 代码审查、grep 结果

---

## Task 7: 健康检查 HTTP endpoint
- **Status**: `pending`
- **Priority**: medium
- **Depends On**: Task 6（需要纯 threading 入口）
- **Description**:
  - 新增 health.py：
    - `HealthServer`：threading.Thread，http.server.BaseHTTPRequestHandler
    - GET /health → JSON {"mysql": bool, "redis": bool, "status": "ok|degraded|down"}
    - GET /status → JSON {各 Service 的 runs/errors/alive}
    - GET /ready → 简单就绪检查（所有 Service alive + MySQL/Redis 连通）
  - runner.py 新增 --http HOST:PORT 参数
  - HealthServer 作为守护线程随 runner 启动/停止
  - 依赖：复用现有 db.ping() / snapshots.ping() / outputs.ping()
- **Acceptance Criteria Addressed**: AC-7
- **Test Requirements**:
  - `rule` TR-7.1: curl http://127.0.0.1:8080/health 返回 200 + JSON {"mysql": true, "redis": true, "status": "ok"}
  - `rule` TR-7.2: MySQL 不可用时 /health 返回 503 + {"mysql": false, "redis": true, "status": "degraded"}
  - `rule` TR-7.3: /status 返回 4 个 Service 的 runs/errors/alive
  - `rubric` TR-7.4: 健康检查完备度；scale 1-5；anchors 1 = 只有 /health 一个端点；3 = 有 /health / /status；5 = 有 /health / /status / /ready 且依赖降级信息完善；threshold >= 4；evidence: curl 输出

---

## Task 8: apps_services.sh 与 runner.py 同步消除
- **Status**: `pending`
- **Priority**: medium
- **Depends On**: Task 3（--list-services CLI）
- **Description**:
  - runner.py --list-services 输出 JSON 后，apps_services.sh 中所有 SUBSERVICES=("...") 硬编码改为：
    ```bash
    local_services=$(python -m stock_services.runner --list-services 2>/dev/null | jq -r '.[].name' 2>/dev/null)
    if [ -z "$local_services" ]; then local_services="basket subscription limit screen"; fi
    ```
  - engine-status / logs / start / stop / restart 命令中遍历服务的循环改为用 $local_services
  - apps_services.sh 移除 SUBSERVICES 硬编码数组
- **Acceptance Criteria Addressed**: AC-10（脚本与代码同步风险消除）
- **Test Requirements**:
  - `rule` TR-8.1: apps_services.sh SUBSERVICES 变量不存在；用 $local_services 替代
  - `rule` TR-8.2: engine-status 输出与重构前格式完全一致
  - `rule` TR-8.3: --list-services 返回 JSON 失败时脚本有 fallback 硬编码
  - `rubric` TR-8.4: 运维脚本健壮度；scale 1-5；anchors 1 = 多个硬编码仍残留；3 = 主要路径消除但 fallback 粗糙；5 = 完全动态且有优雅 fallback；threshold >= 4；evidence: 脚本代码审查

---

## Task 9: 零回归验证与优雅停机测试
- **Status**: `pending`
- **Priority**: high
- **Depends On**: Task 1, Task 2, Task 3, Task 4, Task 5, Task 6, Task 7, Task 8
- **Description**:
  - 全量回归测试：
    - `python -m stock_services.runner --check` → mysql=True redis=True
    - `python -m stock_services.runner --once` 输出与重构前对比（字段值精确匹配）
    - `FORCE_START=1 bash scripts/apps_services.sh engine-start` → 新 PID 运行
    - `bash scripts/apps_services.sh engine-status` → 4 个服务 alive
    - `kill -TERM <PID>` → 进程退出时间 ≤ 15s
    - 检查 Redis limit_stocks / screen:result:* / MySQL tb_basket_weight / tb_limit_weight 数据契约不变
  - graceful shutdown 计时：`time timeout 20 python -m stock_services.runner`，发送 SIGTERM，记录 wall time
  - 新增 monitor_service.py + config.toml [monitor] 段验证 AC-1
- **Acceptance Criteria Addressed**: AC-8（零回归）, AC-9（优雅停机）, AC-10（架构评分）
- **Test Requirements**:
  - `rule` TR-9.1: --once 模式 basket/limit/screen/subscription 输出与重构前逐字段精确匹配
  - `rule` TR-9.2: 优雅停机 wall time ≤ 15s
  - `rule` TR-9.3: Redis/MySQL 数据契约完全一致（key 命名、表结构、字段单位）
  - `rubric` TR-9.4: 架构整体评分；scale 1-5；anchors 1 = 多处设计问题；3 = 基本可用有改进空间；5 = 零摩擦接入 + 统一注入 + 可观测；threshold >= 4；evidence: 全部 AC 通过、代码审查

---

## 任务依赖关系

```
Task 1 (ThreadService 错误恢复) ──┐
Task 2 (TradingCalendar 统一注入) ─┤──► Task 3 (服务自动注册) ──► Task 8 (apps_services.sh)
                                    │
Task 4 (SubscriptionService 缓存) ─┤
Task 5 (basket upsert 批量优化)     ├──► Task 6 (消除 asyncio) ──► Task 7 (健康检查 HTTP)
                                    │
                                    └──► Task 9 (零回归验证)
```

**建议执行顺序**（最大化并行）：
1. Task 1, Task 2, Task 4, Task 5（全部独立，可并行）
2. Task 3（依赖 1+2）
3. Task 6（依赖 1+2，可与 3 并行）
4. Task 7（依赖 6）
5. Task 8（依赖 3）
6. Task 9（全部完成后统一验证）
