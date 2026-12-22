"""跨平台 NNG Consumer — 后台常驻，接受 Windows Producer 的远程任务提交。

启动后监听 tcp://0.0.0.0:16300 (PULL) 和 tcp://0.0.0.0:16301 (PUB result)。

运行:
  python3 tests/test_transport_cross_platform_server.py

端口:
  16300 = PULL (任务入口)
  16301 = PUB  (结果回传 — Windows Producer 订阅)
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pynng

_PKG_ROOT = Path(__file__).resolve().parent.parent.parent
if str(_PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(_PKG_ROOT))

from task_engine.network.transport import RunRequest, dispatch  # noqa: E402

PULL_PORT = 16300
PUB_PORT = 16301


def main() -> int:
    PULL_URL = f"tcp://0.0.0.0:{PULL_PORT}"
    PUB_URL = f"tcp://0.0.0.0:{PUB_PORT}"

    print("=" * 60)
    print("  task_engine Cross-Platform NNG Server")
    print(f"  PULL (task entry): {PULL_URL}")
    print(f"  PUB  (result back): {PUB_URL}")
    print("  Press Ctrl+C to stop")
    print("=" * 60)

    # 1. PULL (接收任务)
    pull = pynng.Pull0()
    pull.listen(PULL_URL)
    pull.recv_timeout = 3000

    # 2. PUB (回传结果)
    pub = pynng.Pub0()
    pub.listen(PUB_URL)

    total_processed = 0
    start_ts = time.time()

    try:
        while True:
            try:
                raw = pull.recv()  # recv_timeout 属性已设置
            except TimeoutError:
                continue  # ← 超时常见，不退出
            except Exception as e:
                print(f"  [recv warn] {e}")
                continue
            except KeyboardInterrupt:
                print("\n[Ctrl+C] shutting down...")
                break

            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception as e:
                print(f"  bad payload: {e}")
                continue

            req = RunRequest.from_dict(payload)
            print(
                f"\n[{total_processed + 1}] RECV: {req.class_path} (req_id={req.request_id})"
            )

            result = dispatch(req)
            total_processed += 1

            # PUB 回传
            result_json = json.dumps(result.to_dict(), ensure_ascii=False).encode(
                "utf-8"
            )
            pub.send(result_json)
            print(f"      SEND back: status={result.status}")

    except Exception as e:
        print(f"\nFATAL: {e}")
    finally:
        uptime = time.time() - start_ts
        print(f"\n{'=' * 60}")
        print(f"  DONE — processed {total_processed} messages in {uptime:.0f}s")
        print(f"{'=' * 60}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
