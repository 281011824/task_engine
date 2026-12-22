# stock_services 选股服务模块 — 架构评审与优化需求

## Overview

- **Summary**: 对 `stock_services/` 选股服务模块进行全面架构评审，识别现有设计的合理性与问题点，确定优化方向，产出可落地的重构计划。模块当前承担 4 个核心业务任务（篮子权重、涨跌停权重、选股筛选、订阅清单），以单进程多线程 ThreadService 模型运行。
- **Purpose**: 确保框架在合理性、易用性、可操作性、可扩展性四个维度达到生产级标准；重点解决任务引擎在并发性、效率性方面的瓶颈；降低新增服务的接入成本；提升故障域隔离与可观测性。
- **Target Users**: 本项目维护者（当前为单人运维开发）、未来可能的协作开发者、运维脚本与 systemd/service 管理。

---

## 当前状态速览（总结）

### 做得好的（保留不动）

| 维度 | 现状 | 评分 |
|------|------|------|
| **分层架构** | 入口层 runner → 服务层 services → 基础设施层 db/redis_store/repository → 外部依赖，单向依赖清晰 | ⭐⭐⭐⭐⭐ |
| **ThreadService 基类** | Event.wait 可中断休眠 + 指数退避错误恢复 + daemon 线程 + 超时 join 优雅停止 | ⭐⭐⭐⭐⭐ |
| **行情新鲜度护栏** | filter_fresh_snapshots 统一校验 trade_date == 今日，过期帧绝不落库 | ⭐⭐⭐⭐⭐ |
| **重试策略分层** | run_with_retry 只处理死锁/连接断连，致命 SQLAlchemyError 向上抛让 ThreadService 统一退避 | ⭐⭐⭐⭐ |
| **代码归一化** | normalize_stock_code 统一处理 000001.SZ ↔ 000001，Redis 用 6 位，MySQL 保留原样 | ⭐⭐⭐⭐⭐ |
| **配置优先级** | 环境变量 > config.toml > 默认值，TaskSchedule 数据类语义清晰 | ⭐⭐⭐⭐ |
| **指数退避与错误不静默退出** | 连续错误递增延迟，不会因为一个坏循环让线程空转或直接死掉 | ⭐⭐⭐⭐⭐ |
| **文档质量** | ARCHITECTURE.md、engine.md、REVIEW.md 覆盖了设计思路、数据契约、故障排查 | ⭐⭐⭐⭐ |

### 需要改进的（目标）

| 维度 | 问题 | 影响 |
|------|------|------|
| **任务引擎实例化分散** | 4 个 Service 各自 new 一个 TradingCalendar，runner 也 new 一个 | 配置不一致风险；TradingCalendar 构造有交易日历文件 I/O |
| **APScheduler 与 asyncio 混合** | 用 asyncio.run 启了 AsyncIOScheduler，但只有一个 task_state job；4 个业务任务都是同步线程 | 过度引入 asyncio 依赖；stop 时 asyncio.to_thread 包装同步调用别扭 |
| **新增服务接入清单长** | 需同时改 runner.py（VALID_SERVICES + 构造 + start/stop）、apps_services.sh（SUBSERVICES）、config.toml、config.py（TaskSchedule 字段）、文档 | 容易漏改导致启动/脚本不同步 |
| **错误退避不可控** | ThreadService.consecutive_errors 是全局的；如果某 Service 退避到 30s，会错过高频执行窗口 | limit（1s 一轮）退避 30s = 30 秒无采样；恢复依赖人工干预 |
| **SubscriptionService 无缓存** | 每 20s 全表扫描 load_basket_codes + load_limit_groups | 对比 limit_service 有 5s 持仓缓存，subscription 是"裸查" |
| **basket_service 逐行 upsert** | for rows: session.execute(sql); commit 一次 | 可以用 executemany 或批量 INSERT 合并 |
| **健康检查缺少端点** | 只有 --check CLI，无 HTTP endpoint 供 systemd/外部探测 | systemd 的 Type=notify 或 REST 探测无法集成 |
| **错误域隔离** | 单进程内一个线程崩掉会带崩整个进程（daemon 线程理论上不会，但 sys.exit 会） | 进程级故障（OOM/kill）会带走全部任务 |

---

## Goals

### G1: 任务引擎合理化
- 消除 asyncio 与线程混用的别扭性，选择一个明确的执行模型
- TradingCalendar 统一实例化注入，消除重复构造
- ThreadService 错误恢复策略可配置化，不强制全局指数退避

### G2: 新增服务零摩擦接入
- 实现服务注册/发现机制：新增一个 ThreadService 子类 + config.toml 段即可自动被 runner 发现并托管
- 消除 runner.py 中的 VALID_SERVICES 硬编码
- apps_services.sh 从 Python 模块动态读取服务列表，消除脚本与代码的同步风险

### G3: 效率与并发性
- SubscriptionService 加入持仓短缓存（参考 limit_service 的 5s 模式）
- basket_service 的 upsert 改为批量
- 评估 ThreadService 是否需要升级为 concurrent.futures.ThreadPoolExecutor 或 asyncio.Task

### G4: 可观测性增强
- 提供 --http 模式：启动一个轻量 HTTP endpoint 暴露健康检查 + 各 Service 状态
- 状态文件增加 run_once 耗时统计（P50/P95），供后续调优使用

### G5: 错误恢复精细化
- 指数退避改为按服务配置（basket 退避 60s 可接受，但 limit 应快速恢复到 1s）
- 退避计数增加"恢复后自动清零"——成功一次即清零，不需要等连续 5 次才从 30s 恢复

### G6: 保持向后兼容
- MySQL/Redis key 契约不变
- config.toml 格式不变，新增可选字段用默认值兜底
- scripts/apps_services.sh 的命令接口不变

---

## Non-Goals

- **不引入多进程**：保持单进程多线程模型；"故障域隔离"问题通过优化恢复策略而非分进程解决
- **不引入消息队列**：Service 间依赖继续通过 DB/Redis 解耦，不新增中间件
- **不替换 MySQL/Redis**：这两个是现有系统的核心依赖，不在本次评估范围内
- **不改算法口径**：basket/limit/screen 的计算逻辑保持不变；性能优化只针对 I/O 层
- **不引入分布式追踪**：可观测性增强停留在本地 HTTP endpoint + 状态文件，不接 OpenTelemetry

---

## Background & Context

### 继承的架构决策

| 决策 | 理由 | 是否保留 |
|------|------|----------|
| 单进程 + ThreadService daemon 线程 | GIL 不是瓶颈（主要是网络 I/O）；进程模型更简单；部署资源有限 | 保留 |
| SQLAlchemy 2.x + asyncio 入口 | 现网已部署；Session per operation 模式避免重试时复用已回滚对象 | 保留入口层 asyncio 但重新审视与线程混合的必要性 |
| MySQL 为唯一真源 | 现有 API 全部读 MySQL 表（tb_basket_weight / tb_limit_weight / screen:result:*） | 保留 |
| Redis 为行情只读 + 结果发布 | 行情由 mds_pro backup_client 写入 snapshot:*，stock_services 只读；结果写 screen:result:* / limit_stocks | 保留 |
| 日级任务独立进程 | db_maintenance 是 DELETE JOIN，与实时计算争抢连接 | 保留 |

### 关键约束

1. **Python 3.12 + SQLAlchemy 2.x + APScheduler 3.x**：现网已部署，平滑迁移
2. **现网数据契约不能改**：MySQL 表结构、Redis key 命名、HTTP API 响应格式
3. **单台机器运行**：不引入分布式组件
4. **手动运维**：systemd scope 管理；无自动扩缩容

### 与旧实现（data_fetcher/）的关键差异

旧实现的 P0 问题已全部修复（REVIEW.md 2026-11-06）：
- 非交易时段空转 CPU 100% → Event.wait 可中断休眠
- 无法优雅停机 → daemon 线程 + 超时 join
- 单条坏数据丢弃整批 → 独立容错，单条 skip
- Redis 代码格式不匹配 → normalize_stock_code 统一处理
- 订阅清单漏篮子股票 → SubscriptionService 并集发布

本次评审聚焦的是**重建实现本身**的架构合理性，而非对比旧实现。

---

## Functional Requirements

### FR-1: 任务引擎应支持服务自动注册
runner.py 不再硬编码 VALID_SERVICES 和手动 import/构造每个 Service。改为通过 `services/` 目录扫描 ThreadService 子类，自动发现、实例化（从 Settings 注入依赖）、启动。

### FR-2: 统一依赖注入
runner.py 构造一次 TradingCalendar、一次 Database、一次 SnapshotStore/OutputStore，通过构造器传入所有 Service。Service 内部不再自行构造基础设施对象。

### FR-3: SubscriptionService 加入短缓存
load_basket_codes + load_limit_groups 加 10s 缓存（可配置），与 limit_service 的持仓缓存模式对齐。DB 读失败时沿用上一次成功结果。

### FR-4: basket_service upsert 改为批量
当前 rows 循环内逐行 execute + 一次 commit 改为 executemany 批量插入，减少 SQL round-trip。

### FR-5: ThreadService 错误恢复策略可配置
新增 ThreadService 构造参数 `max_backoff_seconds`（默认 30）和 `recovery_on_success`（默认 True）：
- 连续错误时退避到 max_backoff_seconds 后不再增加
- 成功 run_once 一次即清零 consecutive_errors，快速恢复正常执行间隔

### FR-6: 消除 asyncio 入口层
评估并移除 asyncio.run + AsyncIOScheduler 入口层。改为纯 threading 启动，APScheduler 仅在需要保留 task_state 时以后台线程运行。

### FR-7: 健康检查 HTTP endpoint
新增 `--http HOST:PORT` 启动模式，暴露 GET /health（依赖 MySQL/Redis 连通性）和 GET /status（各 Service runs/errors/alive）。

### FR-8: apps_services.sh 动态读取服务列表
`engine-status` / `SUBSERVICES` 不再硬编码 4 个服务名，改为 `python -m stock_services.runner --list-services` 返回 JSON，脚本从 JSON 解析。

---

## Non-Functional Requirements

### NFR-1: 单轮增加开销 < 1ms
上述优化（缓存、批量 upsert、自动注册）的引入不应在正常执行路径上增加超过 1ms 的额外开销。

### NFR-2: 零配置启动
新增服务时，开发者只需创建 ThreadService 子类文件 + 在 config.toml 增加同名 `[name]` 段即可被自动发现。不需要改 runner.py / config.py / apps_services.sh。

### NFR-3: 现有功能行为 100% 不变
优化过程中，basket/limit/screen/subscription 的计算口径、输出格式、Redis/MySQL key 契约、config.toml 已有字段解析逻辑必须保持完全一致。

### NFR-4: 优雅停机 < 15s
收到 SIGTERM 后，所有 ThreadService 在 10s 内退出，asyncio 入口层在 15s 内关闭完毕（清理 Redis/DB 连接、删除状态文件）。

### NFR-5: 依赖注入测试友好
ThreadService 构造器参数（db/snapshots/settings 等）允许 None 传入，支持单元测试时用 mock 对象注入。

### NFR-6: 启动时间 < 5s
`engine-start` 命令从执行到 4 个线程 alive 的时间应 < 5s（含 MySQL/Redis 连接池初始化）。

---

## Constraints

### Technical
- Python 3.12.3（现网版本）
- SQLAlchemy 2.0.44 / redis 7.0.1 / APScheduler 3.11.0 / chinese_calendar 1.11.0
- Linux x86_64 / MySQL 8.x / Redis 7.x
- 单台机器，无容器编排

### Business
- 下游 website 模块通过 HTTP API 读 MySQL 表、读 Redis key，格式契约不能变
- 运维脚本 apps_services.sh、run_daily_tasks.sh 的命令接口不变
- systemd scope 管理模型不变

### Dependencies
- `common/config.py` 的 SCREEN_RESULT_CHANNEL（Redis Pub/Sub channel 常量）
- `files/tushare/trade_cal.json`（交易日历，日级任务每日更新）
- `files/params_data.json` / `files/wencai_industry.json`（静态数据产物）

---

## Assumptions

- 4 个现有 Service（basket/limit/screen/subscription）的计算逻辑和数据契约在本次重构过程中不需要改动，仅做 I/O 层和依赖注入优化
- 维护者单人运维 + 单人开发，团队规模增长不是当前需求
- MySQL 连接池 8+2（默认 8 个连接 + 2 个 overflow）对 4 个并发线程绰绰有余，不需要扩容
- Redis 主从/哨兵不是当前需求，单机 Redis 即可
- `--http` 健康检查 endpoint 不需要认证，只监听 127.0.0.1（systemd/service 内部探测）

---

## Acceptance Criteria

### AC-1: 服务自动注册（rule）
- **Type**: `rule`
- **Given**: services/ 目录下有一个 ThreadService 子类文件 `monitor_service.py`，config.toml 新增 `[monitor]` 段，runner.py 没有任何关于 monitor 的 import 或构造代码
- **When**: 执行 `python -m stock_services.runner`
- **Then**: runner 自动发现 monitor_service 并启动其守护线程；engine-status 显示 monitor alive=true；config.toml 的 [monitor] interval/work_windows/idle_interval 生效
- **Pass Condition**: 4 个现有服务 + 1 个新服务自动被发现并托管
- **Evidence**: engine-status 输出、日志、runner --list-services JSON

### AC-2: 统一依赖注入（rule）
- **Type**: `rule`
- **Given**: runner.py 构造了一次 Database、一次 SnapshotStore、一次 TradingCalendar
- **When**: 检查 4 个 Service 实例的依赖注入
- **Then**: Database/SnapshotStore/OutputStore 是同一个对象引用（id() 相同）；TradingCalendar 也是同一个对象；Service 内部不再自行 new 任何基础设施对象
- **Pass Condition**: 依赖对象共享引用；Service 内部 __init__ 不出现 TradingCalendar() / Database() / SnapshotStore() 等直接构造
- **Evidence**: 代码审查、日志输出 "basket/limit/screen/subscription 各持有同一个 TradingCalendar 实例"

### AC-3: SubscriptionService 短缓存（rule）
- **Type**: `rule`
- **Given**: SubscriptionService 运行中，tb_limit_stock 表发生变更
- **When**: 表变更后 10 秒内（缓存窗口内）
- **Then**: run_once 使用上一次成功加载的缓存，不发起新的 DB 查询；日志 DEBUG 级别提示 "using cache, last loaded Xs ago"
- **Pass Condition**: DB 查询频率降低到每 10s 一次（可配置），而不是每 20s 一次
- **Evidence**: DB 连接池状态（active connections 峰值降低）、日志、代码审查

### AC-4: basket_service 批量 upsert（rule）
- **Type**: `rule`
- **Given**: basket_service 准备写入 N 行（N ≥ 10）权重数据
- **When**: 执行 upsert 操作
- **Then**: SQL round-trip 次数从 N 降为 1（executemany）
- **Pass Condition**: profile 输出显示单次 run_once 的 DB 写入耗时降低 ≥ 50%（P50）
- **Evidence**: 日志中新增 "upserted N baskets in Xms"，Xms 对比旧实现减少 ≥ 50%

### AC-5: ThreadService 错误恢复可配置（rule）
- **Type**: `rule`
- **Given**: ThreadService 运行中，连续触发 3 次 run_once 异常
- **When**: 第 4 次 run_once 成功
- **Then**: consecutive_errors 清零，下一轮按正常 interval 休眠（如 limit 1s），而不是继续退避到 30s
- **Pass Condition**: 错误后恢复速度 ≤ 1 个正常 interval
- **Evidence**: 日志 "limit recovered from 3 consecutive errors"；engine-status 显示 error_count 不再增长、runs 重新快速递增

### AC-6: 消除 asyncio 入口层（rule）
- **Type**: `rule`
- **Given**: runner.py 的 _serve 函数
- **When**: 检查代码导入
- **Then**: 不再 `import asyncio`、不再 `asyncio.run()`；APScheduler 不再作为 AsyncIOScheduler
- **Pass Condition**: 入口层为纯 threading + threading.Event 信号处理
- **Evidence**: 代码审查、grep 无 asyncio.run / AsyncIOScheduler

### AC-7: 健康检查 HTTP endpoint（rule）
- **Type**: `rule`
- **Given**: 执行 `python -m stock_services.runner --http 127.0.0.1:8080`
- **When**: curl http://127.0.0.1:8080/health
- **Then**: 返回 200 OK + JSON `{"mysql": true, "redis": true, "status": "ok"}`；任一依赖不可用时返回 503
- **Pass Condition**: health endpoint 响应时间 < 100ms；status endpoint 返回各 Service runs/errors/alive
- **Evidence**: curl 输出、systemd 探测配置验证

### AC-8: 现有功能零回归（rubric）
- **Type**: `rubric`
- **Dimension**: 现有功能行为完全一致
- **Scale**: 1-5
- **Anchors**: 1 = 计算口径/数据契约有明显变化；3 = 有非预期行为但可接受；5 = 100% 行为一致
- **Pass Threshold**: >= 4
- **Evidence**: run_once 模式对比输出、REVIEW.md 修复记录的全部验证项

### AC-9: 优雅停机性能（rule）
- **Type**: `rule`
- **Given**: runner 正常运行中，4 个 Service alive
- **When**: 发送 SIGTERM
- **Then**: 进程退出时间（从 SIGTERM 到进程彻底结束）≤ 15s；退出日志显示每个 Service 都记录了 stop 事件
- **Pass Condition**: 实测 `time timeout 20 python -m stock_services.runner` 停机 ≤ 15s
- **Evidence**: time 命令输出、日志

### AC-10: 架构整体评分（rubric）
- **Type**: `rubric`
- **Dimension**: 框架合理性/易用性/可操作性/可扩展性
- **Scale**: 1-5
- **Anchors**: 1 = 多处硬编码、接入需改 N 个文件；3 = 基本可用但有明显改进空间；5 = 零摩擦接入、统一依赖注入、可观测性完备
- **Pass Threshold**: >= 4
- **Evidence**: 本 spec 所列优化项全部落地后的代码审查

---

## Open Questions

- [ ] **Q1: ThreadService 是否需要升级为 concurrent.futures.ThreadPoolExecutor？** 4 个 Service 每个一个独立线程 → ThreadPoolExecutor 统一管理有什么好处（优雅停止更容易、资源统计集中），有什么代价（ThreadPoolExecutor.shutdown(wait=True) 会阻塞主循环）？倾向：暂不升级，保持一 Service 一线程的模型，因为目前只有 4 个线程且各线程持有独立缓存上下文。
- [ ] **Q2: asyncio.run 入口层完全移除还是保留？** 如果健康检查 HTTP endpoint 需要，是否用 asyncio.start_server 更轻量？还是用 http.server.BaseHTTPRequestHandler + 独立线程？倾向：移除 asyncio.run，健康检查用独立 threading 线程的 http.server。
- [ ] **Q3: apps_services.sh 如何避免硬编码？** 当前 SUBSERVICES=("basket" "limit" "screen" "subscription")，改为 runner.py 暴露 --list-services 后脚本用 $(python -m stock_services.runner --list-services | ...) 解析。这需要脚本先 import 配置。倾向：runner.py 扫描 services/ 目录后输出 JSON，脚本消费 JSON。
- [ ] **Q4: 单元测试覆盖度？** 当前无单元测试。重构过程中是否需要为 ThreadService、TradingCalendar、batch upsert 新增测试？倾向：至少为 ThreadService 基类（错误恢复、优雅停止）和 TradingCalendar 新增测试，覆盖率 ≥ 70%。
