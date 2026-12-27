# task_engine — 快捷命令
# 用法: make <target>
# PYTHONPATH 自动包含项目根（task_engine 是子模块）

PYTHONPATH:=..

.PHONY: list run demo once monitor test test-all bench compileall clean \
        audit-gate audit-gate-full audit-gate-strict type-gate quality-gate gate \
        freeze-artifact

# ------------------------------------------------------------------ 基础运行
list:
	python run.py --list-services

run:
	python run.py

once:
	python run.py --once

# 全功能演示：HealthServer + APIServer
demo:
	python examples/demo.py

# 后台运行
daemon:
	python run.py &

# ------------------------------------------------------------------ 测试
compileall:
	python3 -m compileall -q core/ network/ tasks/ adapters/ business/ examples/
	@echo "compileall OK"

# 快速核心测试（pytest 核心 + 协调层 + TaskManager）
test: compileall
	PYTHONPATH=$(PYTHONPATH) python3 -m pytest tests/test_pytest_core.py -q
	PYTHONPATH=$(PYTHONPATH) python3 -m pytest tests/test_coordination.py -q
	PYTHONPATH=$(PYTHONPATH) python3 tests/test_task_manager.py

# 本地全量回归（允许显式 skip；合并/部署必须改用 quality-gate）
test-all: compileall
	PYTHONPATH=$(PYTHONPATH) python3 -m pytest tests/ -q

# 单进程性能基准（吞吐 / p50 / p95，结果同时写 JSON）
bench:
	PYTHONPATH=$(PYTHONPATH) python3 tests/bench_task_engine.py /tmp/task_engine_bench.json

# ------------------------------------------------------------------ 低延迟 SLO 门禁
# 默认 report-only：产出对比表但不用退出码阻塞合并（quick 档，约 40s）
audit-gate:
	PYTHONPATH=$(PYTHONPATH) python3 tests/audit/run_gate.py --profile quick

# 完整基线档（约 90s），对比表写入固定路径便于 PR 附件
audit-gate-full:
	PYTHONPATH=$(PYTHONPATH) python3 tests/audit/run_gate.py --profile full \
		--out /tmp/task_engine_audit_gate.json

# 严格档：关键阈值、真实 Redis、SKIP 或 p99 抖动失败均非零退出（连续 3 轮）
audit-gate-strict:
	PYTHONPATH=$(PYTHONPATH) python3 tests/audit/run_gate.py --profile full \
		--strict --strict-jitter --with-redis --forbid-skip --repeat 3

# 类型门禁：core 只卡新增错误（基线见 scripts/type_baseline.json），生产包要求 0 错误
type-gate:
	python3 scripts/type_gate.py
	python3 scripts/type_gate.py --production

# 运行配置/制品冻结（要求干净工作树）
freeze-artifact:
	python3 scripts/freeze_artifact.py

# 本地与 CI 共用：静态检查 + 全量测试（金融 skip 失败）
quality-gate:
	PYTHONPATH=$(PYTHONPATH) python3 scripts/quality_gate.py

# 与 CI 唯一 required 状态一致的本地入口
gate: quality-gate audit-gate-strict

# ------------------------------------------------------------------ 其他
monitor:
	python scripts/monitor.py

clean:
	find . -type d -name __pycache__ -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
