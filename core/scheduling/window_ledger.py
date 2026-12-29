"""调度窗口持久台账：fire_id 跨重启幂等。

与 ``core/delivery`` 的消息 inbox 完全独立：调度窗口需要按日期查询、支持补跑、
不可自动裁剪（金融审计要求），生命周期与消息消费不同。

语义：
- 同一 ``(task_name, window_start)`` 至多一条记录；
- ``applied`` 后重投返回"已执行"，不再触发；
- ``skipped`` 的窗口不再补跑（除非显式 ``reset_window``）；
- ``failed`` 的窗口允许重试；
- 不自动清理，仅提供显式 ``prune_applied(before)``。

durability：``synchronous=FULL``，宁可牺牲写入吞吐，也不接受"已确认执行的窗口掉电丢失"。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Final, Literal

from task_engine.core.storage_guard import open_guarded_sqlite

log = logging.getLogger(__name__)

WINDOW_STATES: Final[tuple[str, ...]] = ("pending", "applied", "skipped", "failed")
WindowOutcome = Literal["new", "applied", "skipped"]

_MAX_ERROR_CHARS: Final = 2_000
_MAX_QUERY_LIMIT: Final = 1_000


def _validate_limit(limit: int) -> int:
    """查询 limit 必须是有界正整数，禁止 -1/0/bool/超上限造成无界读取。"""
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or limit < 1
        or limit > _MAX_QUERY_LIMIT
    ):
        raise ValueError(
            f"limit must be an int in [1, {_MAX_QUERY_LIMIT}], got {limit!r}"
        )
    return limit


_SCHEMA = """
CREATE TABLE IF NOT EXISTS schedule_windows (
    task_name     TEXT NOT NULL,
    window_start  TEXT NOT NULL,
    fire_id       TEXT NOT NULL,
    state         TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    first_seen_at REAL NOT NULL,
    updated_at    REAL NOT NULL,
    result_json   TEXT,
    last_error    TEXT,
    PRIMARY KEY (task_name, window_start)
);
CREATE INDEX IF NOT EXISTS idx_schedule_windows_state
    ON schedule_windows (task_name, state, window_start);
CREATE INDEX IF NOT EXISTS idx_schedule_windows_time
    ON schedule_windows (task_name, window_start);
"""


def _dumps(value: Any) -> str:
    """序列化必须是可逆的 JSON：不可序列化就直接失败，不做字符串化兜底。"""
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise TypeError(f"window result is not JSON-serializable: {exc}") from exc


def _loads(text: str | None, *, fire_id: str) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"window {fire_id} holds invalid JSON: {exc}") from exc


def _require_text(value: str, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


class WindowLedger:
    """SQLite 持久窗口台账；所有方法线程安全，遵守单进程单写者约束。"""

    def __init__(self, path: str | Path) -> None:
        self._path = str(Path(path).expanduser().resolve())
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn, self._storage_guard = open_guarded_sqlite(self._path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)

    # ------------------------------------------------------------ 窗口生命周期
    def begin_window(
        self, task_name: str, window_start: str, *, now: float | None = None
    ) -> WindowOutcome:
        """申请执行一个窗口。

        ``new`` 表示调用方应执行；``applied`` 表示已执行过，必须跳过；
        ``skipped`` 表示该窗口已被显式跳过，不再补跑。
        """
        _require_text(task_name, "task_name")
        _require_text(window_start, "window_start")
        stamp = time.time() if now is None else float(now)
        fire_id = f"{task_name}/{window_start}"
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT state FROM schedule_windows "
                    "WHERE task_name = ? AND window_start = ?",
                    (task_name, window_start),
                ).fetchone()
                if row is None:
                    self._conn.execute(
                        """
                        INSERT INTO schedule_windows
                            (task_name, window_start, fire_id, state, attempts,
                             first_seen_at, updated_at)
                        VALUES (?, ?, ?, 'pending', 0, ?, ?)
                        """,
                        (task_name, window_start, fire_id, stamp, stamp),
                    )
                    outcome: WindowOutcome = "new"
                elif row["state"] == "applied":
                    outcome = "applied"
                elif row["state"] == "skipped":
                    outcome = "skipped"
                else:
                    # pending 或 failed → 允许重试
                    self._conn.execute(
                        """
                        UPDATE schedule_windows
                           SET attempts = attempts + 1, updated_at = ?
                         WHERE task_name = ? AND window_start = ?
                        """,
                        (stamp, task_name, window_start),
                    )
                    outcome = "new"
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return outcome

    def complete_window(
        self,
        task_name: str,
        window_start: str,
        result: Any = None,
        *,
        now: float | None = None,
    ) -> bool:
        """把窗口标为已执行并保存结果；必须在副作用提交之后调用。"""
        stamp = time.time() if now is None else float(now)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE schedule_windows
                   SET state = 'applied', result_json = ?, updated_at = ?,
                       last_error = NULL
                 WHERE task_name = ? AND window_start = ?
                """,
                (_dumps(result), stamp, task_name, window_start),
            )
        return cursor.rowcount > 0

    def fail_window(
        self, task_name: str, window_start: str, error: str, *, now: float | None = None
    ) -> bool:
        """标记本次执行失败，允许后续重试。"""
        stamp = time.time() if now is None else float(now)
        text = (error or "unknown error")[:_MAX_ERROR_CHARS]
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE schedule_windows
                   SET state = 'failed', updated_at = ?, last_error = ?
                 WHERE task_name = ? AND window_start = ?
                """,
                (stamp, text, task_name, window_start),
            )
        return cursor.rowcount > 0

    def skip_window(
        self,
        task_name: str,
        window_start: str,
        reason: str,
        *,
        now: float | None = None,
    ) -> bool:
        """显式跳过一个窗口（deadline 过期或 misfire_policy=skip）。"""
        stamp = time.time() if now is None else float(now)
        text = (reason or "skipped")[:_MAX_ERROR_CHARS]
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO schedule_windows
                    (task_name, window_start, fire_id, state, attempts,
                     first_seen_at, updated_at, last_error)
                VALUES (?, ?, ?, 'skipped', 0, ?, ?, ?)
                ON CONFLICT(task_name, window_start) DO UPDATE SET
                    state = 'skipped', updated_at = ?, last_error = ?
                 WHERE schedule_windows.state != 'applied'
                """,
                (
                    task_name,
                    window_start,
                    f"{task_name}/{window_start}",
                    stamp,
                    stamp,
                    text,
                    stamp,
                    text,
                ),
            )
        return cursor.rowcount > 0

    def reset_window(self, task_name: str, window_start: str) -> bool:
        """显式复位 skipped/failed 窗口为 pending，允许补跑。"""
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                UPDATE schedule_windows
                   SET state = 'pending', updated_at = ?, last_error = NULL
                 WHERE task_name = ? AND window_start = ? AND state IN ('skipped', 'failed')
                """,
                (time.time(), task_name, window_start),
            )
        return cursor.rowcount > 0

    # ------------------------------------------------------------ 查询
    def window_state(self, task_name: str, window_start: str) -> str | None:
        """读取窗口状态；不存在返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM schedule_windows "
                "WHERE task_name = ? AND window_start = ?",
                (task_name, window_start),
            ).fetchone()
        return None if row is None else str(row["state"])

    def window_result(self, task_name: str, window_start: str) -> Any:
        """读取已执行结果；未执行返回 None。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT result_json FROM schedule_windows "
                "WHERE task_name = ? AND window_start = ?",
                (task_name, window_start),
            ).fetchone()
        if row is None:
            return None
        fire_id = f"{task_name}/{window_start}"
        return _loads(row["result_json"], fire_id=fire_id)

    def pending_windows(
        self, task_name: str, *, limit: int = 50
    ) -> list[dict[str, Any]]:
        """返回 pending/failed 窗口，按时间顺序；不改变状态。"""
        limit = _validate_limit(limit)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM schedule_windows
                 WHERE task_name = ? AND state IN ('pending', 'failed')
                 ORDER BY window_start
                 LIMIT ?
                """,
                (task_name, limit),
            ).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def applied_windows(
        self,
        task_name: str,
        *,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """按时间范围查询已执行窗口。"""
        limit = _validate_limit(limit)
        if since is not None and until is not None:
            sql = (
                "SELECT * FROM schedule_windows WHERE task_name = ? "
                "AND state = 'applied' AND window_start >= ? "
                "AND window_start <= ? ORDER BY window_start LIMIT ?"
            )
            params: list[Any] = [task_name, since, until, limit]
        elif since is not None:
            sql = (
                "SELECT * FROM schedule_windows WHERE task_name = ? "
                "AND state = 'applied' AND window_start >= ? "
                "ORDER BY window_start LIMIT ?"
            )
            params = [task_name, since, limit]
        elif until is not None:
            sql = (
                "SELECT * FROM schedule_windows WHERE task_name = ? "
                "AND state = 'applied' AND window_start <= ? "
                "ORDER BY window_start LIMIT ?"
            )
            params = [task_name, until, limit]
        else:
            sql = (
                "SELECT * FROM schedule_windows WHERE task_name = ? "
                "AND state = 'applied' ORDER BY window_start LIMIT ?"
            )
            params = [task_name, limit]
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def counts(self, task_name: str) -> dict[str, int]:
        result = dict.fromkeys(WINDOW_STATES, 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM schedule_windows "
                "WHERE task_name = ? GROUP BY state",
                (task_name,),
            ).fetchall()
        for row in rows:
            result[str(row["state"])] = int(row["n"])
        return result

    def stats(self, task_name: str) -> dict[str, Any]:
        """台账整体状态；不含 secret，可直接进快照/面板。"""
        return {
            "path": self._path,
            "durability": "sqlite-wal-synchronous=FULL",
            "task_name": task_name,
            "counts": self.counts(task_name),
        }

    # ------------------------------------------------------------ 生命周期
    def prune_applied(self, before: str, task_name: str | None = None) -> int:
        """显式清理 ``window_start < before`` 的已执行记录；不提供自动裁剪。"""
        if task_name is not None:
            sql = (
                "DELETE FROM schedule_windows WHERE state = 'applied' "
                "AND window_start < ? AND task_name = ?"
            )
            params: list[Any] = [before, task_name]
        else:
            sql = (
                "DELETE FROM schedule_windows WHERE state = 'applied' "
                "AND window_start < ?"
            )
            params = [before]
        with self._lock, self._conn:
            cursor = self._conn.execute(sql, params)
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            self._storage_guard.close()

    @property
    def path(self) -> str:
        return self._path

    # ------------------------------------------------------------ 内部
    def _row_to_dict(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_name": row["task_name"],
            "window_start": row["window_start"],
            "fire_id": row["fire_id"],
            "state": row["state"],
            "attempts": int(row["attempts"]),
            "first_seen_at": float(row["first_seen_at"]),
            "updated_at": float(row["updated_at"]),
            "result": _loads(row["result_json"], fire_id=row["fire_id"]),
            "last_error": row["last_error"] or "",
        }
