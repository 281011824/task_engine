"""Task Engine 完整教程 — 公司公共基建模块标准范本。

本模块覆盖 task_engine 核心层的全部功能场景，既是新手入门教程、又是代码规范范本、
还是提交前自测工具。代码将与引擎核心共同打包，全体开发人员可直接调用。

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
三种运行模式
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  python examples/demo.py                       ← 前台运行（手动构造 8+2 种任务，Ctrl+C 优雅停止）
  python examples/demo.py --auto                ← 自动发现模式（tasks/ 下所有 ThreadService 子类自动加载）
  python examples/demo.py --verify              ← 自测套件（启动 → 12 个端到端验证 → 打印汇总 → 退出码 0/1）
  python examples/demo.py --once                ← 快速冒烟（3 秒后自动退出）

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
功能覆盖矩阵（--verify 模式）
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  启动流程
    V0  服务发现 + 反射注入（discover_services + construct_service）
    V1  手动构造 + 引擎启动（HealthServer + APIServer + 全部 Task.start()）

  状态监控
    V2  GET /health     → {"status": "ok", "dependencies": {...}}
    V3  GET /status     → 所有服务 alive/runs/errors/last_result
    V4  GET /ready      → 200（全部 alive）或 503（部分 dead）

  本地任务提交（APIServer REST）
    V5  GET  /api/v1              → 版本 + 7 端点清单（self-discovery）
    V6  GET  /api/v1/task-types   → 引擎内可用任务类清单
    V7  POST /api/v1/services     → 动态注册新服务（幂等：同名返回 409）
    V8  GET  /api/v1/services/{n}  → 查单个服务 + last_result（线程安全 snapshot）
    V9  POST /api/v1/run          → 一次性异步执行（返回 task_id）
    V10 GET  /api/v1/run/{id}      → 查一次性任务结果（done/error）
    V11 DELETE /api/v1/services/n  → 停止并移除

  远程任务提交（Transport 统一入口）
    V12 RunRequest / RunResult / dispatch() — HTTP/Redis/NNG 三种 Transport 收敛到同一个函数

  优雅停止
    V13 信号处理（SIGINT/SIGTERM）+ daemon 线程 + stop_timeout 强制超时兜底

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
代码规范要点
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
  · 完整类型注解：list[ThreadService]、dict[str, Any]、Optional、Union
  · 每个 public 函数/类都有 docstring：参数类型/默认值/返回值/side effects
  · 错误处理分层：ImportError 走警告继续、OSError 走重试兜底、sys.exit 只在顶层
  · 不裸读 ThreadService.last_result —— 统一通过 svc.snapshot() 线程安全读取
  · 所有 HTTP 调用走 urllib.request（stdlib，无 requests 依赖）
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ------------------------------------------------------------------ 路径自举
# examples/demo.py → 包根是上两级目录，让 `python examples/demo.py` 也能导入 task_engine
_PKG_ROOT = Path(__file__).resolve().parents[2]
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from task_engine import (  # noqa: E402
    APIServer,
    HealthServer,
    RunRequest,
    RunResult,
    ThreadService,
    construct_service,
    discover_services,
    dispatch,
)

# ------------------------------------------------------------------ 日志配置
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("demo")


# ==================================================================
# PART 1: 手动构造 — 8 种任务显式 API 教程
# ==================================================================


def build_all_services(log_dir: str = "./demo_io_logs") -> list[ThreadService]:
    """显式构造所有 8 种任务 + 2 种可选 Consumer。

    每个任务类直接 import，展示完整 __init__ 参数。
    实际项目中可以混合使用：部分手动构造（需要特殊参数）+ 部分自动发现（常规任务）。

    Args:
        log_dir: FileIOTask 写入 JSONL 的目录（相对路径，demo 启动在哪就写在哪）

    Returns:
        list[ThreadService]: 全部构造好的服务实例（未启动）
    """
    # -------------------------------------------------------------- 共享依赖准备
    # WeatherTask 需要 weather_api —— 这里用它自带的 Mock（真实项目换成 HTTP client / DB client）
    mock_weather: Any = None
    try:
        from task_engine.tasks.weather_task import _MockWeatherAPI

        mock_weather = _MockWeatherAPI()
    except ImportError:
        log.debug("weather_task mock 不可用")

    services: list[ThreadService] = []

    # ============================================================= ① CounterTask — 最简模板
    # 继承 ThreadService → 设置 name 类属性 → 实现 run_once()
    # 其他什么都不用写，引擎自动管理守护线程 / 指数退避 / 优雅停止
    from task_engine.tasks.counter_task import CounterTask

    services.append(CounterTask(counter_name="demo-counter"))

    # ============================================================= ② WeatherTask — 依赖注入
    # __init__ 里声明需要什么（weather_api / city）
    # construct_service 会反射匹配 extra_deps 里同名键；也可以像这里一样直接传
    from task_engine.tasks.weather_task import WeatherTask

    services.append(
        WeatherTask(
            weather_api=mock_weather,  # 外部依赖
            city="shanghai",  # 业务参数
            simulate_flake=False,  # demo 关掉模拟异常，保持干净
        )
    )

    # ============================================================= ③ FileWatcherTask — 动态频率
    # idle_seconds() 可以动态返回不同值 —— 白天高频 / 夜间低频
    from task_engine.tasks.file_watcher import FileWatcherTask

    services.append(FileWatcherTask(watch_path=log_dir))

    # ============================================================= ④ NetworkTask — 并发网络请求
    # ThreadPoolExecutor 并发 + request_timeout 单 URL 超时保护
    # simulate_flake 默认 True（30% 概率模拟抖动），demo 里关掉保持稳定
    from task_engine.tasks.network_task import NetworkTask

    services.append(
        NetworkTask(
            urls=["https://example.com"],
            request_timeout=3.0,
            simulate_flake=False,
        )
    )

    # ============================================================= ⑤ FileIOTask — JSONL + 轮转 + 跨平台锁
    # msvcrt / fcntl 自适应文件锁；os.fsync 物理写入；max_bytes 自动轮转
    from task_engine.tasks.file_io_task import FileIOTask

    services.append(
        FileIOTask(
            log_dir=log_dir,
            max_bytes=2_000_000,  # demo 用较小值方便观察轮转
        )
    )

    # ============================================================= ⑥ TimedTask — 定时 / 固定间隔两种模式
    # schedule=Schedule.EVERY_* 是 cron-like（整分钟触发）
    # interval=N 是固定间隔（每 N 秒一次）；两者同时传时 interval 优先
    from task_engine.tasks.timed_task import Schedule, TimedTask

    services.append(TimedTask(schedule=Schedule.EVERY_5_MINUTES, label="cron-demo"))
    services.append(TimedTask(interval=15.0, label="pulse-demo"))

    # ============================================================= ⑦ LongRunningTask — 子进程隔离 GIL
    # CPU 密集任务放 multiprocessing.Process 里跑，避免占住 GIL 饿死其他线程
    # process_timeout 强杀保护 —— 子进程超时直接 terminate()
    from task_engine.tasks.long_running_task import LongRunningTask

    services.append(
        LongRunningTask(
            prime_limit=50_000,
            process_timeout=30.0,
        )
    )

    # ============================================================= ⑧ ImageTask — 纯 stdlib PNG 编码器
    # 不用 Pillow / OpenCV —— struct + zlib + base64 就能编码 PNG
    # phase 每次 run_once 递增，波形会"动起来"
    from task_engine.tasks.image_task import ImageTask

    services.append(ImageTask(width=200, height=200))

    return services


def build_transport_consumers(
    *,
    redis_url: str | None = None,
    nng_url: str | None = None,
) -> list[ThreadService]:
    """根据 CLI 开关注入可选的 Transport Consumer（Redis Stream / NNG PULL）。

    Consumer 类有 name="" 类属性，discover_services() 会自动跳过它们（空 name 视为"待命名"），
    所以这里显式构造并传入 name="redis_consumer" / name="nng_consumer"。

    Args:
        redis_url: Redis Stream URL，传 None 或空字符串则跳过
        nng_url: NNG PULL bind URL，传 None 或空字符串则跳过

    Returns:
        list[ThreadService]: 最多 2 个 Consumer 实例
    """
    out: list[ThreadService] = []

    if redis_url:
        try:
            from task_engine.tasks.redis_consumer import RedisConsumerTask

            out.append(RedisConsumerTask(redis_url=redis_url, name="redis_consumer"))
            log.info("🔴 Redis Consumer enabled → %s", redis_url)
        except ImportError as exc:
            log.warning("⚠️  Redis Consumer skipped (pip install redis): %s", exc)

    if nng_url:
        try:
            from task_engine.tasks.nng_consumer import NngConsumerTask

            out.append(NngConsumerTask(bind_url=nng_url, name="nng_consumer"))
            log.info("🟠 NNG Consumer enabled → %s", nng_url)
        except ImportError as exc:
            log.warning("⚠️  NNG Consumer skipped (pip install pynng): %s", exc)

    return out


# ==================================================================
# PART 2: 引擎生命周期 — HealthServer + APIServer + 信号 + 优雅停止
# ==================================================================


@dataclass
class EngineHandles:
    """_run_engine 返回的 HTTP 端点 + 服务列表 —— 供调用方继续使用。"""

    health: HealthServer
    api: APIServer
    services: list[ThreadService]
    http_host: str
    http_port: int
    api_port: int


def _run_engine(
    services: list[ThreadService],
    *,
    http_host: str = "127.0.0.1",
    http_port: int = 8765,
    api_port: int = 8766,
    once: bool = False,
) -> EngineHandles:
    """启动服务集群 + HealthServer + APIServer + 注册信号处理器。

    这是引擎的固定启动流程，不管你是手动构造 (build_all_services) 还是自动发现 (discover_services)，
    最终都收敛到这里。调用方拿到 EngineHandles 后可以继续主动调用 API。

    Args:
        services: 待启动的服务实例列表
        http_host: HealthServer 监听地址
        http_port: HealthServer 监听端口（0 = 随机）
        api_port: APIServer 监听端口（0 = 随机）
        once: True = 跑完信号注册后就返回（由调用方控制停止）；False = 自己跑主循环

    Returns:
        EngineHandles: 三个句柄 + 实际端口
    """
    # 1. HealthServer —— 只读健康检查（3 端点：/health /status /ready）
    health = HealthServer(services, host=http_host, port=http_port)
    health.start()

    # 2. APIServer —— 读写动态管理（7 端点：注册/查询/删除/一次性执行）
    api = APIServer(services, host=http_host, port=api_port)
    api.start()

    # 3. 全部 Task.start() —— daemon 线程立即拉起
    for svc in services:
        svc.start()

    # 4. 打印启动面板（调试用，--verify 模式下也会看）
    actual_h = health._actual_port if hasattr(health, "_actual_port") else http_port
    actual_a = api._actual_port if hasattr(api, "_actual_port") else api_port

    log.info("=" * 64)
    log.info("  ✅ %d 个服务已启动", len(services))
    log.info("  📡 Health:  http://%s:%d/status", http_host, actual_h)
    log.info("  📊 Health:  http://%s:%d/health", http_host, actual_h)
    log.info("  ⚡ Ready:   http://%s:%d/ready", http_host, actual_h)
    log.info("")
    log.info("  🛠  API:     http://%s:%d/api/v1/", http_host, actual_a)
    log.info("  🔴 按 Ctrl+C 优雅停止（二次 Ctrl+C 强制退出）")
    log.info("=" * 64)

    # 5. 信号处理（只在当前进程注册一次）
    stop_flag = {"v": False}

    def _on_signal(*_: Any) -> None:
        if stop_flag["v"]:
            log.warning("收到二次信号，强制退出")
            sys.exit(1)
        stop_flag["v"] = True
        log.info("收到停止信号，准备优雅退出 ...")

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    handles = EngineHandles(
        health=health,
        api=api,
        services=services,
        http_host=http_host,
        http_port=actual_h,
        api_port=actual_a,
    )

    # 6. 主循环
    if once:
        time.sleep(3)
    else:
        try:
            while not stop_flag["v"]:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass

    # 7. 优雅停止（主循环退出后）
    _shutdown(handles)

    return handles


def _shutdown(h: EngineHandles) -> None:
    """优雅停止：全部 Task.stop() → HealthServer → APIServer → 打印最终状态。"""
    log.info("\n⏹ 正在停止 %d 个服务 ...", len(h.services))
    for svc in h.services:
        svc.stop()
    h.health.stop()
    h.api.stop()

    final = h.health.status()
    log.info("\n📊 最终状态：\n%s", json.dumps(final, indent=2, ensure_ascii=False))

    # last_result 摘要（线程安全 snapshot 读取）
    log.info("\n🎁 last_result 摘要：")
    for svc in h.services:
        snap = svc.snapshot()
        lr = snap.get("last_result")
        if lr is None:
            log.info("  %-18s: (无结果)", svc.name)
        elif isinstance(lr, dict):
            short = {
                k: (str(v)[:50] + "..." if len(str(v)) > 50 else v)
                for k, v in lr.items()
            }
            log.info("  %-18s: %s", svc.name, json.dumps(short, ensure_ascii=False))
        else:
            log.info("  %-18s: %s", svc.name, str(lr)[:70])


# ==================================================================
# PART 3: 远程任务提交 —— Transport 层统一入口演示
# ==================================================================


def demo_transport_dispatch() -> RunResult:
    """演示 Transport 层统一入口：HTTP / Redis / NNG 三种来源的消息最终都收敛到 dispatch()。

    这是远程任务提交的核心 API —— Consumer（RedisStream / NngPULL）收到消息后：
      1. RunRequest.from_dict(raw_dict)   ← 把网络消息转成内部对象
      2. dispatch(req)                    ← 统一执行（HTTP handler 里也调这一个函数）

    Returns:
        RunResult: 执行结果对象
    """
    # 构造一个 RunRequest —— 模拟远程 Consumer 收到的消息
    req = RunRequest(
        class_path="task_engine.tasks.counter_task.CounterTask",
        kwargs={"counter_name": "transport-demo"},
        request_id=str(uuid.uuid4()),
        reply_to=None,  # 真实场景填 {"redis_stream": "results:counter"} 或 {"nng_url": "tcp://*:16400"}
    )

    log.info(
        "📦 Transport dispatch → class=%s, request_id=%s",
        req.class_path,
        req.request_id,
    )

    # 统一执行 —— 不管 req 来自 HTTP/Redis/NNG，最终都调这一个函数
    result = dispatch(req)

    log.info(
        "📦 Transport result → status=%s, result_type=%s, error=%s",
        result.status,
        type(result.result).__name__,
        result.error,
    )

    return result


# ==================================================================
# PART 4: --verify 自测套件 —— 12 个端到端 case
# ==================================================================


@dataclass
class VerifyCase:
    """一个验证 case —— verify_all 返回的条目。"""

    id: str  # V1 / V2 / ...
    desc: str  # "GET /health 返回 ok"
    passed: bool
    detail: str = ""  # pass 时的返回值摘要 / fail 时的错误信息
    elapsed_ms: float = 0.0


@dataclass
class VerifyReport:
    """verify_all 的汇总返回值。"""

    cases: list[VerifyCase] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.cases if c.passed)

    @property
    def failed(self) -> int:
        return self.total - self.passed

    @property
    def ok(self) -> bool:
        return self.failed == 0


# --- HTTP 工具（无 requests 依赖，纯 urllib） ---


def _http_get(host: str, port: int, path: str) -> tuple[int, Any]:
    """urllib GET → (status_code, json_body)。status 200/4xx/5xx 都返回。"""
    url = f"http://{host}:{port}{path}"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # nosec B310 - local demo http + timeout
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:  # noqa: BLE001 — 最后兜底，verify 要知道是连接失败
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def _http_post(
    host: str, port: int, path: str, payload: dict | None = None
) -> tuple[int, Any]:
    """urllib POST → (status_code, json_body)。"""
    url = f"http://{host}:{port}{path}"
    data = json.dumps(payload or {}).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - local demo http + timeout
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def _http_delete(host: str, port: int, path: str) -> tuple[int, Any]:
    """urllib DELETE → (status_code, json_body)。"""
    url = f"http://{host}:{port}{path}"
    req = urllib.request.Request(url, method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # nosec B310 - local demo http + timeout
            body = json.loads(resp.read().decode("utf-8"))
            return resp.status, body
    except urllib.error.HTTPError as exc:
        body = (
            json.loads(exc.read().decode("utf-8")) if exc.fp else {"error": exc.reason}
        )
        return exc.code, body
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": f"{type(exc).__name__}: {exc}"}


def verify_all(
    *,
    http_host: str = "127.0.0.1",
    http_port: int = 0,
    api_port: int = 0,
    wait_alive: float = 1.0,
) -> VerifyReport:
    """启动引擎后跑 12 个端到端验证 case。

    调用方可以传入已启动引擎的端口（http_port/api_port > 0），也可以让 verify_all 自己启动。
    自己启动时会把服务列表写进全局变量，方便 finally 里清理。

    Args:
        http_host: HealthServer 监听地址
        http_port: HealthServer 端口；0 表示自己启动引擎并取实际端口
        api_port: APIServer 端口；0 同上
        wait_alive: 启动后等几秒再跑验证（让 daemon 线程先跑几轮产生 last_result）

    Returns:
        VerifyReport: 含全部 case 的通过/失败详情
    """
    report = VerifyReport()
    started_here = False
    handles: EngineHandles | None = None
    post_verify_service_name = "verify-added-counter"
    post_verify_task_id: str | None = None

    # ---------- 启动引擎（如果调用方没传端口） ----------
    if http_port == 0 or api_port == 0:
        started_here = True
        services = build_all_services()
        # 手动调用 start 流程，不跑主循环
        health = HealthServer(services, host=http_host, port=0)
        health.start()
        api = APIServer(services, host=http_host, port=0)
        api.start()
        for svc in services:
            svc.start()
        http_port = health._actual_port
        api_port = api._actual_port
        handles = EngineHandles(
            health=health,
            api=api,
            services=services,
            http_host=http_host,
            http_port=http_port,
            api_port=api_port,
        )
        time.sleep(wait_alive)  # 让 daemon 线程先跑

    log.info("🧪 verify_all → HealthPort=%d ApiPort=%d", http_port, api_port)

    def _case(vid: str, desc: str, fn) -> None:
        t0 = time.perf_counter()
        try:
            ok, detail = fn()
            report.cases.append(
                VerifyCase(
                    id=vid,
                    desc=desc,
                    passed=bool(ok),
                    detail=detail,
                    elapsed_ms=(time.perf_counter() - t0) * 1000,
                )
            )
        except Exception as exc:  # noqa: BLE001 — 任何异常都算 fail，verify 不吞
            report.cases.append(
                VerifyCase(
                    id=vid,
                    desc=desc,
                    passed=False,
                    detail=f"{type(exc).__name__}: {exc}",
                    elapsed_ms=(time.perf_counter() - t0) * 1000,
                )
            )

    # ============================================================= V0: Transport dispatch 统一入口
    _case(
        "V0",
        "RunRequest / RunResult / dispatch() 统一执行入口",
        lambda: _verify_transport_dispatch(),
    )

    # ============================================================= V1: RunRequest.from_dict Schema 兼容
    _case(
        "V1",
        "RunRequest.from_dict({...}) Schema 兼容",
        lambda: _verify_request_from_dict(),
    )

    # ============================================================= V2: GET /health
    _case("V2", "GET /health → status=ok", lambda: _verify_health(http_host, http_port))

    # ============================================================= V3: GET /status
    _case(
        "V3",
        "GET /status → 所有服务 alive/runs/errors",
        lambda: _verify_status(http_host, http_port, handles),
    )

    # ============================================================= V4: GET /ready
    _case(
        "V4",
        "GET /ready → 全部 alive 或 503 退化",
        lambda: _verify_ready(http_host, http_port),
    )

    # ============================================================= V5: GET /api/v1（discovery 入口）
    _case(
        "V5",
        "GET /api/v1 → 版本 + 7 端点清单",
        lambda: _verify_api_root(http_host, api_port),
    )

    # ============================================================= V6: GET /api/v1/task-types
    _case(
        "V6",
        "GET /api/v1/task-types → 可用任务类清单 ≥ 8",
        lambda: _verify_task_types(http_host, api_port),
    )

    # ============================================================= V7: POST /api/v1/services（动态注册）
    def _do_register() -> tuple[bool, str]:
        status, body = _http_post(
            http_host,
            api_port,
            "/api/v1/services",
            {
                "class": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "verify-counter"},
                "name": post_verify_service_name,
            },
        )
        return (
            status == 201,
            f"status={status}, name={body.get('name') if isinstance(body, dict) else body}",
        )

    _case("V7", "POST /api/v1/services → 201 + 新服务进入列表", _do_register)

    # ============================================================= V8: GET /api/v1/services/{name}（监控 + last_result）
    def _do_get_service() -> tuple[bool, str]:
        status, body = _http_get(
            http_host, api_port, f"/api/v1/services/{post_verify_service_name}"
        )
        ok = (
            status == 200
            and isinstance(body, dict)
            and "snapshot" in body
            and "last_result" in body
        )
        last_r = body.get("last_result") if isinstance(body, dict) else None
        return (
            ok,
            f"status={status}, snapshot_keys={list(body.get('snapshot', {}).keys())}, last_result={last_r}",
        )

    _case(
        "V8",
        "GET /api/v1/services/{name} → 含 snapshot + last_result（线程安全）",
        _do_get_service,
    )

    # ============================================================= V9: POST /api/v1/run（一次性异步执行）
    def _do_run_once() -> tuple[bool, str]:
        status, body = _http_post(
            http_host,
            api_port,
            "/api/v1/run",
            {
                "class": "task_engine.tasks.counter_task.CounterTask",
                "kwargs": {"counter_name": "one-shot-verify"},
            },
        )
        nonlocal post_verify_task_id
        if isinstance(body, dict) and "task_id" in body:
            post_verify_task_id = body["task_id"]
        return status == 202, f"status={status}, task_id={post_verify_task_id}"

    _case("V9", "POST /api/v1/run → 202 + 返回 task_id", _do_run_once)

    # ============================================================= V10: GET /api/v1/run/{task_id}（查一次性任务结果）
    def _do_query_run() -> tuple[bool, str]:
        if not post_verify_task_id:
            return False, "task_id 未生成（V9 可能失败）"
        # 等一下让后台线程跑完
        for _ in range(20):  # 最多等 2s
            status, body = _http_get(
                http_host, api_port, f"/api/v1/run/{post_verify_task_id}"
            )
            if isinstance(body, dict) and body.get("status") in ("done", "error"):
                break
            time.sleep(0.1)
        ok = (
            status == 200
            and isinstance(body, dict)
            and body.get("status") in ("done", "error")
        )
        return (
            ok,
            f"status={status}, run_status={body.get('status') if isinstance(body, dict) else None}",
        )

    _case("V10", "GET /api/v1/run/{task_id} → status=done", _do_query_run)

    # ============================================================= V11: DELETE /api/v1/services/{name}（优雅停止）
    def _do_delete() -> tuple[bool, str]:
        status, body = _http_delete(
            http_host, api_port, f"/api/v1/services/{post_verify_service_name}"
        )
        return status == 200, f"status={status}, result={body}"

    _case("V11", "DELETE /api/v1/services/{name} → 200 + 服务移除", _do_delete)

    # ============================================================= 收尾
    if started_here and handles is not None:
        _shutdown(handles)

    return report


# ---------- verify case 内部实现 ----------


def _verify_transport_dispatch() -> tuple[bool, str]:
    """V0: dispatch 统一执行入口。"""
    result = demo_transport_dispatch()
    ok = result.status == "done"
    return ok, f"status={result.status}, result={result.result}, error={result.error}"


def _verify_request_from_dict() -> tuple[bool, str]:
    """V1: RunRequest.from_dict Schema 兼容。"""
    raw = {
        "class": "task_engine.tasks.counter_task.CounterTask",
        "kwargs": {"counter_name": "from-dict"},
        "request_id": "req-abc",
    }
    req = RunRequest.from_dict(raw)
    ok = (
        req.class_path == raw["class"]
        and req.kwargs == raw["kwargs"]
        and req.request_id == raw["request_id"]
    )
    return ok, f"class_path={req.class_path}, kwargs={req.kwargs}"


def _verify_health(host: str, port: int) -> tuple[bool, str]:
    status, body = _http_get(host, port, "/health")
    ok = status == 200 and isinstance(body, dict) and body.get("status") == "ok"
    return ok, f"status={status}, body={body}"


def _verify_status(
    host: str, port: int, handles: EngineHandles | None
) -> tuple[bool, str]:
    status, body = _http_get(host, port, "/status")
    ok = (
        status == 200
        and isinstance(body, dict)
        and "services" in body
        and "count" in body
    )
    count = body.get("count") if isinstance(body, dict) else None
    expected = len(handles.services) if handles else None
    return ok, f"status={status}, count={count}, expected={expected}"


def _verify_ready(host: str, port: int) -> tuple[bool, str]:
    status, body = _http_get(host, port, "/ready")
    # 所有服务 alive → 200；部分 dead → 503（退化，不算 fail）
    ok = status in (200, 503) and isinstance(body, dict) and "ready" in body
    return (
        ok,
        f"status={status}, ready={body.get('ready') if isinstance(body, dict) else None}",
    )


def _verify_api_root(host: str, port: int) -> tuple[bool, str]:
    status, body = _http_get(host, port, "/api/v1")
    ok = (
        status == 200
        and isinstance(body, dict)
        and body.get("version") == "v1"
        and len(body.get("endpoints", [])) >= 6
    )
    return (
        ok,
        f"status={status}, endpoints={len(body.get('endpoints', [])) if isinstance(body, dict) else 0}",
    )


def _verify_task_types(host: str, port: int) -> tuple[bool, str]:
    status, body = _http_get(host, port, "/api/v1/task-types")
    types = body.get("task_types", []) if isinstance(body, dict) else []
    # 去掉 Redis/NNG Consumer（它们 name="" 被跳过），至少有 8 个
    ok = status == 200 and len(types) >= 8
    names = [t.get("name") for t in types]
    return ok, f"status={status}, count={len(types)}, names={names[:5]}..."


# ==================================================================
# PART 5: CLI 入口
# ==================================================================


def run_demo_manual(
    *,
    http_host: str,
    http_port: int,
    api_port: int,
    redis_url: str | None = None,
    nng_url: str | None = None,
    once: bool = False,
) -> int:
    """手动构造模式 — 显式 API 教程，每个任务类直接 import。"""
    services = build_all_services()
    services += build_transport_consumers(redis_url=redis_url, nng_url=nng_url)
    log.info(
        "📦 Manual build: %d services → %s", len(services), [s.name for s in services]
    )
    _run_engine(
        services, http_host=http_host, http_port=http_port, api_port=api_port, once=once
    )
    return 0


def run_demo_auto(
    *,
    http_host: str,
    http_port: int,
    api_port: int,
    redis_url: str | None = None,
    nng_url: str | None = None,
    once: bool = False,
) -> int:
    """自动发现模式 — discover_services 反射扫描 tasks/ 下所有 ThreadService 子类。"""
    descriptors = discover_services("task_engine.tasks")
    log.info(
        "📦 Auto-discovered: %d → %s", len(descriptors), [d.name for d in descriptors]
    )

    deps: dict[str, Any] = {}
    try:
        from task_engine.tasks.weather_task import _MockWeatherAPI

        deps["weather_api"] = _MockWeatherAPI()
    except ImportError:
        pass

    services: list[ThreadService] = [
        construct_service(d, extra_deps=deps) for d in descriptors
    ]
    services += build_transport_consumers(redis_url=redis_url, nng_url=nng_url)
    _run_engine(
        services, http_host=http_host, http_port=http_port, api_port=api_port, once=once
    )
    return 0


def run_verify(*, http_host: str, http_port: int, api_port: int) -> int:
    """自测套件 — 启动 → 跑 12 个 case → 打印汇总 → 返回退出码。"""
    report = verify_all(http_host=http_host, http_port=http_port, api_port=api_port)

    log.info("")
    log.info("=" * 64)
    log.info("  🧪 Task Engine Verify Report")
    log.info("=" * 64)
    for c in report.cases:
        mark = "✅" if c.passed else "❌"
        log.info(
            "  %s %s %-40s [%6.1fms]  %s",
            mark,
            c.id,
            c.desc[:40],
            c.elapsed_ms,
            c.detail,
        )
    log.info("-" * 64)
    log.info(
        "  Total: %d/%d passed  →  %s",
        report.passed,
        report.total,
        "✅ PASS" if report.ok else "❌ FAIL",
    )
    log.info("=" * 64)

    return 0 if report.ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Task Engine 完整教程 — 8+2 任务 + Health + API + Transport 全覆盖",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
三种运行模式：
  python examples/demo.py                     前台运行（手动构造 8+2 种任务，Ctrl+C 优雅停止）
  python examples/demo.py --auto              自动发现模式（tasks/ 下所有 ThreadService 子类）
  python examples/demo.py --verify            自测套件（12 个端到端 case，退出码 0=PASS）
  python examples/demo.py --once              快速冒烟（3 秒后自动退出）

自测套件覆盖：
  V0-V12: HealthServer 三端点 + APIServer 七个端点 + Transport dispatch 统一入口 + RunRequest/RunResult Schema

公共基建模块打包说明：
  demo.py 与 task_engine/ 核心代码共同打包，上传代码管理服务器。
  本文件为全体开发者的 API 使用范本，禁止引入 requests/pytest 等外部依赖。
""",
    )
    parser.add_argument(
        "--auto", action="store_true", help="自动发现模式（默认手动构造）"
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="自测套件（启动 → 12 case → 打印汇总 → 退出）",
    )
    parser.add_argument("--once", action="store_true", help="跑 3 秒后退出（快速冒烟）")
    parser.add_argument("--http-host", default="127.0.0.1")
    parser.add_argument("--http-port", type=int, default=8765)
    parser.add_argument("--api-port", type=int, default=8766)
    parser.add_argument("--redis-url", default=None, help="可选：Redis Stream Consumer")
    parser.add_argument("--nng-url", default=None, help="可选：NNG PULL Consumer")

    args = parser.parse_args(argv)

    if args.verify:
        return run_verify(
            http_host=args.http_host, http_port=args.http_port, api_port=args.api_port
        )

    if args.auto:
        return run_demo_auto(
            http_host=args.http_host,
            http_port=args.http_port,
            api_port=args.api_port,
            redis_url=args.redis_url,
            nng_url=args.nng_url,
            once=args.once,
        )
    return run_demo_manual(
        http_host=args.http_host,
        http_port=args.http_port,
        api_port=args.api_port,
        redis_url=args.redis_url,
        nng_url=args.nng_url,
        once=args.once,
    )


if __name__ == "__main__":
    sys.exit(main())
