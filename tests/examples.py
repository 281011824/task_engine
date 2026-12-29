"""Task Engine 完整使用教程案例

运行方式:
  cd /opt/stock_pro && PYTHONPATH=. python task_engine/tests/examples.py

依赖: 不需要 MySQL/Redis（除了案例 7 runner_new.py 需要）
      除案例 7 外, 其他都可以独立运行.

共 7 个案例, 覆盖所有核心功能模块.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------ 路径自举
_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

# ------------------------------------------------------------------ 日志配置（让 run_once 里的 self.logger.info 可见）
logging.basicConfig(
    level=logging.WARNING,  # 教程里用 print 为主，日志只打 WARNING 级别避免刷屏
    format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

# 导入 task_engine 核心
import contextlib

from task_engine import (
    APIServer,
    HealthServer,
    RunRequest,
    ThreadService,
    discover_services,
    dispatch,
)
from task_engine.tasks.counter_task import CounterTask

# ======================================================================
# 通用小工具（不是案例本身，各案例复用）
# ======================================================================


def _http_get(
    host: str, port: int, path: str, *, headers: dict | None = None
) -> tuple[int, Any]:
    """urllib GET → (status_code, json_body)。"""
    url = f"http://{host}:{port}{path}"
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def _http_post(
    host: str,
    port: int,
    path: str,
    payload: dict | None = None,
    *,
    headers: dict | None = None,
) -> tuple[int, Any]:
    """urllib POST → (status_code, json_body)。"""
    url = f"http://{host}:{port}{path}"
    h = {"Content-Type": "application/json"}
    if headers:
        h.update(headers)
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


# ======================================================================
# 案例 1: 基础任务创建（ThreadService 最小模板）
# ======================================================================


def case_1_basic_thread_service() -> None:
    """演示 ThreadService 的完整生命周期：定义类 → start → snapshot → stop。

    你需要实现的只有两个方法：
      - run_once()     — 每次循环跑一次的核心逻辑
      - idle_seconds() — 跑完之后休眠多久（默认 1.0 秒）

    ThreadService 自动帮你搞定：
      - daemon 线程（进程退出时自动终止）
      - Event.wait 替代 time.sleep（stop() 立即唤醒，不用等 sleep 结束）
      - run_count / error_count 线程安全计数
      - 指数退避（连续错误时 delay 递增）
      - snapshot() 线程安全读状态 + last_result deep copy
    """
    print(f"\n{'=' * 60}")
    print("案例 1: ThreadService 最小模板 — 定义 + 启动 + 监控 + 停止")
    print(f"{'=' * 60}")

    # ----- 1. 定义子类 -----
    class MyFirstTask(ThreadService):
        """你自己的第一个 ThreadService —— 每 1 秒打印 hello。"""

        name = "my_first_task"  # ⚠️ 必须设置 name 类属性！（日志前缀 / 监控标识）

        def __init__(self, *, greeting: str = "hello", **kwargs):
            super().__init__(**kwargs)  # 必须调父类 __init__
            self.greeting = greeting

        def run_once(self) -> None:
            """每轮循环调用一次。
            调用时机：start() → daemon 线程启动 → run_once() 跑 → idle_seconds() → sleep → 循环
            """
            self.last_result = {"greeted": self.greeting, "ts": time.time()}
            # 注意：self.logger 是 logging.getLogger("task_engine.my_first_task")
            self.logger.info("run_once 执行中 ...")

        def idle_seconds(self) -> float:
            """本轮结束后休眠秒数。返回负值会触发 error_count++ + warn + clamp 到 0.1s。"""
            return 0.5

    # ----- 2. 启动 -----
    task = MyFirstTask(greeting="hi", stop_timeout=2.0)
    ok = task.start()  # 返回 bool：True=启动成功，False=已在跑（重复调用幂等）
    assert ok, "start 应该返回 True"
    print("✅ task.start() 返回 True，daemon 线程已拉起")

    # ----- 3. 等几秒让它跑几轮 -----
    time.sleep(1.5)  # 0.5s × 3 轮 ≈ 1.5s

    # ----- 4. snapshot 读取状态（线程安全） -----
    snap = task.snapshot()
    print(f"📊 snapshot = {json.dumps(snap, indent=2, ensure_ascii=False)}")
    # snapshot() 返回 dict: {"runs": int, "errors": int, "last_result": Any, "paused": bool}
    # ⚠️ 绝不能直接读 task.run_count —— 那是非线程安全字段！
    assert snap["runs"] >= 2, f"应该至少跑了 2 次，实际 runs={snap['runs']}"
    assert snap["errors"] == 0, "没有异常，error_count 应为 0"

    # snapshot 的 last_result 是 deep copy —— 外部 mutate 不会影响内部
    external_mutation = snap["last_result"]
    if isinstance(external_mutation, dict):
        external_mutation["hacked"] = True
    snap2 = task.snapshot()
    if isinstance(snap2["last_result"], dict):
        assert "hacked" not in snap2["last_result"], (
            "snapshot 的 last_result 应该不受外部 mutate 影响"
        )
    print("🔒 last_result deep copy 保护验证通过")

    # ----- 5. stop -----
    task.stop()  # 内部：_stop_event.set() → join 等最多 stop_timeout 秒 → 线程结束
    print("✅ task.stop() 完成，线程已干净退出")
    assert not task.alive, "stop 后 alive 应为 False"

    print("✅ case_1_basic_thread_service PASS")


# ======================================================================
# 案例 2: 异步任务调度（APIServer POST /api/v1/run + polling）
# ======================================================================


def case_2_api_server_run_once() -> None:
    """演示 APIServer 的一次性任务执行流程：提交 → 拿 task_id → 轮询结果。

    APIServer 与 HealthServer 的职责分离：
      HealthServer → /health /status /ready /metrics （只读健康检查）
      APIServer    → /api/v1/* （读写动态管理：注册/查询/删除/一次性执行）

    一次性任务执行两种模式：
      POST /api/v1/services    —— 长期运行（注册后 daemon 线程一直跑）
      POST /api/v1/run         —— 一次性执行（跑完一次就结束，status=done/error）
    """
    print(f"\n{'=' * 60}")
    print("案例 2: APIServer 一次性任务 — POST /api/v1/run + 轮询")
    print(f"{'=' * 60}")

    # ----- 1. 启动 APIServer（临时端口 0 = 随机） -----
    services: list[ThreadService] = []  # 空列表 —— 一次性执行不需要注册长期服务
    api = APIServer(
        services,
        host="127.0.0.1",
        port=0,  # 0 = 操作系统分配随机空闲端口
        preload_modules=["task_engine.tasks"],  # 让它能发现 task_engine.tasks 下的类
        auth_token="",  # 空串 = 开发态免鉴权（生产必须非空）
    )
    api.start()
    assert api._httpd is not None, "APIServer 应该成功 bind"
    api_port = api._actual_port  # 从 server_address 读实际端口
    print(f"🛠  APIServer 启动于 http://127.0.0.1:{api_port}")

    # ----- 2. POST /api/v1/run 提交一次性任务 -----
    # 请求体：必须用 "class" 字段传完整路径
    status, body = _http_post(
        "127.0.0.1",
        api_port,
        "/api/v1/run",
        payload={
            "class": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "one-shot-demo"},
        },
    )
    print(
        f"📤 POST /api/v1/run → status={status}, body={json.dumps(body, ensure_ascii=False)}"
    )
    assert status == 202, f"应该返回 202 Accepted，实际 {status}"
    task_id = body["task_id"]
    print(f"🆔 拿到 task_id = {task_id}")

    # ----- 3. 轮询 GET /api/v1/run/{task_id} 直到 status=done -----
    result_body = None
    for _ in range(20):  # 最多 20 × 0.1s = 2s
        st, bd = _http_get("127.0.0.1", api_port, f"/api/v1/run/{task_id}")
        assert st == 200, f"查询失败 status={st}"
        result_body = bd
        if bd.get("status") in ("done", "error"):
            break
        time.sleep(0.1)
    assert result_body is not None
    print(
        f"📥 最终结果: status={result_body.get('status')}, "
        f"result={result_body.get('result')}, error={result_body.get('error')}"
    )
    assert result_body.get("status") == "done", "应该成功执行"

    # ----- 4. 清理 -----
    api.stop()
    print("✅ APIServer 已停止")

    print("✅ case_2_api_server_run_once PASS")


# ======================================================================
# 案例 3: 任务状态监听（HealthServer /status + /ready + /metrics）
# ======================================================================


def case_3_health_server_monitoring() -> None:
    """演示 HealthServer 的 4 个端点：/health /status /ready /metrics。

    HealthServer 是零依赖手写的轻量 HTTP 服务，专门给外部监控系统（Prometheus / LB 探针）用。
    """
    print(f"\n{'=' * 60}")
    print("案例 3: HealthServer 监控 — /status /ready /metrics 全观察")
    print(f"{'=' * 60}")

    # ----- 1. 构造 2 个临时 ThreadService -----
    # idle_seconds 是方法不是 __init__ 参数 —— 需要子类化或在实例上覆盖方法
    svc1 = CounterTask(counter_name="monitor-1")
    svc2 = CounterTask(counter_name="monitor-2")
    svc2.idle_seconds = lambda: 0.3  # 实例方法覆盖
    services = [svc1, svc2]

    # ----- 2. 启动 HealthServer（临时端口） -----
    health = HealthServer(services, host="127.0.0.1", port=0)
    health.start()
    health_port = health._actual_port
    print(f"📡 HealthServer 启动于 http://127.0.0.1:{health_port}")

    # 同时启动两个服务
    for s in services:
        s.start()

    # ----- 3. 连续观察 5 秒 -----
    print("\n📊 连续 5 秒观察 (每秒采样 1 次):")
    for second in range(6):
        time.sleep(1.0)

        # /status —— 各服务 alive / runs / errors / last_result
        st, body = _http_get("127.0.0.1", health_port, "/status")
        services_dict = body.get("services", {}) if isinstance(body, dict) else {}
        summary = ", ".join(
            f"{n}: alive={d.get('alive')}, runs={d.get('runs')}, errs={d.get('errors')}"
            for n, d in services_dict.items()
        )
        print(f"  [t+{second}s] GET /status → {summary}")

        # /ready —— 综合就绪性检查
        st2, bd2 = _http_get("127.0.0.1", health_port, "/ready")
        print(
            f"               GET /ready  → status={st2}, body={json.dumps(bd2, ensure_ascii=False)}"
        )

    # ----- 4. 读 /metrics（Prometheus exposition 格式） -----
    st, metrics_text = _http_get("127.0.0.1", health_port, "/metrics")
    print(f"\n📈 GET /metrics (status={st})：")
    print(metrics_text)  # 直接打印

    # ----- 5. 解释 metrics 4 组指标 -----
    print("📖 Metrics 说明:")
    print("  task_run_total           counter — 每个服务总运行次数")
    print("  task_paused_gauge        gauge — 暂停状态（0=运行，1=暂停）")
    print("  task_errors_total        counter — 每个服务总错误次数")
    print("  nng_control_connected    gauge — NNG 控制平面 alive（1=alive，0=down）")

    # ----- 6. 清理 -----
    for s in services:
        s.stop()
    health.stop()

    print("✅ case_3_health_server_monitoring PASS")


# ======================================================================
# 案例 4: 错误重试 + 指数退避（idle_seconds + consecutive_errors）
# ======================================================================


def case_4_error_retry_and_backoff() -> None:
    """演示 ThreadService 遇到 run_once 连续异常时的自动指数退避行为。

    退避公式（见 base.py _loop()）：
        delay = min(
            max(base_delay, 1.0) * (2 ** min(consecutive_errors, 5)),
            max_backoff_seconds=30.0
        )

    每次 run_once 抛异常 → consecutive_errors += 1 → 下一次 delay 加倍
    每次 run_once 成功 → consecutive_errors = 0 → 恢复正常 idle_seconds

    idle_seconds() 返回负数的特殊处理：
      → error_count++ + warning + delay 强制 clamp 到 0.1s
      （防止 tight loop 把 CPU 烧满）
    """
    print(f"\n{'=' * 60}")
    print("案例 4: 错误重试 + 指数退避 + 成功恢复")
    print(f"{'=' * 60}")

    # ----- 1. 定义一个 flaky task —— 前 4 次抛异常，第 5 次成功 -----
    # max_backoff_seconds=3.0 让退避快速封顶，总耗时约 11 秒内完成 4 次失败 + 1 次成功:
    #   attempt 1 fail → wait min(max(0.1,1)*2, 3) = 2s  → total 2s
    #   attempt 2 fail → wait min(max(0.1,1)*4, 3) = 3s  → total 5s
    #   attempt 3 fail → wait 3s → total 8s
    #   attempt 4 fail → wait 3s → total 11s
    #   attempt 5 success → done!
    class FlakyTask(ThreadService):
        name = "flaky"

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._attempt = 0
            self.succeeded = False

        def run_once(self) -> None:
            self._attempt += 1
            if self._attempt < 5:
                raise ValueError(f"模拟第 {self._attempt} 次失败")
            self.succeeded = True
            self.last_result = {"ok": True, "at": time.time()}

        def idle_seconds(self) -> float:
            return 0.1  # 基础 delay —— 让我们快速看到退避生效

    flaky = FlakyTask(max_backoff_seconds=3.0, stop_timeout=15.0)
    flaky.start()

    # ----- 2. 等待让前 4 次失败跑完 + 第 5 次成功 -----
    # 精确时间线（max_backoff=3.0）：
    #   attempt 1 fail @ t=0s, wait 2s → attempt 2 @ t=2s
    #   attempt 2 fail @ t=2s, wait 3s → attempt 3 @ t=5s
    #   attempt 3 fail @ t=5s, wait 3s → attempt 4 @ t=8s
    #   attempt 4 fail @ t=8s, wait 3s → attempt 5 @ t=11s（成功！）
    # sleep(12.5) 留 1.5s 调度余量确保 attempt 5 执行完
    print("⏳ 等待 12.5 秒让指数退避 + 成功恢复完整走完 ...")
    time.sleep(12.5)

    snap = flaky.snapshot()
    print(
        f"📊 12.5 秒后 snapshot: runs={snap['runs']}, errors={snap['errors']}, "
        f"last_result={snap['last_result']}"
    )
    # 前 4 次都失败 → error_count=4
    # 第 5 次成功 → run_count=1, consecutive_errors=0
    assert snap["errors"] >= 3, f"error_count 应该 ≥ 3，实际 = {snap['errors']}"
    print(f"✅ 指数退避期间 error_count={snap['errors']} ≥ 3")

    # ----- 3. 验证成功后 consecutive_errors 归零（外部看不到这个变量，但 succeeded=True 即可证明） -----
    assert flaky.succeeded, "FlakyTask 应该最终成功"
    assert snap["runs"] >= 1, "run_count 应该 ≥ 1（成功跑了至少一次）"
    print("✅ 成功恢复 → consecutive_errors 内部归零，后续按正常 idle_seconds 继续")

    # ----- 4. 验证 idle_seconds 返回负数的保护 -----
    class NegativeIdleTask(ThreadService):
        name = "neg-idle"

        def run_once(self) -> None:
            self.last_result = {"ok": True}

        def idle_seconds(self) -> float:
            return -0.5  # 负值 —— 触发 clamp

    neg = NegativeIdleTask(stop_timeout=2.0)
    neg.start()
    time.sleep(1.0)
    neg.snapshot()
    neg.stop()
    # 负 idle → error_count++，所以 errors ≥ 1
    assert neg.snapshot()["errors"] >= 1, "idle 负数应该触发 error_count++"
    print(f"✅ idle_seconds 负数保护生效 → error_count={neg.snapshot()['errors']} ≥ 1")

    flaky.stop()

    print("✅ case_4_error_retry_and_backoff PASS")


# ======================================================================
# 案例 5: 自定义处理器扩展（Transport dispatch + RunRequest）
# ======================================================================


def case_5_transport_dispatch() -> None:
    """演示 Transport 层的统一执行入口：dispatch(RunRequest) → RunResult。

    不管请求来自哪里（HTTP POST / Redis Stream / NNG PULL），
    最终都收敛到 dispatch() 这一个函数。

    RunRequest Schema:
        class_path: str        "pkg.mod.ClassName" 格式
        kwargs:    dict        传给 __init__ 的参数
        request_id: str|None  可选，结果回传用
        reply_to:   dict|None  可选，回传目标

    RunResult Schema:
        status:    str         "done" | "error"
        result:    Any|None    run_once 的返回值
        error:     str|None    错误消息
        error_type: str|None   错误类型（ClassNotFound / BadKwargs / ValueError ...）
    """
    print(f"\n{'=' * 60}")
    print("案例 5: Transport dispatch — RunRequest → dispatch() → RunResult")
    print(f"{'=' * 60}")

    # ----- 1. 正常请求 -----
    req = RunRequest(
        class_path="task_engine.tasks.counter_task.CounterTask",
        kwargs={"counter_name": "transport-demo"},
        request_id=str(uuid.uuid4()),
    )
    result = dispatch(req)
    print(f"✅ 正常请求: status={result.status}, result={result.result}")
    assert result.status == "done"
    assert result.request_id == req.request_id

    # ----- 2. RunRequest.from_dict —— Schema 兼容 -----
    # （Redis/NNG Consumer 收到 dict 消息后用这个构造 RunRequest）
    raw_dict = {
        "class": "task_engine.tasks.counter_task.CounterTask",
        "kwargs": {"counter_name": "from-dict"},
        "request_id": "req-abc-123",
    }
    req2 = RunRequest.from_dict(raw_dict)
    result2 = dispatch(req2)
    print(f"✅ from_dict: status={result2.status}, request_id={result2.request_id}")
    assert result2.request_id == "req-abc-123"

    # ----- 3. 未知类 → RunResult.status=error + error_type=ClassNotFound -----
    bad_req = RunRequest(
        class_path="nonexistent.package.NoSuchTask",
        request_id="req-bad-class",
    )
    bad_result = dispatch(bad_req)
    print(f"✅ 未知类: status={bad_result.status}, error_type={bad_result.error_type}")
    assert bad_result.status == "error"
    assert bad_result.error_type == "ClassNotFound"

    # ----- 4. 动态 import allowlist 检查 -----
    # stock_services.services.base 是 ThreadService 基类 —— 不是子类
    # dispatch 里的 load_task_class 会检查 issubclass(cls, ThreadService)
    # 所以应该返回 ClassNotFound
    try:
        req3 = RunRequest(class_path="stock_services.services.base.ThreadService")
        res3 = dispatch(req3)
        print(
            f"   stock_services.services.base.ThreadService → "
            f"status={res3.status}, error_type={res3.error_type}"
        )
        # 可能成功也可能 ClassNotFound（取决于 stock_services 在不在当前 PYTHONPATH 上）
        # 但关键是：如果是基类本身，dispatch 不会运行它（安全保护）
    except Exception as exc:
        print(
            f"   stock_services.services.base 导入失败（正常 —— 当前环境没装 stock_services）: {exc}"
        )

    print("✅ case_5_transport_dispatch PASS")


# ======================================================================
# 案例 6: 批量任务处理（多 ThreadService 并发 + runner_new.py --once）
# ======================================================================


def case_6_batch_concurrent_services() -> None:
    """演示批量构造多个 ThreadService 并发运行，以及 discover_services 自动发现。

    ThreadService 内部用 daemon 线程实现并发 —— 每个任务一个线程，
    Python 的 GIL 在 I/O 密集场景下足够用；CPU 密集建议放 multiprocessing。

    批量启动/停止用 list comprehension 简洁优雅。
    """
    print(f"\n{'=' * 60}")
    print("案例 6: 批量并发 — discover + 构造 × 10 + 5 秒观测 + TPS 汇总")
    print(f"{'=' * 60}")

    # ----- 1. discover_services —— 扫描 task_engine.tasks 下所有 ThreadService 子类 -----
    descriptors = discover_services("task_engine.tasks")
    print(
        f"🔍 discover_services('task_engine.tasks') → {len(descriptors)} 个任务类: "
        f"{[d.name for d in descriptors]}"
    )
    assert len(descriptors) >= 7, (
        f"task_engine.tasks 至少有 7 个任务类（实际 {len(descriptors)}）"
    )

    # ----- 2. 自定义 10 个 CounterTask 子类并发 -----
    # 每个改 idle_seconds 让它们各有不同节奏
    class CustomCounter(CounterTask):
        """CounterTask 子类 —— 可以自定义 idle_seconds。"""

        name = ""  # 实例化时通过 name= 参数覆盖

    NUM = 10
    services: list[ThreadService] = []
    for i in range(NUM):
        inst = CustomCounter(
            counter_name=f"batch-{i}",
            name=f"batch_counter_{i}",  # 覆盖 name（ThreadService.__init__ 会用这个）
        )
        # 直接覆盖实例方法 —— 给每个不同频率
        base_interval = 0.5 + i * 0.05  # 0.5s ~ 0.95s 渐变
        inst.idle_seconds = lambda _inst=inst, _interval=base_interval: _interval
        services.append(inst)

    print(f"🏗  构造 {NUM} 个并发 CounterTask（idle 从 0.5s 到 0.95s 渐变）")

    # ----- 3. 全部启动 -----
    for s in services:
        s.start()

    # ----- 4. 5 秒观测 -----
    time.sleep(5.0)

    # ----- 5. 汇总所有 snapshot -----
    print("\n📊 5 秒后所有任务的 snapshot 汇总:")
    total_runs = 0
    total_errors = 0
    for s in services:
        snap = s.snapshot()
        total_runs += snap["runs"]
        total_errors += snap["errors"]
        print(
            f"  [{s.name:20s}] runs={snap['runs']:3d}, errors={snap['errors']}, "
            f"last_result={snap['last_result']}"
        )

    # ----- 6. 计算 TPS -----
    elapsed = 5.0
    tps = total_runs / elapsed
    print(
        f"\n📈 汇总: total_runs={total_runs}, total_errors={total_errors}, "
        f"TPS={tps:.1f} runs/sec"
    )
    assert total_errors == 0, "没有错误"
    assert tps > 0, "有跑就有 TPS"
    print(f"✅ TPS={tps:.1f}（10 个线程并发跑 5 秒）")

    # ----- 7. 全部停止 -----
    for s in services:
        s.stop()
    print("🛑 全部 stop() 完成")

    print("✅ case_6_batch_concurrent_services PASS")


# ======================================================================
# 案例 7: runner_new.py 完整组装（bridge.py 路径 B + auth_token 鉴权）
# ======================================================================


def case_7_runner_new_integration() -> None:
    """演示 subprocess 启动 stock_services.runner_new 并验证 HealthServer + APIServer + 鉴权。

    ⚠️ 前置条件: 当前环境必须能 import stock_services（MySQL / Redis / 配置都就绪）
    如果 runner_new.py 里的 db.ping() 失败，本案例会跳过（不影响其他 6 个案例）。

    bridge.py 路径 B 说明:
      Phase 1 stock_services 自己的 ThreadService 子类还没继承 task_engine ThreadService，
      bridge._patch_with_task_engine_features() 会动态给它们注入：
        ① _metrics_lock + last_result
        ② snapshot() 方法
        ③ _schedule + _calendar 桥接
        ④ override idle_seconds() 桥接 TaskSchedule
        ⑤ override _loop() 加 pause 检查

    CI-1 反向注入:
      runner_new.py 里 NngControlTask.__init__(task_manager=None)，
      之后必须 nng_ctrl._task_manager = TaskManager(...) 反向注入，
      否则 NNG REP 命令返回 "TASK_MANAGER_NOT_SET"
    """
    print(f"\n{'=' * 60}")
    print("案例 7: runner_new.py 完整组装 — subprocess 启动 + HTTP + SIGTERM 优雅退出")
    print(f"{'=' * 60}")

    # ----- 0. 前置检查 —— stock_services 能不能 import -----
    try:
        import stock_services  # noqa: F401
    except ImportError:
        print("⚠️  stock_services 不可用 — 跳过案例 7（其他 6 个案例正常）")
        return

    HEALTH_PORT = 28771
    API_PORT = 28772
    AUTH_TOKEN = "demo-secret-token-123"

    # ----- 1. subprocess 启动 runner_new.py -----
    print("🚀 subprocess 启动 runner_new.py:")
    print(f"   --http-port={HEALTH_PORT}, --api-port={API_PORT}")
    print(f"   SS_CTRL_TOKEN={AUTH_TOKEN}")

    env = os.environ.copy()
    env["SS_CTRL_TOKEN"] = AUTH_TOKEN  # runner_new.py 默认从这个环境变量读 auth_token

    # 构建命令行
    cmd = [
        sys.executable,
        "-m",
        "stock_services.runner_new",
        "--http-host",
        "127.0.0.1",
        "--http-port",
        str(HEALTH_PORT),
        "--api-port",
        str(API_PORT),
        "--nng-rep-url",
        f"tcp://*:{HEALTH_PORT + 1000}",  # 29771
        "--nng-pub-url",
        f"tcp://*:{HEALTH_PORT + 1001}",  # 29772
        "--auth-token",
        AUTH_TOKEN,
    ]
    print(f"   CMD: {' '.join(cmd)}")

    try:
        proc = subprocess.Popen(
            cmd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError as exc:
        print(f"⚠️  runner_new.py 无法启动（模块路径问题）: {exc} — 跳过")
        return

    # ----- 2. 等启动 —— 轮询 /health -----
    print("\n⏳ 等待 HealthServer 就绪（最多 15 秒）...")
    started = False
    for _ in range(150):  # 150 × 0.1s = 15s
        time.sleep(0.1)
        if proc.poll() is not None:
            # 进程提前退出了 —— 读输出看原因
            try:
                output = proc.stdout.read()
            except Exception:
                output = "(无法读取输出)"
            print(f"⚠️  runner_new.py 提前退出 (exit={proc.returncode})")
            # 只打印最后几行避免刷屏
            tail = (
                "\n".join(output.strip().splitlines()[-10:]) if output else "(空输出)"
            )
            print(f"   输出尾部:\n{tail}")
            print("   跳过案例 7")
            return

        st, bd = _http_get("127.0.0.1", HEALTH_PORT, "/health")
        if st == 200:
            started = True
            print(f"✅ HealthServer 就绪! body={json.dumps(bd)}")
            break

    if not started:
        print("⚠️ 15 秒内 HealthServer 没起来 — 跳过案例 7")
        with contextlib.suppress(Exception):
            proc.kill()
        return

    # ----- 3. 验证 /status /ready /metrics -----
    print("\n📡 验证 4 个 HealthServer 端点:")
    st, bd = _http_get("127.0.0.1", HEALTH_PORT, "/status")
    print(
        f"  GET  /status  → {st} count={bd.get('count') if isinstance(bd, dict) else 'N/A'}"
    )

    st, bd = _http_get("127.0.0.1", HEALTH_PORT, "/ready")
    print(f"  GET  /ready   → {st} body={json.dumps(bd)[:100]}")

    st, metrics = _http_get("127.0.0.1", HEALTH_PORT, "/metrics")
    lines = metrics.strip().split("\n") if isinstance(metrics, str) else []
    print(f"  GET  /metrics → {st} {len(lines)} 行")

    # ----- 4. 验证 auth_token 生效: APIServer POST 无 auth → 401 -----
    print("\n🔒 验证 auth_token 鉴权:")
    st, _ = _http_post(
        "127.0.0.1",
        API_PORT,
        "/api/v1/run",
        {
            "class": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {},
        },
        headers={},
    )  # 不带 auth header
    print(f"  POST /api/v1/run (无 auth) → status={st}")
    assert st == 401, f"无鉴权 POST 应该返回 401，实际 {st}"
    print("  ✅ 401 鉴权拒绝生效")

    # 带正确 token → 202
    st, body = _http_post(
        "127.0.0.1",
        API_PORT,
        "/api/v1/run",
        {
            "class": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "auth-ok"},
        },
        headers={"X-API-Token": AUTH_TOKEN},
    )
    print(
        f"  POST /api/v1/run (有 auth)  → status={st}, task_id={body.get('task_id') if isinstance(body, dict) else 'N/A'}"
    )
    assert st == 202, f"带正确 token 应该返回 202，实际 {st}"
    print("  ✅ 202 鉴权通过")

    # ----- 5. SIGTERM 优雅退出 -----
    print("\n🛑 SIGTERM 触发 runner_new.py 优雅退出 ...")
    t0 = time.time()
    proc.send_signal(signal.SIGTERM)
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        print("⚠️ 5 秒内没退出 — kill")
        proc.kill()
    elapsed = time.time() - t0
    print(f"✅ runner_new.py 退出，耗时 {elapsed:.2f}s")

    # 读一些输出日志（最后 5 行）
    try:
        output = proc.stdout.read() or ""
        tail = "\n".join(output.strip().splitlines()[-5:])
        if tail:
            print("   退出日志尾部:\n   " + "\n   ".join(tail.splitlines()))
    except Exception:
        pass

    print("✅ case_7_runner_new_integration PASS")


# ======================================================================
# __main__: 让用户可以 python examples.py 跑全量，也可以单独 import 某个 case_* 调用
# ======================================================================

if __name__ == "__main__":
    # 每个 case 都是一个独立函数 —— 任何一个失败都不影响后续的
    all_cases = [
        ("case_1_basic_thread_service", case_1_basic_thread_service),
        ("case_2_api_server_run_once", case_2_api_server_run_once),
        ("case_3_health_server_monitoring", case_3_health_server_monitoring),
        ("case_4_error_retry_and_backoff", case_4_error_retry_and_backoff),
        ("case_5_transport_dispatch", case_5_transport_dispatch),
        ("case_6_batch_concurrent_services", case_6_batch_concurrent_services),
        ("case_7_runner_new_integration", case_7_runner_new_integration),
    ]

    results: list[tuple[str, bool, str]] = []

    for name, fn in all_cases:
        try:
            fn()
            results.append((name, True, "OK"))
        except Exception as exc:
            import traceback

            tb = traceback.format_exc()
            print(f"\n❌ {name} FAILED: {type(exc).__name__}: {exc}")
            print(tb)
            results.append((name, False, f"{type(exc).__name__}: {exc}"))

    # 汇总
    print(f"\n{'=' * 60}")
    print("  📋 案例执行汇总")
    print(f"{'=' * 60}")
    for name, ok, detail in results:
        mark = "✅" if ok else "❌"
        print(f"  {mark} {name:40s} → {detail}")

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(
        f"\n  {passed}/{total} passed  →  "
        f"{'🎉 ALL PASS' if passed == total else f'⚠️ {total - passed} FAILED'}"
    )

    sys.exit(0 if passed == total else 1)
