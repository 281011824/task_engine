# 公共 API 契约审计（M-01，BATCH-48）

> 口径：`core/`、`network/`、`tasks/`、`config/` 下模块级非下划线 `def`/`class`（即包内
> 公开导出符号，不含 `__init__.py` 的纯 re-export、私有 `_` 实现与测试）。要求有
> docstring，函数参数（不含 `self`/`cls`）与返回值有类型标注。

## 审计结果（2026-12-29，BATCH-48）

| 指标 | BATCH-47 前 | BATCH-48 后 |
|---|---:|---:|
| 公共模块级 API 总数 | 231 | 231 |
| docstring 缺失 | 44 | **0** |
| 完整类型签名缺失 | 1（`network/http/sse.py`） | **0** |
| 公共模块级 API 契约覆盖率 | 80.9% | **100%** |

BATCH-48 补充内容：
- `core/events.py`、`core/extensions.py`、`core/security/{gate,rbac,secrets}.py`、
  `core/task_levels.py`、`core/delivery/inbox_guard.py`；
- `network/http/{api_routes,handlers,sse}.py`；
- `network/messaging/{bus,config,router,policy}.py` 与 `adapters/{base,nng,redis_stream}.py`；
- `network/pubsub.py`、`tasks/{hello_world,timed_task}.py` 公开类/函数 docstring；
- `network/http/sse.py` 的 handler 参数补 `Any` 标注。

## 说明与边界

- `py.typed`：延续既有取舍记录（暂不以 PEP 561 对外发布类型包），但运行时代码已通过
  `scripts/type_gate.py --production`（core/生产 0 errors / 0 files）。
- 本审计仅统计模块级公开符号；类内方法/私有 helper 的 docstring 不纳入此 100% 指标，
  避免用空泛注释刷分；新增公开 API 必须同步 docstring 与类型。
- 自动回归：`tests/test_m01_m03_m04_quality_contracts.py::test_public_module_api_contract`
  对上述口径扫描，缺失即失败。

## 验证命令

```bash
cd /opt/plugins/task_engine
PYTHONPATH=/opt/plugins ../env/bin/python -m pytest -q tests/test_m01_m03_m04_quality_contracts.py
PYTHONPATH=/opt/plugins ../env/bin/python scripts/type_gate.py --production
```
