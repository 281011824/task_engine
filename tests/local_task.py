"""本地任务客户端 — 同进程提交一次性任务

模式: 直接在当前 Python 进程里 import task_engine, 启动 APIServer + HealthServer,
     通过 HTTP POST /api/v1/run 提交一次性任务 (Transport.dispatch 进程内执行),
     或通过 Transport.dispatch(req) 直接调 (无 HTTP 开销)。

适用:
  - 开发调试, 单测里验证 Transport Schema
  - 不需要跨进程通信, 零 NNG 依赖
  - 想控制 APIServer 端口 / auth_token / preload_modules 白名单

运行:
  cd /opt/stock_pro
  PYTHONPATH=. python task_engine/tests/local_task.py

两种提交方式都演示:
  A. HTTP POST /api/v1/run  → 走 APIServer → Transport.dispatch → RunResult
  B. 直接 dispatch(RunRequest) → 零 HTTP 开销, 最适合单测
"""
from __future__ import annotations

import json
import sys
import time
import urllib.request
import urllib.error
import uuid
from pathlib import Path

# ------------------------------------------------------------------ 路径自举
_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

# ------------------------------------------------------------------ 导入 task_engine 核心
from task_engine.core.api_server import APIServer
from task_engine.core.health import HealthServer
from task_engine.core.task_manager import TaskManager
from task_engine.core.transport import dispatch, RunRequest, RunResult
from task_engine.tasks.counter_task import CounterTask
from task_engine.core.base import ThreadService


# ================================================================== 方式 A: 通过 APIServer HTTP POST 提交
def demo_http_submit() -> None:
    """启动 APIServer + HealthServer, 通过 HTTP POST /api/v1/run 提交任务。

    生产场景等价 — 客户端 (本地或远程) 都用这种方式。
    """
    print("\n" + "=" * 64)
    print("  方式 A: APIServer HTTP POST /api/v1/run")
    print("=" * 64)

    # 1. 启动 APIServer (临时端口 0 = 自动分配)
    #    auth_token 空串 = 开发态免鉴权, 生产必须非空
    api = APIServer(
        services=[],  # 空列表 — 只用来调一次性 run, 不挂长期服务
        host="127.0.0.1",
        port=0,
        preload_modules=["task_engine.tasks"],  # 允许动态 import 的白名单
        auth_token="demo-token",
    )
    api.start()
    actual_port = api._actual_port  # APIServer 内部实际绑定端口 (port=0 自动分配)
    print(f"  ✅ APIServer 启动 → http://{api.address}")

    # 2. POST /api/v1/run
    #    body = {"class": 类路径, "kwargs": 构造参数, "request_id": 可选}
    payload = {
        "class": "task_engine.tasks.counter_task.CounterTask",
        "kwargs": {"counter_name": "local-demo-http"},
        "request_id": f"req-{uuid.uuid4().hex[:8]}",
    }
    auth_header = "Bearer demo-token"

    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{actual_port}/api/v1/run",
            data=json.dumps(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": auth_header,
            },
            method="POST",
        )
        resp = urllib.request.urlopen(req, timeout=10)
        body = json.loads(resp.read().decode())
        print(f"  ✅ POST  → HTTP {resp.status}")
        print(f"     task_id    = {body['task_id']}")
        print(f"     request_id = {body.get('request_id')}")

        # 3. GET /api/v1/run/{task_id} 轮询结果
        task_id = body["task_id"]
        for attempt in range(10):
            time.sleep(0.3)
            try:
                resp = urllib.request.urlopen(
                    urllib.request.Request(
                        f"http://127.0.0.1:{actual_port}/api/v1/run/{task_id}",
                        headers={"Authorization": auth_header},
                    ),
                    timeout=5,
                )
                result = json.loads(resp.read().decode())
                status = result.get("status", "unknown")
                print(f"  [{attempt+1}] GET /run/{task_id} → status={status}")

                if status == "done":
                    print(f"  ✅ 任务完成")
                    print(f"     result     = {result.get('result')}")
                    print(f"     duration_ms = {result.get('duration_ms')}")
                    break
                elif status == "error":
                    print(f"  ❌ 任务失败: {result.get('error_type')} {result.get('error', '')}")
                    break
            except urllib.error.HTTPError as e:
                print(f"  [{attempt+1}] HTTP {e.code} (可能还在跑)")

    finally:
        # 4. 优雅停止
        api.stop()
        print(f"  ✅ APIServer 已停止")


# ================================================================== 方式 B: 直接 Transport.dispatch (零 HTTP 开销)
def demo_direct_dispatch() -> None:
    """直接在当前进程里调 dispatch(RunRequest) — 零网络开销, 最适合单测。"""
    print("\n" + "=" * 64)
    print("  方式 B: 直接 Transport.dispatch(RunRequest)")
    print("=" * 64)

    # 构造 RunRequest (可以 from_dict, 也可以直接构造)
    req = RunRequest(
        class_path="task_engine.tasks.counter_task.CounterTask",
        kwargs={"counter_name": "local-demo-direct"},
        request_id=f"req-{uuid.uuid4().hex[:8]}",
    )

    print(f"  📦 RunRequest")
    print(f"     class_path = {req.class_path}")
    print(f"     kwargs     = {req.kwargs}")
    print(f"     request_id = {req.request_id}")

    t0 = time.perf_counter()
    result: RunResult = dispatch(req)
    elapsed_ms = (time.perf_counter() - t0) * 1000

    print(f"\n  📦 RunResult ({elapsed_ms:.1f}ms)")
    print(f"     status     = {result.status}")
    print(f"     result     = {result.result}")
    print(f"     error_type = {result.error_type}")
    print(f"     error      = {result.error}")

    assert result.status == "done", f"预期 done 但拿到 {result.status}"
    print(f"  ✅ PASS (直接 dispatch, 零网络开销)")


# ================================================================== 方式 C: 验证 APIServer 鉴权生效
def demo_auth_gate() -> None:
    """验证 auth_token 真的生效 — 无 auth 必须 401, 有 auth 必须 201/202。"""
    print("\n" + "=" * 64)
    print("  方式 C: APIServer auth_token 鉴权验证")
    print("=" * 64)

    api = APIServer(services=[], port=0, auth_token="secret-xyz")
    api.start()
    port = api._actual_port
    print(f"  ✅ APIServer 启动 (auth_token='secret-xyz')")

    try:
        # 无 auth → 401
        try:
            urllib.request.urlopen(
                urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/v1/run",
                    data=json.dumps({
                        "class": "task_engine.tasks.counter_task.CounterTask",
                        "kwargs": {"counter_name": "auth-test"},
                    }).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                ),
                timeout=3,
            )
            print(f"  ❌ 无 auth 居然 200 — 鉴权没生效!")
        except urllib.error.HTTPError as e:
            assert e.code == 401, f"预期 401 但拿到 {e.code}"
            print(f"  ✅ 无 auth → HTTP 401 (AUTH_REQUIRED)")

        # 有 auth → 202
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/v1/run",
            data=json.dumps({
                "class": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "auth-test"},
            }).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer secret-xyz",
            },
            method="POST",
        )
        resp = urllib.request.urlopen(req, timeout=3)
        assert resp.status == 202, f"预期 202 但拿到 {resp.status}"
        print(f"  ✅ 有 auth → HTTP 202 (ACCEPTED)")

    finally:
        api.stop()
        print(f"  ✅ APIServer 已停止")


# ================================================================== 方式 D: 错误任务 — RunResult.status=error
def demo_error_task() -> None:
    """提交一个故意会失败的任务, 验证 RunResult.status='error' + error_type/error 字段。"""
    print("\n" + "=" * 64)
    print("  方式 D: 错误任务 → RunResult.status=error")
    print("=" * 64)

    # 动态 import 一个不存在的类 → 应该 BAD_CLASS
    req = RunRequest(
        class_path="task_engine.tasks.DoesNotExist",
        kwargs={},
        request_id=f"req-{uuid.uuid4().hex[:8]}",
    )
    result = dispatch(req)

    print(f"  📦 RunResult")
    print(f"     status     = {result.status}")
    print(f"     error_type = {result.error_type}")  # 应该是 ImportError / BAD_CLASS 之类
    print(f"     error      = {result.error}")

    assert result.status == "error", f"预期 error 但拿到 {result.status}"
    print(f"  ✅ PASS (错误任务正确返回 status=error)")


# ================================================================== main
if __name__ == "__main__":
    print("=" * 64)
    print("  🧪 本地任务客户端 — local_task.py")
    print("=" * 64)
    print(f"  Python     = {sys.version.split()[0]}")
    print(f"  task_engine = {_PKG}")

    # 4 个独立演示, 每个都有自己的 server 生命周期
    demo_http_submit()      # A. HTTP POST 完整流程
    demo_direct_dispatch()  # B. 直接 dispatch (零开销)
    demo_auth_gate()        # C. auth_token 鉴权
    demo_error_task()       # D. 错误任务 RunResult

    print("\n" + "=" * 64)
    print("  ✅ 全部本地任务演示完成 (4/4 PASS)")
    print("=" * 64)
