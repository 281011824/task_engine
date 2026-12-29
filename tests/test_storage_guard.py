"""A-06：SQLite 网络文件系统拒绝与跨进程单写者锁。"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import task_engine.core.storage_guard as guard_mod
from task_engine.core.job_queue import JobQueueStore
from task_engine.core.security.audit import AuditLog
from task_engine.core.storage_guard import (
    ALLOW_NETWORK_FS_ENV,
    StorageGuardError,
    acquire_storage_guard,
    detect_filesystem_type,
    open_guarded_sqlite,
    parse_mountinfo,
)

_MOUNTINFO = (
    "10 1 0:1 / / rw - overlay overlay rw\n"
    "11 10 0:2 / /data rw - nfs4 nfs-server:/export rw\n"
    "12 11 0:3 / /data/local rw - ext4 /dev/sdb1 rw\n"
    "13 10 0:4 / /mnt/my\\040share rw - cifs //srv/share rw\n"
)


def _run_python(code: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop(ALLOW_NETWORK_FS_ENV, None)
    project_parent = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = project_parent
    return subprocess.run(
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=False,
    )


def test_parse_mountinfo_handles_escape_and_nested_mounts() -> None:
    entries = parse_mountinfo(_MOUNTINFO)
    assert ("/data", "nfs4") in entries
    assert ("/mnt/my share", "cifs") in entries
    assert detect_filesystem_type("/data/jobs.db", mountinfo_text=_MOUNTINFO) == "nfs4"
    assert (
        detect_filesystem_type("/data/local/jobs.db", mountinfo_text=_MOUNTINFO)
        == "ext4"
    )
    assert (
        detect_filesystem_type("/mnt/my share/jobs.db", mountinfo_text=_MOUNTINFO)
        == "cifs"
    )
    assert (
        detect_filesystem_type("/tmp/jobs.db", mountinfo_text=_MOUNTINFO) == "overlay"
    )


def test_detect_filesystem_unknown_when_unavailable(tmp_path: Path) -> None:
    assert detect_filesystem_type(tmp_path / "x.db", mountinfo_text="") == "unknown"
    assert (
        detect_filesystem_type(
            tmp_path / "x.db", mountinfo_path=str(tmp_path / "missing-mountinfo")
        )
        == "unknown"
    )


@pytest.mark.parametrize("fs_type", ["nfs", "nfs4", "cifs", "smb3"])
def test_network_filesystem_rejected_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fs_type: str
) -> None:
    monkeypatch.delenv(ALLOW_NETWORK_FS_ENV, raising=False)
    mountinfo = f"10 1 0:1 / / rw - {fs_type} server:/x rw\n"
    db = tmp_path / "jobs.db"
    with pytest.raises(StorageGuardError, match="网络文件系统"):
        acquire_storage_guard(db, mountinfo_text=mountinfo)
    assert not db.exists()
    assert not (tmp_path / "jobs.db.lock").exists()


def test_network_filesystem_requires_explicit_danger_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(ALLOW_NETWORK_FS_ENV, "1")
    mountinfo = "10 1 0:1 / / rw - nfs4 server:/x rw\n"
    with caplog.at_level("ERROR", logger=guard_mod.__name__):
        guard = acquire_storage_guard(tmp_path / "jobs.db", mountinfo_text=mountinfo)
    try:
        assert guard.fs_type == "nfs4"
        assert any(ALLOW_NETWORK_FS_ENV in record.message for record in caplog.records)
    finally:
        guard.close()


def test_store_init_rejects_network_filesystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ALLOW_NETWORK_FS_ENV, raising=False)
    monkeypatch.setattr(guard_mod, "detect_filesystem_type", lambda *a, **k: "nfs4")
    with pytest.raises(StorageGuardError, match="网络文件系统"):
        JobQueueStore(tmp_path / "jobs.db")
    assert not (tmp_path / "jobs.db").exists()


def test_store_init_network_fs_override_allows_and_closes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ALLOW_NETWORK_FS_ENV, "1")
    monkeypatch.setattr(guard_mod, "detect_filesystem_type", lambda *a, **k: "cifs")
    store = JobQueueStore(tmp_path / "jobs.db")
    try:
        assert store.durability.startswith("sqlite-wal")
    finally:
        store.close()


def test_same_process_reopen_allowed_but_cross_process_blocked(tmp_path: Path) -> None:
    db = tmp_path / "jobs.db"
    first = JobQueueStore(db)
    second = AuditLog(tmp_path / "audit.db")
    code = (
        "import sys\n"
        "from task_engine.core.job_queue import JobQueueStore\n"
        "s = JobQueueStore(sys.argv[1])\n"
        "s.close()\n"
    )
    try:
        # 同进程重开同一数据库允许（引用计数保证锁仍持有）
        reopened = JobQueueStore(db)
        reopened.close()
        blocked = _run_python(code, str(db))
        assert blocked.returncode != 0
        assert "单写者锁" in blocked.stderr
        assert "StorageGuardError" in blocked.stderr
    finally:
        second.close()
        first.close()
    allowed = _run_python(code, str(db))
    assert allowed.returncode == 0, allowed.stderr


def test_close_is_idempotent_and_releases_lock(tmp_path: Path) -> None:
    db = tmp_path / "history.db"
    conn, guard = open_guarded_sqlite(db)
    try:
        conn.execute("CREATE TABLE t (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
        guard.close()
        guard.close()
    again = acquire_storage_guard(db)
    again.close()


def test_open_guarded_sqlite_releases_lock_when_connect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "broken.db"

    def explode(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("connect failed")

    monkeypatch.setattr(guard_mod.sqlite3, "connect", explode)
    with pytest.raises(RuntimeError, match="connect failed"):
        open_guarded_sqlite(db)
    # 连接失败后锁已释放：同进程可立即重新获取
    guard = acquire_storage_guard(db)
    guard.close()


def test_store_guard_attributes_and_lock_file(tmp_path: Path) -> None:
    db = tmp_path / "audit.db"
    log = AuditLog(db)
    try:
        guard = log._storage_guard
        assert guard.path == str(db.resolve())
        assert Path(guard.lock_path).exists()
        assert guard.lock_path.endswith(".lock")
    finally:
        log.close()
