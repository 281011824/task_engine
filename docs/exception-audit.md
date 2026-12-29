# 静默异常分级审计表（M01.5 / M10.4，BATCH-48）

> 口径：对 `core/`、`network/`、`tasks/`、`config/`、`run.py`、`cli.py` 做 AST 扫描，凡
> `except` 处理体仅为 `pass`、`continue`、`return None`/裸 `return` 的视为「静默分支」。
> 处理原则（对齐 `improving-python-code-quality`）：能恢复的恢复，不能恢复的显式记录
> debug/warning 日志或上抛，禁止无痕迹吞错；清理路径保留最小动作并说明原因。

## 1. 当前结果（2026-12-29，BATCH-48）

- R12 审核基线：静默异常分支 84 处，AST 裸静默 25 处；`docs/exception-audit.md` 缺失。
- BATCH-48 收口后：运行时代码范围 AST 裸静默分支 **0 处**；本表 23 个原裸静默点全部
  分级为显式 `logger.debug`/`logger.warning`，行为与返回码保持不变；其余 2 处/同类历史
  分支随上下文已显式日志或上抛，无未分类项。
- 自动回归：`tests/test_m01_m03_m04_quality_contracts.py::test_no_silent_except_handlers_in_runtime_scope`
  持续扫描 AST，若新代码重新出现无日志 `except: pass/continue/return` 将失败。

## 2. 已分级点位清单（BATCH-48）

| # | 位置 | 场景 | 处置 | 级别 |
|---|---|---|---|---|
| 1 | `core/coordination/store.py` | 事件流 payload 非法 JSON | 记录 topic/channel 后 `continue` | debug |
| 2 | `core/history.py` | 历史 `result_json` 损坏 | 记录 service 后返回 `None` | debug |
| 3 | `core/params.py` | Union 契约类型不匹配 | 记录 `name`/成员后尝试下一项 | debug |
| 4 | `core/platform_locks.py` | POSIX `fcntl` 不可用 | 记录平台降级后置 `None` | debug |
| 5 | `core/platform_locks.py` | Windows `msvcrt` 不可用 | 记录平台降级后返回 `None` | debug |
| 6 | `core/process_service.py` | 子进程就绪前父管道关闭 | 记录后退出子进程循环 | debug |
| 7 | `core/redis_compat.py` | Redis 版本串不可解析 | 记录原串（仅版本，非 secret）返回 `None` | debug |
| 8 | `core/registry.py` | 模块属性检查异常 | 记录模块/属性名后跳过 | debug |
| 9 | `core/worker.py` | `/proc` CPU 秒数采样失败 | 记录 pid 后返回 `None` | debug |
| 10 | `core/worker.py` | 父连接 EOF/OSError | 记录后结束读取循环 | debug |
| 11 | `core/worker.py` | 可选 weather mock 缺失 | 记录后跳过注入 | debug |
| 12 | `network/http/api_handler.py` | `Content-Length` 非法 | 记录原值后返回 `None`（上层 400/断开） | debug |
| 13 | `network/http/api_server.py` | 任务类模块不可导入 | 记录模块/class_path 后返回 `None` | debug |
| 14 | `network/http/bounded_server.py` | 过载响应发送时客户端断开 | 记录后忽略该连接 | debug |
| 15 | `network/messaging/adapters/redis_stream.py` | Stream ID 不可解析 | 记录原值后返回 `None` | debug |
| 16 | `tasks/file_io_task.py` | 日志文件尚未创建即检查轮转 | 记录后跳过轮转 | debug |
| 17 | `tasks/nng_consumer.py` | NNG 读超时（空闲） | 记录后返回（正常空闲） | debug |
| 18 | `tasks/nng_control.py` | NNG 控制超时（空闲） | 记录后返回（正常空闲） | debug |
| 19 | `run.py` | PID 文件不可读 | 记录 port/path 后返回 `None` | debug |
| 20 | `run.py` | `fuser` 缺失/超时（单端口探测） | 记录 port 后返回 `None` | debug |
| 21 | `run.py` | `fuser` 缺失/超时（批量端口检查） | 记录端口后继续 | debug |
| 22 | `run.py` | 等待停止信号时 `KeyboardInterrupt` | 记录后进入清理 | debug |
| 23 | `run.py` | 清理时 PID 文件删除失败 | 记录 path 与堆栈 | warning |

## 3. 未列入静默范围但保留的显式清理

- `contextlib.suppress(...)` 仅用于幂等关闭/竞态清理（如 `xgroup_create` 已存在、
  子进程管道关闭、socket/文件 close）；相关行均有注释说明为何可忽略，不吞掉业务失败。
- 边界响应（如 HTTP 400/404）与领域异常继续 fail-loud 上抛，不降级为通用字符串。

## 4. 验证命令

```bash
cd /opt/plugins/task_engine
PYTHONPATH=/opt/plugins ../env/bin/python -m pytest -q tests/test_m01_m03_m04_quality_contracts.py
```
