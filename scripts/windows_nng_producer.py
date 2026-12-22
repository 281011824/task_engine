"""Windows → Linux NNG 远程任务提交脚本。

在 Windows 开发设备上运行，向 Linux 云端 Consumer 推送 RunRequest。

前置:
  pip install pynng

运行:
  # 1. 先在 Linux 云端启动 NNG Server:
  #    python3 tests/test_transport_cross_platform_server.py
  #    (默认监听 tcp://0.0.0.0:16300 和 tcp://0.0.0.0:16301)
  #
  # 2. 然后在 Windows 上运行本脚本:
  python test_transport_cross_platform_client.py --host 124.221.26.96

  # 3. 或手动连
  python test_transport_cross_platform_client.py --host 124.221.26.96 --pull-port 16300 --pub-port 16301
"""

from __future__ import annotations

import argparse
import json
import sys
import time

import pynng


def main() -> int:
    parser = argparse.ArgumentParser(description="Windows → Linux NNG Producer")
    parser.add_argument(
        "--host", required=True, help="Linux 云端 IP (e.g. 124.221.26.96)"
    )
    parser.add_argument(
        "--pull-port", type=int, default=16300, help="Consumer PULL 端口"
    )
    parser.add_argument(
        "--pub-port", type=int, default=16301, help="Consumer PUB 结果端口"
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="总超时秒数")
    args = parser.parse_args()

    PUSH_URL = f"tcp://{args.host}:{args.pull_port}"
    SUB_URL = f"tcp://{args.host}:{args.pub_port}"

    print("=" * 60)
    print("  Windows → Linux NNG Remote Task Submission")
    print(f"  PUSH to: {PUSH_URL}")
    print(f"  SUB  from: {SUB_URL}")
    print(f"  Timeout: {args.timeout}s")
    print("=" * 60)

    # ① PUSH (发送任务)
    print("\n[1/2] Producer Push0 → Consumer Pull0")
    push = pynng.Push0()
    try:
        push.dial(PUSH_URL, block=True)
    except Exception as e:
        print(f"  FAIL — Cannot connect to {PUSH_URL}: {e}")
        print("  提示: 请确认 Linux 云端 NNG Server 已启动, 且防火墙开放 16300 端口")
        return 1
    print(f"  OK: Push0 dial {PUSH_URL}")

    # ② SUB (接收结果)
    print("\n[2/2] Producer Sub0 ← Consumer Pub0")
    sub = pynng.Sub0()
    sub.subscribe("")
    sub.recv_timeout = 5000
    try:
        sub.dial(SUB_URL, block=True)
    except Exception as e:
        print(f"  FAIL — Cannot connect to {SUB_URL}: {e}")
        print("  提示: 请确认 Linux 云端 NNG Server 已启动, 且防火墙开放 16301 端口")
        return 1
    print(f"  OK: Sub0 dial {SUB_URL}")
    time.sleep(0.5)  # 等 PUB/SUB 订阅完成

    # 发送 RunRequests（4 个测试用例）
    test_cases = [
        # (description, class_path, kwargs, request_id, expected_status)
        (
            "CounterTask 基础执行",
            "task_engine.tasks.counter_task.CounterTask",
            {"counter_name": "win-remote-1"},
            "win-001",
            "done",
        ),
        (
            "TimedTask interval 模式",
            "task_engine.tasks.timed_task.TimedTask",
            {"interval": 0.1, "label": "win-pulse"},
            "win-002",
            "done",
        ),
        (
            "LongRunningTask 找素数 (CPU 密集)",
            "task_engine.tasks.long_running_task.LongRunningTask",
            {"prime_limit": 20000, "process_timeout": 10},
            "win-003",
            "done",
        ),
        (
            "未知类 → ClassNotFound (异常)",
            "nonexistent.module.BadClass",
            {},
            "win-004",
            "error",
        ),
    ]

    total_sent = 0
    total_passed = 0
    results = []

    start_ts = time.time()
    for desc, cls_path, kwargs, req_id, expected in test_cases:
        print(f"\n  SEND: {desc}")
        payload = json.dumps(
            {
                "class": cls_path,
                "kwargs": kwargs,
                "request_id": req_id,
            },
            ensure_ascii=False,
        )
        try:
            push.send(payload.encode())
            total_sent += 1
            print(f"    sent → {req_id}")
        except Exception as e:
            print(f"    FAIL send: {e}")
            results.append({"request_id": req_id, "passed": False, "error": str(e)})
            continue

        # 等结果
        try:
            raw = sub.recv()
            result_dict = json.loads(raw.decode("utf-8"))
            got_status = result_dict.get("status")
            passed = got_status == expected
            if not passed:
                # 未知类预期 ClassNotFound
                if (
                    expected == "error"
                    and result_dict.get("error_type") == "ClassNotFound"
                ):
                    passed = True
            total_passed += 1 if passed else 0
            results.append(
                {
                    "request_id": req_id,
                    "passed": passed,
                    "expected": expected,
                    "got_status": got_status,
                    "error_type": result_dict.get("error_type"),
                }
            )
            mark = "✓" if passed else "✗"
            print(f"    {mark} status={got_status} (expected {expected})")
        except TimeoutError:
            print("    ✗ TIMEOUT — 未收到结果")
            results.append({"request_id": req_id, "passed": False, "error": "timeout"})
        except Exception as e:
            print(f"    ✗ recv error: {e}")
            results.append({"request_id": req_id, "passed": False, "error": str(e)})

        if time.time() - start_ts > args.timeout:
            print(f"\n  [timeout] 已超过 {args.timeout}s, 停止发送")
            break

    # 汇总
    elapsed = time.time() - start_ts
    print(f"\n{'=' * 60}")
    print(f"  Cross-Platform NNG Result: {total_passed}/{total_sent} PASS")
    print(f"  Elapsed: {elapsed:.1f}s")
    print(f"{'=' * 60}")
    for r in results:
        mark = "✓" if r["passed"] else "✗"
        print(
            f"  {mark} {r['request_id']}: {json.dumps({k: v for k, v in r.items() if k != 'passed'}, ensure_ascii=False)}"
        )

    return 0 if total_passed == total_sent else 1


if __name__ == "__main__":
    sys.exit(main())
