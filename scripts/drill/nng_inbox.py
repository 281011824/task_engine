#!/usr/bin/env python3
"""M-P0-03 演练：NNG 任务入口共用 inbox 后，重复投递只执行一次副作用。

为什么必须用真实 socket：PULL 的「同一条消息被生产者重发」是传输层行为，
用假 socket 演练等于只测了自己写的分支。这里起真实 pynng PULL/PUSH，
任务副作用是往文件追加一行（可跨进程观察），不看内存计数。

场景：
  1. 同一 request_id 连发两次 → 副作用 1 次，第二次重放结果；
  2. 换 request_id 再发一次 → 副作用 2 次（去重不能误杀正常消息）；
  3. 缺 request_id → 拒绝（无法去重就不执行，不静默降级）；
  4. 另一消费者持租约（in_flight）→ 不执行、状态为 skipped。

用法：
    python task_engine/scripts/drill/nng_inbox.py \
        --output task_io_logs/drill/nng_inbox.json
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.delivery.journal import DeliveryJournal  # noqa: E402
from task_engine.tasks.nng_consumer import NngConsumerTask  # noqa: E402

TASK_SOURCE = '''
"""演练用副作用任务：每执行一次往文件追加一行（跨进程可观察）。"""

from __future__ import annotations

import time

from task_engine import ThreadService


class SideEffectTask(ThreadService):
    name = "drill_side_effect"
    remote_invocable = True

    def __init__(self, *, path: str = "", tag: str = "", **kwargs):
        super().__init__(**kwargs)
        self.path = path
        self.tag = tag

    def run_once(self):
        with open(self.path, "a", encoding="utf-8") as handle:
            handle.write(f"{self.tag},{time.time():.6f}\\n")
        self.last_result = {"tag": self.tag, "path": self.path}
'''


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _result_dict(consumer: NngConsumerTask) -> dict[str, Any]:
    result = consumer.last_result
    if not isinstance(result, dict):
        raise RuntimeError(
            f"consumer.last_result is not a dict: {type(result).__name__}"
        )
    return result


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", default="task_io_logs/drill/nng_inbox.json")
    parser.add_argument("--dir", default="task_io_logs/drill/nng_inbox")
    args = parser.parse_args()

    work = Path(args.dir)
    work.mkdir(parents=True, exist_ok=True)
    (work / "drill_sideeffect_task.py").write_text(TASK_SOURCE, encoding="utf-8")
    for stale in (work / "inbox.db", work / "effects.log"):
        if stale.exists():
            stale.unlink()
    sys.path.insert(0, str(work))

    import pynng  # 真实 NNG 传输

    effects = work / "effects.log"
    port = _free_port()
    bind_url = f"tcp://127.0.0.1:{port}"

    consumer = NngConsumerTask(
        bind_url=bind_url,
        journal_path=str(work / "inbox.db"),
        inbox_topic="nng.tasks",
    )
    consumer.logger.setLevel("ERROR")  # 演练只保留结论，避免刷屏

    output: dict[str, Any] = {
        "generated_at": time.time(),
        "scenario": "nng_inbox",
        "config": {
            "bind_url": bind_url,
            "inbox_topic": "nng.tasks",
            "transport": "pynng",
        },
        "scenarios": {},
        "all_passed": False,
    }

    def push(sock, request_id: str | None) -> None:
        payload = {
            "class": "drill_sideeffect_task.SideEffectTask",
            "kwargs": {"path": str(effects), "tag": request_id or "no-id"},
        }
        if request_id is not None:
            payload["request_id"] = request_id
        sock.send(json.dumps(payload).encode("utf-8"))

    try:
        with pynng.Push0() as pusher:
            pusher.dial(bind_url)
            time.sleep(0.2)  # 等 PULL/PUSH 握手完成

            # 场景 1：同一 request_id 两次
            push(pusher, "req-dup")
            consumer.run_once()
            first = _result_dict(consumer)
            push(pusher, "req-dup")
            consumer.run_once()
            second = _result_dict(consumer)
            after_dup = len(_lines(effects))

            # 场景 2：另一条正常消息
            push(pusher, "req-new")
            consumer.run_once()
            after_new = len(_lines(effects))

            # 场景 3：缺 request_id
            push(pusher, None)
            consumer.run_once()
            missing = _result_dict(consumer)
            after_missing = len(_lines(effects))

            # 场景 4：另一消费者持租约
            holder = DeliveryJournal(str(work / "inbox.db"))
            holder.begin_inbox("nng.tasks:req-busy", "nng.tasks")
            push(pusher, "req-busy")
            consumer.run_once()
            busy = _result_dict(consumer)
            after_busy = len(_lines(effects))
            holder.close()

        output["scenarios"] = {
            "duplicate": {
                "executed": after_dup,
                "first_replayed": first.get("replayed"),
                "second_replayed": second.get("replayed"),
                "passed": after_dup == 1
                and first.get("replayed") is False
                and second.get("replayed") is True,
            },
            "distinct_id": {
                "executed": after_new,
                "passed": after_new == 2,
            },
            "missing_request_id": {
                "executed": after_missing,
                "status": missing.get("last_status"),
                "error": missing.get("last_error"),
                "passed": after_missing == 2
                and missing.get("last_error") == "MissingRequestId",
            },
            "leased_by_other": {
                "executed": after_busy,
                "status": busy.get("last_status"),
                "passed": after_busy == 2 and busy.get("last_status") == "skipped",
            },
        }
        output["replay_count"] = consumer._replayed
        output["rejected_no_id"] = consumer._rejected_no_id
        output["all_passed"] = all(
            item["passed"] for item in output["scenarios"].values()
        )
        for name, item in output["scenarios"].items():
            print(f"  {name}: {'PASS' if item['passed'] else 'FAIL'} {item}")
    finally:
        consumer.stop()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
