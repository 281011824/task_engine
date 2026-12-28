"""双人复核（dual control）：高风险动作必须有“他人”批准。

语义：
- 申请人创建审批单（``request``），申请人**不能**批准自己的单（``approve`` 直接拒绝）；
- 批准后进入 ``approved``，执行时必须 ``consume`` 一次性核销，防止同一审批被重放；
- 审批与动作/目标绑定：拿 A 动作的审批去执行 B 动作会被拒绝；
- 过期（默认 15 分钟）自动不可用；
- 持久化到 SQLite（``synchronous=FULL``）：重启后审批状态不丢，避免“重启即绕过”。

诚实边界：本表按库隔离，跨区域/跨库重放不在本批范围（见台账 BATCH-4 边界）。
"""

from __future__ import annotations

import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Final

from task_engine.core.storage_guard import open_guarded_sqlite

APPROVAL_STATES: Final[tuple[str, ...]] = ("pending", "approved", "consumed", "expired")
DEFAULT_TTL_SECONDS: Final = 900.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    requester   TEXT NOT NULL,
    reason      TEXT NOT NULL DEFAULT '',
    state       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL,
    approved_by TEXT NOT NULL DEFAULT '',
    approved_at REAL,
    consumed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_approvals_state ON approvals (state, expires_at);
"""


class ApprovalError(RuntimeError):
    """审批语义冲突（自审、过期、重放、作用域不符）；调用方必须拒绝该请求。"""


class ApprovalStore:
    """SQLite 持久审批台账；线程安全。"""

    def __init__(
        self, path: str | Path, *, ttl_seconds: float = DEFAULT_TTL_SECONDS
    ) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be > 0")
        self._ttl = float(ttl_seconds)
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

    # ------------------------------------------------------------- 申请
    def request(
        self,
        *,
        action: str,
        target: str,
        requester: str,
        reason: str = "",
        now: float | None = None,
    ) -> str:
        if not action or not target or not requester:
            raise ValueError("action/target/requester must be non-empty")
        stamp = time.time() if now is None else float(now)
        approval_id = uuid.uuid4().hex
        with self._lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO approvals
                    (approval_id, action, target, requester, reason, state,
                     created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    approval_id,
                    action,
                    target,
                    requester,
                    (reason or "")[:500],
                    stamp,
                    stamp + self._ttl,
                ),
            )
        return approval_id

    # ------------------------------------------------------------- 批准
    def approve(
        self, approval_id: str, approver: str, *, now: float | None = None
    ) -> dict[str, Any]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._get_locked(approval_id)
                if row is None:
                    raise ApprovalError(f"unknown approval {approval_id!r}")
                if row["requester"] == approver:
                    raise ApprovalError("requester cannot approve their own request")
                if row["state"] == "consumed":
                    raise ApprovalError("approval already consumed")
                if row["state"] == "approved":
                    raise ApprovalError("approval already approved by another approver")
                if float(row["expires_at"]) <= stamp:
                    self._conn.execute(
                        "UPDATE approvals SET state = 'expired' WHERE approval_id = ?",
                        (approval_id,),
                    )
                    self._conn.commit()
                    raise ApprovalError("approval expired")
                self._conn.execute(
                    """
                    UPDATE approvals
                       SET state = 'approved', approved_by = ?, approved_at = ?
                     WHERE approval_id = ?
                    """,
                    (approver, stamp, approval_id),
                )
                self._conn.commit()
            except ApprovalError:
                if self._conn.in_transaction:
                    self._conn.commit()
                raise
            except Exception:
                self._conn.rollback()
                raise
        return {
            "approval_id": approval_id,
            "state": "approved",
            "approved_by": approver,
        }

    # ------------------------------------------------------------- 核销
    def consume(
        self,
        approval_id: str,
        *,
        action: str,
        target: str,
        requester: str,
        now: float | None = None,
    ) -> None:
        """一次性核销；不匹配或不满足条件时抛 ``ApprovalError``。"""
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._get_locked(approval_id)
                if row is None:
                    raise ApprovalError(f"unknown approval {approval_id!r}")
                if row["state"] != "approved":
                    raise ApprovalError(
                        f"approval state is {row['state']!r}, not approved"
                    )
                if float(row["expires_at"]) <= stamp:
                    self._conn.execute(
                        "UPDATE approvals SET state = 'expired' WHERE approval_id = ?",
                        (approval_id,),
                    )
                    self._conn.commit()
                    raise ApprovalError("approval expired")
                if row["action"] != action or row["target"] != target:
                    raise ApprovalError(
                        f"approval scope mismatch: {row['action']}@{row['target']} "
                        f"!= {action}@{target}"
                    )
                if row["requester"] != requester:
                    raise ApprovalError(
                        f"approval belongs to {row['requester']!r}, not {requester!r}"
                    )
                self._conn.execute(
                    "UPDATE approvals SET state = 'consumed', consumed_at = ? "
                    "WHERE approval_id = ?",
                    (stamp, approval_id),
                )
                self._conn.commit()
            except ApprovalError:
                if self._conn.in_transaction:
                    self._conn.commit()
                raise
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------- 查询
    def status(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._get_locked(approval_id)
        if row is None:
            return None
        return {
            "approval_id": str(row["approval_id"]),
            "action": str(row["action"]),
            "target": str(row["target"]),
            "requester": str(row["requester"]),
            "reason": str(row["reason"]),
            "state": str(row["state"]),
            "created_at": float(row["created_at"]),
            "expires_at": float(row["expires_at"]),
            "approved_by": str(row["approved_by"]),
            "approved_at": None
            if row["approved_at"] is None
            else float(row["approved_at"]),
            "consumed_at": (
                None if row["consumed_at"] is None else float(row["consumed_at"])
            ),
        }

    def expire_stale(self, *, now: float | None = None) -> int:
        """把过期未用的审批标记为 expired；返回受影响条数。"""
        stamp = time.time() if now is None else float(now)
        with self._lock, self._conn:
            cursor = self._conn.execute(
                "UPDATE approvals SET state = 'expired' "
                "WHERE state IN ('pending', 'approved') AND expires_at <= ?",
                (stamp,),
            )
        return cursor.rowcount

    def counts(self) -> dict[str, int]:
        result = dict.fromkeys(APPROVAL_STATES, 0)
        with self._lock:
            rows = self._conn.execute(
                "SELECT state, COUNT(*) AS n FROM approvals GROUP BY state"
            ).fetchall()
        for row in rows:
            result[str(row["state"])] = int(row["n"])
        return result

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            self._storage_guard.close()

    @property
    def path(self) -> str:
        return self._path

    def _get_locked(self, approval_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)
        ).fetchone()
