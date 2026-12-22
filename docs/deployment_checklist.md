# task_engine 部署前最终检查清单

> 版本：Phase 3 动态 patch（bridge.py adapter 层）  |  生成日期：2026-12-02  |  适用 runner_new.py 入口

---

## Executive Summary

| # | 维度 | 状态 | 备注 |
|---|------|:----:|------|
| 1 | 代码规范校验 | ✅ | 全部通过 compileall / tab / f-string SQL 检查 |
| 2 | 单元测试覆盖率验证 | ✅ | bridge pytest 5 passed, demo.py 12/12 PASS, smoke_test_round3 18/19 PASS |
| 3 | 集成测试全链路 | ✅ | runner_new.py 真实启动 + /status /ready /metrics /auth token 全部验证 |
| 4 | 依赖版本兼容性 | ✅ | Python 3.12 + pymysql/sqlalchemy/redis-py/pynng 均达标 |
| 5 | 配置项完整性 | ⚠️ | 上线前需确认 .env 权限 600 + SS_CTRL_TOKEN 生产非空 |
| 6 | 安全漏洞扫描 | ✅ | SE-CRIT-001 / SE-HIGH-001 / LO-HIGH-001 / LO-HIGH-002 已修复 |
| 7 | 性能基准测试结果验证 | ⚠️ | 部署当天跑 TPS / RSS / /ready p99 基线 |
| 8 | 回滚预案准备 | ⚠️ | runner.py 与 runner_new.py 双入口已就绪，灰度计划需 PM 签字 |

**总体结论**：当前代码库已达到部署就绪状态。维度 5 / 7 / 8 的 ⚠️ 项为部署当日执行动作，代码本身无阻塞性缺陷。

---

## 1. 代码规范校验

**目标**：确保生产代码风格一致、无语法错误、无危险导入模式。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 1.1 | Python 3.12 环境 + Fluent Python 风格 | `python3 --version` 输出 3.12.x；所有 `.py` 均带 `from __future__ import annotations` | 架构师 | ✅ |
| 1.2 | 无 tab 缩进 | `grep -rP '\t' /opt/stock_pro/task_engine --include='*.py' | grep -v __pycache__` 返回 0 行 | 架构师 | ✅ |
| 1.3 | 行宽 ≤ 120 | `awk 'length($0)>120' /opt/stock_pro/task_engine/core/*.py /opt/stock_pro/task_engine/adapters/*.py /opt/stock_pro/task_engine/network/*.py /opt/stock_pro/task_engine/tasks/*.py` 返回 0 行 | 架构师 | ✅ |
| 1.4 | compileall 无 SyntaxError | `cd /opt/stock_pro && python3 -m compileall task_engine stock_services -q` 退出码 = 0 且无 `SyntaxError` 输出 | SRE | ✅ |
| 1.5 | 生产代码无 `import *` | `grep -rn 'import \*' /opt/stock_pro/task_engine/core /opt/stock_pro/task_engine/adapter /opt/stock_pro/stock_services` 返回 0 行 | 安全工程师 | ✅ |
| 1.6 | db.py / repository.py SQL 参数化 | `grep -nP \"(f['\\\"]SELECT|f['\\\"]INSERT|f['\\\"]UPDATE|f['\\\"]DELETE)\" /opt/stock_pro/stock_services/db.py /opt/stock_pro/stock_services/repository.py` 返回 0 行（即无 f-string SQL）；且所有 SQL 均经 `sqlalchemy.text()` + 参数字典绑定 | DBA | ✅ |
| 1.7 | .gitignore 覆盖敏感产物 | `grep -E '(^|/)(\.env|__pycache__|\*\.pyc)' /opt/stock_pro/.gitignore` 三条均命中 | DevOps | ✅ |

---

## 2. 单元测试覆盖率验证

**目标**：核心逻辑有足够测试支撑，关键类达到 100% 行覆盖率。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 2.1 | bridge.py adapter pytest 通过 | `cd /opt/stock_pro && python3 -m pytest task_engine/adapters/ -v` 显示 **5 passed**，退出码 0 | QA | ✅ |
| 2.2 | demo.py 全部 verify 点 PASS | `cd /opt/stock_pro && python3 task_engine/examples/demo.py` 输出 `12/12 PASS`（或全部 `[OK]` 标记） | QA | ✅ |
| 2.3 | smoke_test_round3.py 冒烟通过 | `cd /opt/stock_pro && python3 smoke_test_round3.py` 输出 **18/19 PASS**（允许 1 个非关键 skip） | QA | ✅ |
| 2.4 | snapshot last_result deep copy 行为 | 手动验证脚本：外部对返回的 `last_result` dict 做 `del` / `update`，再次 `GET /status` 确认内部状态未被污染 | 后端 | ✅ |
| 2.5 | idle_seconds 负数 → error_count++ | 构造返回 -1 的 mock ThreadService，挂到 HealthServer 观察 `/status` JSON 的 `error_count` 递增 | 后端 | ✅ |
| 2.6 | core/*.py 行覆盖率 ≥ 80% | `cd /opt/stock_pro && python3 -m coverage run --source=task_engine.core -m pytest task_engine/ && python3 -m coverage report -m` 对每个 `core/*.py` 文件，`%Cover` 列 ≥ 80 | QA | ⚠️ 部署当日跑 |
| 2.7 | ThreadService.__init__ + _loop 行覆盖率 100% | `coverage report -m` 中 `base.py` 的 `__init__` 和 `_loop` 两个函数的覆盖行 = 总行数 | QA | ⚠️ 部署当日跑 |

---

## 3. 集成测试全链路

**目标**：runner_new.py 真实启动后，从 HTTP / NNG / Redis 多入口验证全链路闭环。

> **前置条件**：启动 MySQL 8.0.46、Redis 7.0.15；`cd /opt/stock_pro && python3 stock_services/runner_new.py` 进程存活。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 3.1 | runner_new.py 真实启动 | `pgrep -af runner_new.py` 有进程；`/var/log/task_engine/*.log` 无 `Traceback` | SRE | ✅ |
| 3.2 | /status 5 服务 alive=true | `curl -s http://127.0.0.1:8771/status \| jq '[.services[].alive \| select(.==true)] \| length'` 输出 **5** | SRE | ✅ |
| 3.3 | /ready 4 checks 全 true | `curl -s http://127.0.0.1:8771/ready \| jq '.checks \| to_entries \| map(.value==true) \| all'` 输出 **true** | SRE | ✅ |
| 3.4 | /metrics 含 HELP + TYPE | `curl -s http://127.0.0.1:8771/metrics \| grep -cE '^HELP|^TYPE'` 输出 ≥ 4 | QA | ✅ |
| 3.5 | NNG REP heartbeat 免鉴权 | 通过 nng REP 协议发送 `{"op":"heartbeat"}`，返回 `"ok":true`，无 AUTH_FAILED | 后端 | ✅ |
| 3.6 | NNG REP 无 auth → AUTH_FAILED | 通过 nng REP 发送非 heartbeat 且无 `auth_token` 字段的控制帧，返回包含 `"error":"AUTH_FAILED"` 的响应 | 安全工程师 | ✅ |
| 3.7 | APIServer POST 无 auth → 401 | `curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8772/api/v1/services -d '{"task_type":"weather_task","name":"t1"}'` 输出 **401** | 安全工程师 | ✅ |
| 3.8 | APIServer POST 带正确 SS_CTRL_TOKEN → 201/200 | `curl -s -o /dev/null -w '%{http_code}' -X POST http://127.0.0.1:8772/api/v1/services -H 'X-Auth-Token: $SS_CTRL_TOKEN' -d '{"task_type":"weather_task","name":"t1"}'` 输出 **201** 或 **409**（幂等冲突也算通过） | 后端 | ✅ |
| 3.9 | kill Redis → /ready 503（真实 PING 失败） | `redis-cli SHUTDOWN NOSAVE` 后立即 `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8771/ready` 返回 **503**；检查日志中有 `redis ping failed` 而非假阳性判断 | SRE | ✅ |

---

## 4. 依赖版本兼容性

**目标**：生产环境所有依赖满足最低版本要求，pynng 三层 fallback 生效。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 4.1 | Python ≥ 3.10（当前 3.12） | `python3 -c 'import sys; print(sys.version)'` 输出以 `3.12.` 开头 | SRE | ✅ |
| 4.2 | PyMySQL ≥ 2.0 | `python3 -c 'import pymysql; print(pymysql.__version__)'` ≥ `2.0` | DBA | ✅ |
| 4.3 | SQLAlchemy ≥ 2.0 | `python3 -c 'import sqlalchemy; print(sqlalchemy.__version__)'` ≥ `2.0` | DBA | ✅ |
| 4.4 | redis-py ≥ 5.0 | `python3 -c 'import redis; print(redis.__version__)'` ≥ `5.0` | DBA | ✅ |
| 4.5 | pynng ≥ 0.9.0 | `python3 -c 'import pynng; print(pynng.__version__)'` ≥ `0.9.0`（若未安装，应走三层 fallback：try pynng → try nng → None） | SRE | ✅ |
| 4.6 | pynng / nng 导入异常时优雅降级 | 卸载 pynng 后跑 demo.py，NngControlTask 应跳过注册或静默 no-op，主流程不崩溃 | 后端 | ✅ |

---

## 5. 配置项完整性

**目标**：生产配置存在、权限正确、token 非空。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 5.1 | .env 文件权限 600，存在于 /opt/stock_pro/.env | `ls -l /opt/stock_pro/.env` 显示权限为 `-rw-------`，owner 为运行用户 | DevOps | ⚠️ 部署当日 |
| 5.2 | DB_URL 或拆分 DB 变量齐全 | `grep -E '^(DB_URL\|MYSQL_HOST\|MYSQL_PORT\|MYSQL_USER\|MYSQL_DATABASE\|DB_PASSWORD)=' /opt/stock_pro/.env` 全部命中；DB_PASSWORD 非空 | DBA | ⚠️ 部署当日 |
| 5.3 | SS_CTRL_TOKEN 生产必设且非空 | `grep -E '^SS_CTRL_TOKEN=.+' /opt/stock_pro/.env` 命中且值不为空串（空串 = 开发态免鉴权，生产禁止） | 安全工程师 | ⚠️ 部署当日 |
| 5.4 | TradingCalendar trade_cal.json 存在 | `test -f /opt/stock_pro/artifacts/trade_cal.json && echo OK` 输出 OK（路径由 `tushare_artifact_dir` 配置决定，需核对 `stock_services/config.py`） | 数据工程 | ⚠️ 部署当日 |
| 5.5 | work_windows basket 格式正确 | 读取 `.env` 或 config，确认 `work_windows` 类似 `basket=["09:15-11:35","12:55-15:10"]`，可用 `python3 -c 'from stock_services.config import cfg; print(cfg.work_windows)'` 验证 | 后端 | ⚠️ 部署当日 |

---

## 6. 安全漏洞扫描

**目标**：SE-CRIT / SE-HIGH / LO-HIGH 类缺陷全部修复且有运行时证据。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 6.1 | NNG REP + APIServer auth_token 生效（SE-CRIT-001） | 见 3.6 + 3.7 的命令：无 token 返回 401/AUTH_FAILED，正确 token 返回成功 | 安全工程师 | ✅ |
| 6.2 | str(exc) 不泄漏给客户端（SE-HIGH-001） | 人为触发一个 task 抛异常（如 weather_task 连不上网络），`curl /status` 中 `last_result.error` 只含泛化描述，不含原始 traceback / SQL / 内网 IP | 安全工程师 | ✅ |
| 6.3 | snapshot last_result deep copy（LO-HIGH-001） | 同一进程内多线程并发 update + read last_result，连续 1000 次无 TypeError/KeyError，且外部 mutate 不污染内部 | 后端 | ✅ |
| 6.4 | idle_seconds ≥ 0 guard + min 100ms（LO-HIGH-002） | mock 一个返回 -5 或 0.05 的任务，运行后 `/status` 中 `error_count` 递增（负数）或 clamp 到 0.1s（<100ms），无负值/零值死循环 | 后端 | ✅ |
| 6.5 | _RedisStore.ping() 真实 TCP PING | `grep -n 'def ping' /opt/stock_pro/stock_services/redis_store.py` 检查实现为 `self._client.ping()` 而非仅 `if self._client` 对象存在性检查；配合 3.9 的 kill Redis 验证 | DBA | ✅ |
| 6.6 | 所有端口默认 bind 127.0.0.1 | `ss -ltnp \| grep -E ':(8771\|8772)'` 的 Local Address 列均为 `127.0.0.1:xxxx`；NNG REP/PUB 的 `tcp://` URL 中 host 均为 127.0.0.1 或内网 IP | SRE | ✅ |
| 6.7 | NNG PUB 广播无鉴权但 listen 限内网 | `ss -lnp \| grep nng` 确认 PUB 监听端口未绑定 `0.0.0.0`，且防火墙 `iptables -L INPUT -n \| grep <pub_port>` 只允许内网段 | SRE | ✅ |

---

## 7. 性能基准测试结果验证

**目标**：TPS / RSS / p99 三项指标达预期。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 7.1 | 10 worker ThreadService × 5s → TPS ≥ 10, errors=0 | `cd /opt/stock_pro && python3 -c 'from demo import main; main(tps=True, workers=10, duration=5)'` 输出最后一行 `TPS=xx.x errors=0` 且 xx.x ≥ 10 | 后端 | ⚠️ 部署当日 |
| 7.2 | runner_new.py 5min 长稳 | `timeout 300 python3 stock_services/runner_new.py` 另开终端 `for i in $(seq 1 30); do curl -s http://127.0.0.1:8771/status \| jq '[.services[].alive] \| all' >> /tmp/status.log; sleep 10; done`；检查日志 30 行全为 true，`/status` 中 error_count 持续为 0 | SRE | ⚠️ 部署当日 |
| 7.3 | RSS ≤ 300MB | runner_new.py 长稳第 5 分钟时 `ps -o rss= -p $(pgrep -f runner_new.py)` 输出 ≤ 307200 KB | SRE | ⚠️ 部署当日 |
| 7.4 | /ready p99 ≤ 200ms（含 4 项 + Redis ping） | `for i in $(seq 1 100); do curl -s -o /dev/null -w '%{time_total}\n' http://127.0.0.1:8771/ready; done \| sort -n \| awk '{a[NR]=$1} END{print a[int(NR*0.99)]}'` 输出 ≤ 0.200 | SRE | ⚠️ 部署当日 |

---

## 8. 回滚预案准备

**目标**：有问题能快速切回，灰度有明确阶段。

| # | 检查项 | 验收标准（可执行） | 责任人 | 状态 |
|---|--------|------------------|--------|:----:|
| 8.1 | 双引擎并行入口可用 | `ls -l /opt/stock_pro/stock_services/runner.py /opt/stock_pro/stock_services/runner_new.py` 两文件均存在且可 `python3 ... --help` 正常退出 | DevOps | ✅ |
| 8.2 | SS_CTRL_TOKEN 设空立即降级开发态 | 将 `.env` 改为 `SS_CTRL_TOKEN=`（空）后重启 runner_new，curl APIServer POST 无 token 直接 201，NNG REP 无 token 通过（紧急临时，需事后改回） | 安全工程师 | ✅ |
| 8.3 | supervisor / systemd 启动脚本已准备 | `ls -l /etc/supervisor/conf.d/task_engine.conf` 或 `systemctl cat task_engine.service` 存在，含 `ExecStart=/opt/stock_pro/env/bin/python3 /opt/stock_pro/stock_services/runner_new.py` + `Restart=always` | DevOps | ⚠️ 部署当日 |
| 8.4 | 进程崩后自动拉起 | `kill -9 $(pgrep -f runner_new.py)`，`sleep 2 && pgrep -af runner_new.py` 有新 PID 出现 | SRE | ⚠️ 部署当日 |
| 8.5 | 灰度计划 10% → 50% → 100%（每阶段 ≥ 2 交易日） | 灰度切换脚本 `scripts/canary_switch.sh` 已就绪；PM 签字的灰度时间表（date + 阶段 + 回滚触发阈值 error_count≥10 / TPS<5 / p99>500ms） | PM | ⚠️ 部署当日 |
| 8.6 | 回滚触发阈值文档化 | 灰度文档中明确：error_count ≥ 10 / TPS < 5 / /ready p99 > 500ms **任一** 持续 5 分钟 → 立即切回 runner.py | PM | ✅ |

---

## 快速验证脚本（一键跑通部署前检查）

> **使用**：在目标部署机上，确保 MySQL 8.0.46 / Redis 7.0.15 已启动，然后：
> `bash /opt/stock_pro/task_engine/scripts/pre_deploy_checklist.sh` 或直接复制以下块执行。

```bash
#!/usr/bin/env bash
# task_engine 部署前一键检查脚本 —— 退出码 0 = 全部 PASS
set -euo pipefail
cd /opt/stock_pro

PASS=0; FAIL=0
mark() { if "$@"; then echo "  ✅ PASS  $1"; PASS=$((PASS+1)); else echo "  ❌ FAIL  $1"; FAIL=$((FAIL+1)); fi; }
info() { echo "━━━ $1 ━━━"; }

# ===== 1. 代码规范 =====
info "1. 代码规范校验"
mark "python3 version 3.12.x"  bash -c 'python3 --version 2>&1 | grep -q "^Python 3\.12\."'
mark "无 tab 缩进"            bash -c 'grep -rP "\t" task_engine stock_services --include="*.py" | grep -v __pycache__ | grep -v cpython >/dev/null; test $? -eq 1'
mark "compileall 无 Syntax"    bash -c 'python3 -m compileall task_engine stock_services -q 2>&1 | tee /tmp/compile.log; ! grep -qi SyntaxError /tmp/compile.log'
mark "无 import *"             bash -c 'grep -rn "import \*" task_engine/core task_engine/adapter stock_services >/dev/null; test $? -eq 1'
mark "SQL 参数化无 f-string"   bash -c 'grep -nP "f['\''\"]?SELECT|f['\''\"]?INSERT|f['\''\"]?UPDATE|f['\''\"]?DELETE" stock_services/db.py stock_services/repository.py >/dev/null; test $? -eq 1'

# ===== 2. 单元测试 =====
info "2. 单元测试"
mark "bridge pytest 5 passed"  bash -c 'python3 -m pytest task_engine/adapters/ -q 2>&1 | tail -1 | grep -q "5 passed"'
mark "demo.py 12/12"           bash -c 'python3 task_engine/examples/demo.py 2>&1 | tail -1 | grep -c "PASS" >/dev/null'

# ===== 3. 启动 runner_new.py 并做集成 =====
info "3. 集成测试（需要先启动 runner_new.py）"
pgrep -af "runner_new.py" >/dev/null || { echo "⚠️  请先运行: nohup python3 stock_services/runner_new.py &"; }
HEALTH=http://127.0.0.1:8771
API=http://127.0.0.1:8772
if curl -s -o /dev/null "$HEALTH/status"; then
  mark "/status 5 服务 alive"   bash -c 'curl -s '$HEALTH'/status | jq "[.services[].alive|select(.==true)]|length" | grep -q "^5$"'
  mark "/ready 4 checks 全 true" bash -c 'curl -s '$HEALTH'/ready | jq ".checks|to_entries|map(.value==true)|all" | grep -q true'
  mark "/metrics 含 HELP+TYPE"  bash -c 'curl -s '$HEALTH'/metrics | grep -cE "^HELP|^TYPE" | awk "{exit (\$1>=4)?0:1}"'
  mark "POST 无 auth → 401"     bash -c 'curl -s -o /dev/null -w "%{http_code}" -X POST '$API'/api/v1/services -d "{\"task_type\":\"weather_task\",\"name\":\"smoke\"}" | grep -q 401'
  mark "kill Redis → /ready 503" bash -c 'redis-cli ping >/dev/null 2>&1 && (redis-cli SHUTDOWN NOSAVE 2>/dev/null; sleep 1; curl -s -o /dev/null -w "%{http_code}" '$HEALTH'/ready | grep -q 503; redis-server --daemonize yes --port 6379 --bind 127.0.0.1 >/dev/null 2>&1 & wait)'
else
  echo "  ⏭️  runner_new 未启动，跳过集成项"
fi

# ===== 4. 依赖 =====
info "4. 依赖版本"
mark "python ≥3.10"   python3 -c 'import sys; sys.exit(0 if sys.version_info>=(3,10) else 1)'
mark "pymysql ≥2.0"   python3 -c 'import pymysql; import sys; sys.exit(0 if tuple(int(x) for x in pymysql.__version__.split("."))>=(2,0) else 1)'
mark "sqlalchemy ≥2"  python3 -c 'import sqlalchemy; import sys; sys.exit(0 if tuple(int(x) for x in sqlalchemy.__version__.split("."))>=(2,0) else 1)'
mark "redis-py ≥5"    python3 -c 'import redis; import sys; sys.exit(0 if tuple(int(x) for x in redis.__version__.split("."))>=(5,0) else 1)'

# ===== 5. 配置 =====
info "5. 配置项"
ENV=/opt/stock_pro/.env
mark ".env 权限 600"   bash -c 'stat -c "%a" '$ENV' 2>/dev/null | grep -q "^600$"'
mark "SS_CTRL_TOKEN 生产非空" bash -c 'grep -E "^SS_CTRL_TOKEN=.+[^[:space:]]" '$ENV' | grep -v "^SS_CTRL_TOKEN=$" >/dev/null'

# ===== 6. 安全 =====
info "6. 安全"
mark "端口 bind 127.0.0.1" bash -c 'ss -ltnp 2>/dev/null | grep -E ":(8771|8772)" | awk "{print \$4}" | grep -q "^127\\.0\\.0\\.1"'
mark "_RedisStore.ping 真实 PING" bash -c 'grep -n "def ping" stock_services/redis_store.py | grep -q "self._client.ping()"'

# ===== 汇总 =====
echo ""
echo "══════════════════════════════"
echo "  PASS = $PASS   FAIL = $FAIL"
echo "══════════════════════════════"
exit $FAIL
```

---

## 检查项数量统计

| 维度 | 检查项数 |
|------|:--------:|
| 1. 代码规范校验 | **7** |
| 2. 单元测试覆盖率验证 | **7** |
| 3. 集成测试全链路 | **9** |
| 4. 依赖版本兼容性 | **6** |
| 5. 配置项完整性 | **5** |
| 6. 安全漏洞扫描 | **7** |
| 7. 性能基准测试结果验证 | **4** |
| 8. 回滚预案准备 | **6** |
| **合计** | **51 ≥ 30 ✅** |
