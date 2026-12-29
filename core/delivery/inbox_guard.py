"""消费侧去重契约：NNG 入口、消息订阅与 Redis 消费者共用同一套 inbox 语义。

为什么要有这一层：`DeliveryJournal` 只提供 begin/complete/fail 三个原子动作，
各入口自己拼流程就会拼出差异——Redis 消费者先落「已应用」再写结果，NNG 入口
直接 dispatch，订阅链路则完全没有去重。差异意味着同一条消息在 A 入口只执行
一次、在 B 入口执行两次，M-P0-03 要消灭的正是这种不一致。

这里把「一次且仅一次副作用」收口成 :meth:`InboxGuard.run`：

* ``applied`` → 不执行，返回已存结果快照（重放）；
* ``in_flight`` → 抛 :class:`InboxBusy`，调用方不得执行、不得确认；
* ``new`` → 执行；失败先记 ``failed`` 释放租约，再原样抛出（不吞异常）；
* 未配置台账 → 直接执行，``replayed=False``（旧行为，调用方须显式接受）。

``None`` 结果会被归一成 ``{"ok": True}``：台账里 ``NULL`` 表示「没有结果快照」，
必须是「已应用但快照丢失」的显式错误信号，不能被一个合法的 null 结果冒充。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from task_engine.core.delivery.journal import DeliveryJournal, InboxOutcome

logger = logging.getLogger(__name__)


class InboxBusy(RuntimeError):
    """另一个处理者仍持有租约：调用方不得执行副作用，也不得确认消息。"""


@dataclass(frozen=True)
class InboxRun:
    """一次消费的结果：``result`` 为本次值或重放的快照，``replayed`` 表示未执行。"""

    result: Any
    replayed: bool


def snapshot(result: Any) -> Any:
    """把非 None 结果原样保存；None 归一成 ``{"ok": True}``（见模块注释）。"""
    return {"ok": True} if result is None else result


class InboxGuard:
    """消息消费侧去重守卫：基于台账 begin/complete 租约避免重复副作用。"""

    def __init__(
        self, journal: DeliveryJournal | None, *, lease_seconds: float = 300.0
    ) -> None:
        if lease_seconds <= 0:
            raise ValueError(f"lease_seconds must be > 0, got {lease_seconds}")
        self._journal = journal
        self._lease = float(lease_seconds)

    @property
    def enabled(self) -> bool:
        return self._journal is not None

    @staticmethod
    def key(topic: str, message_id: str) -> str:
        return f"{topic}:{message_id}"

    def run(self, message_id: str, topic: str, apply: Callable[[], Any]) -> InboxRun:
        """按 inbox 状态决定「执行一次」还是「重放结果」。"""
        journal = self._journal
        if journal is None:
            # 未启用台账：没有去重能力，也不假装有（调用方须显式接受该语义）
            return InboxRun(apply(), False)
        if not message_id:
            raise ValueError("message_id is required for inbox dedupe")
        if not topic:
            raise ValueError("topic is required for inbox dedupe")

        key = self.key(topic, message_id)
        outcome: InboxOutcome = journal.begin_inbox(key, topic)
        if outcome == "in_flight":
            raise InboxBusy(key)
        if outcome == "applied":
            stored = journal.inbox_result(key)
            if stored is None:
                raise ValueError(f"inbox {key} is applied but holds no result snapshot")
            return InboxRun(stored, True)

        try:
            result = apply()
        except BaseException as exc:
            # 先记失败释放租约，再抛原始异常；记账失败不得掩盖真正的业务错误
            try:
                journal.fail_inbox(key, f"{type(exc).__name__}: {exc}")
            except Exception as record_exc:  # noqa: BLE001 - 只能记日志
                logger.error("inbox fail record for %s failed: %s", key, record_exc)
            raise
        journal.complete_inbox(key, snapshot(result))
        return InboxRun(result, False)

    def close(self) -> None:
        if self._journal is not None:
            self._journal.close()
            self._journal = None
