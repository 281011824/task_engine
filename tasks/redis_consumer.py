"""可选：Redis Stream 任务提交 Consumer。

引擎启动后，这个 ThreadService 会阻塞消费一个 Redis Stream（`task_engine:run_requests`），
拿到 RunRequest 后调 transport.dispatch() 执行，结果回写到 `task_engine:results`。

前置条件：pip install redis

用法（demo.py 里会自动根据 --redis 开关启用）::

    from task_engine.tasks.redis_consumer import RedisConsumerTask
    services.append(RedisConsumerTask(redis_url="redis://localhost:6379/0"))

持久去重（BATCH-2C）：传 ``journal_path`` 启用 inbox，确认顺序为
「执行 → 结果快照落台账 → 结果 XADD → XACK」；XADD/ACK 失败保留 PENDING，
重投命中 ``applied`` 只重放结果、不重复执行。语义仍是 at-least-once：
崩溃在“副作用已发生、尚未登记已应用”之间时仍可能再执行一次。

分组提交与流水线（BATCH-13/14，PERF-P1-02）：``journal_group_commit_ms > 0``
把同一窗口内的多条写合并成一次 fsync；``pipelined_commit=True`` 进一步把
``complete_i`` 的提交与 ``begin_{i+1}`` 合并，使每条消息约 1 次 fsync。
两条开关都只改“什么时候提交”，不改“先落 begin 再执行副作用、complete 落盘
后才 ACK”的顺序；关闭时行为与 BATCH-12 完全一致。

隔离性证明（Experience 1914314 4 元组）：
  stream  = "task_engine:run_requests"   ← 与任何其他系统的 Stream 不同
  group   = "task-engine-grp"             ← 专属 consumer group
  consumer = RedisConsumerTask 实例名      ← 自动生成（每次启动不同）
  schema  = RunRequest JSON               ← 强 schema
  → 其他系统往 Redis 里塞任务不会被这个引擎抢，反之亦然。
"""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from task_engine import ThreadService
from task_engine.common.logging_utils import request_log_context
from task_engine.core.delivery import CommitTicket, DeliveryJournal, InboxOutcome
from task_engine.core.redis_compat import redis_version_note
from task_engine.core.redis_stream_support import (
    dead_letter_stream,
    parse_pending_entry,
)

logger = logging.getLogger(__name__)


class TransientDeliveryError(RuntimeError):
    """可靠提交点或 ACK 未完成：保留 PENDING，禁止死信后误确认。"""


def _json_safe(value: Any) -> Any:
    """结果快照必须可 JSON 序列化；不可序列化时保留可读副本并告警，绝不因此卡死消息。"""
    if value is None:
        return None
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        logger.warning(
            "redis_consumer: task result is not JSON-serializable, storing repr (%s)",
            type(value).__name__,
        )
        return repr(value)
    return value


# 可选依赖 — 没装就优雅降级
try:
    import redis

    _REDIS_AVAILABLE = True
except ImportError:
    _REDIS_AVAILABLE = False


class RedisConsumerTask(ThreadService):
    """消费 Redis Stream，拿到 RunRequest 后分发给引擎执行。

    这是一个**长期运行**任务 — idle_seconds() 返回 0（阻塞等 Stream），
    run_once() 就是"阻塞一次 + 处理一批消息"的逻辑。

    注意：类属性 name 为空 → discover_services 默认跳过，
    只有显式构造时才给 name 赋值（demo.py --redis-url 会自动做）。
    """

    name = ""  # 空 name → discover_services 跳过；显式构造时传 kwargs["name"] 赋值

    # 默认 Stream / Group 名称（可配置）
    DEFAULT_STREAM = "task_engine:run_requests"
    DEFAULT_GROUP = "task-engine-grp"
    DEFAULT_RESULT_STREAM = "task_engine:results"
    CLAIM_MIN_IDLE_MS = 60_000
    CLAIM_SCAN_COUNT = 200

    def __init__(
        self,
        *,
        redis_url: str = "redis://localhost:6379/0",
        stream: str | None = None,
        group: str | None = None,
        consumer_name: str | None = None,
        result_stream: str | None = None,
        block_ms: int = 3000,  # 阻塞等待超时（毫秒）
        max_messages_per_poll: int = 10,
        journal_path: str | Path | None = None,
        journal: DeliveryJournal | None = None,
        journal_group_commit_ms: float = 0.0,
        pipelined_commit: bool = False,
        ack_batch_size: int = 1,
        result_maxlen: int | None = None,
        dead_letter_maxlen: int | None = None,
        **kwargs,
    ):
        super().__init__(**kwargs)

        # 无论有没有依赖，先把所有字段初始化 — 保证 stop() 不会炸
        self._redis: Any = None
        self._init_error = ""
        self._server_version = ""
        self._reclaim_mode = "unknown"
        self._redis_url = redis_url
        self._stream = stream or self.DEFAULT_STREAM
        self._group = group or self.DEFAULT_GROUP
        self._result_stream = result_stream or self.DEFAULT_RESULT_STREAM
        self._consumer_name = consumer_name or f"engine-{uuid.uuid4().hex[:8]}"
        self._block_ms = block_ms
        self._max_msg = max_messages_per_poll
        for limit_name, limit_value in (
            ("result_maxlen", result_maxlen),
            ("dead_letter_maxlen", dead_letter_maxlen),
        ):
            if limit_value is not None and (
                isinstance(limit_value, bool)
                or not isinstance(limit_value, int)
                or limit_value < 1
            ):
                raise ValueError(f"{limit_name} must be a positive int or None")
        # 默认不携带 MAXLEN：未确认的结果/死信不允许被 XADD 盲裁剪（DATA-02）。
        self._result_maxlen = result_maxlen
        self._dead_letter_maxlen = dead_letter_maxlen
        self._journal: DeliveryJournal | None = None
        self._owns_journal = journal is None
        self._pipelined_commit = pipelined_commit
        if isinstance(ack_batch_size, bool) or not isinstance(ack_batch_size, int):
            raise ValueError(f"ack_batch_size must be an int, got {ack_batch_size!r}")
        if ack_batch_size < 1:
            raise ValueError(f"ack_batch_size must be >= 1, got {ack_batch_size}")
        self._ack_batch = ack_batch_size
        # 跨消息提交流水线：已 complete、commit/ACK 还没完成的消息（按到达顺序）
        self._unconfirmed: list[tuple[Any, dict[str, Any], CommitTicket]] = []
        # 结果已写入、等合并 XACK 的消息 id
        self._ready_ack_ids: list[Any] = []
        self._last_delivery: dict[str, Any] | None = None
        self._replayed = 0
        self._in_flight_skips = 0

        if not _REDIS_AVAILABLE:
            self.name = ""  # discover_services 跳过
            self.logger.warning(
                "redis package not installed — RedisConsumerTask disabled (use pip install redis)"
            )
            return

        # 持久 inbox：显式路径才启用；启用失败必须 fail-closed，不允许静默退化成无去重
        self._init_journal(
            journal=journal,
            journal_path=journal_path,
            journal_group_commit_ms=journal_group_commit_ms,
        )
        self._connect_redis(redis_url)

    def _init_journal(
        self,
        *,
        journal: DeliveryJournal | None,
        journal_path: str | Path | None,
        journal_group_commit_ms: float,
    ) -> None:
        """初始化去重台账：共享/显式路径/禁用三态，打开失败 fail-closed。"""
        if journal is not None and journal_path is not None:
            raise ValueError(
                "redis_consumer: pass either journal or journal_path, not both"
            )
        if journal is not None:
            # 共享台账：同进程多个消费线程写同一个台账，分组提交才能合并 fsync。
            # 生命周期由创建方负责，消费者不关闭它。
            self._journal = journal
            self.logger.info(
                "redis_consumer: sharing inbox ledger %s (dedupe by %s)",
                journal.path,
                self._inbox_topic,
            )
        elif journal_path is None:
            self.logger.warning(
                "redis_consumer: inbox ledger disabled (no journal_path) — "
                "redelivery after XADD/XACK failure can repeat task side effects"
            )
        else:
            try:
                self._journal = DeliveryJournal(
                    journal_path,
                    group_commit_window_ms=journal_group_commit_ms,
                )
            except (sqlite3.Error, OSError, ValueError) as exc:
                raise RuntimeError(
                    f"redis_consumer: cannot open inbox ledger at {journal_path}: {exc}"
                ) from exc
            self.logger.info(
                "redis_consumer: inbox ledger %s (at-least-once, dedupe by %s, "
                "group_commit_window_ms=%s)",
                self._journal.path,
                self._inbox_topic,
                journal_group_commit_ms,
            )

    def _connect_redis(self, redis_url: str) -> None:
        """连接 Redis 并做 Stream/回收能力预检；失败记录 init_error 并关闭自建台账。"""
        # 连接 — decode_responses=True 让 xreadgroup 返回 str 而非 bytes
        try:
            self._redis = redis.Redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=5.0,
                socket_timeout=3.0,
            )
            # 确保 Stream + Group 存在（XGROUP CREATE 会在已存在时报错 → ignore）
            with contextlib.suppress(redis.ResponseError):
                self._redis.xgroup_create(self._stream, self._group, mkstream=True)
            # 能力预检 fail-closed：Redis 6.0 没有 XAUTOCLAIM，必须显式切到
            # XPENDING+XCLAIM 等价回收路径；两者都不可用则启动失败。
            self._server_version = self._read_server_version()
            self._init_reclaim_mode()
            self.logger.info(
                "redis_consumer: connected %s, stream=%s, group=%s, consumer=%s, reclaim=%s, version=%s",
                redis_url,
                self._stream,
                self._group,
                self._consumer_name,
                self._reclaim_mode,
                redis_version_note(self._server_version),
            )
        except Exception as exc:
            self._init_error = str(exc)
            self.logger.error("redis_consumer: connect failed: %s", exc)
            self._redis = None
            if self._journal is not None and self._owns_journal:
                self._journal.close()
                self._journal = None

    def _read_server_version(self) -> str:
        """读取服务端版本用于基线说明；探测失败不伪造版本号。"""
        client = self._redis
        if client is None:
            return ""
        try:
            info = client.info("server")
        except Exception as exc:
            self.logger.warning("redis_consumer: read redis version failed: %s", exc)
            return ""
        if not isinstance(info, dict):
            return ""
        return str(info.get("redis_version", "")).strip()

    def _init_reclaim_mode(self) -> None:
        """探测陈旧 PENDING 回收能力；任何未知错误都 fail-closed。"""
        client = self._redis
        if client is None:
            raise RuntimeError("redis client is not connected")
        try:
            client.xautoclaim(
                self._stream,
                self._group,
                self._consumer_name,
                min_idle_time=self.CLAIM_MIN_IDLE_MS,
                count=1,
            )
        except Exception as exc:
            if "unknown command" not in str(exc).lower():
                raise RuntimeError(
                    f"XAUTOCLAIM capability probe failed: {exc}；"
                    f"{redis_version_note(self._server_version)}"
                ) from exc
            # Redis >= 5.0 具备 XPENDING_RANGE + XCLAIM，可作为 Redis 6.0 的等价回收路径
            try:
                client.xpending_range(self._stream, self._group, "-", "+", count=1)
            except Exception as fallback_exc:
                raise RuntimeError(
                    "neither XAUTOCLAIM nor XPENDING/XCLAIM is available: "
                    f"{fallback_exc}；{redis_version_note(self._server_version)}"
                ) from fallback_exc
            self._reclaim_mode = "xclaim"
            self.logger.warning(
                "redis_consumer: XAUTOCLAIM unavailable (Redis < 6.2); "
                "falling back to XPENDING+XCLAIM stale-PENDING reclaim; %s",
                redis_version_note(self._server_version),
            )
        else:
            self._reclaim_mode = "autoclaim"

    def _claim_stale(self) -> None:
        """回收空闲超过阈值的陈旧 PENDING；失败必须显式上抛而非静默跳过。"""
        client = self._redis
        if client is None:
            raise TransientDeliveryError("redis client is not connected")
        if self._reclaim_mode == "autoclaim":
            try:
                client.xautoclaim(
                    self._stream,
                    self._group,
                    self._consumer_name,
                    min_idle_time=self.CLAIM_MIN_IDLE_MS,
                    count=50,
                )
            except Exception as exc:
                raise TransientDeliveryError(f"XAUTOCLAIM failed: {exc}") from exc
            return
        if self._reclaim_mode == "xclaim":
            self._claim_stale_with_xclaim()
            return
        raise TransientDeliveryError(
            f"PENDING reclaim unavailable (mode={self._reclaim_mode})"
        )

    def _claim_stale_with_xclaim(self) -> None:
        """Redis 6.0 兼容路径：扫描 XPENDING，按 idle 过滤后 XCLAIM 给当前 consumer。"""
        client = self._redis
        if client is None:
            raise TransientDeliveryError("redis client is not connected")
        try:
            rows = client.xpending_range(
                self._stream,
                self._group,
                "-",
                "+",
                count=self.CLAIM_SCAN_COUNT,
            )
        except Exception as exc:
            raise TransientDeliveryError(f"XPENDING_RANGE failed: {exc}") from exc
        ids: list[Any] = []
        for row in rows or []:
            entry = parse_pending_entry(row)
            if entry.message_id is not None and entry.idle_ms >= self.CLAIM_MIN_IDLE_MS:
                ids.append(entry.message_id)
        if not ids:
            return
        try:
            client.xclaim(
                self._stream,
                self._group,
                self._consumer_name,
                self.CLAIM_MIN_IDLE_MS,
                ids,
            )
        except Exception as exc:
            raise TransientDeliveryError(f"XCLAIM failed: {exc}") from exc

    # ------------------------------------------------------------- 核心：消费 + 分发
    def run_once(self):
        """阻塞式读一条或一批消息。每次 run_once 处理一批后 return，引擎 idling 回来继续。"""
        if self._redis is None:
            # 没连 Redis → 睡一会儿再试
            time.sleep(1.0)
            return

        # 先轮转空闲超过阈值的陈旧 PENDING（多实例/重启后失联 consumer 的消息）。
        # 失败会被 ThreadService 记录并按退避重试，不能 debug 吞掉后继续消费。
        self._claim_stale()

        # ① 先回收本 consumer 名下的 PENDING（非阻塞；重启后未 ACK 的消息在这里补处理）
        pending = None
        try:
            pending = self._redis.xreadgroup(
                self._group,
                self._consumer_name,
                {self._stream: "0"},  # "0" = 本 consumer 的 PENDING 列表
                count=self._max_msg,
            )
        except Exception as exc:
            self.logger.error("redis_consumer: xreadgroup(pending) failed: %s", exc)

        batch = pending[0][1] if pending and pending[0] else []

        # ② 没有 PENDING → 阻塞读新消息（">" 才是新消息；"0" 永远读不到新消息）
        if not batch:
            try:
                result = self._redis.xreadgroup(
                    self._group,
                    self._consumer_name,
                    {self._stream: ">"},
                    count=self._max_msg,
                    block=self._block_ms,
                )
            except Exception as exc:
                self.logger.error("redis_consumer: xreadgroup(new) failed: %s", exc)
                time.sleep(2.0)
                return
            batch = result[0][1] if result and result[0] else []

        if not batch:
            return  # 阻塞超时，没有新消息
        self.logger.debug("redis_consumer: got %d messages", len(batch))

        for msg_id, fields in batch:
            try:
                self._process_message(msg_id, fields)
            except TransientDeliveryError as exc:
                # 结果/死信未可靠写入或 ACK 失败：保留 PENDING，让下次轮询恢复。
                self._flush_acks_quietly()
                self.logger.error(
                    "redis_consumer: delivery not committed %s: %s", msg_id, exc
                )
                raise
            except (json.JSONDecodeError, UnicodeDecodeError, TypeError) as exc:
                # M-1：坏消息记录后 ACK，避免 PENDING 被 autoclaim 无限重投
                self.logger.error("redis_consumer: bad payload %s: %s", msg_id, exc)
                self._ack(msg_id)
            except Exception as exc:
                # M-1：可解析但无法处理（非对象 JSON / 构造/执行异常）→ 死信 + ACK
                self.logger.error("redis_consumer: message %s failed: %s", msg_id, exc)
                self._dead_letter(msg_id, fields, exc)
                self._ack(msg_id)
        # 批末：把最后一条消息的 complete 提交并确认（流水线只在批内合并）
        self._drain_pending_ack(flush=True)

    def _drain_pending_ack(self, *, flush: bool = False) -> None:
        """按顺序补齐「等 commit 落盘 → 写结果 → 合并 ACK」。

        顺序不可交换：结果快照没有落盘就 ACK，会把「已执行、未记账」放大成
        「已确认、账丢失」。ACK 按 ``ack_batch_size`` 合并成一次 ``XACK``；
        未确认的消息留在 PEL，重投时走 ``applied`` 重放（只多做一次结果 XADD）。
        """
        pending = self._unconfirmed
        if pending:
            self._unconfirmed = []
            for msg_id, record, ticket in pending:
                try:
                    ticket.wait()
                except sqlite3.Error as exc:
                    raise TransientDeliveryError(
                        f"inbox commit failed for {msg_id}: {exc}"
                    ) from exc
                self._write_result(record, msg_id)
                self._ready_ack_ids.append(msg_id)
        if flush or len(self._ready_ack_ids) >= self._ack_batch:
            self._flush_acks()

    def _flush_acks(self) -> None:
        """一次 ``XACK`` 确认多条消息；失败保留 PENDING，由重投走 applied 重放。"""
        if not self._ready_ack_ids:
            return
        ids = self._ready_ack_ids
        self._ready_ack_ids = []
        try:
            self._redis.xack(self._stream, self._group, *ids)
        except Exception as exc:
            raise TransientDeliveryError(
                f"XACK failed for {len(ids)} message(s): {exc}"
            ) from exc

    def _flush_acks_quietly(self) -> None:
        """错误路径上的收尾：只记日志，不覆盖正在抛出的原始异常。"""
        try:
            self._flush_acks()
        except TransientDeliveryError as exc:
            self.logger.error("redis_consumer: ack flush on error path: %s", exc)

    def _process_message(self, msg_id, fields) -> None:
        if not isinstance(fields, dict):
            raise TypeError("message fields must be a mapping")
        payload_json = fields.get("json") or fields.get("payload")
        if not payload_json:
            payload = fields  # 扁平结构
        else:
            payload = json.loads(payload_json)

        from task_engine.network.transport import RunRequest, dispatch

        req = RunRequest.from_dict(payload)  # 非对象 JSON → ValueError
        req.request_id = req.request_id or msg_id

        if self._journal is None:
            # 无台账：沿用原行为，仅保证结果写失败不 ACK
            with request_log_context(request_id=req.request_id, trace_id=msg_id):
                run_result = dispatch(req)
            self._write_result(self._result_record(req, run_result, msg_id), msg_id)
            self._ack(msg_id)
            return

        key = self._inbox_key(req.request_id)
        if any(mid == msg_id for mid, _, _ in self._unconfirmed):
            # 同一条消息被重投，而上次的结果/ACK 还没发出：补齐即算完成，不重复执行
            self._drain_pending_ack(flush=True)
            return
        outcome = self._begin_inbox(key)
        # begin 的提交顺带把上一条消息的 complete 提交掉（跨消息提交流水线）
        try:
            self._drain_pending_ack()
        except TransientDeliveryError:
            if outcome == "new":
                # 上一条消息的结果/ACK 失败：本条尚未执行，必须释放租约，
                # 否则重投要等到租约过期。
                self._fail_inbox(
                    key, TransientDeliveryError("pipeline aborted before side effect")
                )
            raise
        if outcome == "in_flight":
            # 另一处理者租约未过期：不执行、不 ACK，保留 PENDING 等租约到期后重投
            self._in_flight_skips += 1
            self.logger.warning(
                "redis_consumer: skip %s — inbox %s is leased by another consumer",
                msg_id,
                key,
            )
            return
        if outcome == "applied":
            # 已应用过：禁止再执行副作用，只重放已存结果
            record = self._stored_result(key)
            if record is None:
                # 台账损坏：显式失败，不伪造成功结果
                raise ValueError(f"inbox {key} is applied but holds no result snapshot")
            self._replayed += 1
            self.logger.info(
                "redis_consumer: replay result for %s (inbox %s already applied)",
                msg_id,
                key,
            )
            self._write_result(record, msg_id)
            self._ack(msg_id)
            return

        # new：本处理者负责执行一次
        try:
            with request_log_context(request_id=req.request_id, trace_id=msg_id):
                run_result = dispatch(req)
        except Exception as exc:
            self._fail_inbox(key, exc)
            raise
        record = self._result_record(req, run_result, msg_id)
        if self._pipelined_commit:
            # 先落「已应用 + 结果快照」，commit 与 XADD/ACK 交给下一次 begin / 批末完成；
            # 之前仍然保证 begin 落盘在前，之后仍然保证 commit 落盘才 ACK。
            self._unconfirmed.append(
                (msg_id, record, self._complete_inbox_deferred(key, record))
            )
            return
        # 先落「已应用 + 结果快照」，再写结果流：之后任何一步崩溃/失败的重投都走重放
        self._complete_inbox(key, record)
        self._write_result(record, msg_id)
        self._ack(msg_id)

    # ------------------------------------------------ inbox 台账（消费去重）
    @property
    def _inbox_topic(self) -> str:
        """台账 topic：流 + 组，避免不同组在同一台账里互相顶掉同键消息。"""
        return f"{self._stream}/{self._group}"

    def _inbox_key(self, request_id: str) -> str:
        return f"{self._inbox_topic}:{request_id}"

    def _require_journal(self) -> DeliveryJournal:
        """inbox 台账不可用时显式失败，不依赖会被 -O 移除的 assert。"""
        if self._journal is None:
            raise RuntimeError(
                "redis_consumer: inbox journal is not configured; "
                "set journal_path or inject journal before consuming"
            )
        return self._journal

    def _begin_inbox(self, key: str) -> InboxOutcome:
        journal = self._require_journal()
        try:
            return journal.begin_inbox(key, self._inbox_topic)
        except sqlite3.Error as exc:
            # 台账不可用 → 不 ACK（宁可重复投递，也不静默确认已处理）
            raise TransientDeliveryError(
                f"inbox begin failed for {key}: {exc}"
            ) from exc

    def _stored_result(self, key: str) -> dict[str, Any] | None:
        journal = self._require_journal()
        try:
            stored = journal.inbox_result(key)
        except sqlite3.Error as exc:
            raise TransientDeliveryError(
                f"inbox result read failed for {key}: {exc}"
            ) from exc
        return stored if isinstance(stored, dict) else None

    def _complete_inbox(self, key: str, record: dict[str, Any]) -> None:
        journal = self._require_journal()
        try:
            journal.complete_inbox(key, record)
        except sqlite3.Error as exc:
            raise TransientDeliveryError(
                f"inbox complete failed for {key}: {exc}"
            ) from exc

    def _complete_inbox_deferred(
        self, key: str, record: dict[str, Any]
    ) -> CommitTicket:
        journal = self._require_journal()
        try:
            return journal.complete_inbox_deferred(key, record)
        except sqlite3.Error as exc:
            raise TransientDeliveryError(
                f"inbox complete failed for {key}: {exc}"
            ) from exc

    def _fail_inbox(self, key: str, exc: BaseException) -> None:
        if self._journal is None:
            return
        try:
            self._journal.fail_inbox(key, f"{type(exc).__name__}: {exc}")
        except sqlite3.Error as fail_exc:
            # 记录失败不改变“任务执行失败”这个事实，保留原异常向上抛
            self.logger.error("redis_consumer: inbox fail record %s: %s", key, fail_exc)

    def _result_record(self, req, run_result, msg_id) -> dict[str, Any]:
        """结果快照：既进台账也进结果流，重放时字段逐项一致。"""
        return {
            "request_id": run_result.request_id or msg_id,
            "class": req.class_path,
            "status": run_result.status,
            "error": run_result.error or "",
            "result": _json_safe(run_result.result),
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }

    def _write_result(self, record: dict[str, Any], msg_id) -> None:
        """结果回写到 result stream；失败不 ACK，由重投走 inbox 重放。

        默认不携带 MAXLEN（DATA-02）：结果流被盲裁剪会让已执行任务的结果静默丢失；
        如需容量上限必须由调用方显式传入并配套消费确认/归档策略。
        """
        kwargs: dict[str, Any] = {}
        if self._result_maxlen is not None:
            kwargs["maxlen"] = self._result_maxlen
        try:
            self._redis.xadd(
                self._result_stream,
                {
                    "request_id": record["request_id"] or msg_id,
                    "class": record["class"],
                    "status": record["status"],
                    "error": record["error"],
                    "result": ""
                    if record["result"] is None
                    else json.dumps(record["result"], ensure_ascii=False),
                    "finished_at": record["finished_at"],
                },
                **kwargs,
            )
        except Exception as exc:
            self.logger.error("redis_consumer: xadd result failed: %s", exc)
            raise TransientDeliveryError(f"result XADD failed: {exc}") from exc

    def _dead_letter(self, msg_id, fields, exc) -> None:
        """M-1：把无法处理的消息写入死信 Stream，便于排查且不再重投。"""
        kwargs: dict[str, Any] = {}
        if self._dead_letter_maxlen is not None:
            kwargs["maxlen"] = self._dead_letter_maxlen
        try:
            self._redis.xadd(
                dead_letter_stream(self._stream),
                {
                    "original_id": str(msg_id),
                    "payload": json.dumps(fields, ensure_ascii=False, default=str)[
                        :8000
                    ],
                    "error_type": exc.__class__.__name__,
                    "error": str(exc)[:500],
                    "consumer": self._consumer_name,
                    "failed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                },
                **kwargs,
            )
        except Exception as dl_exc:
            self.logger.error("redis_consumer: dead-letter failed: %s", dl_exc)
            raise TransientDeliveryError(
                f"dead-letter XADD failed: {dl_exc}"
            ) from dl_exc

    def _ack(self, msg_id) -> None:
        try:
            self._redis.xack(self._stream, self._group, msg_id)
        except Exception as exc:
            raise TransientDeliveryError(f"XACK failed for {msg_id}: {exc}") from exc

    @property
    def ready(self) -> bool:
        """是否已连上 Redis（启动期健康门禁用，避免静默降级）。"""
        return self._redis is not None

    @property
    def init_error(self) -> str:
        """初始化失败原因（供启动日志明确暴露能力预检/连接错误）。"""
        return self._init_error

    @property
    def delivery(self) -> dict[str, Any]:
        """inbox 台账快照（含重放/跳过计数）；未启用时 enabled=False 显式暴露。"""
        snapshot: dict[str, Any] = {
            "enabled": False,
            "replayed": self._replayed,
            "in_flight_skips": self._in_flight_skips,
            # 流水线里「已 complete 未 ACK」的条数与待合并 XACK 的条数
            "pending_ack": len(self._unconfirmed),
            "unacked_results": len(self._ready_ack_ids),
            "reclaim_mode": self._reclaim_mode,
            "result_maxlen": self._result_maxlen,
            "dead_letter_maxlen": self._dead_letter_maxlen,
        }
        if self._init_error:
            snapshot["init_error"] = self._init_error
        if self._journal is not None:
            snapshot.update(self._journal.stats())
            snapshot["enabled"] = True
        elif self._last_delivery is not None:
            snapshot.update(self._last_delivery)
            snapshot["enabled"] = True
        return snapshot

    def idle_seconds(self) -> float:
        """永远不 sleep — run_once 自己阻塞等 Stream。"""
        return 0.0

    def stop(self) -> None:
        """先停消费线程并确认退出，再排空待合并 ACK，最后关闭 Redis/台账。

        原实现先 ``_drain_pending_ack`` 并关闭 Redis 再 ``super().stop()``：
        消费线程可能仍在 run_once 里操作同一批 ``_unconfirmed``/``_ready_ack_ids``，
        存在并发丢 ACK / 使用已关闭连接的竞态。
        """
        super().stop()
        if self._redis is not None:
            # 线程退出后安全地补齐「已 complete 未 ACK」的消息
            try:
                self._drain_pending_ack(flush=True)
            except TransientDeliveryError as exc:
                self.logger.error("redis_consumer: pending ack on stop: %s", exc)
            # 保留既有语义：优雅关闭时尝试回收陈旧 PENDING（Redis 6.0 走 XCLAIM 回退）
            try:
                self._claim_stale()
            except TransientDeliveryError as exc:
                self.logger.error("redis_consumer: reclaim on stop failed: %s", exc)
            try:
                self._redis.close()
            except Exception as exc:
                self.logger.error("redis_consumer: close failed: %s", exc)
            self._redis = None
        if self._journal is not None:
            try:
                self._last_delivery = dict(self._journal.stats())
            except sqlite3.Error as exc:
                self.logger.error("redis_consumer: inbox stats on stop: %s", exc)
            if self._owns_journal:
                self._journal.close()
                self._journal = None
