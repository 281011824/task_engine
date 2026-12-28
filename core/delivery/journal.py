"""持久投递台账：业务意图（outbox）与消费去重（inbox）。

为什么独立于 ``core/job_queue.py``：job queue 管的是「任务执行的租约与重试」，
它不能代替业务幂等台账。这里只做三件事：

1. 用调用方给的稳定键登记业务意图，同键不会产生第二行；
2. 把「已决定、未发布」的意图留在 outbox，崩溃后按**同一个** ``message_id`` 重发；
3. 用 ``message_id`` 记录「已应用」结果，重投时跳过副作用并复用结果。

语义仍是 at-least-once（见 docs/financial-production-guidance.md §8）：

- 发布成功到标记 ``sent`` 之间崩溃，会用同一 ``message_id`` 再发一次；
- 因此消费侧必须用 inbox（或下游自身幂等键）挡住重复应用；
- 本模块不定义幂等键语义，也不承诺 exactly-once。

durability：本台账默认 ``synchronous=FULL``，宁可牺牲写入吞吐，也不接受
「已确认、掉电后意图消失」。这与 ``job_queue`` 的 NORMAL 是有意不同的取舍。

分组提交（PERF-P1-02 方案 A）：``group_commit_window_ms > 0`` 时，同一窗口内
的多条写共用一次 commit（一次 fsync），但**每条写仍单独执行**，并且调用方只有
等到自己的 commit 落盘才继续 —— 「副作用执行前先落 begin」的顺序不变，批内
任何一条失败都整批回滚并把异常抛给批内全部等待者（INV-22 fail-closed）。
默认 0 表示关闭，行为与旧版逐条提交完全一致。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final, Literal, TypeVar

from task_engine.core.storage_guard import open_guarded_sqlite

log = logging.getLogger(__name__)

OUTBOX_STATES: Final[tuple[str, ...]] = ("pending", "sent", "dead", "failed")
INBOX_STATES: Final[tuple[str, ...]] = ("processing", "applied", "failed")
InboxOutcome = Literal["new", "applied", "in_flight"]

_MAX_ERROR_CHARS: Final = 2_000
_MAX_BACKOFF_SECONDS: Final = 30.0
_MAX_BATCH: Final = 500
_DEFAULT_GROUP_COMMIT_MAX_BATCH: Final = 256
# 单条写最多等这么久拿到自己的 commit 结果；flusher 挂死时不允许调用方无限挂起。
_FLUSH_TIMEOUT_SECONDS: Final = 30.0

T = TypeVar("T")


class _CommitWaiter:
    """一次写操作的提交凭据：commit 落盘（或整批回滚）后由 flusher 唤醒。"""

    __slots__ = ("error", "event")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.error: BaseException | None = None


class CommitTicket:
    """延迟提交的凭据：``wait()`` 之前不得把这次写当成已持久化。

    只有 ``complete_inbox_deferred`` 会返回未完成的凭据；其它写方法在返回前
    已经 ``wait()`` 过。用于「跨消息提交流水线」：把上一条消息的 complete 与
    下一条消息的 begin 合并成一次 commit，但顺序仍是「begin 落盘在前、complete
    落盘后才允许 ACK」。
    """

    __slots__ = ("_waiter",)

    def __init__(self, waiter: _CommitWaiter | None = None) -> None:
        self._waiter = waiter

    @property
    def settled(self) -> bool:
        return self._waiter is None or self._waiter.event.is_set()

    def wait(self, timeout: float = _FLUSH_TIMEOUT_SECONDS) -> None:
        waiter = self._waiter
        if waiter is None:
            return
        if not waiter.event.wait(timeout):
            raise sqlite3.OperationalError(
                "group commit did not flush within "
                f"{timeout:.0f}s; journal state is unconfirmed"
            )
        if waiter.error is not None:
            raise waiter.error


_SETTLED = CommitTicket()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS delivery_outbox (
    message_id      TEXT PRIMARY KEY,
    topic           TEXT NOT NULL,
    payload_json    TEXT NOT NULL,
    state           TEXT NOT NULL,
    attempts        INTEGER NOT NULL DEFAULT 0,
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL,
    next_attempt_at REAL NOT NULL,
    sent_at         REAL,
    last_error      TEXT
);
CREATE INDEX IF NOT EXISTS idx_delivery_outbox_pending
    ON delivery_outbox (state, next_attempt_at, created_at);
CREATE INDEX IF NOT EXISTS idx_delivery_outbox_created
    ON delivery_outbox (created_at);
CREATE TABLE IF NOT EXISTS delivery_inbox (
    message_id    TEXT PRIMARY KEY,
    topic         TEXT NOT NULL,
    state         TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    updated_at    REAL NOT NULL,
    claimed_until REAL,
    result_json   TEXT,
    last_error    TEXT
);
CREATE INDEX IF NOT EXISTS idx_delivery_inbox_state
    ON delivery_inbox (state, updated_at);
"""


def _dumps(value: Any) -> str:
    """序列化必须是可逆的 JSON：不可序列化就直接失败，不做字符串化兜底。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"delivery payload is not JSON-serializable: {exc}") from exc


def _loads(text: str | None, *, message_id: str) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"delivery record {message_id} holds invalid JSON: {exc}"
        ) from exc


def _require_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


class DeliveryJournal:
    """SQLite 持久台账；所有方法线程安全，遵守单进程单写者约束。"""

    def __init__(
        self,
        path: str | Path,
        *,
        max_attempts: int = 10,
        inbox_lease_seconds: float = 300.0,
        group_commit_window_ms: float = 0.0,
        group_commit_max_batch: int = _DEFAULT_GROUP_COMMIT_MAX_BATCH,
    ) -> None:
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise ValueError(f"max_attempts must be an int, got {max_attempts!r}")
        if max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")
        if inbox_lease_seconds <= 0:
            raise ValueError(
                f"inbox_lease_seconds must be > 0, got {inbox_lease_seconds}"
            )
        if isinstance(group_commit_window_ms, bool) or not isinstance(
            group_commit_window_ms, (int, float)
        ):
            raise ValueError(
                f"group_commit_window_ms must be a number, got {group_commit_window_ms!r}"
            )
        if group_commit_window_ms < 0:
            raise ValueError(
                f"group_commit_window_ms must be >= 0, got {group_commit_window_ms}"
            )
        if isinstance(group_commit_max_batch, bool) or not isinstance(
            group_commit_max_batch, int
        ):
            raise ValueError(
                f"group_commit_max_batch must be an int, got {group_commit_max_batch!r}"
            )
        if group_commit_max_batch < 1:
            raise ValueError(
                f"group_commit_max_batch must be >= 1, got {group_commit_max_batch}"
            )
        self._path = str(Path(path).expanduser().resolve())
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._max_attempts = max_attempts
        self._lease = float(inbox_lease_seconds)
        self._lock = threading.RLock()
        # 分组提交（PERF-P1-02 方案 A）：只合并 commit，不合并语句。
        self._batch_window = float(group_commit_window_ms) / 1000.0
        self._batch_max = int(group_commit_max_batch)
        self._commit_cv = threading.Condition(self._lock)
        self._txn_open = False
        self._commit_waiters: list[_CommitWaiter] = []
        self._flush_now = False
        self._closing = False
        self._flusher: threading.Thread | None = None
        self._commits = 0
        self._batched_writes = 0
        self._conn, self._storage_guard = open_guarded_sqlite(self._path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            # 资金决策台账不接受「最近提交的意图掉电丢失」，因此不用 job_queue 的 NORMAL
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)
        if self._batch_window > 0:
            self._flusher = threading.Thread(
                target=self._flusher_loop,
                name="delivery-journal-flusher",
                daemon=True,
            )
            self._flusher.start()

    # ------------------------------------------------------------ 分组提交
    def _write(
        self,
        work: Callable[[sqlite3.Connection], tuple[T, bool]],
        *,
        immediate: bool = False,
    ) -> T:
        """执行一次写，并保证返回时其 commit 已落盘。

        ``work`` 返回 ``(结果, 是否真的写了数据)``。未开分组提交时一次写一次
        commit（与旧行为一致）；开启后同一窗口内的多条写共用一次 commit，
        但每条写仍然**单独执行**，且调用方只有等到 commit 返回才继续 ——
        「副作用执行前先落 begin」的顺序不因分组而改变（INV-20/22）。
        """
        result, ticket = self._enqueue(work, immediate=immediate)
        ticket.wait()
        return result

    def _enqueue(
        self,
        work: Callable[[sqlite3.Connection], tuple[T, bool]],
        *,
        immediate: bool = False,
    ) -> tuple[T, CommitTicket]:
        """执行写语句但不强制等待提交；返回 ``(结果, 提交凭据)``。"""
        if self._batch_window <= 0:
            with self._lock:
                if not immediate:
                    with self._conn:
                        result, wrote = work(self._conn)
                    if wrote:
                        self._batched_writes += 1
                        self._commits += 1
                    return result, _SETTLED
                self._conn.execute("BEGIN IMMEDIATE")
                try:
                    result, wrote = work(self._conn)
                    self._conn.commit()
                except BaseException:
                    self._conn.rollback()
                    raise
                if wrote:
                    self._batched_writes += 1
                    self._commits += 1
                return result, _SETTLED

        waiter = _CommitWaiter()
        with self._commit_cv:
            if self._closing:
                raise sqlite3.ProgrammingError("delivery journal is closed")
            opened = False
            if not self._txn_open:
                self._conn.execute("BEGIN IMMEDIATE")
                self._txn_open = True
                opened = True
            try:
                result, wrote = work(self._conn)
            except BaseException as exc:
                self._abort_locked(exc)
                raise
            if not wrote:
                # 只读路径（如 inbox 已被应用）：不占住事务，也不排队等 commit
                if opened:
                    self._conn.rollback()
                    self._txn_open = False
                return result, _SETTLED
            self._commit_waiters.append(waiter)
            self._batched_writes += 1
            self._commit_cv.notify()
        return result, CommitTicket(waiter)

    def _abort_locked(self, exc: BaseException) -> None:
        """语句失败：整批回滚，同批其他等待者显式失败（绝不假装提交成功）。"""
        waiters = self._commit_waiters
        self._commit_waiters = []
        try:
            if self._conn.in_transaction:
                self._conn.rollback()
        except sqlite3.Error:
            log.exception("delivery journal: rollback after write failure failed")
        finally:
            self._txn_open = False
        for waiter in waiters:
            waiter.error = sqlite3.OperationalError(
                f"group commit rolled back after {type(exc).__name__}: {exc}"
            )
            waiter.event.set()

    def _commit_locked(self, batch: list[_CommitWaiter]) -> None:
        """在持锁状态下提交一个批次，并把结果广播给批内等待者。"""
        error: sqlite3.Error | None = None
        try:
            self._conn.commit()
            self._commits += 1
        except sqlite3.Error as exc:
            log.error(
                "delivery journal: group commit of %d writes rolled back: %s",
                len(batch),
                exc,
            )
            try:
                self._conn.rollback()
            except sqlite3.Error:
                log.exception("delivery journal: rollback after commit failure failed")
            error = sqlite3.OperationalError(f"group commit failed: {exc}")
        finally:
            self._txn_open = False
        for waiter in batch:
            waiter.error = (
                None if error is None else sqlite3.OperationalError(str(error))
            )
            waiter.event.set()
        self._commit_cv.notify_all()

    def _flusher_loop(self) -> None:
        """聚合窗口到期、批量满、显式 flush 或 close 时提交一次。"""
        while True:
            with self._commit_cv:
                while not self._commit_waiters and not self._closing:
                    self._commit_cv.wait()
                if not self._commit_waiters:
                    self._commit_cv.notify_all()
                    return  # closing 且已无待提交
                deadline = time.monotonic() + self._batch_window
                while (
                    not self._closing
                    and not self._flush_now
                    and len(self._commit_waiters) < self._batch_max
                ):
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._commit_cv.wait(remaining)
                batch = self._commit_waiters
                self._commit_waiters = []
                self._flush_now = False
                self._commit_locked(batch)

    def flush(self, timeout: float = _FLUSH_TIMEOUT_SECONDS) -> bool:
        """立刻提交排队中的写；返回是否在超时前完成（未开分组提交时恒为 True）。"""
        if self._batch_window <= 0:
            return True
        deadline = time.monotonic() + timeout
        with self._commit_cv:
            self._flush_now = True
            self._commit_cv.notify_all()
            while self._txn_open:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._commit_cv.wait(remaining)
        return True

    # ------------------------------------------------------------ 生产者侧
    def record_intent(
        self,
        message_id: str,
        topic: str,
        payload: dict[str, Any],
        *,
        now: float | None = None,
    ) -> bool:
        """登记业务意图；新键返回 True，已存在返回 False 且不覆盖原状态与正文。"""
        _require_text(message_id, "message_id")
        _require_text(topic, "topic")
        if not isinstance(payload, dict):
            raise TypeError("payload must be a dict")
        stamp = time.time() if now is None else float(now)
        body = _dumps(payload)

        def work(conn: sqlite3.Connection) -> tuple[tuple[bool, str | None], bool]:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO delivery_outbox
                    (message_id, topic, payload_json, state, attempts,
                     created_at, updated_at, next_attempt_at)
                VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)
                """,
                (message_id, topic, body, stamp, stamp, stamp),
            )
            if cursor.rowcount > 0:
                return (True, None), True
            row = conn.execute(
                "SELECT topic FROM delivery_outbox WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            return (False, None if row is None else str(row["topic"])), False

        created, existing_topic = self._write(work)
        if existing_topic is not None and existing_topic != topic:
            log.warning(
                "delivery intent %s already registered on topic %s (got %s)",
                message_id,
                existing_topic,
                topic,
            )
        return created

    def intent(self, message_id: str) -> dict[str, Any] | None:
        """读取意图快照；不存在返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM delivery_outbox WHERE message_id = ?", (message_id,)
            ).fetchone()
        if row is None:
            return None
        return {
            "message_id": row["message_id"],
            "topic": row["topic"],
            "payload": _loads(row["payload_json"], message_id=row["message_id"]),
            "state": row["state"],
            "attempts": int(row["attempts"]),
            "created_at": float(row["created_at"]),
            "updated_at": float(row["updated_at"]),
            "sent_at": None if row["sent_at"] is None else float(row["sent_at"]),
            "last_error": row["last_error"] or "",
        }

    def pending_intents(
        self, limit: int = 50, *, now: float | None = None
    ) -> list[dict[str, Any]]:
        """到期可发布的待发意图，按登记顺序返回；不改变状态。"""
        if not 1 <= limit <= _MAX_BATCH:
            raise ValueError(f"limit must be in [1, {_MAX_BATCH}], got {limit}")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM delivery_outbox
                 WHERE state = 'pending' AND next_attempt_at <= ?
                 ORDER BY created_at, message_id
                 LIMIT ?
                """,
                (stamp, limit),
            ).fetchall()
        return [
            {
                "message_id": row["message_id"],
                "topic": row["topic"],
                "payload": _loads(row["payload_json"], message_id=row["message_id"]),
                "attempts": int(row["attempts"]),
            }
            for row in rows
        ]

    def mark_sent(self, message_id: str, *, now: float | None = None) -> bool:
        """发布已被通路接受；仅 pending 可转 sent，重复调用不会复活旧记录。"""
        stamp = time.time() if now is None else float(now)

        def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
            cursor = conn.execute(
                """
                UPDATE delivery_outbox
                   SET state = 'sent', attempts = attempts + 1,
                       updated_at = ?, sent_at = ?, next_attempt_at = ?,
                       last_error = NULL
                 WHERE message_id = ? AND state = 'pending'
                """,
                (stamp, stamp, stamp, message_id),
            )
            return cursor.rowcount > 0, cursor.rowcount > 0

        return self._write(work)

    def mark_failed(
        self,
        message_id: str,
        error: str,
        *,
        retryable: bool = True,
        now: float | None = None,
    ) -> str | None:
        """记录失败并返回新状态；记录不存在或已发送时返回 None。

        ``retryable=True``：未超次数回 ``pending`` 并退避，超过次数进 ``dead``；
        ``retryable=False``：直接进 ``failed``，不自动重试，只能显式复位。
        两条路径都保留 ``attempts`` 与 ``last_error``，失败必须可见。
        """
        stamp = time.time() if now is None else float(now)
        text = (error or "unknown error")[:_MAX_ERROR_CHARS]

        def work(conn: sqlite3.Connection) -> tuple[str | None, bool]:
            row = conn.execute(
                "SELECT state, attempts FROM delivery_outbox WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None or row["state"] == "sent":
                return None, False
            attempts = int(row["attempts"]) + 1
            if not retryable:
                state, next_at = "failed", stamp
            elif attempts >= self._max_attempts:
                state, next_at = "dead", stamp
            else:
                state = "pending"
                next_at = stamp + min(2 ** (attempts - 1), _MAX_BACKOFF_SECONDS)
            conn.execute(
                """
                UPDATE delivery_outbox
                   SET state = ?, attempts = ?, updated_at = ?,
                       next_attempt_at = ?, last_error = ?
                 WHERE message_id = ?
                """,
                (state, attempts, stamp, next_at, text, message_id),
            )
            return state, True

        return self._write(work, immediate=True)

    def reset_for_retry(self, message_id: str, *, now: float | None = None) -> bool:
        """把 failed/dead 意图显式复位成 pending；sent 与 pending 保持不变。"""
        stamp = time.time() if now is None else float(now)

        def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
            cursor = conn.execute(
                """
                UPDATE delivery_outbox
                   SET state = 'pending', attempts = 0, updated_at = ?,
                       next_attempt_at = ?, last_error = NULL
                 WHERE message_id = ? AND state IN ('failed', 'dead')
                """,
                (stamp, stamp, message_id),
            )
            return cursor.rowcount > 0, cursor.rowcount > 0

        return self._write(work)

    def fail_stale_pending(self, reason: str, *, topic: str | None = None) -> int:
        """把遗留的 pending 意图标为 failed（不自动重放），返回处理条数。

        重启后是否重发未发布意图属于业务决策：机制层只负责让它可见、
        可被显式复位，绝不代替业务自动补发。
        """
        text = (reason or "stale pending intent")[:_MAX_ERROR_CHARS]
        stamp = time.time()
        sql = (
            "UPDATE delivery_outbox SET state = 'failed', updated_at = ?, "
            "last_error = ? WHERE state = 'pending'"
        )
        params: list[Any] = [stamp, text]
        if topic is not None:
            sql += " AND topic = ?"
            params.append(topic)

        def work(conn: sqlite3.Connection) -> tuple[int, bool]:
            cursor = conn.execute(sql, params)
            return cursor.rowcount, cursor.rowcount > 0

        count = self._write(work)
        if count:
            log.warning(
                "delivery: %d stale pending intent(s) marked failed: %s", count, text
            )
        return count

    def outbox_counts(self) -> dict[str, int]:
        """按状态统计意图数；未出现的状态补 0，便于导出固定族指标。"""
        result = dict.fromkeys(OUTBOX_STATES, 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM delivery_outbox GROUP BY state"
            ).fetchall()
        for row in rows:
            result[str(row["state"])] = int(row["n"])
        return result

    def prune_sent(self, before: float) -> int:
        """显式清理 ``sent_at < before`` 的已发记录；不提供自动裁剪策略。"""

        def work(conn: sqlite3.Connection) -> tuple[int, bool]:
            cursor = conn.execute(
                "DELETE FROM delivery_outbox "
                "WHERE state = 'sent' AND sent_at IS NOT NULL AND sent_at < ?",
                (float(before),),
            )
            return cursor.rowcount, cursor.rowcount > 0

        return self._write(work)

    # ------------------------------------------------------------ 消费侧
    def begin_inbox(
        self, message_id: str, topic: str, *, now: float | None = None
    ) -> InboxOutcome:
        """申请应用一条消息。

        ``new`` 表示调用方应执行副作用；``applied`` 表示已应用过，必须跳过并
        复用 ``inbox_result``；``in_flight`` 表示另一个处理者租约未过期，调用方
        不得并发应用（应稍后重投，且不得 ACK）。
        """
        _require_text(message_id, "message_id")
        _require_text(topic, "topic")
        stamp = time.time() if now is None else float(now)
        deadline = stamp + self._lease

        def work(conn: sqlite3.Connection) -> tuple[InboxOutcome, bool]:
            row = conn.execute(
                "SELECT state, claimed_until FROM delivery_inbox WHERE message_id = ?",
                (message_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO delivery_inbox
                        (message_id, topic, state, attempts,
                         first_seen_at, updated_at, claimed_until)
                    VALUES (?, ?, 'processing', 1, ?, ?, ?)
                    """,
                    (message_id, topic, stamp, stamp, deadline),
                )
                return "new", True
            if row["state"] == "applied":
                return "applied", False
            if (
                row["state"] == "processing"
                and row["claimed_until"] is not None
                and float(row["claimed_until"]) > stamp
            ):
                return "in_flight", False
            # failed 或 processing 租约过期（上一个处理者崩溃）→ 允许重试
            conn.execute(
                """
                UPDATE delivery_inbox
                   SET state = 'processing', topic = ?, attempts = attempts + 1,
                       updated_at = ?, claimed_until = ?
                 WHERE message_id = ?
                """,
                (topic, stamp, deadline, message_id),
            )
            return "new", True

        # BEGIN IMMEDIATE：两个进程同时「读到无记录再插入」时，必须有一个先拿到写锁，
        # 否则后到者会撞主键冲突并把一次正常重投变成异常。
        return self._write(work, immediate=True)

    def inbox_result(self, message_id: str) -> Any:
        """读取已应用结果；未应用过返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT result_json FROM delivery_inbox WHERE message_id = ?",
                (message_id,),
            ).fetchone()
        if row is None:
            return None
        return _loads(row["result_json"], message_id=message_id)

    def complete_inbox(
        self, message_id: str, result: Any = None, *, now: float | None = None
    ) -> bool:
        """把消息标为已应用并保存结果；必须在副作用提交之后调用。"""
        stamp = time.time() if now is None else float(now)
        body = _dumps(result)

        def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
            cursor = conn.execute(
                """
                UPDATE delivery_inbox
                   SET state = 'applied', result_json = ?, updated_at = ?,
                       claimed_until = NULL, last_error = NULL
                 WHERE message_id = ?
                """,
                (body, stamp, message_id),
            )
            return cursor.rowcount > 0, cursor.rowcount > 0

        return self._write(work)

    def complete_inbox_deferred(
        self, message_id: str, result: Any = None, *, now: float | None = None
    ) -> CommitTicket:
        """写入 applied+结果快照，但把 commit 留给窗口或下一次写。

        用于「跨消息提交流水线」：调用方随后写**下一条**消息的 begin，两条写
        共用一次 commit，从而把每条消息两次 fsync 降为一次。

        契约（不得放宽）：**在 ``ticket.wait()`` 返回之前不能 ACK**。ACK 意味着
        对端可以丢掉这条消息，而这里的结果快照还没落盘；未 wait 就 ACK 会把
        「已执行、未记账」的崩溃窗口放大成「已确认、账丢失」。
        """
        stamp = time.time() if now is None else float(now)
        body = _dumps(result)

        def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
            cursor = conn.execute(
                """
                UPDATE delivery_inbox
                   SET state = 'applied', result_json = ?, updated_at = ?,
                       claimed_until = NULL, last_error = NULL
                 WHERE message_id = ?
                """,
                (body, stamp, message_id),
            )
            return cursor.rowcount > 0, cursor.rowcount > 0

        _, ticket = self._enqueue(work)
        return ticket

    def fail_inbox(
        self, message_id: str, error: str, *, now: float | None = None
    ) -> bool:
        """标记本次应用失败并释放租约，允许后续重投再试。"""
        stamp = time.time() if now is None else float(now)
        text = (error or "unknown error")[:_MAX_ERROR_CHARS]

        def work(conn: sqlite3.Connection) -> tuple[bool, bool]:
            cursor = conn.execute(
                """
                UPDATE delivery_inbox
                   SET state = 'failed', updated_at = ?, claimed_until = NULL,
                       last_error = ?
                 WHERE message_id = ?
                """,
                (stamp, text, message_id),
            )
            return cursor.rowcount > 0, cursor.rowcount > 0

        return self._write(work)

    def inbox_counts(self) -> dict[str, int]:
        result = dict.fromkeys(INBOX_STATES, 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM delivery_inbox GROUP BY state"
            ).fetchall()
        for row in rows:
            result[str(row["state"])] = int(row["n"])
        return result

    # ------------------------------------------------------------ 观测与生命周期
    def stats(self) -> dict[str, Any]:
        """台账整体状态；不含 secret，可直接进快照/面板。"""
        now = time.time()
        with self._lock:
            oldest = self._conn.execute(
                "SELECT MIN(created_at) AS at FROM delivery_outbox WHERE state = 'pending'"
            ).fetchone()
            commits = self._commits
            batched_writes = self._batched_writes
        oldest_at = oldest["at"] if oldest is not None else None
        return {
            "path": self._path,
            "durability": "sqlite-wal-synchronous=FULL",
            "max_attempts": self._max_attempts,
            "inbox_lease_seconds": self._lease,
            "outbox": self.outbox_counts(),
            "inbox": self.inbox_counts(),
            "commit_batching": {
                "window_ms": round(self._batch_window * 1000.0, 3),
                "max_batch": self._batch_max,
                "commits": commits,
                "batched_writes": batched_writes,
                "avg_writes_per_commit": (
                    round(batched_writes / commits, 2) if commits else 0.0
                ),
            },
            "pending_age_seconds": (
                None
                if oldest_at is None
                else round(max(0.0, now - float(oldest_at)), 3)
            ),
        }

    def close(self) -> None:
        flusher = self._flusher
        with self._commit_cv:
            self._closing = True
            self._flush_now = True
            self._commit_cv.notify_all()
        if flusher is not None:
            flusher.join(timeout=_FLUSH_TIMEOUT_SECONDS)
            if flusher.is_alive():
                log.error(
                    "delivery journal: flusher did not stop in %.0fs",
                    _FLUSH_TIMEOUT_SECONDS,
                )
        with self._commit_cv:
            leftovers = self._commit_waiters
            self._commit_waiters = []
            error: sqlite3.Error | None = None
            if self._txn_open:
                try:
                    self._conn.commit()
                except sqlite3.Error as exc:
                    self._conn.rollback()
                    error = sqlite3.OperationalError(f"group commit failed: {exc}")
                finally:
                    self._txn_open = False
            for waiter in leftovers:
                waiter.error = (
                    None if error is None else sqlite3.OperationalError(str(error))
                )
                waiter.event.set()
            self._conn.close()
            self._storage_guard.close()

    @property
    def path(self) -> str:
        return self._path
