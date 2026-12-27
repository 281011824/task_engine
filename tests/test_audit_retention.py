"""审计留存（S-P1-02）：按月归档、只读封存、裁撤后续链、WORM 篡改检测、异地副本。

覆盖台账 §6.8 冻结的三个子项应有的可验证行为：

- 归档按 UTC 月分片、一次写成、文件只读、清单记 sha256 与链尾；
- 裁掉已归档行后 ``verify_chain`` 仍完整，新事件续在归档链尾之后；
- 篡改归档（即使同步改清单哈希）必须被哈希链抓到；
- 崩溃/误操作导致的缺文件、多文件必须被判为不完整。
"""

from __future__ import annotations

import calendar
import hashlib
import json
import time
from pathlib import Path

import pytest
from task_engine.core.security import AuditArchive, AuditLog, month_start
from task_engine.core.security.retention import ErasureStore


def _months_ago(months: int, day: int = 15) -> float:
    broken = time.gmtime(time.time())
    year, month = broken.tm_year, broken.tm_mon - months
    while month <= 0:
        month += 12
        year -= 1
    return float(calendar.timegm((year, month, day, 12, 0, 0, 0, 0, 0)))


def _seed(
    log: AuditLog, months: tuple[int, ...] = (3, 2, 1), per_month: int = 4
) -> None:
    for offset in months:
        for index in range(per_month):
            log.record(
                actor="ops",
                roles=("admin",),
                action="trade.submit",
                target=f"acct-{offset}-{index}",
                outcome="ok",
                now=_months_ago(offset) + index,
            )


def test_archive_groups_by_month_and_seals_files(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        info = archive.archive(log, until_ts=month_start())
        assert info["files"] == 3
        assert info["records"] == 12
        assert len(info["written"]) == 3
        for path in archive.files:
            assert path.stat().st_mode & 0o777 == 0o444, "归档必须封成只读"
        stats = archive.stats()
        assert stats["records"] == 12
        assert stats["index_sha256"] is not None
        assert archive.verify()["ok"] is True
    finally:
        log.close()


def test_archive_is_idempotent(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        first = archive.archive(log, until_ts=month_start())
        again = archive.archive(log, until_ts=month_start())
        assert first["files"] == again["files"] == 3
        assert again["written"] == [], "重复归档不得改写已封存文件"
    finally:
        log.close()


def test_archive_refuses_backdated_event_into_sealed_month(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        archive.archive(log, until_ts=month_start())
        log.record(
            actor="ops",
            roles=("admin",),
            action="trade.submit",
            target="late",
            outcome="ok",
            now=_months_ago(2),
        )
        with pytest.raises(RuntimeError):
            archive.archive(log, until_ts=month_start())
    finally:
        log.close()


def test_verify_detects_byte_tampering(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        archive.archive(log, until_ts=month_start())
        target = archive.files[0]
        body = target.read_bytes()
        target.chmod(0o644)
        target.write_bytes(body.replace(b'"outcome": "ok"', b'"outcome": "no"', 1))
        report = archive.verify()
        assert report["ok"] is False
        assert report["first_bad"] == target.name
        assert "sha256" in str(report["reason"])
    finally:
        log.close()


def test_verify_detects_tampering_even_if_index_hash_is_updated(
    tmp_path: Path,
) -> None:
    """把清单哈希一起改掉也要被逐行哈希链抓到（清单不是唯一防线）。"""
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        directory = tmp_path / "archive"
        archive = AuditArchive(directory)
        archive.archive(log, until_ts=month_start())
        index_path = directory / "index.json"
        index = json.loads(index_path.read_text(encoding="utf-8"))
        name = sorted(index["files"])[0]
        target = directory / name
        body = target.read_bytes().replace(b'"outcome": "ok"', b'"outcome": "no"', 1)
        target.chmod(0o644)
        target.write_bytes(body)
        index["files"][name]["sha256"] = hashlib.sha256(body).hexdigest()
        index_path.write_text(json.dumps(index), encoding="utf-8")

        report = archive.verify()
        assert report["ok"] is False
        assert "hash" in str(report["reason"])
    finally:
        log.close()


def test_verify_detects_missing_and_extra_files(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        archive.archive(log, until_ts=month_start())
        newest = archive.files[-1]
        newest.chmod(0o644)
        newest.unlink()
        missing = archive.verify()
        assert missing["ok"] is False
        assert "missing" in str(missing["reason"])

        (archive.directory / "audit-199901.jsonl").write_text("{}\n", encoding="utf-8")
        extra = archive.verify()
        assert extra["ok"] is False
        assert "unexpected" in str(extra["reason"])
    finally:
        log.close()


def test_prune_keeps_chain_valid_and_continues_it(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        log.record(
            actor="ops",
            roles=("admin",),
            action="trade.settle",
            target="now",
            outcome="ok",
        )
        archive = AuditArchive(tmp_path / "archive")
        info = archive.archive(log, until_ts=month_start())
        deleted = log.prune_archived(info["last_seq"], info["last_hash"])
        assert deleted == info["records"]
        assert log.verify_chain() == (True, None), "裁撤后链必须仍然完整"
        assert log.archived_until_seq == info["last_seq"]

        log.record(
            actor="ops",
            roles=("admin",),
            action="audit.archive.verify",
            target="x",
            outcome="ok",
        )
        assert log.verify_chain() == (True, None), "新事件必须续在归档链尾之后"
        assert log.stats()["archived_until_seq"] == info["last_seq"]
        assert log.count() == 2
    finally:
        log.close()


def test_prune_rejects_wrong_anchor(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        info = archive.archive(log, until_ts=month_start())
        with pytest.raises(ValueError):
            log.prune_archived(info["last_seq"], "f" * 64)
        with pytest.raises(ValueError):
            log.prune_archived(10_000, info["last_hash"])
        assert log.count() == 12, "锚点不匹配时不得删除任何行"
    finally:
        log.close()


def test_replicate_copies_and_verifies_independently(tmp_path: Path) -> None:
    log = AuditLog(tmp_path / "audit.db")
    try:
        _seed(log)
        archive = AuditArchive(tmp_path / "archive")
        archive.archive(log, until_ts=month_start())
        report = archive.replicate(tmp_path / "replica")
        assert report["ok"] is True
        assert report["files"] == 3
        assert len(report["sha256"]) == 4  # 3 份归档 + index.json
        replica = AuditArchive(tmp_path / "replica", immutable=False)
        assert replica.verify()["ok"] is True
        for path in replica.files:
            assert path.stat().st_mode & 0o777 == 0o444, "副本也必须按只读留存"
    finally:
        log.close()


def test_month_start_is_utc_month_boundary() -> None:
    boundary = month_start(time.time())
    broken = time.gmtime(boundary)
    assert (broken.tm_mday, broken.tm_hour, broken.tm_min) == (1, 0, 0)


# ---------------------------------------------------------------- 纠删码冗余（4+1）
def _seal_one(tmp_path: Path, body: bytes | None = None) -> tuple[Path, ErasureStore]:
    source = tmp_path / "audit-202601.jsonl"
    source.write_bytes(body or b'{"seq": 1, "outcome": "ok"}\n' * 60 + b"tail")
    store = ErasureStore(tmp_path / "parity")
    store.seal(source)
    return source, store


def test_erasure_store_uses_25_percent_overhead(tmp_path: Path) -> None:
    source, store = _seal_one(tmp_path)
    stats = store.stats()
    assert stats["data_shards"] == 4
    assert stats["overhead_ratio"] == 1.25, "4+1 纠删码只能多占 25%，不是整份副本"
    assert len(list((tmp_path / "parity").glob("*.d*"))) == 4
    assert store.verify()["ok"] is True
    for shard in (tmp_path / "parity").glob("audit-*.jsonl.*"):
        assert shard.stat().st_mode & 0o777 == 0o444
    assert len(source.read_bytes()) == stats["logical_bytes"]


def test_erasure_store_recovers_single_lost_shard(tmp_path: Path) -> None:
    source, store = _seal_one(tmp_path)
    (tmp_path / "parity" / "audit-202601.jsonl.d2").unlink()
    report = store.verify()
    assert report["ok"] is False
    assert report["degraded"] == ["audit-202601.jsonl"]
    assert store.recover("audit-202601.jsonl") == source.read_bytes()
    assert store.repair("audit-202601.jsonl")["repaired"] == ["2"]
    assert store.verify()["ok"] is True


def test_erasure_store_detects_corruption_and_repairs(tmp_path: Path) -> None:
    source, store = _seal_one(tmp_path)
    shard = tmp_path / "parity" / "audit-202601.jsonl.d0"
    shard.chmod(0o644)
    body = bytearray(shard.read_bytes())
    body[0] ^= 0xFF
    shard.write_bytes(bytes(body))
    assert any("hash mismatch" in item for item in store.verify()["bad_shards"])
    assert store.recover("audit-202601.jsonl") == source.read_bytes()
    store.repair("audit-202601.jsonl")
    assert store.verify()["ok"] is True


def test_erasure_store_refuses_two_lost_shards(tmp_path: Path) -> None:
    _, store = _seal_one(tmp_path)
    for suffix in ("d0", "d3"):
        (tmp_path / "parity" / f"audit-202601.jsonl.{suffix}").unlink()
    assert store.verify()["unrecoverable"] == ["audit-202601.jsonl"]
    with pytest.raises(RuntimeError):
        store.recover("audit-202601.jsonl")


def test_erasure_store_handles_unaligned_length(tmp_path: Path) -> None:
    body = b"x" * 1003  # 不能被 4 整除，必须靠 length 截断还原
    source, store = _seal_one(tmp_path, body)
    assert store.recover("audit-202601.jsonl") == source.read_bytes()
