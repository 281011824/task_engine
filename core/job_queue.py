"""Phase 3：一次性任务持久队列（SQLite）。

特性：
- 入队即落盘；Manager 崩溃后重启可继续执行
- 租约 + lease_token 栅栏，避免旧执行者回写覆盖新执行者
- 失败指数退避重试；超过次数进入死信（dead）
- 记录 attempts / result / error，API 可查询
- 终态（succeeded/dead）job 按时间保留并可归档到同库 ``archived_jobs``；容量上限
  作为第二道防线，自动/显式清理均在事务内先归档再删除，避免数据丢失

保留策略与审计策略解耦（P-05）：
- 本模块只管理 ``jobs.db`` 内的 ``jobs`` / ``archived_jobs`` / ``meta``；
  ``terminal_retention_seconds``（默认 7 天）、``max_terminal_jobs``（默认 2000）、
  ``archive`` 与 ``archive_retention_seconds``（默认 30 天，可设 ``None`` 关闭）各自独立配置。
- 与 ``AuditLog``（audit.db + 按月只读归档）、``ApprovalStore``（approvals.db）、
  ``RunHistoryStore``（run_history.db）完全独立：job 清理/归档不会触碰审计、审批或
  运行历史记录，反之审计归档/清理也不会影响 jobs/归档表。三套策略需分别配置与执行。
- 容量评估：``capacity_report()`` / ``archive_stats()`` 提供行数、DB/WAL 字节、
  每行平均字节、日速率与 7/30/90 天容量估算，供离线脚本与运维阈值评估。

语义是 **at-least-once**：崩溃恢复可能重复执行，业务需幂等。
"""

from __future__ import annotations

import functools
import json
import logging
import math
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from task_engine.common.logging_utils import request_log_context
from task_engine.common.thread_pool import BoundedDaemonThreadPool, ThreadPoolClosed
from task_engine.core.storage_guard import open_guarded_sqlite
from task_engine.core.task_levels import (
    level_for_priority,
    normalize_level,
    priority_for_level,
)

logger = logging.getLogger(__name__)

_MAX_RESULT_CHARS = 20_000
_MAX_ERROR_CHARS = 8_000
# 终态任务保留上限；每 _PRUNE_EVERY 次入队才检查一次，按时间/容量清理。
_MAX_TERMINAL_JOBS = 2_000
_PRUNE_EVERY = 64
# P-05：终态 job 默认按时间保留 7 天，归档保留 30 天（仅 jobs.db 内，与审计策略无关）
_DEFAULT_TERMINAL_RETENTION_SECONDS = 7 * 24 * 60 * 60
_DEFAULT_ARCHIVE_RETENTION_SECONDS = 30 * 24 * 60 * 60
# 容量估算的行固定开销（索引/头部近似）与 SQLite 基础开销
_ROW_OVERHEAD_BYTES = 96
_SQLITE_BASE_OVERHEAD_BYTES = 64 * 1024
# 入队容量默认上限：宽松但有限，避免无界写入吃满磁盘
_DEFAULT_MAX_QUEUE = 100_000
# 任务的全部合法状态（与 DB 内取值一致），指标与参数校验共用
_STATUSES = ("pending", "running", "succeeded", "dead")
# 类内有方法名 list，类作用域内直接写 list[...] 会被 mypy 解析成方法；用别名避开
_RowList = list[sqlite3.Row]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    seq           INTEGER,
    label         TEXT NOT NULL,
    request_id    TEXT,
    class_path    TEXT,
    service_name  TEXT,
    kwargs_json   TEXT NOT NULL,
    status        TEXT NOT NULL,
    level         TEXT NOT NULL DEFAULT 'normal',
    priority      INTEGER NOT NULL DEFAULT 0,
    attempts      INTEGER NOT NULL DEFAULT 0,
    max_attempts  INTEGER NOT NULL DEFAULT 3,
    available_at  REAL NOT NULL,
    lease_until   REAL,
    lease_token   TEXT,
    created_at    REAL NOT NULL,
    started_at    REAL,
    heartbeat_at  REAL,
    finished_at   REAL,
    result_json   TEXT,
    error_type    TEXT,
    error_text    TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs (status, available_at, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_terminal ON jobs (status, finished_at);
CREATE TABLE IF NOT EXISTS archived_jobs (
    id           TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    finished_at  REAL,
    archived_at  REAL NOT NULL,
    job_json     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_archived_jobs_finished
    ON archived_jobs (finished_at);
CREATE INDEX IF NOT EXISTS idx_archived_jobs_archived
    ON archived_jobs (archived_at);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""


def _validate_positive_seconds(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return number


def _validate_now(now: Any) -> float:
    if now is None:
        return time.time()
    if isinstance(now, bool) or not isinstance(now, (int, float)):
        raise ValueError(f"now must be a finite number, got {now!r}")
    stamp = float(now)
    if not math.isfinite(stamp):
        raise ValueError(f"now must be a finite number, got {now!r}")
    return stamp


def _validate_max_rows(max_rows: Any) -> int:
    if isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 1:
        raise ValueError(f"max_rows must be an int >= 1, got {max_rows!r}")
    return max_rows


def _file_size(path: Path) -> int:
    try:
        return int(path.stat().st_size)
    except FileNotFoundError:
        return 0


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return (
        datetime.fromtimestamp(float(epoch), tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _dumps(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        return json.dumps(
            {
                "_serialization_error": f"{type(exc).__name__}: {exc}",
                "repr": repr(value)[:1_000],
            },
            ensure_ascii=False,
        )
    if len(text) <= _MAX_RESULT_CHARS:
        return text
    # 截断必须仍是合法 JSON：读取端要能区分「超长被截断」与「数据损坏」，
    # 旧实现直接切字符串会产出非法 JSON，被 _to_api 误判成 _invalid_json。
    # 预览长度按转义最坏翻倍预留，保证信封本身不超限。
    preview = text[: (_MAX_RESULT_CHARS - 200) // 2]
    return json.dumps(
        {
            "_truncated": True,
            "_original_chars": len(text),
            "_preview": preview,
        },
        ensure_ascii=False,
    )


class QueueFull(RuntimeError):
    """入队背压触发：pending + running 已达容量上限。

    显式失败而不是静默写入：无上限的队列会用"磁盘写满"代替"拒绝入队"报错。
    """

    def __init__(self, pending: int, limit: int) -> None:
        super().__init__(f"job queue is full: pending={pending}, limit={limit}")
        self.pending = pending
        self.limit = limit


class JobQueueClosed(RuntimeError):
    """队列已关闭：停机 sequence 走完后仍在收尾的执行线程必须显式失败。

    旧实现直接 `sqlite3.Connection.close()`，迟到的写回会抛
    `sqlite3.ProgrammingError: Cannot operate on a closed database`，
    看起来像 bug 而不是"停机已放弃这条写回"。这里把它变成有名字的错误，
    调用方据此保留租约、让重启按 at-least-once 恢复。
    """


class JobQueueStore:
    """SQLite 持久队列；所有方法线程安全。"""

    def __init__(
        self,
        path: str | Path,
        *,
        max_queue: int = _DEFAULT_MAX_QUEUE,
        terminal_retention_seconds: float = _DEFAULT_TERMINAL_RETENTION_SECONDS,
        max_terminal_jobs: int | None = None,
        archive: bool = True,
        archive_retention_seconds: float | None = _DEFAULT_ARCHIVE_RETENTION_SECONDS,
    ) -> None:
        if isinstance(max_queue, bool) or not isinstance(max_queue, int):
            raise ValueError(f"max_queue must be an int, got {max_queue!r}")
        if max_queue < 1:
            raise ValueError(f"max_queue must be >= 1, got {max_queue}")
        terminal_retention = _validate_positive_seconds(
            terminal_retention_seconds, "terminal_retention_seconds"
        )
        if max_terminal_jobs is not None:
            _validate_max_rows(max_terminal_jobs)
        if not isinstance(archive, bool):
            raise ValueError(f"archive must be a bool, got {archive!r}")
        archive_retention = (
            None
            if archive_retention_seconds is None
            else _validate_positive_seconds(
                archive_retention_seconds, "archive_retention_seconds"
            )
        )
        self._path = str(Path(path).expanduser().resolve())
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._max_queue = max_queue
        self._terminal_retention_seconds = terminal_retention
        self._max_terminal_jobs = max_terminal_jobs
        self._archive_enabled = archive
        self._archive_retention_seconds = archive_retention
        # 容量检查按 1s 或每 64 次入队节流：COUNT(*) 与入队同量级，不能每次入队都扫一遍
        self._last_capacity_check = 0.0
        self._enq_since_check = 0
        self._lock = threading.RLock()
        self._closed = False  # L-P1-02：关闭后所有读写显式抛 JobQueueClosed
        self._conn, self._storage_guard = open_guarded_sqlite(self._path, timeout=5.0)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.execute("PRAGMA journal_mode=WAL")
            # 金融生产前置：已接受入队的任务不允许因掉电丢失最近提交（D-P0-01）。
            # 与交易意图/窗口/审计台账统一使用 FULL；吞吐取舍交给调用方批处理。
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.executescript(_SCHEMA)
            columns = {
                row[1] for row in self._db.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "priority" not in columns:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"
                )
            if "request_id" not in columns:
                self._db.execute("ALTER TABLE jobs ADD COLUMN request_id TEXT")
            if "level" not in columns:
                self._db.execute(
                    "ALTER TABLE jobs ADD COLUMN level TEXT NOT NULL DEFAULT 'normal'"
                )
                self._db.execute(
                    """
                    UPDATE jobs SET level = CASE
                        WHEN priority >= 30 THEN 'emg'
                        WHEN priority >= 20 THEN 'high'
                        WHEN priority = 10 THEN 'low'
                        WHEN priority >= 0 THEN 'normal'
                        ELSE 'low'
                    END
                    """
                )
            self._db.execute(
                "CREATE INDEX IF NOT EXISTS idx_jobs_priority_claim "
                "ON jobs (status, available_at, priority DESC, created_at)"
            )
            # 兼容旧库：补 seq / heartbeat_at 列，并按创建时间回填 seq
            if "seq" not in columns:
                self._db.execute("ALTER TABLE jobs ADD COLUMN seq INTEGER")
            if "heartbeat_at" not in columns:
                self._db.execute("ALTER TABLE jobs ADD COLUMN heartbeat_at REAL")
                self._db.execute(
                    "UPDATE jobs SET heartbeat_at = "
                    "COALESCE(finished_at, started_at, created_at)"
                )
            self._db.execute("CREATE INDEX IF NOT EXISTS idx_jobs_seq ON jobs (seq)")
            self._backfill_seq_locked()
            seq_row = self._db.execute(
                "SELECT value FROM meta WHERE key = 'job_seq'"
            ).fetchone()
            if seq_row is None:
                max_seq = self._db.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM jobs"
                ).fetchone()[0]
                self._db.execute(
                    "INSERT INTO meta (key, value) VALUES ('job_seq', ?)",
                    (int(max_seq or 0),),
                )
        self._enqueues_since_prune = 0

    def _backfill_seq_locked(self) -> None:
        """给升级前没有 seq 的历史任务按创建时间补号；必须持有事务。"""
        missing = self._db.execute(
            "SELECT COUNT(*) FROM jobs WHERE seq IS NULL"
        ).fetchone()[0]
        if not missing:
            return
        rows = self._db.execute(
            "SELECT id FROM jobs ORDER BY created_at, id"
        ).fetchall()
        self._db.executemany(
            "UPDATE jobs SET seq = ? WHERE id = ?",
            [(index, row["id"]) for index, row in enumerate(rows, 1)],
        )

    def _next_seq_locked(self) -> int:
        """取下一个单调递增的任务序号；持久化在 meta 表，不受清理影响。"""
        row = self._db.execute(
            "SELECT value FROM meta WHERE key = 'job_seq'"
        ).fetchone()
        if row is None:
            seq = 1
            self._db.execute(
                "INSERT INTO meta (key, value) VALUES ('job_seq', ?)", (seq,)
            )
            return seq
        seq = int(row["value"]) + 1
        self._db.execute("UPDATE meta SET value = ? WHERE key = 'job_seq'", (seq,))
        return seq

    @property
    def path(self) -> str:
        return self._path

    @property
    def durability(self) -> str:
        """持久性口径（供面板/运维核对，直接读取连接 PRAGMA）。"""
        with self._lock:
            sync = int(self._db.execute("PRAGMA synchronous").fetchone()[0])
            journal = str(self._db.execute("PRAGMA journal_mode").fetchone()[0])
        sync_name = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}.get(sync, str(sync))
        return f"sqlite-{journal}-synchronous={sync_name}"

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def _db(self) -> sqlite3.Connection:
        """唯一连接出口：关闭后抛 ``JobQueueClosed``，而不是 sqlite3 的裸异常。"""
        if self._closed:
            raise JobQueueClosed(f"job queue {self._path} is closed")
        return self._conn

    def enqueue(
        self,
        *,
        class_path: str | None = None,
        service_name: str | None = None,
        kwargs: dict[str, Any] | None = None,
        label: str = "",
        request_id: str | None = None,
        max_attempts: int = 3,
        priority: int = 0,
        level: str | None = None,
    ) -> str:
        if not class_path and not service_name:
            raise ValueError("enqueue needs class_path or service_name")
        if max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {max_attempts}")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError(f"priority must be an integer, got {priority!r}")
        if level is not None:
            level = normalize_level(level)
            priority = priority_for_level(level)
        else:
            level = level_for_priority(priority)
        job_id = uuid.uuid4().hex
        now = time.time()
        with self._lock:
            # 背压：按 1s 或每 64 次入队校验一次 pending+running
            # 双条件保证小 max_queue 下超发量也有界（最多 +64），而不是 +1s 的入队量
            self._enq_since_check += 1
            if now - self._last_capacity_check >= 1.0 or self._enq_since_check >= 64:
                self._last_capacity_check = now
                self._enq_since_check = 0
                pending = self.pending_count()
                if pending >= self._max_queue:
                    raise QueueFull(pending, self._max_queue)
            self._db.execute("BEGIN IMMEDIATE")
            try:
                seq = self._next_seq_locked()
                self._db.execute(
                    """
                    INSERT INTO jobs
                        (id, seq, label, request_id, class_path, service_name,
                         kwargs_json, status, level, priority, attempts,
                         max_attempts, available_at, created_at, heartbeat_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, 0, ?, ?, ?, ?)
                    """,
                    (
                        job_id,
                        seq,
                        label or f"job:{job_id[:8]}",
                        request_id or None,
                        class_path,
                        service_name,
                        _dumps(kwargs or {}),
                        level,
                        priority,
                        max_attempts,
                        now,
                        now,
                        now,
                    ),
                )
                self._prune_locked(now)
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return job_id

    def submit(
        self,
        fn: type,
        *,
        label: str = "",
        request_id: str | None = None,
        max_attempts: int = 3,
        priority: int = 0,
        level: str | None = None,
        **kwargs: Any,
    ) -> str:
        """按任务类入队，内部仍落 ``class_path``，保持跨进程可重建。

        持久化队列不能存类引用（Worker 在别的进程里恢复任务），落盘格式仍是
        ``module.qualname``；这里只是把「手写字符串」换成可补全、可改名检查的
        写法。执行侧只认 ``ThreadService`` 子类，所以这里提前拒绝其他对象，
        避免入队成功、执行时才报错。函数内定义的类（``<locals>``）无法跨进程
        导入，同样直接拒绝。
        """
        from task_engine.core.base import ThreadService

        if not (isinstance(fn, type) and issubclass(fn, ThreadService)):
            raise TypeError(f"submit() needs a ThreadService subclass, got {fn!r}")
        module = getattr(fn, "__module__", "")
        qualname = getattr(fn, "__qualname__", "")
        if not module or not qualname:
            raise TypeError(f"submit() needs an importable task class, got {fn!r}")
        if "<locals>" in qualname:
            raise ValueError(
                f"submit() cannot persist local classes: {module}.{qualname}"
            )
        return self.enqueue(
            class_path=f"{module}.{qualname}",
            kwargs=kwargs,
            label=label,
            request_id=request_id,
            max_attempts=max_attempts,
            priority=priority,
            level=level,
        )

    def claim(self, owner: str, lease_seconds: float) -> dict[str, Any] | None:
        """原子领取一个到期任务；返回带 lease_token 的任务行。"""
        now = time.time()
        token = uuid.uuid4().hex
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    """
                    SELECT * FROM jobs
                     WHERE status = 'pending' AND available_at <= ?
                     ORDER BY
                       CASE level
                         WHEN 'emg' THEN 4
                         WHEN 'high' THEN 3
                         WHEN 'normal' THEN 2
                         WHEN 'low' THEN 1
                         ELSE 0
                       END DESC,
                       priority DESC,
                       created_at ASC
                     LIMIT 1
                    """,
                    (now,),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return None
                self._db.execute(
                    """
                    UPDATE jobs
                       SET status = 'running', attempts = attempts + 1,
                           started_at = ?, heartbeat_at = ?,
                           lease_until = ?, lease_token = ?
                     WHERE id = ?
                    """,
                    (now, now, now + lease_seconds, token, row["id"]),
                )
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        claimed = dict(row)
        claimed["status"] = "running"
        claimed["attempts"] = int(row["attempts"]) + 1
        claimed["lease_token"] = token
        claimed["owner"] = owner
        claimed["started_at"] = now
        claimed["heartbeat_at"] = now
        claimed["kwargs"] = json.loads(row["kwargs_json"] or "{}")
        return claimed

    def renew(self, job_id: str, token: str, lease_seconds: float) -> bool:
        now = time.time()
        with self._lock, self._db:
            cursor = self._db.execute(
                """
                UPDATE jobs SET lease_until = ?, heartbeat_at = ?
                 WHERE id = ? AND lease_token = ? AND status = 'running'
                """,
                (now + lease_seconds, now, job_id, token),
            )
            return cursor.rowcount > 0

    def succeed(self, job_id: str, token: str, result: Any) -> bool:
        now = time.time()
        with self._lock, self._db:
            cursor = self._db.execute(
                """
                UPDATE jobs
                   SET status = 'succeeded', finished_at = ?, heartbeat_at = ?,
                       result_json = ?,
                       error_type = NULL, error_text = NULL,
                       lease_until = NULL, lease_token = NULL
                 WHERE id = ? AND lease_token = ? AND status = 'running'
                """,
                (now, now, _dumps(result), job_id, token),
            )
            return cursor.rowcount > 0

    def fail(self, job_id: str, token: str, error_type: str, error: str) -> str | None:
        """失败：未超次数 → 回到 pending；否则 → dead。返回新状态。"""
        now = time.time()
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                row = self._db.execute(
                    "SELECT attempts, max_attempts FROM jobs "
                    "WHERE id = ? AND lease_token = ? AND status = 'running'",
                    (job_id, token),
                ).fetchone()
                if row is None:
                    self._db.commit()
                    return None
                if int(row["attempts"]) >= int(row["max_attempts"]):
                    status = "dead"
                    self._db.execute(
                        """
                        UPDATE jobs
                           SET status = 'dead', finished_at = ?, heartbeat_at = ?,
                               error_type = ?, error_text = ?,
                               lease_until = NULL, lease_token = NULL
                         WHERE id = ? AND lease_token = ?
                        """,
                        (now, now, error_type, error[:_MAX_ERROR_CHARS], job_id, token),
                    )
                else:
                    status = "pending"
                    delay = min(2 ** (int(row["attempts"]) - 1) * 5, 60)
                    self._db.execute(
                        """
                        UPDATE jobs
                           SET status = 'pending', available_at = ?,
                               heartbeat_at = ?,
                               error_type = ?, error_text = ?,
                               lease_until = NULL, lease_token = NULL
                         WHERE id = ? AND lease_token = ?
                        """,
                        (
                            now + delay,
                            now,
                            error_type,
                            error[:_MAX_ERROR_CHARS],
                            job_id,
                            token,
                        ),
                    )
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return status

    def recover_expired(self, *, exclude_ids: set[str] | None = None) -> list[str]:
        """回收租约过期的 running 任务；返回被回收的 job id。

        ``exclude_ids`` 用于排除本进程仍在执行的任务：租约续期短暂失败时，
        执行线程尚未退出，不能把同一 job 重新放回 pending 再被本地 claim，
        否则会产生同进程内的重复执行。
        """
        now = time.time()
        recovered: list[str] = []
        excluded = sorted(exclude_ids or ())
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                sql = (
                    "SELECT id, attempts, max_attempts FROM jobs "
                    "WHERE status = 'running' AND lease_until IS NOT NULL "
                    "AND lease_until < ?"
                )
                params: list[Any] = [now]
                if excluded:
                    placeholders = ",".join("?" for _ in excluded)
                    sql += f" AND id NOT IN ({placeholders})"
                    params.extend(excluded)
                rows = self._db.execute(sql, params).fetchall()
                for row in rows:
                    recovered.append(row["id"])
                    if int(row["attempts"]) >= int(row["max_attempts"]):
                        self._db.execute(
                            """
                            UPDATE jobs
                               SET status = 'dead', finished_at = ?,
                                   error_type = 'LeaseExpired',
                                   error_text = 'lease expired before completion',
                                   lease_until = NULL, lease_token = NULL
                             WHERE id = ?
                            """,
                            (now, row["id"]),
                        )
                    else:
                        self._db.execute(
                            """
                            UPDATE jobs
                               SET status = 'pending', available_at = ?,
                                   error_type = 'LeaseExpired',
                                   error_text = 'lease expired, retry scheduled',
                                   lease_until = NULL, lease_token = NULL
                             WHERE id = ?
                            """,
                            (now, row["id"]),
                        )
                self._db.commit()
            except Exception:
                self._db.rollback()
                raise
        return recovered

    def expire_all_running(self) -> int:
        """启动时强制回收上一个 Manager 遗留的 running 任务（单 Manager 场景）。"""
        now = time.time()
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE jobs SET lease_until = ? WHERE status = 'running'",
                (now - 1,),
            )
            return cursor.rowcount

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute(
                "SELECT * FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
        return self._to_api(row) if row is not None else None

    def list(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise ValueError(f"limit must be in [1, 500], got {limit}")
        allowed = set(_STATUSES)
        if status is not None and status not in allowed:
            raise ValueError(f"status must be one of {sorted(allowed)}, got {status!r}")
        with self._lock:
            if status is None:
                rows = self._db.execute(
                    "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
            else:
                rows = self._db.execute(
                    "SELECT * FROM jobs WHERE status = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
        return [self._to_api(row) for row in rows]

    def requeue(self, job_id: str) -> bool:
        """把死信任务重新放回 pending；保留原 max_attempts，重置尝试次数。"""
        now = time.time()
        with self._lock, self._db:
            cursor = self._db.execute(
                """
                UPDATE jobs
                   SET status = 'pending', attempts = 0, available_at = ?,
                       started_at = NULL, finished_at = NULL, heartbeat_at = NULL,
                       lease_until = NULL, lease_token = NULL,
                       result_json = NULL, error_type = NULL, error_text = NULL
                 WHERE id = ? AND status = 'dead'
                """,
                (now, job_id),
            )
        return cursor.rowcount > 0

    def reprioritize(
        self, job_id: str, priority: int | None = None, *, level: str | None = None
    ) -> bool:
        """调整待执行任务的等级/优先级；运行中/终态任务不允许改。"""
        if level is not None:
            level = normalize_level(level)
            priority = priority_for_level(level)
        elif priority is not None:
            if isinstance(priority, bool) or not isinstance(priority, int):
                raise ValueError(f"priority must be an integer, got {priority!r}")
            level = level_for_priority(priority)
        else:
            raise ValueError("reprioritize needs priority or level")
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE jobs SET priority = ?, level = ? "
                "WHERE id = ? AND status = 'pending'",
                (priority, level, job_id),
            )
        return cursor.rowcount > 0

    def pending_count(self) -> int:
        with self._lock:
            row = self._db.execute(
                "SELECT COUNT(*) AS n FROM jobs WHERE status IN ('pending', 'running')"
            ).fetchone()
        return int(row["n"])

    def counts(self) -> dict[str, int]:
        """按状态统计任务数（指标用）；未出现的状态补 0，便于导出固定族。"""
        result = dict.fromkeys(_STATUSES, 0)
        with self._lock:
            rows = self._db.execute(
                "SELECT status, COUNT(*) AS n FROM jobs GROUP BY status"
            ).fetchall()
        for row in rows:
            result[str(row["status"])] = int(row["n"])
        return result

    # ------------------------------------------------------------------ P-05 保留/归档/容量
    def _effective_max_terminal_jobs(self) -> int:
        return (
            self._max_terminal_jobs
            if self._max_terminal_jobs is not None
            else int(_MAX_TERMINAL_JOBS)
        )

    def prune_policy(self) -> dict[str, Any]:
        """返回当前终态保留/归档策略（仅供 jobs.db，不影响审计等独立策略）。"""
        return {
            "terminal_retention_seconds": self._terminal_retention_seconds,
            "max_terminal_jobs": self._effective_max_terminal_jobs(),
            "archive_enabled": self._archive_enabled,
            "archive_retention_seconds": self._archive_retention_seconds,
            "auto_prune_every": int(_PRUNE_EVERY),
        }

    def _terminal_counts_locked(self, cutoff: float) -> tuple[int, int]:
        row = self._db.execute(
            """
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(
                       CASE WHEN COALESCE(finished_at, created_at) < ?
                            THEN 1 ELSE 0 END
                   ), 0) AS old
              FROM jobs
             WHERE status IN ('succeeded', 'dead')
            """,
            (cutoff,),
        ).fetchone()
        return int(row["total"]), int(row["old"])

    def _select_terminal_candidates_locked(
        self, now: float, retention_seconds: float, max_rows: int
    ) -> tuple[_RowList, int, int]:
        """选出需要清理的终态行：时间过期优先，再按容量上限删最旧溢出。

        行按 ``COALESCE(finished_at, created_at)`` 升序排列，因此时间过期行是
        排序前缀，候选数 = max(过期数, 超出容量数)。返回 ``(rows, by_time, by_capacity)``。
        """
        cutoff = now - retention_seconds
        total, old = self._terminal_counts_locked(cutoff)
        if total <= 0:
            return [], 0, 0
        capacity_over = max(total - max_rows, 0)
        candidate_count = min(max(old, capacity_over), total)
        if candidate_count <= 0:
            return [], 0, 0
        rows = self._db.execute(
            """
            SELECT * FROM jobs
             WHERE status IN ('succeeded', 'dead')
             ORDER BY COALESCE(finished_at, created_at) ASC, created_at ASC, id ASC
             LIMIT ?
            """,
            (candidate_count,),
        ).fetchall()
        by_time = min(old, len(rows))
        return rows, by_time, len(rows) - by_time

    def _archive_rows_locked(self, rows: _RowList, now: float) -> int:
        """把终态 job 完整行以 JSON 写入 archived_jobs（与删除同一事务）。"""
        for row in rows:
            payload = {column: row[column] for column in row.keys()}
            encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            self._db.execute(
                """
                INSERT INTO archived_jobs
                    (id, status, finished_at, archived_at, job_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(row["id"]),
                    str(row["status"]),
                    row["finished_at"],
                    float(now),
                    encoded,
                ),
            )
        return len(rows)

    def _delete_rows_locked(self, rows: _RowList) -> int:
        if not rows:
            return 0
        ids = [(str(row["id"]),) for row in rows]
        self._db.executemany("DELETE FROM jobs WHERE id = ?", ids)
        return len(ids)

    def _count_expired_archive_locked(self, now: float) -> int:
        if not self._archive_enabled or self._archive_retention_seconds is None:
            return 0
        cutoff = now - self._archive_retention_seconds
        row = self._db.execute(
            "SELECT COUNT(*) AS n FROM archived_jobs WHERE archived_at < ?",
            (cutoff,),
        ).fetchone()
        return int(row["n"])

    def _delete_expired_archive_locked(self, now: float) -> int:
        if not self._archive_enabled or self._archive_retention_seconds is None:
            return 0
        cutoff = now - self._archive_retention_seconds
        cursor = self._db.execute(
            "DELETE FROM archived_jobs WHERE archived_at < ?", (cutoff,)
        )
        return max(int(cursor.rowcount), 0)

    def _apply_prune_locked(self, rows: _RowList, now: float) -> tuple[int, int, int]:
        """先归档再删除终态行，最后清理超过 archive_retention 的旧归档。"""
        archived = 0
        if rows and self._archive_enabled:
            archived = self._archive_rows_locked(rows, now)
        deleted = self._delete_rows_locked(rows)
        expired = self._delete_expired_archive_locked(now)
        return archived, deleted, expired

    def prune_terminal(
        self,
        now: float | None = None,
        retention_seconds: float | None = None,
        max_rows: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """显式清理终态 job：按时间保留 + 容量第二道防线 + 先归档后删除。

        ``dry_run=True`` 只计算候选与预计动作，不写入/删除任何行。策略参数非法
        直接抛 ``ValueError``；事务失败回滚，jobs 与归档表保持一致。
        """
        if not isinstance(dry_run, bool):
            raise ValueError(f"dry_run must be a bool, got {dry_run!r}")
        stamp = _validate_now(now)
        retention = (
            self._terminal_retention_seconds
            if retention_seconds is None
            else _validate_positive_seconds(retention_seconds, "retention_seconds")
        )
        limit = (
            self._effective_max_terminal_jobs()
            if max_rows is None
            else _validate_max_rows(max_rows)
        )
        cutoff = stamp - retention
        archive_cutoff = (
            stamp - self._archive_retention_seconds
            if self._archive_enabled and self._archive_retention_seconds is not None
            else None
        )
        with self._lock:
            if dry_run:
                rows, by_time, by_capacity = self._select_terminal_candidates_locked(
                    stamp, retention, limit
                )
                would_archive = len(rows) if self._archive_enabled else 0
                would_expired = self._count_expired_archive_locked(stamp)
                return {
                    "dry_run": True,
                    "applied": False,
                    "now": stamp,
                    "cutoff": cutoff,
                    "retention_seconds": retention,
                    "max_rows": limit,
                    "archive_enabled": self._archive_enabled,
                    "archive_expired_cutoff": archive_cutoff,
                    "candidates": len(rows),
                    "by_time": by_time,
                    "by_capacity": by_capacity,
                    "would_archive": would_archive,
                    "would_delete": len(rows),
                    "would_archive_expired_delete": would_expired,
                    "archived": 0,
                    "deleted": 0,
                    "archive_expired_deleted": 0,
                }
            self._db.execute("BEGIN IMMEDIATE")
            try:
                rows, by_time, by_capacity = self._select_terminal_candidates_locked(
                    stamp, retention, limit
                )
                would_expired = self._count_expired_archive_locked(stamp)
                archived, deleted, expired = self._apply_prune_locked(rows, stamp)
                self._db.commit()
            except Exception:
                if self._db.in_transaction:
                    self._db.rollback()
                raise
            return {
                "dry_run": False,
                "applied": True,
                "now": stamp,
                "cutoff": cutoff,
                "retention_seconds": retention,
                "max_rows": limit,
                "archive_enabled": self._archive_enabled,
                "archive_expired_cutoff": archive_cutoff,
                "candidates": len(rows),
                "by_time": by_time,
                "by_capacity": by_capacity,
                "would_archive": len(rows) if self._archive_enabled else 0,
                "would_delete": len(rows),
                "would_archive_expired_delete": would_expired,
                "archived": archived,
                "deleted": deleted,
                "archive_expired_deleted": expired,
            }

    def archive_stats(self, now: float | None = None) -> dict[str, Any]:
        """jobs / 归档表统计（供观测与容量评估）。"""
        stamp = _validate_now(now)
        with self._lock:
            counts = self.counts()
            term = self._db.execute(
                """
                SELECT COUNT(*) AS n,
                       MIN(COALESCE(finished_at, created_at)) AS oldest,
                       MAX(COALESCE(finished_at, created_at)) AS newest
                  FROM jobs
                 WHERE status IN ('succeeded', 'dead')
                """
            ).fetchone()
            archive = self._db.execute(
                """
                SELECT COUNT(*) AS n,
                       MIN(archived_at) AS oldest,
                       MAX(archived_at) AS newest
                  FROM archived_jobs
                """
            ).fetchone()
        return {
            "now": stamp,
            "jobs": counts,
            "jobs_total": sum(counts.values()),
            "terminal_jobs": int(term["n"]),
            "archived_jobs": int(archive["n"]),
            "oldest_terminal_finished_at": (
                None if term["oldest"] is None else float(term["oldest"])
            ),
            "newest_terminal_finished_at": (
                None if term["newest"] is None else float(term["newest"])
            ),
            "oldest_archived_at": (
                None if archive["oldest"] is None else float(archive["oldest"])
            ),
            "newest_archived_at": (
                None if archive["newest"] is None else float(archive["newest"])
            ),
            "archive_enabled": self._archive_enabled,
            "archive_retention_seconds": self._archive_retention_seconds,
            "terminal_retention_seconds": self._terminal_retention_seconds,
            "max_terminal_jobs": self._effective_max_terminal_jobs(),
        }

    def _row_payload_bytes_locked(self) -> tuple[int, float, int, float]:
        job_row = self._db.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(
                       COALESCE(LENGTH(CAST(id AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(label AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(class_path, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(service_name, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(kwargs_json AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(result_json, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(error_type, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(error_text, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(COALESCE(lease_token, '') AS BLOB)), 0)
                   ), 0) AS payload
              FROM jobs
            """
        ).fetchone()
        archive_row = self._db.execute(
            """
            SELECT COUNT(*) AS n,
                   COALESCE(SUM(
                       COALESCE(LENGTH(CAST(COALESCE(job_json, '') AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(id AS BLOB)), 0) +
                       COALESCE(LENGTH(CAST(status AS BLOB)), 0)
                   ), 0) AS payload
              FROM archived_jobs
            """
        ).fetchone()
        job_count = int(job_row["n"])
        job_avg = (
            round(
                (int(job_row["payload"]) + job_count * _ROW_OVERHEAD_BYTES) / job_count,
                2,
            )
            if job_count
            else 0.0
        )
        archive_count = int(archive_row["n"])
        archive_avg = (
            round(
                (int(archive_row["payload"]) + archive_count * _ROW_OVERHEAD_BYTES)
                / archive_count,
                2,
            )
            if archive_count
            else 0.0
        )
        return job_count, job_avg, archive_count, archive_avg

    def capacity_report(self, now: float | None = None) -> dict[str, Any]:
        """容量评估：当前行数/字节/行均大小、日速率与 7/30/90 天估算与建议阈值。"""
        stamp = _validate_now(now)
        with self._lock:
            counts = self.counts()
            archived_count = int(
                self._db.execute("SELECT COUNT(*) AS n FROM archived_jobs").fetchone()[
                    "n"
                ]
            )
            rate_row = self._db.execute(
                """
                SELECT COUNT(*) AS n
                  FROM jobs
                 WHERE status IN ('succeeded', 'dead')
                   AND COALESCE(finished_at, created_at) >= ?
                   AND COALESCE(finished_at, created_at) <= ?
                """,
                (stamp - 86_400.0, stamp),
            ).fetchone()
            span_row = self._db.execute(
                """
                SELECT MIN(COALESCE(finished_at, created_at)) AS oldest,
                       MAX(COALESCE(finished_at, created_at)) AS newest
                  FROM jobs
                 WHERE status IN ('succeeded', 'dead')
                """
            ).fetchone()
            _, avg_job_row_bytes, _, avg_archive_row_bytes = (
                self._row_payload_bytes_locked()
            )

        db_path = Path(self._path)
        db_bytes = _file_size(db_path)
        wal_bytes = _file_size(Path(f"{self._path}-wal"))
        shm_bytes = _file_size(Path(f"{self._path}-shm"))
        terminal_last_24h = int(rate_row["n"])
        daily_rate = float(terminal_last_24h)
        if span_row["oldest"] is None or span_row["newest"] is None:
            observed_span_seconds = 0.0
        else:
            observed_span_seconds = max(
                float(span_row["newest"]) - float(span_row["oldest"]), 0.0
            )
        retention_days = self._terminal_retention_seconds / 86_400.0
        archive_days = (
            self._archive_retention_seconds / 86_400.0
            if self._archive_enabled and self._archive_retention_seconds is not None
            else None
        )
        active_rows = int(counts.get("pending", 0)) + int(counts.get("running", 0))
        projections: dict[str, dict[str, Any]] = {}
        for horizon in (7, 30, 90):
            terminal_days = min(float(horizon), retention_days)
            projected_terminal_rows = math.ceil(daily_rate * terminal_days)
            if self._archive_enabled and archive_days is not None:
                projected_archived_rows = math.ceil(
                    daily_rate * min(float(horizon), archive_days)
                )
                archive_unbounded = False
            elif self._archive_enabled:
                projected_archived_rows = math.ceil(daily_rate * float(horizon))
                archive_unbounded = True
            else:
                projected_archived_rows = 0
                archive_unbounded = False
            jobs_bytes = math.ceil(projected_terminal_rows * avg_job_row_bytes)
            archived_bytes = math.ceil(projected_archived_rows * avg_archive_row_bytes)
            projections[f"{horizon}d"] = {
                "horizon_days": horizon,
                "terminal_days": round(terminal_days, 6),
                "projected_jobs_rows": projected_terminal_rows,
                "projected_archived_rows": projected_archived_rows,
                "projected_jobs_bytes": jobs_bytes,
                "projected_archived_bytes": archived_bytes,
                "projected_storage_bytes": (
                    jobs_bytes + archived_bytes + _SQLITE_BASE_OVERHEAD_BYTES
                ),
                "archive_unbounded": archive_unbounded,
            }
        steady_terminal_rows = math.ceil(daily_rate * retention_days)
        projected_90d = int(projections["90d"]["projected_storage_bytes"])
        recommended = {
            "max_terminal_jobs": max(
                self._effective_max_terminal_jobs(),
                math.ceil(steady_terminal_rows * 1.5),
            ),
            "max_queue": self._max_queue,
            "warn_db_bytes": max(64 * 1024 * 1024, math.ceil(projected_90d * 1.5)),
            "critical_db_bytes": max(256 * 1024 * 1024, math.ceil(projected_90d * 3.0)),
            "archive_retention_seconds": self._archive_retention_seconds,
        }
        return {
            "now": stamp,
            "job_db": self._path,
            "db_bytes": db_bytes,
            "wal_bytes": wal_bytes,
            "shm_bytes": shm_bytes,
            "total_disk_bytes": db_bytes + wal_bytes + shm_bytes,
            "jobs": counts,
            "jobs_total": sum(counts.values()),
            "active_jobs": active_rows,
            "terminal_jobs": int(counts.get("succeeded", 0))
            + int(counts.get("dead", 0)),
            "archived_jobs": archived_count,
            "avg_job_row_bytes": avg_job_row_bytes,
            "avg_archived_row_bytes": avg_archive_row_bytes,
            "row_bytes_basis": (
                "sqlite text payload bytes + "
                f"{_ROW_OVERHEAD_BYTES} fixed overhead per row"
            ),
            "rate_window_seconds": 86_400.0,
            "terminal_last_24h": terminal_last_24h,
            "daily_rate_jobs": daily_rate,
            "observed_span_seconds": round(observed_span_seconds, 3),
            "policy": self.prune_policy(),
            "projections": projections,
            "recommended_thresholds": recommended,
        }

    def close(self) -> None:
        """关闭 SQLite 连接；重复调用是安全的。

        L-P1-02：先置 ``_closed`` 再关连接。仍在收尾的执行线程之后的写回会拿到
        ``JobQueueClosed``（调用方据此保留租约），不会撞上
        ``sqlite3.ProgrammingError``。
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._conn.close()
            self._storage_guard.close()

    @staticmethod
    def _to_api(row: sqlite3.Row) -> dict[str, Any]:
        status_map = {
            "pending": "pending",
            "running": "in_progress",
            "succeeded": "done",
            "dead": "error",
        }
        result = None
        if row["result_json"]:
            try:
                result = json.loads(row["result_json"])
            except json.JSONDecodeError:
                result = {"_invalid_json": True}
        error = None
        if row["status"] == "dead":
            error = {
                "type": row["error_type"] or "JobFailed",
                # 沿用 API 的错误脱敏策略，完整异常只写服务端日志
                "message": "task execution failed",
                "attempts": row["attempts"],
                "dead": True,
            }
        return {
            "task_id": row["id"],
            "seq": row["seq"],
            "label": row["label"],
            "request_id": row["request_id"] or "",
            "status": status_map.get(row["status"], row["status"]),
            "level": row["level"],
            "priority": row["priority"],
            "result": result,
            "error": error,
            "attempts": row["attempts"],
            "max_attempts": row["max_attempts"],
            "created_at": _iso(row["created_at"]),
            "started_at": _iso(row["started_at"]),
            "heartbeat_at": _iso(row["heartbeat_at"]),
            "finished_at": _iso(row["finished_at"]),
        }

    def _prune_locked(self, now: float) -> None:
        """自动摊销清理：每 `_PRUNE_EVERY` 次入队按时间+容量策略检查一次。

        候选选择与显式 ``prune_terminal`` 共用同一逻辑；必须在调用方事务里执行，
        先归档再删除终态行，避免数据丢失。
        """
        self._enqueues_since_prune += 1
        if self._enqueues_since_prune < _PRUNE_EVERY:
            return
        self._enqueues_since_prune = 0
        rows, _by_time, _by_capacity = self._select_terminal_candidates_locked(
            now,
            self._terminal_retention_seconds,
            self._effective_max_terminal_jobs(),
        )
        self._apply_prune_locked(rows, now)


@dataclass(frozen=True)
class StopReport:
    """``JobRunner.stop()`` 的结果：停机是否真正排空。

    - ``drained=True``：所有在跑任务都已写回终态，此时关闭 SQLite 是安全的。
    - ``drained=False``：``drain_timeout`` 内仍有任务在跑，``abandoned`` 列出
      被放弃写回的 job id；它们的租约被保留，重启后按 at-least-once 恢复。
    """

    drained: bool
    abandoned: tuple[str, ...] = ()


_current_job_cancel_event: ContextVar[threading.Event | None] = ContextVar(
    "current_job_cancel_event", default=None
)


def current_job_cancel_event() -> threading.Event | None:
    """供长任务协作检查取消/超时事件；非 JobRunner 线程返回 ``None``。"""
    return _current_job_cancel_event.get()


class JobRunner:
    """从持久队列领取任务并执行；失败重试，超限进死信。"""

    def __init__(
        self,
        store: JobQueueStore,
        execute: Callable[[dict[str, Any]], Any],
        *,
        concurrency: int = 8,
        lease_seconds: float = 300.0,
        max_attempts: int = 3,
        poll_interval: float = 0.5,
        recover_on_start: bool = True,
        drain_timeout: float = 5.0,
        job_timeout_seconds: float | None = None,
    ) -> None:
        if concurrency < 1:
            raise ValueError(f"concurrency must be >= 1, got {concurrency}")
        if lease_seconds <= 0:
            raise ValueError(f"lease_seconds must be > 0, got {lease_seconds}")
        if drain_timeout <= 0:
            raise ValueError(f"drain_timeout must be > 0, got {drain_timeout}")
        if job_timeout_seconds is not None and (
            isinstance(job_timeout_seconds, bool)
            or not isinstance(job_timeout_seconds, (int, float))
            or job_timeout_seconds <= 0
        ):
            raise ValueError(
                f"job_timeout_seconds must be > 0 or None, got {job_timeout_seconds!r}"
            )
        self._store = store
        self._execute = execute
        self._concurrency = concurrency
        self._lease = lease_seconds
        self._max_attempts = max_attempts
        self._poll = poll_interval
        self._recover_on_start = recover_on_start
        self._drain_timeout = float(drain_timeout)
        self._recover_interval = max(lease_seconds / 3.0, 0.5)
        self._last_recover = 0.0
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._active: dict[str, str] = {}  # job_id -> token
        self._renewed_at: dict[str, float] = {}  # job_id -> monotonic 续租时间
        self._lease_renew_failures = 0
        self._lease_lost = 0
        self._job_timeout = (
            None if job_timeout_seconds is None else float(job_timeout_seconds)
        )
        self._timers: dict[str, threading.Timer] = {}
        self._timed_out: set[str] = set()
        self._timeout_count = 0
        self._cancel_events: dict[str, threading.Event] = {}
        self._active_lock = threading.Lock()
        self._pool = BoundedDaemonThreadPool(concurrency, name_prefix="job-worker")

    def start(self) -> None:
        if self._pool.closed:
            raise RuntimeError("job runner thread pool is closed")
        # 单 Manager 场景：启动时立即回收上次遗留的 running 任务。
        # 多实例/协调模式必须关掉（recover_on_start=False）：同库里的 running
        # 可能是别的 Manager 正在跑的任务，强制回收会导致重复执行。
        expired = self._store.expire_all_running() if self._recover_on_start else 0
        recovered = self._store.recover_expired()
        self._last_recover = time.monotonic()
        if expired or recovered:
            logger.info(
                "job queue recovery: expired_running=%d recovered=%d",
                expired,
                len(recovered),
            )
        self._pool.start()
        self._thread = threading.Thread(
            target=self._loop, name="job-runner", daemon=True
        )
        self._thread.start()
        self._wake.set()

    def wake(self) -> None:
        """有新任务入队或任务完成时唤醒调度线程，避免等轮询间隔。"""
        self._wake.set()

    def active_jobs(self) -> tuple[str, ...]:
        """当前仍在执行的 job id（停机排障 / 测试断言用）。"""
        with self._active_lock:
            return tuple(sorted(self._active))

    @property
    def alive(self) -> bool:
        """调度线程是否存活（/ready 观测用）。"""
        return self._thread is not None and self._thread.is_alive()

    def lease_stats(self) -> dict[str, int]:
        """租约续期失败/丢失计数，供运维确认是否存在重复执行风险。"""
        with self._active_lock:
            return {
                "renew_failures": self._lease_renew_failures,
                "lease_lost": self._lease_lost,
                "active": len(self._active),
            }

    def pool_stats(self) -> dict[str, Any]:
        """执行线程池快照（固定 worker、排队/在跑/完成/失败）。"""
        return self._pool.stats()

    def timeout_stats(self) -> dict[str, Any]:
        """执行超时观测：配置阈值、累计超时数、活跃 timer/超时任务数。"""
        with self._active_lock:
            return {
                "job_timeout_seconds": self._job_timeout,
                "timed_out_total": self._timeout_count,
                "timers": len(self._timers),
                "timed_out_active": len(self._timed_out),
            }

    def stop(self, drain_timeout: float | None = None) -> StopReport:
        """停止领取 → 排空在跑任务 → 超时则显式升级，返回可判定的停机结果。

        旧实现只盲等 2s 就返回，调用方随后关闭 SQLite，仍在跑的执行线程再写回
        就会撞上 ``sqlite3.ProgrammingError``，任务终态也没人知道。现在的顺序：

        1. 置 ``_stop_event``：不再 claim 新任务（`_pump` 首行即检查）；
        2. join 调度线程（不再有新 job 进入 `_active`）；
        3. 按 ``drain_timeout`` 等 `_active` 清空 —— 正常停机在这里排空；
        4. 超时则**升级为显式失败**：返回 ``drained=False`` + 被放弃的 job id，
           由调用方决定是否继续关库。被放弃任务的租约保持不变，
           重启后按 at-least-once 恢复（这是既有语义，不是静默丢失）。
        """
        timeout = self._drain_timeout if drain_timeout is None else float(drain_timeout)
        if timeout <= 0:
            raise ValueError(f"drain_timeout must be > 0, got {timeout}")
        self._stop_event.set()
        self._wake.set()
        if self._thread is not None:
            self._thread.join(2.0)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._active_lock:
                idle = not self._active
            if idle:
                self._cancel_all_timers()
                self._pool.shutdown(wait=True, timeout=0.5)
                return StopReport(drained=True)
            time.sleep(0.05)
        abandoned = self.active_jobs()
        self._cancel_all_timers()
        if abandoned:
            logger.error(
                "job queue drain timed out after %.1fs: %d job(s) still running (%s); "
                "保留租约，重启后按 at-least-once 恢复",
                timeout,
                len(abandoned),
                ",".join(job_id[:8] for job_id in abandoned),
            )
            self._pool.shutdown(wait=False)
            return StopReport(drained=False, abandoned=abandoned)
        self._pool.shutdown(wait=False)
        return StopReport(drained=True)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake.wait(self._poll)
            self._wake.clear()
            if self._stop_event.is_set():
                break
            try:
                self._recover_if_due()
                self._renew_active()
                self._pump()
            except JobQueueClosed:
                # 停机收尾阶段队列已关闭：调度线程安静退出，不刷栈
                logger.debug("job runner stopped: queue closed")
                break
            except Exception:
                logger.exception("job runner loop failed")

    def _recover_if_due(self) -> None:
        """回收过期租约；无在跑任务时按 `lease/3` 节流，避免每次唤醒都写锁。

        每轮唤醒都起 `BEGIN IMMEDIATE` 会和 enqueue 的写事务在同一 SQLite
        单写者上互排队（实测 e2e 只有纯入队的 1/7）。
        """
        with self._active_lock:
            active_ids = set(self._active)
        now = time.monotonic()
        if not active_ids and now - self._last_recover < self._recover_interval:
            return
        # 本地仍在执行的 job 不参与本地过期回收：续租短暂失败时旧线程尚未退出，
        # 若把同一 job 放回 pending 再被本进程 claim，会造成重复执行副作用。
        self._store.recover_expired(exclude_ids=active_ids)
        self._last_recover = now

    def _renew_active(self) -> None:
        # 租约较长时无需每个轮询周期都写 SQLite；按 1/3 租约续租即可，
        # 既保证安全余量，也避免长期运行任务的 WAL 写放大。
        interval = max(self._lease / 3.0, 0.05)
        now = time.monotonic()
        with self._active_lock:
            active = list(self._active.items())
            renewed = dict(self._renewed_at)
        for job_id, token in active:
            if now - renewed.get(job_id, 0.0) < interval:
                continue
            try:
                ok = self._store.renew(job_id, token, self._lease)
            except Exception:
                with self._active_lock:
                    self._lease_renew_failures += 1
                logger.exception("job lease renew failed: %s", job_id)
                continue
            if ok:
                with self._active_lock:
                    self._renewed_at[job_id] = now
            else:
                with self._active_lock:
                    self._lease_lost += 1
                logger.error(
                    "job %s lease lost before renewal；执行结果将按 stale lease 丢弃"
                    "（不会由本进程重复回收）",
                    job_id,
                )

    def _pump(self) -> None:
        while not self._stop_event.is_set():
            with self._active_lock:
                if len(self._active) >= self._concurrency:
                    return
            job = self._store.claim("manager", self._lease)
            if job is None:
                return
            job["max_attempts"] = job.get("max_attempts", self._max_attempts)
            job_id = str(job["id"])
            token = str(job["lease_token"])
            with self._active_lock:
                self._active[job_id] = token
                self._renewed_at[job_id] = time.monotonic()
                self._cancel_events[job_id] = threading.Event()
                if self._job_timeout is not None:
                    timer = threading.Timer(
                        self._job_timeout,
                        self._on_job_timeout,
                        args=(job_id, token),
                    )
                    timer.daemon = True
                    self._timers[job_id] = timer
                    timer.start()
            try:
                self._pool.submit(
                    functools.partial(self._run_one, job),
                    name=f"job-{job_id[:8]}",
                )
            except ThreadPoolClosed:
                with self._active_lock:
                    self._drop_job_state_locked(job_id)
                logger.warning(
                    "job %s 未能提交：执行线程池已关闭，租约保留待恢复", job_id
                )
                return
            except Exception:
                with self._active_lock:
                    self._drop_job_state_locked(job_id)
                raise

    def _drop_job_state_locked(self, job_id: str) -> None:
        self._active.pop(job_id, None)
        self._renewed_at.pop(job_id, None)
        self._cancel_events.pop(job_id, None)
        self._timed_out.discard(job_id)
        timer = self._timers.pop(job_id, None)
        if timer is not None:
            timer.cancel()

    def _cancel_all_timers(self) -> None:
        with self._active_lock:
            timers = list(self._timers.values())
            for timer in timers:
                timer.cancel()
            self._timers.clear()

    def _on_job_timeout(self, job_id: str, token: str) -> None:
        """硬超时：标记失败并释放调度槽；阻塞线程无法被强杀，晚到结果须忽略。"""
        with self._active_lock:
            if job_id not in self._active or job_id in self._timed_out:
                return
            self._timed_out.add(job_id)
            self._timeout_count += 1
            self._active.pop(job_id, None)
            self._renewed_at.pop(job_id, None)
            self._timers.pop(job_id, None)
            event = self._cancel_events.get(job_id)
            if event is not None:
                event.set()
        timeout = self._job_timeout
        logger.error(
            "job %s exceeded hard timeout %ss; marking failed and freeing slot",
            job_id,
            timeout,
        )
        try:
            status = self._store.fail(
                job_id,
                token,
                "JobTimeoutError",
                f"JobTimeoutError: exceeded {timeout}s execution timeout",
            )
            logger.info("job %s -> %s (timeout)", job_id, status)
        except JobQueueClosed:
            logger.warning(
                "job %s timeout bookkeeping skipped: queue closed; lease will recover",
                job_id,
            )
        except Exception:
            logger.exception("job %s timeout bookkeeping failed", job_id)
        self._wake.set()

    def _run_one(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        with self._active_lock:
            cancel_event = self._cancel_events.get(job_id) or threading.Event()
        context_token = _current_job_cancel_event.set(cancel_event)
        try:
            with request_log_context(
                request_id=str(job.get("request_id") or job_id),
                trace_id=job_id,
            ):
                self._run_one_inner(job)
        finally:
            _current_job_cancel_event.reset(context_token)

    def _run_one_inner(self, job: dict[str, Any]) -> None:
        job_id = str(job["id"])
        token = str(job["lease_token"])
        try:
            try:
                result = self._execute(job)
            except Exception as exc:
                with self._active_lock:
                    timed_out = job_id in self._timed_out
                    if not timed_out:
                        timer = self._timers.pop(job_id, None)
                        if timer is not None:
                            timer.cancel()
                if timed_out:
                    logger.warning(
                        "job %s raised after hard timeout; late failure ignored: %s",
                        job_id,
                        type(exc).__name__,
                    )
                else:
                    logger.exception(
                        "job %s failed (attempt %s)", job_id, job.get("attempts")
                    )
                    try:
                        status = self._store.fail(
                            job_id,
                            token,
                            type(exc).__name__,
                            f"{type(exc).__name__}: {exc}",
                        )
                        logger.info("job %s -> %s", job_id, status)
                    except JobQueueClosed:
                        logger.warning(
                            "job %s 失败结果未落盘：队列已关闭，租约保留待重启恢复",
                            job_id,
                        )
                    except Exception:
                        logger.exception("job %s fail bookkeeping failed", job_id)
            else:
                with self._active_lock:
                    timed_out = job_id in self._timed_out
                    if not timed_out:
                        timer = self._timers.pop(job_id, None)
                        if timer is not None:
                            timer.cancel()
                if timed_out:
                    logger.warning(
                        "job %s completed after hard timeout; late result ignored",
                        job_id,
                    )
                else:
                    try:
                        if not self._store.succeed(job_id, token, result):
                            logger.warning(
                                "job %s completion ignored (stale lease)", job_id
                            )
                    except JobQueueClosed:
                        logger.warning(
                            "job %s 成功结果未落盘：停机超过 drain_timeout 且队列已关闭，"
                            "租约保留，重启后按 at-least-once 恢复",
                            job_id,
                        )
                    except Exception:
                        logger.exception("job %s success bookkeeping failed", job_id)
        finally:
            with self._active_lock:
                self._drop_job_state_locked(job_id)
            self._wake.set()
