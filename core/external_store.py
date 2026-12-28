"""外部任务租约与指令的 SQLite 持久化后端（F-04）。

设计要点：

* **单写者与本地文件系统守卫。** 复用 :func:`task_engine.core.storage_guard.open_guarded_sqlite`，
  与 JobQueue/Audit 等 SQLite 台账一样默认拒绝 NFS/CIFS 并持有跨进程写者锁。
* **写操作事务化、失败即回滚。** 每次变更先在事务里落盘，调用方确认成功后才更新
  内存视图；序列化失败、磁盘错误或损坏的库都抛 :class:`ExternalStoreError`，
  不保留半截状态，也不静默降级成内存模式。
* **完整字段持久化。** 租约保存 ``task_id/name/pid/endpoint/status/registered_at/
  last_heartbeat/runs/errors/last_result/meta/generation/data_plane/data_plane_at``；
  指令保存 ``command_id/command/created_at/expires_at/deliveries/last_delivered_at/
  next_delivery_at/acknowledged_at/outcome/result/error``。
* **重启补偿数据基础。** ``external_meta`` 持久化单调递增的 ``generation_seq``，
  重启后不会重用代际；未 ACK 指令按原 ``command_id`` 保留投递计数与重投时间。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from task_engine.core.external import (
    COMMAND_OUTCOMES,
    COMMANDS,
    LOST,
    PAUSED,
    RUNNING,
    STOPPED,
    ExternalCommand,
    ExternalTask,
)
from task_engine.core.storage_guard import open_guarded_sqlite

_VALID_STATUSES = (RUNNING, PAUSED, LOST, STOPPED)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS external_tasks (
    task_id          TEXT PRIMARY KEY,
    name             TEXT NOT NULL,
    pid              INTEGER,
    endpoint         TEXT NOT NULL,
    status           TEXT NOT NULL,
    registered_at    REAL NOT NULL,
    last_heartbeat   REAL NOT NULL,
    runs             INTEGER NOT NULL,
    errors           INTEGER NOT NULL,
    last_result_json TEXT NOT NULL,
    meta_json        TEXT NOT NULL,
    generation       INTEGER NOT NULL,
    data_plane_json  TEXT,
    data_plane_at    REAL
);
CREATE INDEX IF NOT EXISTS idx_external_tasks_name ON external_tasks (name);
CREATE TABLE IF NOT EXISTS external_commands (
    task_id           TEXT NOT NULL,
    command_id        TEXT NOT NULL,
    command           TEXT NOT NULL,
    created_at        REAL NOT NULL,
    expires_at        REAL NOT NULL,
    deliveries        INTEGER NOT NULL,
    last_delivered_at REAL,
    next_delivery_at  REAL NOT NULL,
    acknowledged_at   REAL,
    outcome           TEXT,
    result_json       TEXT,
    error             TEXT,
    PRIMARY KEY (task_id, command_id),
    FOREIGN KEY (task_id) REFERENCES external_tasks(task_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_external_commands_task
    ON external_commands (task_id, created_at, command_id);
CREATE TABLE IF NOT EXISTS external_meta (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
"""

_UPSERT_TASK_SQL = """
INSERT INTO external_tasks (
    task_id, name, pid, endpoint, status, registered_at, last_heartbeat,
    runs, errors, last_result_json, meta_json, generation,
    data_plane_json, data_plane_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(task_id) DO UPDATE SET
    name             = excluded.name,
    pid              = excluded.pid,
    endpoint         = excluded.endpoint,
    status           = excluded.status,
    registered_at    = excluded.registered_at,
    last_heartbeat   = excluded.last_heartbeat,
    runs             = excluded.runs,
    errors           = excluded.errors,
    last_result_json = excluded.last_result_json,
    meta_json        = excluded.meta_json,
    generation       = excluded.generation,
    data_plane_json  = excluded.data_plane_json,
    data_plane_at    = excluded.data_plane_at
"""

_UPSERT_COMMAND_SQL = """
INSERT INTO external_commands (
    task_id, command_id, command, created_at, expires_at, deliveries,
    last_delivered_at, next_delivery_at, acknowledged_at, outcome,
    result_json, error
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(task_id, command_id) DO UPDATE SET
    command           = excluded.command,
    created_at        = excluded.created_at,
    expires_at        = excluded.expires_at,
    deliveries        = excluded.deliveries,
    last_delivered_at = excluded.last_delivered_at,
    next_delivery_at  = excluded.next_delivery_at,
    acknowledged_at   = excluded.acknowledged_at,
    outcome           = excluded.outcome,
    result_json       = excluded.result_json,
    error             = excluded.error
"""


class ExternalStoreError(RuntimeError):
    """外部任务持久化读写/序列化/加载失败；调用方必须显式失败。"""


class ExternalStoreClosed(ExternalStoreError):
    """持久化后端已关闭，拒绝继续读写。"""


def _dump_json(value: Any, *, field: str) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ExternalStoreError(
            f"无法序列化外部任务字段 {field}: {type(exc).__name__}: {exc}"
        ) from exc


def _parse_json(raw: str | None, *, field: str) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ExternalStoreError(
            f"外部任务库字段 {field} 不是合法 JSON: {exc}"
        ) from exc


class ExternalTaskStore:
    """外部任务注册表的 SQLite 后端；所有方法线程安全。"""

    def __init__(self, path: str | Path) -> None:
        raw = str(path).strip() if isinstance(path, str) else path
        if not raw:
            raise ValueError("external store path 不能为空")
        self._path = str(Path(raw).expanduser().resolve())
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn, self._storage_guard = open_guarded_sqlite(self._path, timeout=5.0)
        try:
            self._conn.row_factory = sqlite3.Row
            with self._lock, self._conn:
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=FULL")
                self._conn.execute("PRAGMA busy_timeout=5000")
                self._conn.execute("PRAGMA foreign_keys=ON")
                self._conn.executescript(_SCHEMA)
        except BaseException:
            try:
                self._conn.close()
            finally:
                self._storage_guard.close()
            raise

    # ------------------------------------------------------------------ 属性
    @property
    def path(self) -> str:
        return self._path

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def durability(self) -> str:
        with self._lock:
            sync = int(self._db.execute("PRAGMA synchronous").fetchone()[0])
            journal = str(self._db.execute("PRAGMA journal_mode").fetchone()[0])
        sync_name = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}.get(sync, str(sync))
        return f"sqlite-{journal}-synchronous={sync_name}"

    @property
    def _db(self) -> sqlite3.Connection:
        if self._closed:
            raise ExternalStoreClosed(f"external task store {self._path} is closed")
        return self._conn

    def ensure_open(self) -> None:
        """关闭后显式失败，而不是让调用方拿到过期的内存视图。"""
        with self._lock:
            self._db  # noqa: B018 - 触发关闭检查

    @contextmanager
    def _write_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._db
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise

    # ------------------------------------------------------------------ 加载
    def load_state(self) -> tuple[dict[str, ExternalTask], int]:
        """全量加载租约/指令与单调代际；损坏数据显式失败。"""
        with self._lock:
            conn = self._db
            task_rows = conn.execute(
                "SELECT * FROM external_tasks ORDER BY registered_at, task_id"
            ).fetchall()
            command_rows = conn.execute(
                "SELECT * FROM external_commands "
                "ORDER BY task_id, created_at, command_id"
            ).fetchall()
            meta_row = conn.execute(
                "SELECT value FROM external_meta WHERE key = 'generation_seq'"
            ).fetchone()
        try:
            tasks: dict[str, ExternalTask] = {}
            for row in task_rows:
                task = self._task_from_row(row)
                tasks[task.task_id] = task
            for row in command_rows:
                task_id = str(row["task_id"])
                owner = tasks.get(task_id)
                if owner is None:
                    raise ExternalStoreError(
                        f"外部任务库存在孤立指令：task_id={task_id!r}, "
                        f"command_id={row['command_id']!r}"
                    )
                command = self._command_from_row(task_id, row)
                owner.commands[command.command_id] = command
            stored_generation = int(meta_row["value"]) if meta_row is not None else 0
            max_generation = max(
                (task.generation for task in tasks.values()), default=0
            )
            return tasks, max(stored_generation, max_generation)
        except ExternalStoreError:
            raise
        except (TypeError, ValueError, KeyError) as exc:
            raise ExternalStoreError(
                f"外部任务库 {self._path} 数据损坏: {type(exc).__name__}: {exc}"
            ) from exc

    def _task_from_row(self, row: sqlite3.Row) -> ExternalTask:
        task_id = str(row["task_id"])
        status = str(row["status"])
        if status not in _VALID_STATUSES:
            raise ExternalStoreError(f"外部任务 {task_id!r} 状态非法：{status!r}")
        meta = _parse_json(str(row["meta_json"]), field=f"meta[{task_id}]")
        if not isinstance(meta, dict):
            raise ExternalStoreError(f"外部任务 {task_id!r} meta 不是 JSON 对象")
        data_plane = _parse_json(row["data_plane_json"], field=f"data_plane[{task_id}]")
        if data_plane is not None and not isinstance(data_plane, dict):
            raise ExternalStoreError(
                f"外部任务 {task_id!r} data_plane 不是 JSON 对象或 null"
            )
        return ExternalTask(
            task_id=task_id,
            name=str(row["name"]),
            pid=None if row["pid"] is None else int(row["pid"]),
            endpoint=str(row["endpoint"]),
            status=status,
            registered_at=float(row["registered_at"]),
            last_heartbeat=float(row["last_heartbeat"]),
            runs=int(row["runs"]),
            errors=int(row["errors"]),
            last_result=_parse_json(
                str(row["last_result_json"]), field=f"last_result[{task_id}]"
            ),
            meta=meta,
            generation=int(row["generation"]),
            data_plane=data_plane,
            data_plane_at=(
                None if row["data_plane_at"] is None else float(row["data_plane_at"])
            ),
        )

    def _command_from_row(self, task_id: str, row: sqlite3.Row) -> ExternalCommand:
        command_id = str(row["command_id"])
        command = str(row["command"])
        if command not in COMMANDS:
            raise ExternalStoreError(
                f"外部任务 {task_id!r} 指令 {command_id!r} 非法：{command!r}"
            )
        outcome_raw = row["outcome"]
        outcome = None if outcome_raw is None else str(outcome_raw)
        if outcome is not None and outcome not in COMMAND_OUTCOMES:
            raise ExternalStoreError(
                f"外部任务 {task_id!r} 指令 {command_id!r} outcome 非法：{outcome!r}"
            )
        result_json = row["result_json"]
        result = (
            None
            if result_json is None
            else _parse_json(str(result_json), field=f"result[{task_id}/{command_id}]")
        )
        return ExternalCommand(
            command_id=command_id,
            command=command,
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            deliveries=int(row["deliveries"]),
            last_delivered_at=(
                None
                if row["last_delivered_at"] is None
                else float(row["last_delivered_at"])
            ),
            next_delivery_at=float(row["next_delivery_at"]),
            acknowledged_at=(
                None
                if row["acknowledged_at"] is None
                else float(row["acknowledged_at"])
            ),
            outcome=outcome,
            result=result,
            error=None if row["error"] is None else str(row["error"]),
        )

    # ------------------------------------------------------------------ 写入
    def _task_values(self, task: ExternalTask) -> tuple[Any, ...]:
        if not isinstance(task.meta, dict):
            raise ExternalStoreError(f"外部任务 {task.task_id!r} meta 必须是 dict")
        data_plane_json = (
            None
            if task.data_plane is None
            else _dump_json(task.data_plane, field=f"data_plane[{task.task_id}]")
        )
        return (
            task.task_id,
            task.name,
            task.pid,
            task.endpoint,
            task.status,
            float(task.registered_at),
            float(task.last_heartbeat),
            int(task.runs),
            int(task.errors),
            _dump_json(task.last_result, field=f"last_result[{task.task_id}]"),
            _dump_json(task.meta, field=f"meta[{task.task_id}]"),
            int(task.generation),
            data_plane_json,
            None if task.data_plane_at is None else float(task.data_plane_at),
        )

    def _command_values(
        self, task_id: str, command: ExternalCommand
    ) -> tuple[Any, ...]:
        result_json = (
            None
            if command.result is None
            else _dump_json(
                command.result, field=f"result[{task_id}/{command.command_id}]"
            )
        )
        return (
            task_id,
            command.command_id,
            command.command,
            float(command.created_at),
            float(command.expires_at),
            int(command.deliveries),
            None
            if command.last_delivered_at is None
            else float(command.last_delivered_at),
            float(command.next_delivery_at),
            None if command.acknowledged_at is None else float(command.acknowledged_at),
            command.outcome,
            result_json,
            command.error,
        )

    @staticmethod
    def _write_generation(conn: sqlite3.Connection, generation_seq: int) -> None:
        conn.execute(
            """
            INSERT INTO external_meta (key, value) VALUES ('generation_seq', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (int(generation_seq),),
        )

    def upsert_task(
        self, task: ExternalTask, *, generation_seq: int | None = None
    ) -> None:
        values = self._task_values(task)
        with self._write_tx() as conn:
            conn.execute(_UPSERT_TASK_SQL, values)
            if generation_seq is not None:
                self._write_generation(conn, generation_seq)

    def upsert_tasks(
        self,
        tasks: Iterable[ExternalTask],
        *,
        generation_seq: int | None = None,
    ) -> None:
        rows = [self._task_values(task) for task in tasks]
        if not rows and generation_seq is None:
            return
        with self._write_tx() as conn:
            for values in rows:
                conn.execute(_UPSERT_TASK_SQL, values)
            if generation_seq is not None:
                self._write_generation(conn, generation_seq)

    def replace_task(
        self,
        new_task: ExternalTask,
        delete_task_ids: Iterable[str],
        generation_seq: int,
    ) -> None:
        """原子清理被取代的旧租约并插入新租约，同时推进单调代际。"""
        stale = sorted({str(item) for item in delete_task_ids})
        values = self._task_values(new_task)
        with self._write_tx() as conn:
            for task_id in stale:
                conn.execute(
                    "DELETE FROM external_commands WHERE task_id = ?", (task_id,)
                )
                conn.execute("DELETE FROM external_tasks WHERE task_id = ?", (task_id,))
            conn.execute(_UPSERT_TASK_SQL, values)
            self._write_generation(conn, generation_seq)

    def delete_task(self, task_id: str) -> None:
        with self._write_tx() as conn:
            conn.execute("DELETE FROM external_commands WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM external_tasks WHERE task_id = ?", (task_id,))

    def upsert_command(self, task_id: str, command: ExternalCommand) -> None:
        values = self._command_values(task_id, command)
        with self._write_tx() as conn:
            conn.execute(_UPSERT_COMMAND_SQL, values)

    def upsert_task_commands(
        self,
        task: ExternalTask,
        commands: Iterable[ExternalCommand],
    ) -> None:
        """同一事务里更新任务（如续约心跳）与指令投递计数。"""
        task_values = self._task_values(task)
        command_rows = [
            self._command_values(task.task_id, command) for command in commands
        ]
        with self._write_tx() as conn:
            conn.execute(_UPSERT_TASK_SQL, task_values)
            for values in command_rows:
                conn.execute(_UPSERT_COMMAND_SQL, values)

    # ------------------------------------------------------------------ 关闭
    def close(self) -> None:
        """关闭连接并释放 StorageGuard 写者锁；重复调用安全。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._conn.close()
            finally:
                self._storage_guard.close()


__all__ = [
    "ExternalStoreClosed",
    "ExternalStoreError",
    "ExternalTaskStore",
]
