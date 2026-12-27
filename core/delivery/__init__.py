"""持久投递台账与 outbox 中继。

本包只提供机制：稳定键、状态机、崩溃可恢复。幂等键语义、是否重发、
保留策略全部由调用方（业务模块）决定，详见 docs/financial-production-guidance.md §8。
"""

from task_engine.core.delivery.inbox_guard import InboxBusy, InboxGuard, InboxRun
from task_engine.core.delivery.journal import (
    INBOX_STATES,
    OUTBOX_STATES,
    CommitTicket,
    DeliveryJournal,
    InboxOutcome,
)
from task_engine.core.delivery.relay import OutboxRelay

__all__ = [
    "CommitTicket",
    "DeliveryJournal",
    "InboxBusy",
    "InboxGuard",
    "InboxOutcome",
    "InboxRun",
    "INBOX_STATES",
    "OUTBOX_STATES",
    "OutboxRelay",
]
