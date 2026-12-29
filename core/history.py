"""运行历史持久化（SQLite，零外部依赖）。

启用方式：设置环境变量 ``TASK_ENGINE_HISTORY_DB`` 指向数据库文件，
引擎启动时通过 ``--history-db`` 自动设置；未设置则不写历史。

表结构只保留最近 ``keep_per_service`` 条/服务，避免长期运行无限膨胀。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

from task_engine.core.storage_guard import open_guarded_sqlite

logger = logging.getLogger(__name__)

_ENV_VAR = "TASK_ENGINE_HISTORY_DB"
_OFF_VALUES = {"", "0", "off", "none", "false"}
_MAX_RESULT_CHARS = 20_000
_MAX_ERROR_CHARS = 8_000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS run_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    service     TEXT    NOT NULL,
    ok          INTEGER NOT NULL,
    started_at  TEXT    NOT NULL,
    finished_at TEXT    NOT NULL,
    elapsed_ms  REAL    NOT NULL,
    result_json TEXT,
    error_text  TEXT
);
CREATE INDEX IF NOT EXISTS idx_run_history_service_id
    ON run_history (service, id DESC);
"""


def _dumps(value: Any, max_chars: int) -> str | None:
    """JSON 序列化；不可序列化时写入显式错误标记，而不是伪装成正常结果。"""
    if value is None:
        return None
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError) as exc:
        text = json.dumps(
            {
                "_serialization_error": f"{type(exc).__name__}: {exc}",
                "repr": repr(value)[:1_000],
            },
            ensure_ascii=False,
        )
    if len(text) > max_chars:
        text = text[:max_chars] + "…(truncated)"
    return text


class RunHistoryStore:
    """SQLite 运行历史存储；同一路径的实例通过 :meth:`from_env` 复用。"""

    def __init__(self, path: str | Path, *, keep_per_service: int = 500) -> None:
        if keep_per_service < 1:
            raise ValueError(f"keep_per_service must be >= 1, got {keep_per_service}")
        self._path = str(Path(path).expanduser().resolve())
        self._keep = keep_per_service
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn, self._storage_guard = open_guarded_sqlite(self._path, timeout=5.0)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(_SCHEMA)

    @property
    def path(self) -> str:
        return self._path

    @property
    def closed(self) -> bool:
        """是否已关闭；关闭后的实例不得再被缓存或查询。"""
        return self._closed

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError(f"RunHistoryStore is closed: {self._path}")

    def record(
        self,
        service: str,
        *,
        ok: bool,
        started_at: str,
        finished_at: str,
        elapsed_ms: float,
        result: Any = None,
        error: str | None = None,
    ) -> int:
        """写入一条执行记录并裁剪旧记录，返回记录 id。"""
        self._ensure_open()
        result_json = _dumps(result, _MAX_RESULT_CHARS)
        error_text = error[:_MAX_ERROR_CHARS] if error else None
        with self._lock, self._conn:
            cursor = self._conn.execute(
                """
                INSERT INTO run_history
                    (service, ok, started_at, finished_at, elapsed_ms,
                     result_json, error_text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    service,
                    int(ok),
                    started_at,
                    finished_at,
                    float(elapsed_ms),
                    result_json,
                    error_text,
                ),
            )
            run_id = int(cursor.lastrowid or 0)
            self._conn.execute(
                """
                DELETE FROM run_history
                 WHERE service = ?
                   AND id NOT IN (
                       SELECT id FROM run_history
                        WHERE service = ?
                        ORDER BY id DESC
                        LIMIT ?
                   )
                """,
                (service, service, self._keep),
            )
        return run_id

    def recent(
        self, service: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """按 id 倒序返回最近记录。"""
        self._ensure_open()
        if not 1 <= limit <= 500:
            raise ValueError(f"limit must be in [1, 500], got {limit}")
        sql = (
            "SELECT id, service, ok, started_at, finished_at, elapsed_ms, "
            "result_json, error_text FROM run_history"
        )
        params: list[Any] = []
        if service:
            sql += " WHERE service = ?"
            params.append(service)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(limit)

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def last_result(self, service: str) -> Any:
        """最近一次成功执行的 result；没有记录时返回 ``None``。"""
        self._ensure_open()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT result_json FROM run_history
                 WHERE service = ? AND ok = 1 AND result_json IS NOT NULL
                 ORDER BY id DESC LIMIT 1
                """,
                (service,),
            ).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["result_json"])
        except json.JSONDecodeError:
            logger.debug("history: invalid result_json for service=%s", service)
            return None

    def stats(self, service: str | None = None) -> dict[str, Any]:
        """执行计数与最近成功/失败时间（跨进程重启累计）。"""
        self._ensure_open()
        sql = (
            "SELECT COUNT(*) AS runs, "
            "COALESCE(SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END), 0) AS errors, "
            "MAX(CASE WHEN ok = 1 THEN finished_at END) AS last_ok_at, "
            "MAX(CASE WHEN ok = 0 THEN finished_at END) AS last_error_at "
            "FROM run_history"
        )
        params: list[Any] = []
        if service:
            sql += " WHERE service = ?"
            params.append(service)
        with self._lock:
            row = self._conn.execute(sql, params).fetchone()
        return {
            "runs": int(row["runs"]),
            "errors": int(row["errors"]),
            "last_ok_at": row["last_ok_at"],
            "last_error_at": row["last_error_at"],
        }

    def close(self, *, evict: bool = False) -> None:
        """幂等关闭；``evict=True`` 时同时移除缓存条目避免复用已关闭实例。"""
        with self._lock:
            if not self._closed:
                self._conn.close()
                self._storage_guard.close()
                self._closed = True
        if evict:
            with _CACHE_LOCK:
                if _CACHE.get(self._path) is self:
                    _CACHE.pop(self._path, None)

    @staticmethod
    def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        result = None
        if row["result_json"]:
            try:
                result = json.loads(row["result_json"])
            except json.JSONDecodeError:
                result = {"_invalid_json": True}
        return {
            "id": row["id"],
            "service": row["service"],
            "ok": bool(row["ok"]),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "elapsed_ms": row["elapsed_ms"],
            "result": result,
            "error": row["error_text"],
        }

    @classmethod
    def from_env(cls) -> RunHistoryStore | None:
        """按 ``TASK_ENGINE_HISTORY_DB`` 打开（并复用）存储；未配置返回 ``None``。"""
        raw = os.environ.get(_ENV_VAR, "").strip()
        if raw.lower() in _OFF_VALUES:
            return None
        key = str(Path(raw).expanduser().resolve())
        with _CACHE_LOCK:
            store = _CACHE.get(key)
            if store is not None and store.closed:
                _CACHE.pop(key, None)
                store = None
            if store is None:
                store = cls(key)
                _CACHE[key] = store
            return store

    def __enter__(self) -> RunHistoryStore:
        return self

    def __exit__(self, *_exc_info: object) -> None:
        self.close(evict=True)


_CACHE: dict[str, RunHistoryStore] = {}
_CACHE_LOCK = threading.Lock()
