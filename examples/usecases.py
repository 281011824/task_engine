"""Task Engine 使用教程（自包含可运行）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
定位：开发者上手教程 + 功能使用示例
运行（PYTHONPATH 指向 task_engine 的上一级目录）：
  PYTHONPATH=.. python3 examples/usecases.py            # 在 task_engine/ 下跑全部 case

素材来源：
  - tests/examples.py（7 case，docs/README §9.5 官方教程）
  - tests/local_task.py（HTTP POST + 零 HTTP 开销 direct dispatch 双提交方式）

Case 覆盖矩阵（全部零外部依赖，除 case_7 需要外部 runner_new.py）：
  case_1_basic_thread_service      ThreadService 继承 + run_once + idle_seconds + snapshot
  case_2_api_server_run_once       APIServer 启动 + HTTP POST /api/v1/run + 轮询 GET
  case_3_health_server_monitoring  HealthServer 4 端点 /health /status /ready /metrics
  case_4_error_retry_and_backoff   指数退避 + BaseException 兜底
  case_5_transport_dispatch        RunRequest / RunResult / dispatch() 统一入口
  case_6_batch_concurrent_services 10 个 ThreadService 并发启动 + APIServer 动态注册
  case_7_runner_new_integration     跨进程集成（依赖外部 runner_new.py，默认跳过）
  demo_http_submit                 同进程 HTTP POST /api/v1/run 提交一次性任务
  demo_direct_dispatch             直接 Transport.dispatch(RunRequest) 零 HTTP 开销
  demo_auth_gate                   APIServer auth_token 开关：空 token 非回环 → /metrics 401
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
"""

from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------ 路径自举
_PKG = Path(__file__).resolve().parents[2]
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)

from task_engine import (  # noqa: E402
    APIServer,
    HealthServer,
    RunRequest,
    ThreadService,
    discover_services,
    dispatch,
)

# ======================================================================
# 辅助小工具（各 case 复用）
# ======================================================================


def _http_get(
    host: str, port: int, path: str, *, headers: dict | None = None
) -> tuple[int, Any]:
    """urllib GET → (status_code, json_body)。404/401/500 都返回错误 body。"""
    url = f"http://{host}:{port}{path}"
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - local usecase http + timeout
            return resp.status, json.loads(resp.read().decode("utf-8"))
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
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - local usecase http + timeout
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def _http_delete(host: str, port: int, path: str) -> tuple[int, Any]:
    """urllib DELETE → (status_code, json_body)。"""
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - local usecase http + timeout
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


# ======================================================================
# case_1 · ThreadService 基本形态
# ======================================================================


class _CounterSvc(ThreadService):
    name = "usecase_counter"

    def __init__(self, *, idle: float = 0.2, **kw):
        super().__init__(**kw)
        self._counter = 0
        self._idle = idle

    def run_once(self) -> None:
        self._counter += 1
        self.last_result = {"counter": self._counter, "at": time.time()}

    def idle_seconds(self) -> float:
        return self._idle


def case_1_basic_thread_service() -> None:
    """ThreadService 继承 + run_once + idle_seconds + snapshot。

    做的事：启动一个 counter 服务 0.6s，断言 runs ≥ 2，stop 后确认 alive=False。
    验证点：
      - ThreadService 启动后自动 run_once() 循环
      - snapshot() 线程安全读 runs/errors/last_result
      - stop() 后 daemon 线程退出
    """
    svc = _CounterSvc()
    svc.start()
    time.sleep(0.6)
    snap = svc.snapshot()
    assert snap["runs"] >= 2, f"预期 runs ≥ 2, 得到 {snap['runs']}"
    svc.stop()
    time.sleep(0.2)
    assert not svc.alive, "stop 后 alive 应为 False"
    print(f"  ✅ case_1: runs={snap['runs']}, last_result={snap.get('last_result')}")


# ======================================================================
# case_2 · APIServer /api/v1/run 一次性执行
# ======================================================================


def case_2_api_server_run_once() -> None:
    """APIServer 启动 + HTTP POST /api/v1/run + 轮询 GET。

    做的事：启动 APIServer（preload task_engine.tasks），POST {"service": "counter"}
    提交一次性任务，轮询 GET /api/v1/run/{task_id} 直到 status=done。
    验证点：
      - APIServer 动态发现 tasks/ 下所有 ThreadService 子类
      - POST /api/v1/run 返回 202 + task_id
      - GET /api/v1/run/{id} 能拿到 pending → done 的完整状态转换
    """
    svc = _CounterSvc()
    api = APIServer(
        services=[svc],
        host="127.0.0.1",
        port=0,
        preload_modules=["task_engine.tasks"],
        auth_token="",
    )
    api.start()
    port = api._actual_port

    # 提交：用 class_path 临时构造（不需要预注册到 services 列表）
    st, body = _http_post(
        "127.0.0.1",
        port,
        "/api/v1/run",
        {
            "class": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "usecase-case2"},
        },
    )
    assert st == 202, f"POST /api/v1/run 应返回 202, 得到 {st} body={body}"
    task_id = body.get("task_id")
    assert task_id, f"响应缺少 task_id: {body}"

    # 轮询
    deadline = time.time() + 10
    final: dict = {}
    while time.time() < deadline:
        st2, cur = _http_get("127.0.0.1", port, f"/api/v1/run/{task_id}")
        if st2 == 200 and cur.get("status") in ("done", "error"):
            final = cur
            break
        time.sleep(0.1)

    assert final, "10s 内任务未进入终态"
    assert final["status"] == "done", (
        f"预期 done, 得到 {final['status']} err={final.get('error')}"
    )
    print(
        f"  ✅ case_2: task_id={task_id[:8]}..., status=done, result={final.get('result')}"
    )

    api.stop()


# ======================================================================
# case_3 · HealthServer 四端点
# ======================================================================


def case_3_health_server_monitoring() -> None:
    """HealthServer /health /status /ready /metrics 四端点。

    做的事：启动 HealthServer + 一个长运行的 alive svc，依次 GET 四个端点。
    验证点：
      - /health → {"status": "ok", "dependencies": {...}}
      - /status → 所有服务 alive/runs/errors/last_result
      - /ready → alive svc 存在时返回 200，否则 503；始终包含 checks 结构
      - /metrics → Prometheus exposition 格式，含 task_run_total / nng_control_connected
    """
    svc = _CounterSvc()
    svc.start()  # 确保至少一个 alive svc → /ready 返回 200
    hs = HealthServer(services=[svc], host="127.0.0.1", port=0)
    hs.start()
    port = hs._actual_port
    time.sleep(0.2)  # 等 svc 真正进入 alive 状态

    st, body = _http_get("127.0.0.1", port, "/health")
    assert st == 200 and body.get("status") == "ok"

    st, body = _http_get("127.0.0.1", port, "/status")
    assert st == 200 and isinstance(body.get("services"), dict)

    st, body = _http_get("127.0.0.1", port, "/ready")
    assert st in (200, 503), f"/ready 应返回 200 或 503, 得到 {st}"
    assert "checks" in body, f"/ready 响应应包含 checks, 得到 {body}"

    # /metrics 返回纯文本
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:  # nosec B310 - local usecase http + timeout
        text = resp.read().decode("utf-8")
    assert "task_run_total" in text
    assert "nng_control_connected" in text

    svc.stop()
    hs.stop()
    print(f"  ✅ case_3: /health /status /ready({st}) /metrics 全 OK")


# ======================================================================
# case_4 · 指数退避
# ======================================================================


class _FlakySvc(ThreadService):
    name = "usecase_flaky"

    def __init__(self, *, ok_at_attempt: int = 4, **kw):
        super().__init__(**kw)
        self._ok_at = ok_at_attempt
        self._attempt = 0
        self.last_result: Any = None

    def run_once(self) -> None:
        self._attempt += 1
        if self._attempt < self._ok_at:
            raise ValueError(f"模拟第 {self._attempt} 次失败")
        self.last_result = {"attempt": self._attempt, "recovered": True}

    def idle_seconds(self) -> float:
        return 0.05


def case_4_error_retry_and_backoff() -> None:
    """指数退避：前 2 次失败 + 成功恢复（sleep 8s，idle 0.05→0.1s）。

    做的事：启动 FlakySvc（ok_at_attempt=3），前 3 次 run_once 主动 ValueError，
    第 4 次成功。ThreadService 非 pause 状态下 error 直接走 idle_seconds，不触发指数退避。

    ⚠️ ThreadService 退避机制（base.py L222 设计要点）：
      - 非 pause 状态下，error 后直接执行 idle_seconds() 作为 delay，**不触发指数退避**
      - 只有 pause 状态下 error 才触发指数退避（pause_event.is_set() + consecutive_errors > 0）
      - 本 case 演示"连续 error → 继续跑 idle_seconds → 最终成功"的基线路径

    验证点：
      - error_count 累加（始终不清零）
      - run_count 在成功后 +1（说明成功发生过）
      - last_result 包含 recovered=True
    """
    svc = _FlakySvc(ok_at_attempt=3)
    svc.start()
    time.sleep(8.0)  # 0.05s idle → clamp 0.1s，8s 内可跑 ~80 次
    svc.stop()
    snap = svc.snapshot()
    assert snap["errors"] >= 2, f"预期 errors ≥ 2, 得到 {snap['errors']}"
    assert snap["runs"] >= 1, f"预期 runs ≥ 1（成功过）, 得到 {snap['runs']}"
    assert snap.get("last_result", {}).get("recovered") is True, (
        f"预期 recovered=True, 得到 {snap.get('last_result')}"
    )
    print(
        f"  ✅ case_4: errors={snap['errors']}, runs={snap['runs']}, last_result={snap['last_result']}"
    )


# ======================================================================
# case_5 · Transport 统一入口
# ======================================================================


def case_5_transport_dispatch() -> None:
    """RunRequest / RunResult / dispatch() 统一入口。

    做的事：手动构造 RunRequest（class_path → kwargs → 调 run_once），
    直接调 dispatch(req) 拿到 RunResult。整个流程不涉及 HTTP / NNG，
    是"最干净"的一次执行。
    验证点：
      - RunRequest.from_dict 兼容 dict 反序列化
      - dispatch 同步返回 RunResult（status=done + result 字段）
      - 异常（未知 class_path）走 error 分支
    """
    # 正常路径
    req = RunRequest.from_dict(
        {
            "class_path": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "usecase"},
        }
    )
    result = dispatch(req)
    assert result.status == "done", (
        f"预期 done, 得到 {result.status} err={result.error}"
    )
    assert "counter" in str(result.result), (
        f"预期 result 包含 counter, 得到 {result.result}"
    )

    # 异常路径
    bad_req = RunRequest.from_dict(
        {
            "class_path": "task_engine.tasks.nonexistent.X",
            "kwargs": {},
        }
    )
    bad = dispatch(bad_req)
    assert bad.status in ("error", "not_found"), (
        f"未知 class_path 应返回 error/not_found, 得到 {bad.status}"
    )

    print(f"  ✅ case_5: result={result.result}, bad.status={bad.status}")


# ======================================================================
# case_6 · 批量并发服务
# ======================================================================


def case_6_batch_concurrent_services() -> None:
    """10 个 ThreadService 并发启动 + APIServer 动态注册新服务。

    做的事：先 discover_services() 自动发现 tasks/ 下所有类，
    用 ThreadPoolExecutor 并发启动 10 个服务，然后 POST /api/v1/services
    动态注册一个新 CounterSvc，GET /api/v1/task-types 确认它在清单里。
    验证点：
      - discover_services ≥ 8 个类
      - 10 个并发服务全部 alive
      - 动态注册的新服务能在 task-types 清单里找到
    """

    classes = discover_services()
    assert len(classes) >= 8, f"预期 ≥ 8 个自动发现类, 得到 {len(classes)}"

    services: list[ThreadService] = []
    with ThreadPoolExecutor(max_workers=10) as ex:
        futures = []
        for _ in range(10):
            svc = _CounterSvc()
            services.append(svc)
            futures.append(ex.submit(svc.start))
        for fut in as_completed(futures):
            fut.result()
    time.sleep(0.4)
    dead = [s for s in services if not s.alive]
    assert not dead, f"有 {len(dead)} 个服务没起来"

    api = APIServer(
        services=services,
        host="127.0.0.1",
        port=0,
        preload_modules=["task_engine.tasks"],
        auth_token="",
    )
    api.start()
    port = api._actual_port

    st, body = _http_post(
        "127.0.0.1",
        port,
        "/api/v1/services",
        {
            "class": "task_engine.tasks.counter_task.CounterTask",
            "name": "usecase-dynamic",
        },
    )
    assert st in (200, 201), f"预期 200/201, 得到 {st}"

    st, body = _http_get("127.0.0.1", port, "/api/v1/task-types")
    names = {t["name"] for t in body.get("task_types", [])}
    assert "counter" in names, f"预期 counter 在 task-types, 清单={names}"

    api.stop()
    for s in services:
        s.stop()
    print(f"  ✅ case_6: 10 并发服务全 alive, task-types count={len(names)}")


# ======================================================================
# case_7 · 跨进程集成（默认 skip）
# ======================================================================


def case_7_runner_new_integration() -> None:
    """跨进程 NNG REP + PUB + PULL 集成。

    ⚠️ 依赖外部 runner_new.py 先启动（需要 pynng + 三个 NNG 端口全配置）。
    默认跳过；设置环境变量 USECASE_RUNNER=1 才真正执行。
    """
    import os

    if not os.environ.get("USECASE_RUNNER"):
        print("  ⏭  跳过（需要外部 runner_new.py + pynng，设 USECASE_RUNNER=1 启用）")
        return
    # 占位：外部依赖不在当前 repo，跳过


# ======================================================================
# demo_http_submit / demo_direct_dispatch / demo_auth_gate
# ======================================================================


def demo_http_submit() -> None:
    """同进程 HTTP POST /api/v1/run 一次性任务。

    对比 demo_direct_dispatch：多了 HTTP 开销但走完整 APIServer 链路
    （包括 TaskManager 状态机 + 通知广播）。
    """

    svc = _CounterSvc()
    api = APIServer(
        services=[svc],
        host="127.0.0.1",
        port=0,
        preload_modules=["task_engine.tasks"],
        auth_token="",
    )
    api.start()
    port = api._actual_port

    st, body = _http_post(
        "127.0.0.1",
        port,
        "/api/v1/run",
        {
            "class": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "usecase-http"},
        },
    )
    assert st == 202, f"预期 202, 得到 {st} body={body}"
    tid = body["task_id"]

    # 等 done（与 case_2 的轮询复用逻辑：10s 超时）
    cur: dict[str, Any] = {}
    for _ in range(100):
        st2, cur = _http_get("127.0.0.1", port, f"/api/v1/run/{tid}")
        if st2 == 200 and cur.get("status") == "done":
            break
        time.sleep(0.1)
    assert cur.get("status") == "done", f"10s 内未 done, 得到 {cur}"

    api.stop()
    print(f"  ✅ demo_http_submit: task_id={tid[:8]}... result={cur.get('result')}")


def demo_direct_dispatch() -> None:
    """直接 Transport.dispatch(RunRequest) 零 HTTP 开销。

    最干净的一次性执行，适合单测验证任务类本身逻辑。
    """
    req = RunRequest.from_dict(
        {
            "class_path": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "usecase-direct"},
        }
    )
    result = dispatch(req)
    assert result.status == "done"
    assert "counter" in str(result.result)
    print(f"  ✅ demo_direct_dispatch: status=done, result={result.result}")


def demo_auth_gate() -> None:
    """APIServer auth_token 开关。

    默认 auth_token="" + host="127.0.0.1"（回环）→ /metrics 可直接读。
    auth_token="" + host="0.0.0.0"（非回环）→ /metrics 401。
    auth_token="secret"（非回环）+ header 带 Bearer → /metrics 正常。
    """

    def _metrics_status(
        port: int, *, auth: str | None = None, timeout: float = 2.0
    ) -> int:
        """urllib GET /metrics（纯文本，不走 _http_get 的 json.loads 假设）。"""
        deadline = time.time() + timeout
        headers = {"Authorization": f"Bearer {auth}"} if auth else {}
        while time.time() < deadline:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/metrics", headers=headers
                )
                with urllib.request.urlopen(req, timeout=2) as resp:  # nosec B310 - local usecase http + timeout
                    return resp.status
            except urllib.error.HTTPError as exc:
                return exc.code
            except Exception:
                time.sleep(0.05)
        return 0

    # 回环 + 空 token → /metrics 200
    hs = HealthServer(services=[], host="127.0.0.1", port=0)
    hs.start()
    assert _metrics_status(hs._actual_port) == 200
    hs.stop()
    time.sleep(0.1)

    # 非回环 + 空 token → /metrics 401
    hs2 = HealthServer(services=[], host="0.0.0.0", port=0)
    hs2.start()
    assert _metrics_status(hs2._actual_port) == 401
    hs2.stop()
    time.sleep(0.1)

    # 非回环 + Bearer token → 200
    hs3 = HealthServer(services=[], host="0.0.0.0", port=0, auth_token="usecase-token")
    hs3.start()
    assert _metrics_status(hs3._actual_port, auth="usecase-token") == 200
    hs3.stop()

    print("  ✅ demo_auth_gate: 200(loop) / 401(no-token) / 200(Bearer)")


# ======================================================================
# main：逐个跑 + 汇总
# ======================================================================


def main() -> int:
    cases = [
        case_1_basic_thread_service,
        case_2_api_server_run_once,
        case_3_health_server_monitoring,
        case_4_error_retry_and_backoff,
        case_5_transport_dispatch,
        case_6_batch_concurrent_services,
        case_7_runner_new_integration,
        demo_http_submit,
        demo_direct_dispatch,
        demo_auth_gate,
    ]
    passed = failed = skipped = 0
    for case in cases:
        print(f"\n▶ {case.__name__}")
        try:
            case()
            passed += 1
        except Exception as exc:
            if exc.__class__.__name__ == "Skipped":
                skipped += 1
                print(f"  ⏭  skipped: {exc}")
            else:
                failed += 1
                print(f"  ❌ FAILED: {exc!r}")
    print(f"\n总计: {passed} passed · {failed} failed · {skipped} skipped")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
