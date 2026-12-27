"""审计留存演练：按月归档 → 只读封存 → 裁撤后跨文件校验 → WORM 篡改检测 → 异地副本。

对应台账 §6.8 冻结的 S-P1-02 三个子项：

1. 保留期：``AuditLog.rows_before`` + ``AuditArchive.archive`` 导出按月 NDJSON，
   ``prune_archived`` 裁掉已归档行，``verify_chain`` 从归档链尾继续校验；
2. WORM：归档文件写后 ``chmod 0444``（尽力 ``chattr +i``），每份文件 sha256 入清单，
   篡改后 ``verify()`` 必须失败，并把失败写进审计链；
3. 异地留存：``replicate`` 复制到独立目录并对副本独立复算校验。

用法：
    python task_engine/scripts/drill/audit_retention.py \
        --dir task_io_logs/drill/audit_retention \
        --output task_io_logs/drill/audit_retention.json
"""

from __future__ import annotations

import argparse
import calendar
import json
import sys
import time
from pathlib import Path
from typing import Any

# 项目根目录（/opt/plugins）加入导入路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent.parent))

from task_engine.core.security import AuditLog
from task_engine.core.security.retention import AuditArchive, month_start

ACTOR = "drill-retention"
ROLES = ("auditor", "admin")


def _months_ago(months: int, day: int = 15) -> float:
    """上一个第 N 月的中午（UTC），用于把事件写进历史月份。"""
    broken = time.gmtime(time.time())
    year, month = broken.tm_year, broken.tm_mon - months
    while month <= 0:
        month += 12
        year -= 1
    return float(calendar.timegm((year, month, day, 12, 0, 0, 0, 0, 0)))


def _seed(log: AuditLog) -> dict[str, int]:
    """3 个历史月份各 40 条 + 当月 5 条（当月不应被归档）。"""
    counts: dict[str, int] = {}
    for months in (3, 2, 1):
        for index in range(40):
            log.record(
                actor=ACTOR,
                roles=ROLES,
                action="trade.submit",
                target=f"acct-{months}-{index}",
                outcome="ok",
                detail={"amount": index * 100, "month_offset": months},
                now=_months_ago(months) + index,
            )
        counts[f"month-{months}"] = 40
    for index in range(5):
        log.record(
            actor=ACTOR,
            roles=ROLES,
            action="trade.submit",
            target=f"acct-current-{index}",
            outcome="ok",
            detail={"amount": index},
        )
    counts["current"] = 5
    return counts


def _tamper_first_file(archive: AuditArchive) -> dict[str, Any]:
    """模拟越权改写归档文件（先绕过只读位，再改字节），返回篡改与检测结果。"""
    target = archive.files[0]
    original = target.read_bytes()
    replaced = original.replace(b'"outcome": "ok"', b'"outcome": "no"', 1)
    if replaced == original:
        raise RuntimeError("tamper probe did not change any byte; check record layout")
    target.chmod(0o644)  # 攻击者/错误配置绕过 WORM 只读位
    target.write_bytes(replaced)
    detected = archive.verify()
    target.chmod(0o644)
    target.write_bytes(original)
    target.chmod(0o444)
    restored = archive.verify()
    return {
        "file": target.name,
        "bytes_before": len(original),
        "bytes_after": len(replaced),
        "detected": detected,
        "after_restore": restored,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dir",
        default="task_io_logs/drill/audit_retention",
        help="演练工作目录（归档与异地副本放在其子目录）",
    )
    parser.add_argument("--output", default="task_io_logs/drill/audit_retention.json")
    args = parser.parse_args()

    work = Path(args.dir)
    work.mkdir(parents=True, exist_ok=True)
    db_path = work / "audit.db"
    for stale in (db_path, Path(f"{db_path}-wal"), Path(f"{db_path}-shm")):
        if stale.exists():
            stale.unlink()

    output: dict[str, Any] = {
        "generated_at": time.time(),
        "scenario": "audit_retention",
        "all_passed": False,
        "scenarios": {},
    }
    checks: dict[str, Any] = {}
    log = AuditLog(db_path)
    try:
        seeded = _seed(log)
        checks["seeded"] = seeded
        checks["chain_before"] = log.verify_chain()
        print(f"  写入 {log.count()} 条审计事件，链完整={checks['chain_before'][0]}")

        archive = AuditArchive(work / "archive")
        info = archive.archive(log, until_ts=month_start())
        checks["archive"] = info
        checks["archive_stats"] = archive.stats()
        checks["archive_verify"] = archive.verify()
        print(
            f"  归档 {info['files']} 个文件 / {info['records']} 条（新增 {len(info['written'])}），"
            f"校验={checks['archive_verify']['ok']}"
        )

        deleted = log.prune_archived(info["last_seq"], info["last_hash"])
        checks["prune"] = {
            "deleted": deleted,
            "archived_until_seq": log.archived_until_seq,
            "remaining": log.count(),
            "chain_after_prune": log.verify_chain(),
        }
        print(
            f"  裁撤 {deleted} 条，剩余 {log.count()} 条，"
            f"裁撤后链完整={checks['prune']['chain_after_prune'][0]}"
        )

        log.record(
            actor=ACTOR,
            roles=("auditor",),
            action="audit.archive.verify",
            target=str(archive.directory),
            outcome="ok" if checks["archive_verify"]["ok"] else "failed",
            detail={
                "files": checks["archive_verify"]["files"],
                "records": checks["archive_verify"]["records"],
            },
        )
        checks["chain_after_append"] = log.verify_chain()

        tamper = _tamper_first_file(archive)
        checks["tamper"] = tamper
        log.record(
            actor=ACTOR,
            roles=("auditor",),
            action="audit.archive.verify",
            target=str(archive.directory),
            outcome="ok" if tamper["detected"]["ok"] else "failed",
            detail={
                "file": tamper["file"],
                "reason": tamper["detected"]["reason"],
                "first_bad": tamper["detected"]["first_bad"],
            },
        )
        checks["chain_after_tamper_record"] = log.verify_chain()
        print(
            f"  篡改 {tamper['file']} → 检测={'失败' if not tamper['detected']['ok'] else '未检测到'}"
            f"（{tamper['detected']['reason']}），恢复后校验={tamper['after_restore']['ok']}"
        )

        replica = archive.replicate(work / "replica")
        checks["replica"] = replica
        print(
            f"  异地副本 {replica['dir']}：文件 {replica['files']} 个，校验={replica['ok']}"
        )

        checks["live_stats"] = log.stats()
        output["scenarios"] = checks
        output["all_passed"] = bool(
            checks["chain_before"][0]
            and checks["archive_verify"]["ok"]
            and checks["prune"]["chain_after_prune"][0]
            and checks["chain_after_append"][0]
            and not tamper["detected"]["ok"]
            and tamper["after_restore"]["ok"]
            and replica["ok"]
            and checks["live_stats"]["chain_intact"]
            and checks["prune"]["remaining"] > 0
        )
    except Exception as exc:  # noqa: BLE001 - 演练失败必须留下证据
        output["all_passed"] = False
        output["error"] = f"{type(exc).__name__}: {exc}"
        output["scenarios"] = checks
        print(f"  FAIL: {type(exc).__name__}: {exc}")
    finally:
        log.close()

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(output, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )
    print(f"\n证据已保存: {output_path}")
    return 0 if output["all_passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
