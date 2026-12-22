# 冒烟测试验证 — stock_services 架构重构

## Overview

对刚刚完成 9 项架构重构的 stock_services 引擎执行充分的冒烟测试验证，覆盖 8 个 AC，产出测试报告并更新项目进度。

## 风险 → 检查矩阵

| 风险 | 对应 AC | 检查 | 类型 | 运行代价 |
|------|---------|------|------|----------|
| R1: 服务自动发现不生效 | AC-1 | `--list-services` 输出 + registry.discover_services() 返回 3+ 服务 | rule | 无网络，< 10ms |
| R2: 依赖注入单例不一致 | AC-2 | runner.py 只 new 一次 TradingCalendar；Service 内部不再自行构造基础设施 | rule | 无网络，< 10ms |
| R3: ThreadService 错误恢复逻辑 | AC-5 | 构造参数默认值正确；success 后清零 consecutive_errors；max_backoff 封顶 | rule | 无网络，< 100ms |
| R4: SubscriptionService 缓存 | AC-3 | _cache_ttl / _loaded_at 字段存在；TTL 过期判断正确 | rule | 无网络，< 10ms |
| R5: 批量 upsert 不破坏数据契约 | AC-4 | session.execute(sql, rows) 被调用；ON DUPLICATE KEY UPDATE 逻辑保留 | rule | 代码静态检查 + 可选 dry-run |
| R6: 残留 asyncio import | AC-6 | grep runner.py 无 asyncio/AsyncIOScheduler/apscheduler（注释除外） | rule | < 1ms |
| R7: HealthServer HTTP 端点 | AC-7 | 启动 → /health /status /ready 返回 200 | rule | 无外部依赖，< 200ms |
| R8: 向后兼容 | AC-8 | 所有 Service 构造器新增参数有 None 默认值；旧调用代码不报错 | rule | compileall + import |
| R9: 优雅停机 | AC-9 | runner 启动 → SIGTERM → 所有 Service stop() 被调用；进程退出 < 15s | rule | 真实启动测试，< 20s |
| R10: apps_services.sh 语法 | AC-8 | bash -n 通过；SUBSERVICES 数组存在且可消费 | rule | < 10ms |

## 验收标准

### AC-SMOKE-1: 所有 8 项重构改动通过冒烟测试（rule）
- **Given**: 重构后的 stock_services 代码
- **When**: 执行完整冒烟测试套件
- **Then**: 10 个风险检查点（R1-R10）全部 PASS；FAIL 的有明确定位
- **Pass**: 所有 rule 检查返回 True；无 BLOCKED 且无未解释的 FAIL

### AC-SMOKE-2: 测试报告完整（rule）
- **Given**: 冒烟测试执行完毕
- **When**: 检查报告
- **Then**: 报告包含每个测试的 PASS/FAIL、证据输出、耗时、和修复建议（如有 FAIL）
- **Pass**: HTML 报告生成，包含风险 → 检查矩阵、每项测试详细证据、时间戳

### AC-SMOKE-3: 项目进度更新（rule）
- **Given**: 测试报告生成完毕
- **When**: 检查项目记录
- **Then**: 项目进度文件（.trae/memory 或 specs 目录）更新；重构任务标记完成；已知遗留问题记录
- **Pass**: review.md 更新；项目进度有时间戳、通过的测试项、遗留问题清单
