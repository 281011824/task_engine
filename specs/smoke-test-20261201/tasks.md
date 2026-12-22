# 冒烟测试实施计划

## Task 1: 代码静态验证（R1, R2, R6, R8, R10）— 秒级
- **Status**: `in_progress`
- **Priority**: high
- 内容: grep, compileall, import, bash -n
- TR: rule — 所有 grep 返回预期结果；compileall 退出码 0；bash -n 退出码 0

## Task 2: 单元级验证（R3, R4, R7）— 秒级
- **Status**: `pending`
- **Priority**: high
- 内容: Python 直接构造 ThreadService / HealthServer 测试；registry.discover_services() 调用
- TR: rule — ThreadService._max_backoff 默认 30；连续 error 后 success 清零；HealthServer /health /status /ready 返回 200

## Task 3: 集成级验证（R9）— 真实启动
- **Status**: `pending`
- **Priority**: high
- 内容: `python -m stock_services.runner` 真实启动 → SIGTERM → 计时退出
- TR: rule — 4 个 Service alive；进程退出时间 ≤ 15s；退出日志显示每个 Service stop 事件

## Task 4: 报告生成
- **Status**: `pending`
- **Priority**: high
- 内容: 汇总所有 PASS/FAIL 证据，生成 HTML 报告（复用 html-report skill）
- TR: rule — 报告包含风险矩阵、每项测试证据、时间戳

## Task 5: 项目进度更新
- **Status**: `pending`
- **Priority**: medium
- 内容: 更新 review.md 和项目进度记录
- TR: rule — review.md 新增本次冒烟测试记录；遗留问题清单（如有）
