"""防篡改审计：只追加 + 哈希链。

为什么用哈希链而不是“再写一张日志表”：改写/删除任意一行都会让后续行的
``prev_hash`` 对不上，``verify_chain()`` 能直接定位首个损坏序号；不需要外部
WORM 存储也能给出可验证的完整性证据。

为什么 ``synchronous=FULL``：审计丢了就无法追责，这里不接受“掉电丢最后几条”。
代价是每条一次 fsync，写入吞吐低于业务表，这是安全与性能的有意取舍。

为什么不在审计里做异步批量写：崩溃时队列里的记录会一起消失，等于审计可被
“制造崩溃”绕过。
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Final

from task_engine.common.redaction import redact
from task_engine.core.storage_guard import open_guarded_sqlite

log = logging.getLogger(__name__)

GENESIS_HASH: Final = "0" * 64
_MAX_DETAIL_CHARS: Final = 4000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          REAL NOT NULL,
    actor       TEXT NOT NULL,
    roles       TEXT NOT NULL,
    action      TEXT NOT NULL,
    target      TEXT NOT NULL,
    outcome     TEXT NOT NULL,
    detail_json TEXT NOT NULL,
    prev_hash   TEXT NOT NULL,
    hash        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_events_action ON audit_events (action, seq);
CREATE INDEX IF NOT EXISTS idx_audit_events_actor ON audit_events (actor, seq);
CREATE TABLE IF NOT EXISTS audit_prune_state (
    id                 INTEGER PRIMARY KEY CHECK (id = 1),
    archived_until_seq INTEGER NOT NULL,
    anchor_hash        TEXT NOT NULL,
    updated_at         REAL NOT NULL
);
"""


def _canonical(
    ts: float,
    actor: str,
    roles: str,
    action: str,
    target: str,
    outcome: str,
    detail_json: str,
    prev_hash: str,
) -> str:
    """规范化待哈希内容：字段顺序固定、分隔符固定，保证跨进程可复算。"""
    payload = {
        "ts": f"{ts:.6f}",
        "actor": actor,
        "roles": roles,
        "action": action,
        "target": target,
        "outcome": outcome,
        "detail": detail_json,
        "prev": prev_hash,
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def hash_event(
    *,
    ts: float,
    actor: str,
    roles: str,
    action: str,
    target: str,
    outcome: str,
    detail_json: str,
    prev_hash: str,
) -> str:
    """复算单条事件的哈希；归档校验与写入必须用同一个函数。"""
    return hashlib.sha256(
        _canonical(
            ts=ts,
            actor=actor,
            roles=roles,
            action=action,
            target=target,
            outcome=outcome,
            detail_json=detail_json,
            prev_hash=prev_hash,
        ).encode("utf-8")
    ).hexdigest()


class AuditLog:
    """SQLite 审计台账；线程安全，单进程单写者。"""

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

    # ------------------------------------------------------------- 写入
    def record(
        self,
        *,
        actor: str,
        roles: tuple[str, ...] | list[str],
        action: str,
        target: str,
        outcome: str,
        detail: dict[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """追加一条审计事件；detail 在落库前脱敏。

        写入失败直接抛出：调用方必须让请求失败，不允许“业务成功、审计丢失”。

        ``now`` 只用于回放/演练（把事件写进历史月份以验证归档），生产写入不传。
        """
        if not actor:
            raise ValueError("audit actor must be non-empty")
        stamp = time.time() if now is None else float(now)
        roles_text = ",".join(sorted(roles))
        detail_json = self._encode_detail(detail)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT hash FROM audit_events ORDER BY seq DESC LIMIT 1"
                ).fetchone()
                if row is None:
                    # 已归档并裁空台账时，链起点是归档链尾，不是创世哈希
                    prev_hash, _ = self._prune_state_locked()
                else:
                    prev_hash = str(row["hash"])
                digest = hash_event(
                    ts=stamp,
                    actor=actor,
                    roles=roles_text,
                    action=action,
                    target=target,
                    outcome=outcome,
                    detail_json=detail_json,
                    prev_hash=prev_hash,
                )
                cursor = self._conn.execute(
                    """
                    INSERT INTO audit_events
                        (ts, actor, roles, action, target, outcome,
                         detail_json, prev_hash, hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        stamp,
                        actor,
                        roles_text,
                        action,
                        target,
                        outcome,
                        detail_json,
                        prev_hash,
                        digest,
                    ),
                )
                seq = int(cursor.lastrowid or 0)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return {
            "seq": seq,
            "ts": stamp,
            "actor": actor,
            "roles": roles_text,
            "action": action,
            "target": target,
            "outcome": outcome,
            "detail": detail,
            "hash": digest,
        }

    @staticmethod
    def _encode_detail(detail: dict[str, Any] | None) -> str:
        if detail is None:
            return "{}"
        safe = redact(detail)
        try:
            text = json.dumps(safe, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError) as exc:
            # 审计不能因为 detail 怪类型而丢记录：退化为可读文本，但显式标注
            log.warning("audit detail is not JSON-serializable (%s), storing repr", exc)
            text = json.dumps({"_unserializable": repr(safe)}, ensure_ascii=False)
        if len(text) > _MAX_DETAIL_CHARS:
            # 截断后仍必须是合法 JSON，否则 events()/归档解析会直接失败；
            # 用带原长度与预览的信封替代在字符串中途硬切。
            preview_budget = max(0, _MAX_DETAIL_CHARS - 160)
            text = json.dumps(
                {
                    "_truncated": True,
                    "_original_chars": len(text),
                    "_preview": text[:preview_budget],
                },
                ensure_ascii=False,
                sort_keys=True,
            )
        return text

    # ------------------------------------------------------------- 校验
    def verify_chain(self) -> tuple[bool, int | None]:
        """逐行复算哈希链；返回 (是否完整, 首个损坏的 seq)。

        若已归档并裁掉老事件，链的起点从 ``audit_prune_state.anchor_hash`` 续算：
        归档文件尾部 → 台账首行的 ``prev_hash`` 必须接得上，跨文件校验见
        ``core/security/retention.py``。
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, ts, actor, roles, action, target, outcome,
                       detail_json, prev_hash, hash
                  FROM audit_events ORDER BY seq
                """
            ).fetchall()
            anchor_hash, _ = self._prune_state_locked()
        expected_prev = anchor_hash
        for row in rows:
            if str(row["prev_hash"]) != expected_prev:
                return False, int(row["seq"])
            digest = hash_event(
                ts=float(row["ts"]),
                actor=str(row["actor"]),
                roles=str(row["roles"]),
                action=str(row["action"]),
                target=str(row["target"]),
                outcome=str(row["outcome"]),
                detail_json=str(row["detail_json"]),
                prev_hash=expected_prev,
            )
            if digest != str(row["hash"]):
                return False, int(row["seq"])
            expected_prev = digest
        return True, None

    # ------------------------------------------------------------- 归档/裁撤
    def _prune_state_locked(self) -> tuple[str, int]:
        row = self._conn.execute(
            "SELECT archived_until_seq, anchor_hash FROM audit_prune_state WHERE id = 1"
        ).fetchone()
        if row is None:
            return GENESIS_HASH, 0
        return str(row["anchor_hash"]), int(row["archived_until_seq"])

    @property
    def archived_until_seq(self) -> int:
        """已归档并裁掉的最大 seq（0 表示从未归档）。"""
        with self._lock:
            _, seq = self._prune_state_locked()
        return seq

    def rows_before(self, until_ts: float) -> list[dict[str, Any]]:
        """返回 ``ts < until_ts`` 的全部事件（含哈希列），按 seq 升序。"""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT seq, ts, actor, roles, action, target, outcome,
                       detail_json, prev_hash, hash
                  FROM audit_events WHERE ts < ? ORDER BY seq
                """,
                (float(until_ts),),
            ).fetchall()
        return [
            {
                "seq": int(row["seq"]),
                "ts": float(row["ts"]),
                "actor": str(row["actor"]),
                "roles": str(row["roles"]),
                "action": str(row["action"]),
                "target": str(row["target"]),
                "outcome": str(row["outcome"]),
                "detail_json": str(row["detail_json"]),
                "prev_hash": str(row["prev_hash"]),
                "hash": str(row["hash"]),
            }
            for row in rows
        ]

    def prune_archived(
        self, until_seq: int, anchor_hash: str, *, now: float | None = None
    ) -> int:
        """删除 ``seq <= until_seq`` 的已归档事件，并把链起点固定到 ``anchor_hash``。

        只允许单调前进，且 ``anchor_hash`` 必须等于台账里 ``until_seq`` 那一行的
        哈希 —— 防止用错误的锚点把链截断成“看起来完整”。
        """
        if until_seq < 1:
            raise ValueError(f"until_seq must be >= 1, got {until_seq}")
        if len(anchor_hash) != 64:
            raise ValueError("anchor_hash must be a 64-char sha256 hex digest")
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                hash_row = self._conn.execute(
                    "SELECT hash FROM audit_events WHERE seq = ?", (until_seq,)
                ).fetchone()
                if hash_row is None:
                    raise ValueError(
                        f"audit seq {until_seq} not found; cannot anchor the chain"
                    )
                if str(hash_row["hash"]) != anchor_hash:
                    raise ValueError(
                        f"anchor mismatch at seq {until_seq}: "
                        f"ledger has {str(hash_row['hash'])[:12]}…"
                    )
                _, already = self._prune_state_locked()
                if until_seq <= already:
                    self._conn.commit()
                    return 0
                cursor = self._conn.execute(
                    "DELETE FROM audit_events WHERE seq <= ?", (until_seq,)
                )
                self._conn.execute(
                    """
                    INSERT INTO audit_prune_state
                        (id, archived_until_seq, anchor_hash, updated_at)
                    VALUES (1, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        archived_until_seq = excluded.archived_until_seq,
                        anchor_hash = excluded.anchor_hash,
                        updated_at = excluded.updated_at
                    """,
                    (until_seq, anchor_hash, stamp),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return int(cursor.rowcount)

    # ------------------------------------------------------------- 查询
    def events(
        self,
        *,
        limit: int = 100,
        action: str | None = None,
        actor: str | None = None,
    ) -> list[dict[str, Any]]:
        if action is not None and actor is not None:
            sql = (
                "SELECT * FROM audit_events WHERE action = ? AND actor = ? "
                "ORDER BY seq DESC LIMIT ?"
            )
            params: list[Any] = [action, actor]
        elif action is not None:
            sql = (
                "SELECT * FROM audit_events WHERE action = ? ORDER BY seq DESC LIMIT ?"
            )
            params = [action]
        elif actor is not None:
            sql = "SELECT * FROM audit_events WHERE actor = ? ORDER BY seq DESC LIMIT ?"
            params = [actor]
        else:
            sql = "SELECT * FROM audit_events ORDER BY seq DESC LIMIT ?"
            params = []
        params.append(max(1, min(int(limit), 1000)))
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        events: list[dict[str, Any]] = []
        for row in rows:
            raw_detail = str(row["detail_json"])
            try:
                detail = json.loads(raw_detail)
            except json.JSONDecodeError:
                # 兼容旧版在字符串中间截断留下的非法 JSON：查询接口仍可读，
                # 但显式标注损坏，哈希链原值保持不变供 verify_chain 判定。
                detail = {"_invalid_json": True, "_preview": raw_detail[:500]}
            events.append(
                {
                    "seq": int(row["seq"]),
                    "ts": float(row["ts"]),
                    "actor": str(row["actor"]),
                    "roles": str(row["roles"]),
                    "action": str(row["action"]),
                    "target": str(row["target"]),
                    "outcome": str(row["outcome"]),
                    "detail": detail,
                    "hash": str(row["hash"]),
                }
            )
        return events

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM audit_events"
            ).fetchone()
        return int(row["n"])

    def close(self) -> None:
        with self._lock:
            self._conn.close()
            self._storage_guard.close()

    @property
    def path(self) -> str:
        return self._path

    def stats(self) -> dict[str, Any]:
        intact, bad_seq = self.verify_chain()
        return {
            "path": self._path,
            "events": self.count(),
            "archived_until_seq": self.archived_until_seq,
            "chain_intact": intact,
            "first_bad_seq": bad_seq,
            "durability": "sqlite-wal-synchronous=FULL",
        }
