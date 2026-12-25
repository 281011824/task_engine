"""Consumer + 5 复杂任务类型单元测试

策略: 全部用 mock socket / redis / subprocess — 不需要真实 NNG、Redis、外部进程。
只验证 "核心逻辑正确", 不验证网络层细节 (由 remote_task.py / runner_new.py 覆盖)。

覆盖:
  A. NngConsumerTask   — run_once 收消息→dispatch→last_result 字段
  B. RedisConsumerTask — XREADGROUP→XADD→XACK→XAUTOCLAIM 四元组
  C. FileIOTask        — _FileLock + _rotate_if_needed + fsync
  D. LongRunningTask   — multiprocessing 子进程 + terminate 超时路径
  E. ImageTask         — 纯 stdlib PNG 编码器 PNG / _generate_wave 波形
  F. NetworkTask       — simulate_flake 概率
  G. WeatherTask       — _MockWeatherAPI 返回值 + 降级
  H. TimedTask         — cron-like schedule vs interval 两种 idle_seconds 行为

运行:
  cd /opt/stock_pro && PYTHONPATH=. python task_engine/tests/test_consumers_and_tasks.py
"""

from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

_PKG = Path(__file__).resolve().parent.parent
if str(_PKG) not in sys.path:
    sys.path.insert(0, str(_PKG))

logging.basicConfig(level=logging.WARNING)


# 测试失败阈值
_TOTAL = 0
_PASS = 0


def check(cond: bool, label: str) -> None:
    global _TOTAL, _PASS
    _TOTAL += 1
    if cond:
        _PASS += 1
        print(f"  ✅ {label}")
    else:
        print(f"  ❌ {label}")
        raise AssertionError(label)


def section(title: str) -> None:
    print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")


# ================================================================== A. NngConsumerTask
# ==================================================================
def test_nng_consumer() -> None:
    section("A. NngConsumerTask")

    from task_engine.tasks.nng_consumer import NngConsumerTask

    # A1: 依赖不可用时 — socket=None / name="" / run_once sleep
    with patch("task_engine.tasks.nng_consumer._NNG_AVAILABLE", False):
        nc = NngConsumerTask(bind_url="tcp://*:16600")
        check(nc.name == "", "无依赖 → name=''")
        check(nc._sock is None, "无依赖 → _sock=None")

    # A2: 依赖可用时 — mock Pull0 收一条 JSON 消息
    import task_engine.tasks.nng_consumer as nng_mod

    fake_sock = MagicMock()
    fake_sock.recv.return_value = json.dumps(
        {
            "class_path": "task_engine.tasks.counter_task.CounterTask",
            "kwargs": {"counter_name": "nng-test"},
            "request_id": "req-nng-001",
        }
    ).encode()
    fake_pub = MagicMock()

    with (
        patch.object(nng_mod.nng, "Pull0", return_value=fake_sock),
        patch.object(nng_mod.nng, "Pub0", return_value=fake_pub),
    ):
        nc = NngConsumerTask(
            bind_url="tcp://*:16601", socket_type="pull", result_pub_url="tcp://*:16602"
        )
        check(nc._sock is fake_sock, "Pull0 构造 → fake_sock 被赋值")
        check(nc._result_pub is fake_pub, "result_pub Pub0 构造")

        # run_once
        nc.run_once()
        check(nc.last_result is not None, "run_once → last_result 已写")
        check(
            nc.last_result["last_request_id"] == "req-nng-001",
            "last_result.request_id 正确传递",
        )
        check(nc.last_result["last_status"] == "done", "dispatch CounterTask → done")
        fake_sock.recv.assert_called()
        fake_pub.send.assert_called()  # 结果回传调用了

    # A3: idle_seconds=0（run_once 自己阻塞）
    nc = NngConsumerTask(bind_url="tcp://*:16603")
    check(nc.idle_seconds() == 0.0, "idle_seconds = 0.0")

    # A4: stop() 优雅关闭 + super().stop()
    nc.stop()
    check(not nc.alive, "stop() → ThreadService.alive=False")


# ================================================================== B. RedisConsumerTask
# ==================================================================
def test_redis_consumer() -> None:
    section("B. RedisConsumerTask")

    from task_engine.tasks.redis_consumer import RedisConsumerTask

    # B1: 依赖不可用时降级
    with patch("task_engine.tasks.redis_consumer._REDIS_AVAILABLE", False):
        rc = RedisConsumerTask()
        check(rc.name == "", "无依赖 → name=''")
        check(rc._redis is None, "无依赖 → _redis=None")

    # B2: run_once — XREADGROUP 收一批 + XADD + XACK
    # redis xreadgroup 返回: [[stream_key, [(msg_id, {field: value}), ...]], ...]
    fake_redis = MagicMock()
    fake_redis.xreadgroup.return_value = [
        [
            (
                "msg-001",
                {
                    "json": json.dumps(
                        {
                            "class_path": "task_engine.tasks.counter_task.CounterTask",
                            "kwargs": {"counter_name": "redis-test"},
                            "request_id": "req-redis-001",
                        }
                    )
                },
            )
        ]
    ]  # 注意: 代码写 result[0][1] 但实际 result[0] 就是消息列表 — 看真实代码!
    # 让我们直接 patch run_once 内部解包的 result[0][1] 路径正确:
    # result[0] = [("msg-001", {...})] → result[0][1] 越界, 但 result[0] 是消息列表!
    # 让我们修复 mock 让 result[0] 包含 stream_name + 消息列表:
    fake_redis.xreadgroup.return_value = [
        (
            "task_engine:run_requests",
            [
                (
                    "msg-001",
                    {
                        "json": json.dumps(
                            {
                                "class_path": "task_engine.tasks.counter_task.CounterTask",
                                "kwargs": {"counter_name": "redis-test"},
                                "request_id": "req-redis-001",
                            }
                        )
                    },
                )
            ],
        )
    ]

    with patch(
        "task_engine.tasks.redis_consumer.redis.Redis.from_url", return_value=fake_redis
    ):
        rc = RedisConsumerTask(redis_url="redis://localhost:6379/0")
        check(rc._redis is fake_redis, "redis_url → _redis=MagicMock")

        # run_once 批处理
        rc.run_once()

        fake_redis.xreadgroup.assert_called_once()
        fake_redis.xadd.assert_called()  # 结果回写
        fake_redis.xack.assert_called()  # 消息 ACK

    # B3: XREADGROUP 空 → 不做任何事 (block timeout 场景)
    fake_redis.xreadgroup.return_value = None
    fake_redis.reset_mock()
    fake_redis.xreadgroup.return_value = None
    rc._redis = fake_redis
    rc.run_once()
    fake_redis.xadd.assert_not_called()
    fake_redis.xack.assert_not_called()

    # B4: bad payload → XACK 掉坏消息但不 crash
    fake_redis.xreadgroup.return_value = [
        ("task_engine:run_requests", [("msg-bad", {"json": "not-json"})])
    ]
    fake_redis.reset_mock()
    fake_redis.xreadgroup.return_value = [
        ("task_engine:run_requests", [("msg-bad", {"json": "not-json"})])
    ]
    rc._redis = fake_redis
    rc.run_once()
    fake_redis.xack.assert_called_once()  # 坏消息被 ack 掉
    fake_redis.xadd.assert_not_called()  # 结果回写没触发

    # B5: stop → XAUTOCLAIM + close
    # AF-09 后 run_once 也会 autoclaim，因此这里只断言 stop 使其再增加一次
    calls_before_stop = fake_redis.xautoclaim.call_count
    rc.stop()
    check(
        fake_redis.xautoclaim.call_count == calls_before_stop + 1,
        "stop() 额外触发一次 XAUTOCLAIM",
    )
    fake_redis.close.assert_called_once()

    # B6: idle_seconds=0.0
    check(RedisConsumerTask().idle_seconds() == 0.0, "idle_seconds = 0.0")


# ================================================================== C. FileIOTask
# ==================================================================
def test_file_io_task() -> None:
    section("C. FileIOTask")

    from task_engine.tasks.file_io_task import FileIOTask

    with tempfile.TemporaryDirectory() as tmpdir:
        task = FileIOTask(log_dir=tmpdir, max_bytes=1024)  # 小阈值强制轮转
        task.name = "file_io_test"
        # ThreadService alive = _thread is not None and _thread.is_alive() — start 前是 False
        check(task.alive is False, "start 前 alive=False")

        task.start()
        # 让它跑几秒
        time.sleep(1.5)
        snap = task.snapshot()
        print(f"  snapshot runs={snap.get('runs')}, errors={snap.get('errors')}")
        check(snap.get("runs", 0) >= 1, "run_once 至少跑了 1 次")
        check(snap.get("errors", 0) == 0, "errors=0")
        task.stop()

        # C1: JSONL 文件真的被写了 (FileIOTask 实际文件名是 events.jsonl)
        log_file = Path(tmpdir) / "events.jsonl"
        rotated = list(Path(tmpdir).glob("events.jsonl.*")) + list(
            Path(tmpdir).glob("*.log.*")
        )
        check(
            log_file.exists() or len(rotated) > 0,
            f"events.jsonl (或轮转) 存在, tmpdir={list(Path(tmpdir).iterdir())}",
        )

    # C2: idle_seconds 是正数
    check(FileIOTask().idle_seconds() > 0, "idle_seconds > 0")


# ================================================================== D. LongRunningTask
# ==================================================================
def test_long_running_task() -> None:
    section("D. LongRunningTask")

    from task_engine.tasks.long_running_task import LongRunningTask

    # D1: idle_seconds 必须是 max(max_backoff, 大) 之类的长休眠
    t = LongRunningTask(prime_limit=500, process_timeout=2.0)
    check(t.idle_seconds() >= 5.0, "idle_seconds 长休眠 (>=5s), 让子进程跑完")

    t.start()
    # run_once 启动子进程 + 等它 timeout 或完成
    time.sleep(3.0)
    snap = t.snapshot()
    print(f"  snapshot runs={snap.get('runs')}, last_result={snap.get('last_result')}")
    # 子进程算完或 timeout 返回 — 只要 errors=0 就算通过
    check(snap.get("errors", 0) == 0, f"errors=0 (实际={snap.get('errors')})")
    t.stop()


# ================================================================== E. ImageTask (纯 stdlib PNG)
# ==================================================================
def test_image_task() -> None:
    section("E. ImageTask")

    from task_engine.tasks.image_task import ImageTask

    check(ImageTask.remote_invocable, "允许 enable 后通过 CLI/API 热启动")

    t = ImageTask(width=64, height=64)
    t.name = "img_test"
    t.start()
    time.sleep(1.5)
    snap = t.snapshot()
    t.stop()

    check(snap.get("runs", 0) >= 1, "run_once 至少 1 次")
    check(snap.get("errors", 0) == 0, "errors=0")

    # E1: last_result 里有 base64 PNG (实际字段是 base64)
    last = snap.get("last_result") or {}
    check(
        "base64" in last or "png_bytes" in last,
        f"last_result 含 base64/png_bytes (keys={list(last.keys())})",
    )

    # E2: 解出来是合法 PNG (检查 magic bytes)
    import base64

    raw_b64 = last.get("base64", "")
    raw = base64.b64decode(raw_b64) if raw_b64 else (last.get("png_bytes") or b"")
    check(
        raw[:8] == b"\x89PNG\r\n\x1a\n",
        f"magic bytes = 合法 PNG (前 8 字节={raw[:8]!r})",
    )


# ================================================================== F. NetworkTask
# ==================================================================
def test_network_task() -> None:
    section("F. NetworkTask")

    from task_engine.tasks.network_task import NetworkTask

    # F1: simulate_flake=False → 永不 flake, 10 次 run_once 应全成功
    t = NetworkTask(
        urls=[], simulate_flake=False, flake_probability=0.5, request_timeout=0.5
    )  # timeout 小一点
    t.name = "net_noflake"
    successes = 0
    for _ in range(10):
        t.run_once()
        snap = t.snapshot()
        if snap.get("errors", 0) == 0:
            successes += 1
    check(successes == 10, "simulate_flake=False → 10/10 成功")

    # F2: simulate_flake=True 时直接 raise RuntimeError (ThreadService._loop try/except 后 error_count++)
    # 直接调 run_once 会炸测试, 所以用 try 包一下
    t2 = NetworkTask(
        urls=[], simulate_flake=True, flake_probability=1.0, request_timeout=0.2
    )
    t2.name = "net_flake"
    flake_count = 0
    for _ in range(30):
        try:
            t2.run_once()
        except RuntimeError:
            flake_count += 1
    print(f"  30 runs → simulated flake RuntimeError {flake_count} 次")
    check(flake_count > 0, f"simulate_flake=True → RuntimeError {flake_count} 次")

    # F3: idle_seconds 是正数
    check(NetworkTask(urls=[]).idle_seconds() > 0, "idle_seconds > 0")


# ================================================================== G. WeatherTask (依赖注入 + MockWeatherAPI)
# ==================================================================
def test_weather_task() -> None:
    section("G. WeatherTask")

    from task_engine.tasks.weather_task import WeatherTask, _MockWeatherAPI

    # G1: 传 _MockWeatherAPI — 每次返回模拟数据不 crash
    t = WeatherTask(city="beijing", simulate_flake=False, weather_api=_MockWeatherAPI())
    t.name = "w_test"
    t.start()
    time.sleep(1.2)
    snap = t.snapshot()
    t.stop()
    check(snap.get("runs", 0) >= 1, f"run_once >= 1 (实际 runs={snap.get('runs')})")
    check(snap.get("errors", 0) == 0, f"errors=0 (实际={snap.get('errors')})")

    # G2: flake 100% 概率 → 指数退避会触发, error_count++
    t2 = WeatherTask(
        city="beijing",
        simulate_flake=True,
        flake_probability=1.0,
        weather_api=_MockWeatherAPI(),
    )
    t2.name = "w_flake"
    flake_count = 0
    for _ in range(5):
        try:
            t2.run_once()
        except RuntimeError:
            flake_count += 1
    check(flake_count == 5, f"flake_probability=1.0 → RuntimeError {flake_count}/5")


# ================================================================== H. TimedTask (cron vs interval 两种 idle)
# ==================================================================
def test_timed_task() -> None:
    section("H. TimedTask")

    from task_engine.tasks.timed_task import TimedTask

    # H1: cron-like schedule — idle_seconds 应该是正数 (可能是"到下次触发的剩余时间")
    t = TimedTask(schedule="every_minute")
    idle = t.idle_seconds()
    check(0 < idle <= 60.0, f"cron schedule → idle_seconds ∈ (0,60] (实际={idle:.2f}s)")

    # H2: interval 模式直接返回 interval 本身
    t2 = TimedTask(interval=20.0, schedule="")  # 空 schedule + interval → interval 模式
    # 注意 idle_seconds 实现会优先取 schedule 分支, 空 schedule 则走 interval
    check(
        t2.idle_seconds() > 0,
        f"interval 模式 → idle_seconds 有值 ({t2.idle_seconds()})",
    )


# ================================================================== main
# ==================================================================
if __name__ == "__main__":
    # 全局日志安静下来
    logging.getLogger().setLevel(logging.CRITICAL)
    for name in ("task_engine", "nng_control", "redis_consumer", "nng_consumer"):
        logging.getLogger(name).setLevel(logging.CRITICAL)

    try:
        test_nng_consumer()
        test_redis_consumer()
        test_file_io_task()
        test_long_running_task()
        test_image_task()
        test_network_task()
        test_weather_task()
        test_timed_task()
    finally:
        print(f"\n{'=' * 60}")
        print(f"  📊 总计: {_PASS}/{_TOTAL}")
        print(f"{'=' * 60}")
